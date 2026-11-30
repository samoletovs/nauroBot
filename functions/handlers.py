"""Route Telegram updates for the NauroLabs idea feedback loop.

autoRefine proposes a functional idea, files it as a ``needs-approval`` issue, and sends a
Telegram card with ``[👍 Build] [👎 Not now]``. The button carries ``arf:<repo>:<num>:<y|n>``
and the card text carries the same ``arf:<repo>:<num>`` token so a text *reply* to the card
can be attributed back to the issue.

- 👍 → drop ``needs-approval`` and any triage ``needs-info``, add ``approved``, assign the Copilot agent → build starts.
- 🅿️ → drop ``needs-approval``, add ``parked``, keep the issue open as a stepping-stone.
- 👎 → drop ``needs-approval``, add ``declined``, close the issue, invite a reason.
- reply to a card → logged as a feedback comment on the issue. autoRefine reads the reasons
  on declined ideas and feeds them back into the generator so it proposes differently.
- ``/evaluate <idea or link>`` → an "Evaluate" issue in the kiosk queue (``KIOSK_REPO``).
  Text with a seller contact or an ID code is refused. See ``kiosk_evaluate``.

The GitHub issue is the shared bus: both nauroBot and the (CI-only) autoRefine job speak it,
so neither needs access to the other's storage.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

import httpx

import kiosk_evaluate
from config import (
    KIOSK_REPO, LABEL_APPROVED, LABEL_DECLINED, LABEL_NEEDS_APPROVAL, LABEL_NEEDS_INFO,
    LABEL_PARKED,
)
from github_ops import GitHub, GitHubError, is_repo_slug
from telegram import Telegram

log = logging.getLogger("naurobot.handlers")

# arf:<repo>:<issue-number> — matched in both callback_data and card text.
_ARF = re.compile(r"arf:([A-Za-z0-9_.-]+):(\d+)")


def _parse_callback(data: str) -> Optional[tuple[str, int, str]]:
    """Parse ``arf:<repo>:<num>:<y|p|n>`` → ``(repo, num, verdict)`` or None if malformed."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != "arf":
        return None
    _, repo, raw_num, verdict = parts
    if verdict not in ("y", "p", "n") or not raw_num.isdigit():
        return None
    return repo, int(raw_num), verdict


# arfpr:<repo>:<pr-number> — the PR-approval card. A distinct namespace from arf: so the
# idea and PR flows never collide ("arf:" never matches "arfpr:" and vice-versa).
_ARFPR = re.compile(r"arfpr:([A-Za-z0-9_.-]+):(\d+)")


