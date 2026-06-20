"""Background batch-confirmation jobs with Redis-backed progress.

Bulk confirmations are paced through the global Steam throttle, so a batch of N
items can take a while. To keep the HTTP request fast and let the frontend show
incremental progress ("3/10 confirmed"), the actual work runs in a background
asyncio task and reports progress into Redis. The frontend polls a status
endpoint that reads that progress.

Progress state (stored in Redis under ``conf_batch_job:{job_id}``)::

    {
      "job_id", "account_id", "account_name", "user_id",
      "actor_type", "actor_id", "action",
      "status": "pending" | "running" | "done",
      "total", "completed", "succeeded", "failed",
      "results": [{"id", "success", "error"}],
      "error": null | "rate_limited" | "session_expired" | <message>,
    }
"""

import asyncio
import json
import logging
import secrets

from app.config import settings
from app.core.audit import record_audit
from app.core.redis import get_redis
from app.core.steam_throttle import SteamThrottleTimeout
from app.database import async_session_factory
from app.models.steam_account import SteamAccount
from app.services.steam_confirmations import (
    SessionExpiredError,
    SteamConfirmationError,
    SteamRateLimitedError,
    fetch_confirmations,
    respond_to_confirmation,
    respond_to_confirmations_batch,
)

logger = logging.getLogger("steam_auth.jobs")

TRADE_CONFIRMATION_TYPE = 2
JOB_TTL_SECONDS = 600

# Keep strong references to in-flight tasks so they aren't garbage collected.
_background_tasks: set[asyncio.Task] = set()


def _job_key(job_id: str) -> str:
    return f"conf_batch_job:{job_id}"


async def _save_job(state: dict) -> None:
    r = await get_redis()
    await r.set(_job_key(state["job_id"]), json.dumps(state), ex=JOB_TTL_SECONDS)


async def get_batch_job(job_id: str) -> dict | None:
    r = await get_redis()
    raw = await r.get(_job_key(job_id))
    return json.loads(raw) if raw else None


