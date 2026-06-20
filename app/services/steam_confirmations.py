import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from app.core.steam_throttle import SteamThrottleTimeout, throttle_steam_web
from app.services.steam_guard import generate_confirmation_key

STEAM_MOBILECONF_URL = "https://steamcommunity.com/mobileconf"

_USER_AGENT = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"

CONFIRMATION_TYPE_NAMES = {
    1: "Generic",
    2: "Trade",
    3: "Market Listing",
    5: "Phone Change",
    6: "Account Recovery",
}


@dataclass
class Confirmation:
    id: str
    nonce: str
    type: int
    type_name: str
    creator_id: str
    headline: str
    summary: list[str]
    icon: str | None = None
    created_at: datetime | None = None


def _build_conf_params(
    identity_secret: str,
    device_id: str,
    steam_id: int,
    tag: str,
    timestamp: int | None = None,
) -> dict:
    if timestamp is None:
        timestamp = int(time.time())
    key = generate_confirmation_key(identity_secret, tag, timestamp)
    return {
        "p": device_id,
        "a": str(steam_id),
        "k": key,
        "t": str(timestamp),
        "m": "react",
        "tag": tag,
    }


def _build_cookies(steam_id: int, session_cookies: dict) -> dict:
    cookies = {
        "steamLoginSecure": session_cookies["steamLoginSecure"],
    }
    if "sessionid" in session_cookies:
        cookies["sessionid"] = session_cookies["sessionid"]
    return cookies


def _parse_steam_response(resp: httpx.Response) -> dict:
    """Validate an mobileconf HTTP response and return its JSON body.

    Steam signals throttling either via HTTP 429 or (less helpfully) via a 200
    response carrying ``{"success": false}``. We surface 429 explicitly so the
    caller can distinguish "rate limited" from "trade rejected".
    """
    if resp.status_code == 429:
        retry_after = resp.headers.get("retry-after")
        raise SteamRateLimitedError(
            "Steam is rate-limiting confirmation requests (HTTP 429). "
            "Please wait a few minutes before trying again."
            + (f" Retry after {retry_after}s." if retry_after else "")
        )
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise SteamConfirmationError(
            f"Steam returned HTTP {resp.status_code}"
        ) from exc
    try:
        return resp.json()
    except ValueError as exc:
        raise SteamConfirmationError("Unexpected non-JSON response from Steam") from exc


async def fetch_confirmations(
    identity_secret: str,
    device_id: str,
    steam_id: int,
    session_cookies: dict,
) -> list[Confirmation]:
    params = _build_conf_params(identity_secret, device_id, steam_id, "conf")
    cookies = _build_cookies(steam_id, session_cookies)

    await throttle_steam_web()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{STEAM_MOBILECONF_URL}/getlist",
            params=params,
            cookies=cookies,
            headers={"User-Agent": _USER_AGENT},
        )
    data = _parse_steam_response(resp)

    if not data.get("success"):
        if data.get("needauth") or data.get("needsauth"):
            raise SessionExpiredError("Steam session expired, please log in again")
        raise SteamConfirmationError(data.get("message", "Failed to fetch confirmations"))

    confirmations = []
    for conf in data.get("conf", []):
        conf_type = conf.get("type", 1)
        confirmations.append(Confirmation(
            id=str(conf["id"]),
            nonce=str(conf["nonce"]),
            type=conf_type,
            type_name=CONFIRMATION_TYPE_NAMES.get(conf_type, "Unknown"),
            creator_id=str(conf.get("creator_id", "")),
            headline=conf.get("headline", ""),
            summary=conf.get("summary", []),
            icon=conf.get("icon"),
            created_at=datetime.fromtimestamp(conf["creation_time"], tz=timezone.utc)
            if conf.get("creation_time")
            else None,
        ))

    return confirmations


async def respond_to_confirmation(
    identity_secret: str,
    device_id: str,
    steam_id: int,
    session_cookies: dict,
    conf_id: str,
    conf_nonce: str,
    action: str,
) -> bool:
    tag = "allow" if action == "accept" else "cancel"
    op = "allow" if action == "accept" else "cancel"

    params = _build_conf_params(identity_secret, device_id, steam_id, tag)
    params["op"] = op
    params["cid"] = conf_id
    params["ck"] = conf_nonce
    cookies = _build_cookies(steam_id, session_cookies)

    await throttle_steam_web()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{STEAM_MOBILECONF_URL}/ajaxop",
            params=params,
            cookies=cookies,
            headers={
                "User-Agent": _USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"https://steamcommunity.com/mobileconf/details/{conf_id}",
            },
        )
    data = _parse_steam_response(resp)

    if not data.get("success"):
        if data.get("needauth") or data.get("needsauth"):
            raise SessionExpiredError("Steam session expired, please log in again")
        return False

    return True


async def respond_to_confirmations_batch(
    identity_secret: str,
    device_id: str,
    steam_id: int,
    session_cookies: dict,
    confirmations: list[tuple[str, str]],
    action: str,
) -> bool:
    """Accept/cancel MANY confirmations in a single mobileconf/multiajaxop request.

    `confirmations` is a list of ``(conf_id, conf_nonce)`` tuples, all handled with
    the same action. Collapses N requests into 1, which is the key mitigation for
    rapid multi-select bursts tripping Steam's rate limit.

    Steam returns a single ``success`` flag for the whole batch (no per-item
    result), so this returns one bool for the chunk. Per the node-steamcommunity
    maintainer, batching *trade-acceptance* confirmations can time out Steam-side,
    so callers should serialize those and only batch declines / non-trade actions.
    """
    if not confirmations:
        return True

    tag = "allow" if action == "accept" else "cancel"
    op = tag

    params = _build_conf_params(identity_secret, device_id, steam_id, tag)
    params["op"] = op
    params["cid[]"] = [cid for cid, _ in confirmations]
    params["ck[]"] = [nonce for _, nonce in confirmations]
    cookies = _build_cookies(steam_id, session_cookies)

    await throttle_steam_web()
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            f"{STEAM_MOBILECONF_URL}/multiajaxop",
            data=params,
            cookies=cookies,
            headers={
                "User-Agent": _USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://steamcommunity.com/mobileconf/conf",
            },
        )
    data = _parse_steam_response(resp)

    if not data.get("success"):
        if data.get("needauth") or data.get("needsauth"):
            raise SessionExpiredError("Steam session expired, please log in again")
        return False

    return True


async def validate_session(steam_id: int, session_cookies: dict) -> bool:
    cookies = _build_cookies(steam_id, session_cookies)

    try:
        await throttle_steam_web()
    except SteamThrottleTimeout:
        # Couldn't check right now due to throttling — assume still valid rather
        # than wrongly clearing the session.
        return True

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"https://steamcommunity.com/profiles/{steam_id}",
                cookies=cookies,
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=False,
            )
            # Only a redirect to the login page is positive proof the session is
            # dead. Treat any other non-200 (429 rate-limit, 5xx, etc.) as
            # inconclusive and assume valid — a transient error must never cause
            # the caller to wipe a working session.
            if resp.status_code in (301, 302):
                location = resp.headers.get("location", "")
                return "login" not in location.lower()
            return True
    except httpx.HTTPError:
        # Network/transport error is inconclusive — don't destroy the session.
        return True


class SteamConfirmationError(Exception):
    pass


class SessionExpiredError(SteamConfirmationError):
    pass


class SteamRateLimitedError(SteamConfirmationError):
    """Steam returned HTTP 429 — the shared IP bucket is being throttled."""
    pass