def _parse_pr_callback(data: str) -> Optional[tuple[str, int, str]]:
    """Parse ``arfpr:<repo>:<num>:<y|n>`` → ``(repo, num, verdict)`` or None if malformed."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != "arfpr":
        return None
    _, repo, raw_num, verdict = parts
    if verdict not in ("y", "n") or not raw_num.isdigit():
        return None
    return repo, int(raw_num), verdict


def _authorised(chat_id: Any, allowed_chat: str) -> bool:
    """True when no allow-list is configured, or the chat matches it."""
    return not allowed_chat or str(chat_id) == str(allowed_chat)


async def _approve(
    gh: GitHub, tg: Telegram, repo: str, num: int, callback_id: str, chat_id: Any,
    message_id: Optional[int],
) -> dict[str, Any]:
    await gh.remove_label(repo, num, LABEL_NEEDS_APPROVAL)
    await gh.remove_label(repo, num, LABEL_NEEDS_INFO)
    await gh.add_labels(repo, num, [LABEL_APPROVED])
    assigned = await gh.assign_copilot(repo, num)
    note = "🛠️ Build started. Copilot is assigned." if assigned else "Approved (assign Copilot manually)."
    await gh.comment(repo, num, f"Approved via Telegram. {note}")
    await tg.answer_callback(callback_id, "Building ✅" if assigned else "Approved ✅")
    if message_id is not None:
        await tg.edit_reply_markup(chat_id, message_id, None)
    return {"ok": True, "action": "approved", "repo": repo, "num": num, "assigned": assigned}


async def _decline(
    gh: GitHub, tg: Telegram, repo: str, num: int, callback_id: str, chat_id: Any,
    message_id: Optional[int],
) -> dict[str, Any]:
    await gh.remove_label(repo, num, LABEL_NEEDS_APPROVAL)
    await gh.add_labels(repo, num, [LABEL_DECLINED])
    await gh.close_issue(repo, num, state_reason="not_planned")
    await gh.comment(repo, num, "Declined via Telegram.")
    await tg.answer_callback(callback_id, "Declined 👎")
    if message_id is not None:
        await tg.edit_reply_markup(chat_id, message_id, None)
    # Invite an optional reason. The message carries the arf token so a reply to it is
    # attributed back to the issue by _handle_reply and fed to the generator.
    await tg.send_message(
        chat_id,
        f"Noted. The idea is declined. Reply to this message with a reason. "
        f"I will use it to teach the idea generator.\n\narf:{repo}:{num}",
        reply_to_message_id=message_id,
    )
    return {"ok": True, "action": "declined", "repo": repo, "num": num}


async def _park(
    gh: GitHub, tg: Telegram, repo: str, num: int, callback_id: str, chat_id: Any,
    message_id: Optional[int],
) -> dict[str, Any]:
    """🅿️ on an idea card: keep it, but not now.

    Drop ``needs-approval``, add ``parked``, and leave the issue OPEN as a stepping-stone
    (EVOLUTION.md §2 archive) — no Copilot, no close. A later harvest or scan can revive it.
    """
    await gh.remove_label(repo, num, LABEL_NEEDS_APPROVAL)
    await gh.add_labels(repo, num, [LABEL_PARKED])
    await gh.comment(repo, num, "Parked via Telegram — kept as a stepping-stone (still open).")
    await tg.answer_callback(callback_id, "Parked 🅿️")
    if message_id is not None:
        await tg.edit_reply_markup(chat_id, message_id, None)
    return {"ok": True, "action": "parked", "repo": repo, "num": num}


async def _approve_pr(
    gh: GitHub, tg: Telegram, repo: str, num: int, callback_id: str, chat_id: Any,
    message_id: Optional[int],
) -> dict[str, Any]:
    """👍 on a PR card: verify CI is green, then approve (as the PAT user) and squash-merge.

    The CI check is done here, client-side, before any write. It is not redundant with
    GitHub's 405: that only refuses a red PR when the repo has branch protection with
    required status checks, and audited 2026-08-21 **no NauroLabs repo has any** — so
    without this gate a single Telegram tap squash-merges a failing PR into the default
    branch and GitHub returns 200.

    Anything that is not positively green (failing, pending, no checks, or an unresolvable
    rollup) refuses the merge and tells the human why. The card keeps its buttons so they
    can tap again once CI settles.

    The merge is pinned to the exact commit whose checks were read, so a push that lands
    between the check and the merge produces a 409 rather than silently merging a head
    nobody verified.
    """
    checks = await gh.checks_state(repo, num)
    if checks.state != "passing":
        # Each case gets its own next step. A gate whose only advice is "tap again"
        # is a dead end when the PR has no CI at all, and a gate people can't satisfy
        # is a gate people route around.
        guidance = {
            "failing": (
                "CI is red",
                "Fix the failure and push the fix. The card stays live. When CI is green, tap ✅ again.",
            ),
            "pending": (
                "CI is still running",
                "Wait one minute, then tap ✅ again.",
            ),
            "none": (
                "this PR has no CI checks at all",
                "Nothing here can turn green, so I will not merge it unattended. "
                "Review and merge it on GitHub if you intend to ship it.",
            ),
            "unverified": (
                "every CI check on this PR was skipped",
                "GitHub shows that as green, but nothing ran against this change, so I "
                "will not merge it unattended. Review and merge it on GitHub if you "
                "intend to ship it.",
            ),
            "unknown": (
                "I could not read the CI status",
                "I treat that as not green on purpose. Check the PR on GitHub.",
            ),
        }
        reason, next_step = guidance.get(
            checks.state, ("CI is not green", "Check the PR on GitHub.")
        )
        await tg.answer_callback(callback_id, f"Not merged — {reason}")
        await tg.send_message(
            chat_id,
            f"🛑 Refused to merge {repo}#{num}: {reason}.\n{checks.detail}\n\n"
            f"Nothing was approved or merged.\n{next_step}\n\n"
            f"arfpr:{repo}:{num}",
            reply_to_message_id=message_id,
        )
        return {
            "ok": True, "action": "merge_refused", "repo": repo, "num": num,
            "checks": checks.state, "detail": checks.detail,
        }

    approval_recorded = False
    try:
        await gh.approve_pr(repo, num)
        approval_recorded = True
    except httpx.HTTPError:
        log.exception("approve_pr failed for %s#%s", repo, num)
    merged, detail = await gh.merge_pr(repo, num, sha=checks.sha)
    if merged:
        note = (
            "Approved + squash-merged via Telegram. 🚢"
            if approval_recorded else
            "Squash-merged via Telegram. Approval review could not be recorded."
        )
        await gh.comment(repo, num, note)
        await tg.answer_callback(callback_id, "Merged 🚢")
        if message_id is not None:
            await tg.edit_reply_markup(chat_id, message_id, None)
        return {
            "ok": True, "action": "merged", "repo": repo, "num": num,
            "approval_recorded": approval_recorded,
        }
    if not approval_recorded:
        await tg.answer_callback(callback_id, "Not approved or merged")
        await tg.send_message(
            chat_id,
            f"I could not record approval for {repo}#{num}, and the PR was not merged.\n"
            f"GitHub merge result: {detail}\n\n"
            f"Check review permissions and the PR on GitHub before retrying. "
            f"The next tap re-checks the current commit.\n\narfpr:{repo}:{num}",
            reply_to_message_id=message_id,
        )
        return {
            "ok": True, "action": "approval_failed", "repo": repo, "num": num,
            "approval_recorded": False, "detail": detail,
        }
    await tg.answer_callback(callback_id, "Approved — not mergeable yet")
    await tg.send_message(
        chat_id,
        f"👍 Approved {repo}#{num}, but GitHub does not merge it yet:\n{detail}\n\n"
        f"When CI is green, tap ✅ again. If new commits arrived, the next tap checks "
        f"them again.\n\narfpr:{repo}:{num}",
        reply_to_message_id=message_id,
    )
    return {
        "ok": True, "action": "approved_unmerged", "repo": repo, "num": num,
        "approval_recorded": True, "detail": detail,
    }


async def _decline_pr(
    gh: GitHub, tg: Telegram, repo: str, num: int, callback_id: str, chat_id: Any,
    message_id: Optional[int],
) -> dict[str, Any]:
    """👎 on a PR card: close the PR without merging."""
    await gh.comment(repo, num, "Closed via Telegram (not merged).")
    await gh.close_pr(repo, num)
    await tg.answer_callback(callback_id, "Closed 👎")
    if message_id is not None:
        await tg.edit_reply_markup(chat_id, message_id, None)
    return {"ok": True, "action": "pr_closed", "repo": repo, "num": num}


async def _handle_callback(
    cq: dict[str, Any], tg: Telegram, gh: GitHub, allowed_chat: str
) -> dict[str, Any]:
    callback_id = cq.get("id", "")
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if not _authorised(chat_id, allowed_chat):
        await tg.answer_callback(callback_id, "Not authorised")
        return {"ok": False, "error": "unauthorised"}
    data = cq.get("data") or ""
    # PR-approval card (arfpr:) is a distinct namespace from the idea card (arf:).
    pr_parsed = _parse_pr_callback(data)
    if pr_parsed is not None:
        repo, num, verdict = pr_parsed
        if verdict == "y":
            return await _approve_pr(gh, tg, repo, num, callback_id, chat_id, message_id)
        return await _decline_pr(gh, tg, repo, num, callback_id, chat_id, message_id)
    parsed = _parse_callback(data)
    if parsed is None:
        await tg.answer_callback(callback_id)
        return {"ok": True, "action": "ignored"}
    repo, num, verdict = parsed
    if verdict == "y":
        return await _approve(gh, tg, repo, num, callback_id, chat_id, message_id)
    if verdict == "p":
        return await _park(gh, tg, repo, num, callback_id, chat_id, message_id)
    return await _decline(gh, tg, repo, num, callback_id, chat_id, message_id)


async def _handle_reply(
    message: dict[str, Any], tg: Telegram, gh: GitHub, allowed_chat: str
) -> dict[str, Any]:
    chat_id = (message.get("chat") or {}).get("id")
    if not _authorised(chat_id, allowed_chat):
        return {"ok": False, "error": "unauthorised"}
    reason = (message.get("text") or "").strip()
    parent_text = (message.get("reply_to_message") or {}).get("text") or ""
    match = _ARF.search(parent_text)
    if not reason or match is None:
        return {"ok": True, "action": "ignored"}
    repo, num = match.group(1), int(match.group(2))
    await gh.comment(repo, num, f"Feedback from Telegram: {reason}")
    return {"ok": True, "action": "reason", "repo": repo, "num": num}


async def _handle_evaluate(
    message: dict[str, Any], text: str, tg: Telegram, gh: GitHub, allowed_chat: str,
    kiosk_repo: str,
) -> dict[str, Any]:
    """``/evaluate <idea or link>`` → an "Evaluate" issue in the kiosk queue.

    The privacy check runs on the raw text and on the exact title and body that would be
    sent, and a match stops the request: seller contacts must never reach the kiosk repo.
    Parsing folds whitespace, so a number that hides behind a non-breaking space or a line
    break in the message is still caught in what GitHub would store. Neither the text nor
    what matched is logged. Only the kinds of data found are named, in the log and reply.
    """
    chat_id = (message.get("chat") or {}).get("id")
    # A card action needs a card the bot posted, but any chat can send a command, and this
    # one writes to another repo. So it needs an allow-list: an empty one is not "any chat".
    if not allowed_chat:
        log.warning("evaluate refused: NAURO_CHAT_ID is not set, so /evaluate is off")
        return {"ok": False, "error": "unauthorised"}
    if not _authorised(chat_id, allowed_chat):
        return {"ok": False, "error": "unauthorised"}
    message_id = message.get("message_id")

    async def reply(answer: str) -> None:
        await tg.send_message(chat_id, answer, reply_to_message_id=message_id)

    request = kiosk_evaluate.parse(text)
    title = kiosk_evaluate.issue_title(request)
    body = kiosk_evaluate.issue_body(request)
    found = kiosk_evaluate.contact_findings(text, title, body)
    if found:
        log.info("evaluate refused: the text holds %s", ", ".join(found))
        await reply(kiosk_evaluate.refusal_reply(found))
        return {"ok": True, "action": "evaluate_refused", "found": found}
    if not request.link and not request.idea:
        await reply(kiosk_evaluate.USAGE)
        return {"ok": True, "action": "evaluate_usage"}
    if not is_repo_slug(kiosk_repo):
        log.error("KIOSK_REPO is not an owner/name repo slug")
        await reply(kiosk_evaluate.CONFIG_FAILURE)
        return {"ok": False, "error": "config"}
    labels = kiosk_evaluate.issue_labels(request)
    try:
        issue = await gh.create_issue(kiosk_repo, title, body, labels)
    except GitHubError as exc:
        # A timeout cannot prove that GitHub did not open the issue, so the reply asks the
        # human to look before sending the idea again.
        await reply(kiosk_evaluate.FAILURE)
        return {"ok": False, "error": "github_api", "detail": str(exc)}
    missing = [label for label in labels if label not in issue.labels]
    if missing:
        log.warning("evaluate: %s#%s lacks labels %s", kiosk_repo, issue.number, missing)
    else:
        log.info("evaluate: opened %s#%s", kiosk_repo, issue.number)
    await reply(kiosk_evaluate.created_reply(issue.number, issue.url, request, missing))
    return {
        "ok": True, "action": "evaluate", "repo": kiosk_repo, "num": issue.number,
        "kind": request.kind, "depth": request.depth, "missing_labels": missing,
    }


async def handle_update(
    update: dict[str, Any], tg: Telegram, gh: GitHub, allowed_chat: str = "",
    kiosk_repo: str = KIOSK_REPO,
) -> dict[str, Any]:
    """Route one Telegram update to the idea feedback or ``/evaluate`` handlers."""
    try:
        if "callback_query" in update:
            return await _handle_callback(update["callback_query"], tg, gh, allowed_chat)
        message = update.get("message") or {}
        # A command wins over the reply flow, so "/evaluate …" sent as a reply to a card
        # is a new request, not feedback on that card.
        evaluate_text = kiosk_evaluate.command_text(message.get("text"))
        if evaluate_text is not None:
            return await _handle_evaluate(
                message, evaluate_text, tg, gh, allowed_chat, kiosk_repo
            )
        if message.get("reply_to_message"):
            return await _handle_reply(message, tg, gh, allowed_chat)
        return {"ok": True, "action": "ignored"}
    except GitHubError as exc:
        callback = update.get("callback_query")
        if callback:
            await tg.answer_callback(
                callback.get("id", ""),
                "GitHub request failed — check GitHub before retrying.",
            )
        return {"ok": False, "error": "github_api", "detail": str(exc)}
