"""Environment configuration for the nauroBot webhook.

All values come from Function App settings. Secrets (bot token, GitHub PAT,
webhook secret) are set after the first deploy — never committed. See ``deploy.ps1``.
"""
from __future__ import annotations

import os

# The NauroLabs ops bot token. Shared with autoRefine, which sends the idea cards;
# nauroBot receives the taps and replies on the same bot.
BOT_TOKEN: str = os.getenv("NAURO_BOT_TOKEN", "")

# Secret token registered with Telegram's setWebhook. Telegram echoes it back in the
# ``X-Telegram-Bot-Api-Secret-Token`` header, which we verify on every request.
# Required: while it is empty, every request is refused.
WEBHOOK_SECRET: str = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()

# Only updates originating from this chat are honoured (Sam's ops chat).
# Required: while it is empty, no chat is honoured.
ALLOWED_CHAT_ID: str = os.getenv("NAURO_CHAT_ID", "").strip()

# User PAT (classic, ``repo`` scope) used to relabel/close/comment issues and assign the
# Copilot coding agent cross-repo. A user token is required — the Actions installation
# token cannot add the Copilot bot via ``replaceActorsForAssignable``. ``/evaluate`` uses
# it to open issues in ``KIOSK_REPO``, so it also needs Issues: write on that repo.
GITHUB_TOKEN: str = os.getenv("GH_ASSIGN_PAT", "")

# Owner for all NauroLabs project repos.
GITHUB_OWNER: str = os.getenv("NAURO_GITHUB_OWNER", "samoletovs")

# Storage connection string for the table of handled update ids (see ``update_store.py``).
# Optional: defaults to the Function App's own storage account. Without a usable key the
# bot still answers, but a redelivered update is processed again.
UPDATE_STORE_CONNECTION: str = (
    os.getenv("UPDATE_STORE_CONNECTION") or os.getenv("AzureWebJobsStorage", "")
).strip()

# ``owner/name`` of the repo where ``/evaluate`` opens "Evaluate" issues for the kiosk
# queue. Checked where it is used: a value that is not a repo slug fails the command
# closed, with an error in the log, and leaves every other flow running.
KIOSK_REPO: str = os.getenv("KIOSK_REPO", "samoletovs/kiosk")

# Labels that model the idea lifecycle. autoRefine files ideas as ``needs-approval``;
# a 👍 moves them to ``approved`` (and assigns Copilot), a 👎 to ``declined``, and a
# 🅿️ to ``parked`` (kept open as a stepping-stone — neither built nor closed).
LABEL_NEEDS_APPROVAL: str = "needs-approval"
LABEL_APPROVED: str = "approved"
LABEL_DECLINED: str = "declined"
LABEL_PARKED: str = "parked"
# AI triage adds this when it has a question about an idea. A 👍 is the owner's
# answer, so approving clears it; left behind, it hides the build from the
# governance "building" notification, which skips needs-info issues.
LABEL_NEEDS_INFO: str = "needs-info"


def missing_settings() -> list[str]:
    """Names of the required settings that are empty.

    The webhook is anonymous (Telegram cannot send a Function key) and its handlers change
    GitHub, so it fails closed: while any of these is empty it processes no update, rather
    than trusting every caller or every chat.
    """
    required = {
        "TELEGRAM_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "NAURO_CHAT_ID": ALLOWED_CHAT_ID,
        "NAURO_BOT_TOKEN": BOT_TOKEN,
        "GH_ASSIGN_PAT": GITHUB_TOKEN,
    }
    return [name for name, value in required.items() if not value]
