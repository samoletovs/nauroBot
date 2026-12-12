"""Azure Functions entry point — the NauroLabs interactive ops bot webhook.

One always-on HTTP endpoint that Telegram POSTs updates to. Today it drives the idea
feedback loop (approve/decline autoRefine proposals); new scenarios — approve deploys,
status queries, trigger a plan run — slot in as new branches in ``handlers.handle_update``.
"""
import hmac
import json
import logging
from typing import Any, Optional

import azure.functions as func
import httpx

import config
from github_ops import GitHub
from handlers import handle_update
from telegram import Telegram
from update_store import UpdateStore, UpdateStoreError, parse_connection_string

app = func.FunctionApp()
log = logging.getLogger("naurobot")

# httpx logs the full request URL at INFO, and the Telegram API carries the bot token in
# the path — which writes the live token into Application Insights, where it is retained.
# No request detail here is worth a leaked credential.
logging.getLogger("httpx").setLevel(logging.WARNING)

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def _json_response(body: dict[str, Any], status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body), mimetype="application/json", status_code=status_code)


def _secret_matches(req: func.HttpRequest) -> bool:
    """True only when a secret is configured and the request carries exactly that secret.

    An unset secret refuses every request: a missing app setting must not open an anonymous
    endpoint that changes GitHub. The comparison takes constant time, so response timing
    does not reveal how much of a guess was right.
    """
    if not config.WEBHOOK_SECRET:
        log.error("TELEGRAM_WEBHOOK_SECRET is not set; refusing every request")
        return False
    sent = req.headers.get(SECRET_HEADER, "")
    return hmac.compare_digest(sent.encode(), config.WEBHOOK_SECRET.encode())


def _update_id(update: Any) -> Optional[int]:
    """The update's integer ``update_id``; None when absent or not an integer."""
    value = update.get("update_id") if isinstance(update, dict) else None
    # bool is an int subclass, and a JSON ``true`` is no update id.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _first_delivery(update_id: int, client: httpx.AsyncClient) -> bool:
    """False only when the store confirms ``update_id`` was handled before.

    Fails open: when the store is unconfigured or unreachable the update is processed, as
    it was before deduplication existed. Dropping it instead would silently lose an owner's
    tap; a repeat is the smaller harm, and the error is logged.
    """
    account = parse_connection_string(config.UPDATE_STORE_CONNECTION)
    if account is None:
        log.error("UPDATE_STORE_CONNECTION has no usable account key; update %s not deduplicated",
                  update_id)
        return True
    try:
        return await UpdateStore(account, client).claim(update_id)
    except UpdateStoreError as exc:
        log.error("update store unavailable (%s); update %s not deduplicated", exc, update_id)
        return True


@app.route(route="telegram", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
async def telegram_webhook(req: func.HttpRequest) -> func.HttpResponse:
    """Receive a Telegram update and drive the idea feedback loop.

    Telegram can't send a Function key, so we authenticate via the secret token registered
    at setWebhook time (echoed in the ``X-Telegram-Bot-Api-Secret-Token`` header).
    """
    if not _secret_matches(req):
        return func.HttpResponse("forbidden", status_code=403)

    try:
        update = req.get_json()
    except ValueError:
        return _json_response({"ok": False}, status_code=400)

    update_id = _update_id(update)
    if update_id is None:
        return _json_response({"ok": False, "error": "no_update_id"}, status_code=400)

    missing = config.missing_settings()
    if missing:
        log.error("nauroBot not configured (missing %s); update not processed", ", ".join(missing))
        # 200 so Telegram doesn't retry a config problem it can't fix.
        return _json_response({"ok": False, "error": "config"})

    async with httpx.AsyncClient(timeout=20) as client:
        # Telegram redelivers an update it thinks went unanswered; apply each one once.
        if not await _first_delivery(update_id, client):
            log.info("update %s already handled; ignoring the redelivery", update_id)
            return _json_response({"ok": True, "action": "duplicate", "update_id": update_id})
        tg = Telegram(config.BOT_TOKEN, client)
        gh = GitHub(config.GITHUB_TOKEN, config.GITHUB_OWNER, client)
        try:
            result = await handle_update(update, tg, gh, config.ALLOWED_CHAT_ID)
        except Exception:
            log.exception("update handling failed")
            result = {"ok": False, "error": "exception"}

    # Always 200 — a non-200 makes Telegram retry-storm on a handler bug.
    return _json_response(result)


@app.timer_trigger(schedule="0 */5 * * * *", arg_name="timer", run_on_startup=True)
def keep_warm(timer: func.TimerRequest) -> None:
    """Keep the Consumption instance warm so Telegram taps don't hit a cold-start 503.

    Telegram drops a webhook update when the endpoint returns 503 (which a cold
    Consumption worker does while spinning up), so an idle bot would silently miss
    taps. A no-op timer every 5 minutes keeps one instance alive and responsive.
    """
    if timer.past_due:
        log.info("keep_warm timer past due")
