"""Handler routing tests (offline; mocked Telegram + GitHub clients)."""
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, call

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

from github_ops import ChecksState, CreatedIssue, GitHub, GitHubError  # noqa: E402
from handlers import _parse_callback, _parse_pr_callback, handle_update  # noqa: E402
from telegram import Telegram  # noqa: E402


def _callback_update(data, chat_id=42, message_id=7, text="idea\narf:era:12"):
    return {
        "callback_query": {
            "id": "cb1",
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id}, "text": text},
        }
    }


class ParseCallbackTests(unittest.TestCase):
    def test_valid_yes(self):
        self.assertEqual(_parse_callback("arf:era:12:y"), ("era", 12, "y"))

    def test_valid_no(self):
        self.assertEqual(_parse_callback("arf:amberRepublic:3:n"), ("amberRepublic", 3, "n"))

    def test_valid_park(self):
        self.assertEqual(_parse_callback("arf:era:12:p"), ("era", 12, "p"))

    def test_wrong_prefix_rejected(self):
        self.assertIsNone(_parse_callback("hs:1:era:12"))

    def test_bad_verdict_rejected(self):
        self.assertIsNone(_parse_callback("arf:era:12:x"))

    def test_non_numeric_rejected(self):
        self.assertIsNone(_parse_callback("arf:era:xx:y"))


class HandleCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = AsyncMock(spec=Telegram)
        self.gh = AsyncMock(spec=GitHub)
        self.gh.assign_copilot.return_value = True

    async def test_approve_relabels_and_assigns(self):
        result = await handle_update(_callback_update("arf:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "approved")
        self.assertTrue(result["assigned"])
        self.assertEqual(self.gh.remove_label.await_args_list,
                         [call("era", 12, "needs-approval"), call("era", 12, "needs-info")])
        self.gh.add_labels.assert_awaited_once_with("era", 12, ["approved"])
        self.gh.assign_copilot.assert_awaited_once_with("era", 12)
        self.gh.close_issue.assert_not_awaited()
        self.tg.answer_callback.assert_awaited()
        self.tg.edit_reply_markup.assert_awaited_once()

    async def test_approve_without_agent_notes_manual(self):
        self.gh.assign_copilot.return_value = False
        result = await handle_update(_callback_update("arf:era:12:y"), self.tg, self.gh, "42")
        self.assertFalse(result["assigned"])

    async def test_decline_closes_and_labels(self):
        result = await handle_update(_callback_update("arf:era:12:n"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "declined")
        self.gh.add_labels.assert_awaited_once_with("era", 12, ["declined"])
        self.gh.close_issue.assert_awaited_once()
        self.gh.assign_copilot.assert_not_awaited()
        self.tg.send_message.assert_awaited_once()  # invites a reason

    async def test_park_relabels_keeps_open(self):
        result = await handle_update(_callback_update("arf:era:12:p"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "parked")
        self.gh.add_labels.assert_awaited_once_with("era", 12, ["parked"])
        self.gh.remove_label.assert_awaited_once_with("era", 12, "needs-approval")
        self.gh.close_issue.assert_not_awaited()
        self.gh.assign_copilot.assert_not_awaited()
        self.tg.edit_reply_markup.assert_awaited_once()

    async def test_unauthorised_chat_rejected(self):
        result = await handle_update(
            _callback_update("arf:era:12:y", chat_id=999), self.tg, self.gh, "42"
        )
        self.assertFalse(result["ok"])
        self.gh.remove_label.assert_not_awaited()
        self.gh.assign_copilot.assert_not_awaited()

    async def test_unparseable_callback_ignored(self):
        result = await handle_update(_callback_update("garbage"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "ignored")
        self.gh.add_labels.assert_not_awaited()

    async def test_every_chat_denied_when_no_allowlist(self):
        # An empty NAURO_CHAT_ID is a missing setting, not "allow any chat".
        updates = {
            "callback": _callback_update("arf:era:12:y", chat_id=123),
            "reply": {"message": {
                "chat": {"id": 123}, "text": "reason",
                "reply_to_message": {"text": "idea\narf:era:12"},
            }},
        }
        for kind, update in updates.items():
            with self.subTest(kind=kind):
                result = await handle_update(update, self.tg, self.gh, "")
                self.assertEqual(result, {"ok": False, "error": "unauthorised"})
        self.assertEqual(self.gh.mock_calls, [])


class HandleReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = AsyncMock(spec=Telegram)
        self.gh = AsyncMock(spec=GitHub)

    def _reply(self, reason, parent_text="idea\narf:era:12", chat_id=42):
        return {
            "message": {
                "chat": {"id": chat_id},
                "text": reason,
                "reply_to_message": {"text": parent_text},
            }
        }

    async def test_reply_logged_as_comment(self):
        result = await handle_update(self._reply("too complex"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "reason")
        self.gh.comment.assert_awaited_once()
        repo, num, body = self.gh.comment.await_args.args
        self.assertEqual((repo, num), ("era", 12))
        self.assertIn("too complex", body)

    async def test_reply_without_token_ignored(self):
        result = await handle_update(
            self._reply("hi", parent_text="no token here"), self.tg, self.gh, "42"
        )
        self.assertEqual(result["action"], "ignored")
        self.gh.comment.assert_not_awaited()

    async def test_empty_reply_ignored(self):
        result = await handle_update(self._reply(""), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "ignored")
        self.gh.comment.assert_not_awaited()

    async def test_plain_message_ignored(self):
        result = await handle_update(
            {"message": {"chat": {"id": 42}, "text": "hello"}}, self.tg, self.gh, "42"
        )
        self.assertEqual(result["action"], "ignored")


class ParsePrCallbackTests(unittest.TestCase):
    def test_valid_yes(self):
        self.assertEqual(_parse_pr_callback("arfpr:era:12:y"), ("era", 12, "y"))

    def test_valid_no(self):
        self.assertEqual(_parse_pr_callback("arfpr:turgo:5:n"), ("turgo", 5, "n"))

    def test_idea_callback_is_not_a_pr_callback(self):
        self.assertIsNone(_parse_pr_callback("arf:era:12:y"))

    def test_bad_verdict_rejected(self):
        self.assertIsNone(_parse_pr_callback("arfpr:era:12:x"))

    def test_idea_parser_rejects_pr_callback(self):
        # No namespace collision: the arf: parser must not match an arfpr: payload.
        self.assertIsNone(_parse_callback("arfpr:era:12:y"))


class HandlePrCallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = AsyncMock(spec=Telegram)
        self.gh = AsyncMock(spec=GitHub)
        self.gh.merge_pr.return_value = (True, "merged")
        self.gh.checks_state.return_value = ChecksState("passing", "SUCCESS", "c0ffee")

    def _pr_update(self, data, chat_id=42, message_id=7):
        return {
            "callback_query": {
                "id": "cb1",
                "data": data,
                "message": {
                    "message_id": message_id,
                    "chat": {"id": chat_id},
                    "text": "PR ready\narfpr:era:12",
                },
            }
        }

    async def test_approve_merges(self):
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "merged")
        self.gh.approve_pr.assert_awaited_once_with("era", 12)
        # Pinned to the commit whose checks were read, not to "whatever the head is now".
        self.gh.merge_pr.assert_awaited_once_with("era", 12, sha="c0ffee")
        self.gh.comment.assert_awaited_once()
        self.tg.edit_reply_markup.assert_awaited_once()
        # A PR tap must never touch the idea-issue lifecycle.
        self.gh.close_issue.assert_not_awaited()
        self.gh.assign_copilot.assert_not_awaited()

    async def test_merge_is_pinned_to_the_verified_commit(self):
        # The requirement: whatever commit was judged is the commit that gets merged.
        # If these ever drift apart the bot merges code it never checked.
        self.gh.checks_state.return_value = ChecksState("passing", "SUCCESS", "abc123")
        await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(self.gh.merge_pr.await_args.kwargs["sha"], "abc123")

    async def test_approve_reports_when_not_mergeable(self):
        self.gh.merge_pr.return_value = (False, "405: Base branch was modified")
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "approved_unmerged")
        self.gh.approve_pr.assert_awaited_once()
        self.tg.send_message.assert_awaited_once()  # tells the human why it won't merge
        self.tg.edit_reply_markup.assert_not_awaited()  # keep the buttons for a retry

    async def test_failed_approval_and_merge_do_not_claim_approval(self) -> None:
        request = httpx.Request("POST", "https://api.github.test/reviews")
        self.gh.approve_pr.side_effect = httpx.HTTPStatusError(
            "Approval refused", request=request,
            response=httpx.Response(403, request=request),
        )
        self.gh.merge_pr.return_value = (False, "405: Required approval missing")

        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")

        self.assertEqual("approval_failed", result["action"])
        self.assertFalse(result["approval_recorded"])
        self.assertIn("Not approved or merged", self.tg.answer_callback.await_args.args[1])
        message = self.tg.send_message.await_args.args[1]
        self.assertIn("could not record approval", message)
        self.assertNotIn("Approved era#12", message)
        self.gh.comment.assert_not_awaited()
        self.tg.edit_reply_markup.assert_not_awaited()

    async def test_confirmed_merge_after_failed_approval_reports_only_what_succeeded(self) -> None:
        self.gh.approve_pr.side_effect = httpx.ConnectError("Review endpoint unavailable")

        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")

        self.assertEqual("merged", result["action"])
        self.assertFalse(result["approval_recorded"])
        self.assertNotIn("Approved +", self.gh.comment.await_args.args[2])
        self.assertIn("could not be recorded", self.gh.comment.await_args.args[2])
        self.tg.answer_callback.assert_awaited_once_with("cb1", "Merged 🚢")
        self.tg.edit_reply_markup.assert_awaited_once()

    async def test_unexpected_approval_error_does_not_continue_to_merge(self) -> None:
        self.gh.approve_pr.side_effect = RuntimeError("Unexpected application defect")

        with self.assertRaisesRegex(RuntimeError, "Unexpected application defect"):
            await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")

        self.gh.merge_pr.assert_not_awaited()
        self.tg.answer_callback.assert_not_awaited()

    async def test_decline_closes_pr(self):
        result = await handle_update(self._pr_update("arfpr:era:12:n"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "pr_closed")
        self.gh.close_pr.assert_awaited_once_with("era", 12)
        self.gh.comment.assert_awaited_once()
        self.gh.merge_pr.assert_not_awaited()

    async def test_unauthorised_pr_rejected(self):
        result = await handle_update(
            self._pr_update("arfpr:era:12:y", chat_id=999), self.tg, self.gh, "42"
        )
        self.assertFalse(result["ok"])
        self.gh.approve_pr.assert_not_awaited()
        self.gh.merge_pr.assert_not_awaited()

    # ── CI gate ──────────────────────────────────────────────────────────────
    # These assert the *requirement* (a PR that is not green is never merged), so they
    # fail if the gate is removed — not merely if the code is reshaped. Without the gate
    # every one of these cases merges, because no NauroLabs repo requires status checks
    # and GitHub therefore returns 200 rather than the 405 the old path relied on.

    async def test_red_ci_is_never_merged_or_approved(self):
        self.gh.checks_state.return_value = ChecksState("failing", "FAILURE", "c0ffee")
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "merge_refused")
        self.gh.merge_pr.assert_not_awaited()
        self.gh.approve_pr.assert_not_awaited()
        self.gh.comment.assert_not_awaited()
        self.tg.send_message.assert_awaited_once()
        self.tg.edit_reply_markup.assert_not_awaited()  # keep buttons for a retry

    async def test_pending_ci_is_not_merged(self):
        self.gh.checks_state.return_value = ChecksState("pending", "PENDING", "c0ffee")
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "merge_refused")
        self.gh.merge_pr.assert_not_awaited()

    async def test_pr_without_checks_is_not_merged(self):
        # A repo with no CI must not read as green — that is the silent-failure case.
        self.gh.checks_state.return_value = ChecksState("none", "no checks configured", "c0ffee")
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "merge_refused")
        self.gh.merge_pr.assert_not_awaited()

    async def test_unreadable_ci_fails_closed(self):
        self.gh.checks_state.return_value = ChecksState("unknown", "network error")
        result = await handle_update(self._pr_update("arfpr:era:12:y"), self.tg, self.gh, "42")
        self.assertEqual(result["action"], "merge_refused")
        self.gh.merge_pr.assert_not_awaited()


class PrMergeWireTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end over the wire: a real GitHub client, only the HTTP layer faked.

    The tests above mock `checks_state` wholesale, so they prove the *handler* honours a
    verdict — not that a red PR produces one. These drive the real `checks_state` from a
    real GraphQL body and assert that no merge request is ever *issued*. That is the
    requirement stated at the only layer where it cannot be faked: the network.
    """

    def _update(self):
        return {"callback_query": {
            "id": "cb1", "data": "arfpr:era:12",
            "message": {"message_id": 7, "chat": {"id": 42}, "text": "PR\narfpr:era:12"},
        }}

    async def _tap_approve(self, rollup_state, conclusions=("SUCCESS",)):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == "/graphql":
                nodes = [{"__typename": "CheckRun", "conclusion": c} for c in conclusions]
                return httpx.Response(200, json={"data": {"repository": {"pullRequest": {
                    "commits": {"nodes": [{"commit": {
                        "oid": "c0ffee",
                        "statusCheckRollup": (
                            None if rollup_state is None else {
                                "state": rollup_state,
                                "contexts": {"totalCount": len(nodes), "nodes": nodes},
                            }
                        ),
                    }}]}}}}})
            return httpx.Response(200, json={"merged": True, "id": 1})

        update = self._update()
        update["callback_query"]["data"] = "arfpr:era:12:y"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            tg = AsyncMock(spec=Telegram)
            result = await handle_update(update, tg, gh, "42")
        return result, requests

    async def test_red_rollup_issues_no_merge_request(self):
        result, requests = await self._tap_approve("FAILURE")
        self.assertEqual(result["action"], "merge_refused")
        self.assertEqual([r for r in requests if r.method == "PUT"], [])
        self.assertEqual([r for r in requests if "/reviews" in r.url.path], [])

    async def test_missing_rollup_issues_no_merge_request(self):
        result, requests = await self._tap_approve(None)
        self.assertEqual(result["action"], "merge_refused")
        self.assertEqual([r for r in requests if r.method == "PUT"], [])

    async def test_green_rollup_where_every_check_skipped_issues_no_merge_request(self):
        result, requests = await self._tap_approve("SUCCESS", ("SKIPPED", "SKIPPED"))
        self.assertEqual(result["action"], "merge_refused")
        self.assertEqual(result["checks"], "unverified")
        self.assertEqual([r for r in requests if r.method == "PUT"], [])
        self.assertEqual([r for r in requests if "/reviews" in r.url.path], [])

    async def test_green_rollup_merges_pinned_to_the_checked_commit(self):
        result, requests = await self._tap_approve("SUCCESS")
        self.assertEqual(result["action"], "merged")
        merges = [r for r in requests if r.method == "PUT"]
        self.assertEqual(len(merges), 1)
        self.assertEqual(json.loads(merges[0].content)["sha"], "c0ffee")


class GitHubFailureWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_merge_timeout_does_not_claim_the_pr_was_not_merged(self):
        def handler(request):
            if request.method == "PUT":
                raise httpx.ReadTimeout("private response", request=request)
            return httpx.Response(200, json={})

        tg = AsyncMock(spec=Telegram)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            gh.checks_state = AsyncMock(return_value=ChecksState("passing", "SUCCESS", "c0ffee"))
            with self.assertLogs("naurobot.github", level="ERROR"):
                result = await handle_update(_callback_update("arfpr:era:12:y"), tg, gh, "42")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "github_api")
        self.assertNotIn("action", result)
        tg.send_message.assert_not_awaited()
        tg.edit_reply_markup.assert_not_awaited()
        self.assertIn("check GitHub", tg.answer_callback.await_args.args[1])

    async def test_assignment_failure_stops_after_relabelling_without_claiming_success(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == "/graphql":
                return httpx.Response(200, json={"errors": [{"message": "private response"}]})
            return httpx.Response(200, json={})

        tg = AsyncMock(spec=Telegram)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertLogs("naurobot.github", level="ERROR"):
                result = await handle_update(
                    _callback_update("arf:era:12:y"),
                    tg, GitHub("tok", "samoletovs", client), "42",
                )
        self.assertFalse(result["ok"])
        self.assertIn("GraphQL returned errors", result["detail"])
        self.assertFalse(any(r.url.path.endswith("/comments") for r in requests))
        tg.edit_reply_markup.assert_not_awaited()
        self.assertIn("check GitHub", tg.answer_callback.await_args.args[1])

    async def test_reply_timeout_returns_safe_error(self):
        def handler(request):
            raise httpx.ReadTimeout("private response", request=request)

        update = {"message": {
            "chat": {"id": 42}, "text": "reason",
            "reply_to_message": {"text": "arf:era:12"},
        }}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertLogs("naurobot.github", level="ERROR"):
                result = await handle_update(
                    update, AsyncMock(spec=Telegram), GitHub("tok", "samoletovs", client), "42",
                )
        self.assertFalse(result["ok"])
        self.assertIn("ReadTimeout", result["detail"])
        self.assertNotIn("private response", result["detail"])

    async def test_failed_actions_return_errors_and_keep_controls(self):
        updates = [
            _callback_update(data)
            for data in (
                "arf:era:12:y", "arf:era:12:p", "arf:era:12:n", "arfpr:era:12:n",
            )
        ]
        updates.append({"message": {
            "chat": {"id": 42}, "text": "reason",
            "reply_to_message": {"text": "arf:era:12"},
        }})
        for update in updates:
            with self.subTest(update=update):
                requests = []

                def handler(request):
                    requests.append(request)
                    return httpx.Response(503, text="private response")

                tg = AsyncMock(spec=Telegram)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    with self.assertLogs("naurobot.github", level="ERROR"):
                        result = await handle_update(
                            update, tg, GitHub("tok", "samoletovs", client), "42"
                        )
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "github_api")
                self.assertIn("503", result["detail"])
                self.assertEqual(len(requests), 1)
                tg.edit_reply_markup.assert_not_awaited()
                if "callback_query" in update:
                    self.assertIn("GitHub", tg.answer_callback.await_args.args[1])


SS_AD = "https://www.ss.lv/msg/lv/business/ready-business/other/abcde.html"
KIOSK_ISSUE_URL = "https://github.com/samoletovs/kiosk/issues/7"


def _evaluate_update(text, chat_id=42, message_id=5, **message):
    return {"message": {"message_id": message_id, "chat": {"id": chat_id}, "text": text, **message}}


class EvaluateCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tg = AsyncMock(spec=Telegram)
        self.gh = AsyncMock(spec=GitHub)
        self.gh.create_issue.return_value = CreatedIssue(
            7, KIOSK_ISSUE_URL, ("kiosk:evaluate", "kiosk:screen")
        )

    async def _send(self, text, chat_id=42, kiosk_repo="samoletovs/kiosk", **message):
        return await handle_update(
            _evaluate_update(text, chat_id, **message), self.tg, self.gh, "42",
            kiosk_repo=kiosk_repo,
        )

    def _reply(self):
        self.tg.send_message.assert_awaited_once()
        chat_id, text = self.tg.send_message.await_args.args
        self.assertEqual(chat_id, 42)
        self.assertEqual(self.tg.send_message.await_args.kwargs, {"reply_to_message_id": 5})
        return text

    async def test_opens_the_kiosk_issue_and_replies_with_number_kind_depth_and_next_step(self):
        result = await self._send(f"/evaluate {SS_AD}")

        self.gh.create_issue.assert_awaited_once()
        repo, title, body, labels = self.gh.create_issue.await_args.args
        self.assertEqual(repo, "samoletovs/kiosk")
        self.assertEqual(title, f"Evaluate: {SS_AD}")
        self.assertTrue(body.startswith(f"### Link\n\n{SS_AD}\n\n### The idea\n\n_No response_"))
        self.assertEqual(labels, ["kiosk:evaluate", "kiosk:screen"])
        self.assertEqual(
            result,
            {"ok": True, "action": "evaluate", "repo": "samoletovs/kiosk", "num": 7,
             "kind": "acquire", "depth": "screen", "missing_labels": []},
        )
        reply = self._reply()
        self.assertIn("#7", reply)
        self.assertIn(KIOSK_ISSUE_URL, reply)
        self.assertIn("Kind: acquire. Depth: screen.", reply)
        self.assertIn("Open the kiosk queue in the Copilot app: /kiosk-evaluate queue", reply)
        self.gh.comment.assert_not_awaited()

    async def test_keywords_set_depth_label_and_kind(self):
        self.gh.create_issue.return_value = CreatedIssue(
            7, KIOSK_ISSUE_URL, ("kiosk:evaluate", "kiosk:deep")
        )
        result = await self._send("/evaluate Coffee van at the station deep acquire")
        _, title, _, labels = self.gh.create_issue.await_args.args
        self.assertEqual(title, "Evaluate: Coffee van at the station")
        self.assertEqual(labels, ["kiosk:evaluate", "kiosk:deep"])
        self.assertEqual((result["kind"], result["depth"]), ("acquire", "deep"))

    async def test_unauthorised_chat_is_ignored_silently(self):
        result = await self._send(f"/evaluate {SS_AD}", chat_id=999)
        self.assertEqual(result, {"ok": False, "error": "unauthorised"})
        self.gh.create_issue.assert_not_awaited()
        self.tg.send_message.assert_not_awaited()

    async def test_is_off_for_every_chat_without_an_allow_list(self):
        # /evaluate writes to another repo, so an empty NAURO_CHAT_ID must refuse it.
        result = await handle_update(
            _evaluate_update(f"/evaluate {SS_AD}", chat_id=123), self.tg, self.gh, "",
            kiosk_repo="samoletovs/kiosk",
        )
        self.assertEqual(result, {"ok": False, "error": "unauthorised"})
        self.gh.create_issue.assert_not_awaited()
        self.tg.send_message.assert_not_awaited()

    async def test_empty_input_gets_the_one_line_usage_reply(self):
        for text in ("/evaluate", "/evaluate   ", "/evaluate deep acquire"):
            with self.subTest(text=text):
                self.tg.reset_mock()
                result = await self._send(text)
                self.assertEqual(result["action"], "evaluate_usage")
                self.gh.create_issue.assert_not_awaited()
                reply = self._reply()
                self.assertTrue(reply.startswith("Usage: /evaluate"))
                self.assertNotIn("\n", reply)

    async def test_contacts_refuse_the_request_and_are_not_echoed(self):
        result = await self._send(f"/evaluate {SS_AD} call 29 123 456 or seller@example.com")
        self.assertEqual(result["action"], "evaluate_refused")
        self.assertEqual(result["found"], ["an e-mail address", "a phone number"])
        self.gh.create_issue.assert_not_awaited()
        reply = self._reply()
        self.assertIn("did not make the issue", reply)
        self.assertIn("private vault", reply)
        self.assertNotIn("29 123 456", reply)
        self.assertNotIn("seller@", reply)

    async def test_contacts_that_parsing_would_reveal_are_refused(self):
        # Parsing folds whitespace and drops keywords, so the check also reads the title
        # and body that would be sent, not only the raw message.
        for text in (
            "/evaluate Bakery, owner 29\u00a0123\u00a0456",
            "/evaluate Bakery, owner 2912\u202f3456",
            "/evaluate Bakery, owner 2912\n3456",
            "/evaluate Bakery, owner 2912 deep 3456",
        ):
            with self.subTest(text=text):
                self.tg.reset_mock()
                result = await self._send(text)
                self.assertEqual(result["action"], "evaluate_refused")
                self.assertEqual(result["found"], ["a phone number"])
                self.gh.create_issue.assert_not_awaited()
                self.assertIn("did not make the issue", self._reply())

    async def test_dates_and_year_ranges_pass_after_folding_and_removal(self):
        # The title folds lines, and the body loses keywords and the link, so dates and
        # year ranges that were apart in the message end up side by side.
        for text in (
            "/evaluate Ski rental shop\nSeasons:\n2023-2024\n2024-2025",
            f"/evaluate Season 2025-2026 {SS_AD} 2026-11-30",
            "/evaluate Actual 2024-2025 plan 2025-2026",
            "/evaluate Bakery for sale, founded 2012\n2025 turnover EUR 1,250,000",
        ):
            with self.subTest(text=text):
                self.tg.reset_mock()
                self.gh.reset_mock()
                result = await self._send(text)
                self.assertEqual(result["action"], "evaluate")
                self.gh.create_issue.assert_awaited_once()

    async def test_github_failure_replies_with_one_line_and_returns_an_error(self):
        self.gh.create_issue.side_effect = GitHubError(
            "GitHub API failed: POST /repos/samoletovs/kiosk/issues (HTTP 403)"
        )
        result = await self._send("/evaluate Coffee van")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "github_api")
        self.assertIn("HTTP 403", result["detail"])
        reply = self._reply()
        self.assertIn("could not make the kiosk issue", reply)
        self.assertIn("before you send the idea again", reply)

    async def test_a_kiosk_repo_that_is_not_owner_name_fails_closed(self):
        for kiosk_repo in ("", "kiosk", "samoletovs/kiosk/issues", "samoletovs/..", "../kiosk"):
            with self.subTest(kiosk_repo=kiosk_repo):
                self.tg.reset_mock()
                with self.assertLogs("naurobot.handlers", level="ERROR"):
                    result = await self._send("/evaluate Coffee van", kiosk_repo=kiosk_repo)
                self.assertEqual(result, {"ok": False, "error": "config"})
                self.gh.create_issue.assert_not_awaited()
                self.assertIn("KIOSK_REPO", self._reply())

    async def test_labels_github_dropped_are_named_in_the_reply(self):
        self.gh.create_issue.return_value = CreatedIssue(7, KIOSK_ISSUE_URL, ())
        result = await self._send("/evaluate Coffee van")
        self.assertTrue(result["ok"])
        self.assertEqual(result["missing_labels"], ["kiosk:evaluate", "kiosk:screen"])
        self.assertIn("did not add the labels kiosk:evaluate, kiosk:screen", self._reply())

    async def test_the_command_in_a_reply_to_a_card_is_a_request_not_feedback(self):
        result = await self._send(
            "/evaluate Coffee van", reply_to_message={"text": "idea\narf:era:12"}
        )
        self.assertEqual(result["action"], "evaluate")
        self.gh.comment.assert_not_awaited()
        self.gh.create_issue.assert_awaited_once()

    async def test_group_command_with_the_bot_name_works(self):
        result = await self._send("/evaluate@nauroLabs_bot Coffee van")
        self.assertEqual(result["action"], "evaluate")


class EvaluateWireTests(unittest.IsolatedAsyncioTestCase):
    """The request GitHub receives, with only the HTTP layer faked."""

    async def test_issue_request_carries_the_exact_form_body(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(201, json={
                "number": 7, "html_url": KIOSK_ISSUE_URL,
                "labels": [{"name": "kiosk:evaluate"}, {"name": "kiosk:plan"}],
            })

        update = _evaluate_update("/evaluate Pārdod kafejnīcu Mārupē\nplan")
        tg = AsyncMock(spec=Telegram)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await handle_update(
                update, tg, GitHub("tok", "samoletovs", client), "42",
                kiosk_repo="samoletovs/kiosk",
            )

        self.assertEqual(result["action"], "evaluate")
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/repos/samoletovs/kiosk/issues")
        self.assertEqual(json.loads(request.content), {
            "title": "Evaluate: Pārdod kafejnīcu Mārupē",
            "body": (
                "### Link\n\n_No response_\n\n"
                "### The idea\n\nPārdod kafejnīcu Mārupē\n\n"
                "### Kind\n\nacquire\n\n"
                "### How deep\n\nplan\n\n"
                "### Notes\n\nSent from Telegram via nauroBot."
            ),
            "labels": ["kiosk:evaluate", "kiosk:plan"],
        })
        self.assertIn("Kind: acquire. Depth: plan.", tg.send_message.await_args.args[1])


if __name__ == "__main__":
    unittest.main()