async def start_batch_job(
    *,
    account_id: int,
    account_name: str,
    user_id: int | None,
    actor_type: str,
    actor_id: str,
    identity_secret: str,
    device_id: str,
    steam_id: int,
    session_cookies: dict,
    action: str,
    confirmation_ids: list[str],
) -> dict:
    """Create a job, persist its initial state, and spawn the background worker."""
    job_id = secrets.token_urlsafe(12)
    state = {
        "job_id": job_id,
        "account_id": account_id,
        "account_name": account_name,
        "user_id": user_id,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "action": action,
        "status": "pending",
        "total": len(confirmation_ids),
        "completed": 0,
        "succeeded": 0,
        "failed": 0,
        "results": [],
        "error": None,
    }
    await _save_job(state)

    task = asyncio.create_task(
        _run_batch_job(
            state=state,
            identity_secret=identity_secret,
            device_id=device_id,
            steam_id=steam_id,
            session_cookies=session_cookies,
            confirmation_ids=list(confirmation_ids),
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return state


def _add_result(state: dict, conf_id: str, success: bool, error: str | None = None) -> None:
    state["results"].append({"id": conf_id, "success": success, "error": error})
    state["completed"] += 1
    if success:
        state["succeeded"] += 1
    else:
        state["failed"] += 1


def _fail_remaining(state: dict, confirmation_ids: list[str], message: str) -> None:
    handled = {r["id"] for r in state["results"]}
    for conf_id in confirmation_ids:
        if conf_id not in handled:
            _add_result(state, conf_id, success=False, error=message)


async def _commit_quietly(session) -> None:
    """Best-effort commit of pending audit rows; roll back on failure."""
    try:
        await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Failed to commit audit rows for batch job", exc_info=True)
        await session.rollback()


async def _record_success(session, state: dict, conf_ids: list[str]) -> None:
    """Write audit rows for confirmed items and commit immediately.

    Committing per unit (rather than once at the end) keeps the transaction short
    and makes the audit trail durable as soon as Steam actually actions an item —
    so a later rate-limit/crash can't roll back audit for work already done.
    """
    for conf_id in conf_ids:
        await record_audit(
            session,
            actor_type=state["actor_type"],
            actor_id=state["actor_id"],
            entity_type="confirmation",
            entity_id=None,
            action=f"confirmation_{state['action']}",
            payload={
                "account_id": state["account_id"],
                "account_name": state["account_name"],
                "confirmation_id": conf_id,
                "batch": True,
            },
        )
    await _commit_quietly(session)


async def _run_batch_job(
    *,
    state: dict,
    identity_secret: str,
    device_id: str,
    steam_id: int,
    session_cookies: dict,
    confirmation_ids: list[str],
) -> None:
    job_id = state["job_id"]
    action = state["action"]
    account_id = state["account_id"]

    state["status"] = "running"
    await _save_job(state)

    async with async_session_factory() as session:
        try:
            # 1. Fetch fresh confirmations to resolve nonces + types.
            confs = await fetch_confirmations(
                identity_secret=identity_secret,
                device_id=device_id,
                steam_id=steam_id,
                session_cookies=session_cookies,
            )
            conf_map = {c.id: c for c in confs}

            # 2. Partition selected ids in one pass: not-found, trade-accepts
            #    (serialized — Steam can time out when batch-accepting trades),
            #    and everything else (batched via multiajaxop to cut requests).
            serialize_ids: list[str] = []
            batch_ids: list[str] = []
            for cid in confirmation_ids:
                conf = conf_map.get(cid)
                if conf is None:
                    _add_result(
                        state, cid, success=False,
                        error="Confirmation not found (may have already been handled)",
                    )
                elif action == "accept" and conf.type == TRADE_CONFIRMATION_TYPE:
                    serialize_ids.append(cid)
                else:
                    batch_ids.append(cid)
            if state["completed"]:
                await _save_job(state)

            async def _apply_one(cid: str) -> None:
                """Action a single confirmation via ajaxop and record the result."""
                ok_one = await respond_to_confirmation(
                    identity_secret=identity_secret,
                    device_id=device_id,
                    steam_id=steam_id,
                    session_cookies=session_cookies,
                    conf_id=cid,
                    conf_nonce=conf_map[cid].nonce,
                    action=action,
                )
                if ok_one:
                    _add_result(state, cid, success=True)
                    await _record_success(session, state, [cid])
                else:
                    _add_result(state, cid, success=False, error="Steam rejected this confirmation")
                await _save_job(state)

            # 3. Batched path (declines + non-trade accepts), chunked. multiajaxop
            #    returns one flag for the whole chunk, so on failure we retry the
            #    chunk per-item to get accurate per-confirmation results + audit.
            chunk_size = max(1, settings.STEAM_MULTIACCEPT_CHUNK)
            for i in range(0, len(batch_ids), chunk_size):
                chunk = batch_ids[i:i + chunk_size]
                pairs = [(cid, conf_map[cid].nonce) for cid in chunk]
                ok = await respond_to_confirmations_batch(
                    identity_secret=identity_secret,
                    device_id=device_id,
                    steam_id=steam_id,
                    session_cookies=session_cookies,
                    confirmations=pairs,
                    action=action,
                )
                if ok:
                    for cid in chunk:
                        _add_result(state, cid, success=True)
                    await _record_success(session, state, chunk)
                    await _save_job(state)
                elif len(chunk) == 1:
                    _add_result(state, chunk[0], success=False, error="Steam rejected this confirmation")
                    await _save_job(state)
                else:
                    for cid in chunk:
                        await _apply_one(cid)

            # 4. Serialized trade-accept path.
            for cid in serialize_ids:
                await _apply_one(cid)

            state["status"] = "done"
            await _save_job(state)

        except SessionExpiredError:
            # Clear the dead session defensively — if the session object is in a
            # bad state (e.g. needs rollback after an earlier failed commit), this
            # must not throw past the handler and leave the job unfinalized.
            try:
                account = await session.get(SteamAccount, account_id)
                if account:
                    account.steam_session_encrypted = None
                    account.session_expires_at = None
                await _commit_quietly(session)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to clear expired Steam session for account %s", account_id, exc_info=True
                )
            _fail_remaining(state, confirmation_ids, "Steam session expired. Please log in again.")
            state["error"] = "session_expired"
            state["status"] = "done"
            await _save_job(state)
        except (SteamRateLimitedError, SteamThrottleTimeout) as exc:
            await _commit_quietly(session)  # persist audit for chunks already confirmed
            _fail_remaining(state, confirmation_ids, str(exc))
            state["error"] = "rate_limited"
            state["status"] = "done"
            await _save_job(state)
        except SteamConfirmationError as exc:
            await _commit_quietly(session)
            _fail_remaining(state, confirmation_ids, str(exc))
            state["error"] = str(exc)
            state["status"] = "done"
            await _save_job(state)
        except Exception:  # noqa: BLE001 - never let a background task die silently
            logger.exception("Batch confirmation job %s crashed", job_id)
            await _commit_quietly(session)
            _fail_remaining(state, confirmation_ids, "Internal error while processing confirmations")
            state["error"] = "internal_error"
            state["status"] = "done"
            await _save_job(state)
        finally:
            # Backstop: never leave a job stuck in "running" — if an except body
            # itself failed before persisting a terminal state, finalize here so
            # the frontend's poll resolves instead of spinning until the TTL.
            if state["status"] != "done":
                state["status"] = "done"
                state["error"] = state["error"] or "internal_error"
                try:
                    await _save_job(state)
                except Exception:  # noqa: BLE001
                    logger.warning("Failed to persist terminal state for job %s", job_id, exc_info=True)
            # Invalidate the cached confirmation list so the next fetch is fresh.
            try:
                r = await get_redis()
                await r.delete(f"confirmations:{account_id}")
            except Exception:  # noqa: BLE001
                logger.warning("Failed to invalidate confirmations cache for account %s", account_id)
