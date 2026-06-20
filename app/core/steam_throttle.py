"""Global outbound throttle for steamcommunity.com requests.

All Steam confirmation/session traffic egresses from a single server IP, so Steam
applies one shared per-IP rate-limit bucket across every user and account. Without
throttling, two users (or one user bulk-confirming many trades) can collectively
burst enough requests to trigger a multi-hour IP ban that locks out everyone.

This module reserves globally-spaced time-slots in Redis so that outbound requests
are serialized and paced across the whole process (and across workers, since the
state lives in Redis), regardless of which user triggered them.
"""

import asyncio

from app.config import settings
from app.core.redis import get_redis

# Atomically reserve the next time-slot for an outbound Steam request and return
# how long (ms) the caller must wait before proceeding.
#   KEYS[1] = throttle key
#   ARGV[1] = interval_ms, ARGV[2] = max_wait_ms, ARGV[3] = ttl_ms
# `now` is read from the Redis server clock (via TIME) so every caller — across
# workers and processes — measures slots against one shared clock; no client
# wall-clock skew. Returns the delay in ms (>= 0) the caller should sleep, or -1
# (without reserving) if the projected wait would exceed max_wait, so callers
# back off instead of queueing forever during a flood.
_RESERVE_SLOT_LUA = """
local t = redis.call('TIME')
local now = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local last = tonumber(redis.call('get', KEYS[1]) or '0')
local interval = tonumber(ARGV[1])
local max_wait = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local next_allowed = now
if (last + interval) > now then
    next_allowed = last + interval
end
if (next_allowed - now) > max_wait then
    return -1
end
redis.call('set', KEYS[1], next_allowed, 'PX', ttl)
return next_allowed - now
"""

DEFAULT_THROTTLE_KEY = "steam:throttle:steamcommunity"
_SLOT_TTL_MS = 60000


class SteamThrottleTimeout(Exception):
    """Raised when too many Steam requests are queued to wait for a slot."""


async def throttle_steam_web(key: str = DEFAULT_THROTTLE_KEY) -> None:
    """Block until it is safe to send the next outbound steamcommunity.com request.

    Reserves a globally-spaced slot in Redis (clock read server-side), then sleeps
    for the returned delay. Raises SteamThrottleTimeout if the queue is so deep
    that the wait would exceed STEAM_THROTTLE_MAX_WAIT_S.
    """
    r = await get_redis()
    interval = settings.STEAM_WEB_MIN_INTERVAL_MS
    max_wait_ms = int(settings.STEAM_THROTTLE_MAX_WAIT_S * 1000)

    result = await r.eval(_RESERVE_SLOT_LUA, 1, key, interval, max_wait_ms, _SLOT_TTL_MS)
    delay_ms = int(result)
    if delay_ms < 0:
        raise SteamThrottleTimeout(
            "Steam request queue is full right now. Please retry in a moment."
        )

    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000.0)
