"""GitHub ops tests (offline; httpx MockTransport — no network)."""
import json
import os
import sys
import unittest

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

from github_ops import CreatedIssue, GitHub, GitHubError  # noqa: E402


def _contexts(*checks):
    """A rollup's ``contexts`` block from (typename, conclusion-or-state) pairs."""
    nodes = [{"__typename": kind, "conclusion" if kind == "CheckRun" else "state": value}
             for kind, value in checks]
    return {"totalCount": len(nodes), "nodes": nodes}


class AssignCopilotTests(unittest.IsolatedAsyncioTestCase):
    async def _run_assign(self, actor_login):
        calls = []

        def handler(request):
            query = json.loads(request.content).get("query", "")
            calls.append(query)
            if "suggestedActors" in query:
                return httpx.Response(200, json={"data": {"repository": {"suggestedActors": {
                    "nodes": [{"login": actor_login, "__typename": "Bot", "id": "BOT_ID"}]}}}})
            if "issue(number" in query:
                return httpx.Response(200, json={"data": {"repository": {"issue": {"id": "ISSUE_ID"}}}})
            return httpx.Response(200, json={"data": {"replaceActorsForAssignable": {
                "assignable": {"number": 12}}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            return await gh.assign_copilot("era", 12), calls

    async def test_assigns_when_agent_available(self):
        ok, calls = await self._run_assign("copilot-swe-agent")
        self.assertTrue(ok)
        self.assertEqual(len(calls), 3)  # actors → issue id → mutation

    async def test_returns_false_when_agent_absent(self):
        ok, calls = await self._run_assign("someone-else")
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)  # stops after the actors lookup


class RestTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_failures_are_logged_with_safe_context(self):
        operations = [
            ("add_labels", (["approved"],)),
            ("remove_label", ("needs-approval",)),
            ("comment", ("feedback",)),
            ("close_issue", ()),
            ("approve_pr", ()),
            ("close_pr", ()),
            ("assign_copilot", ()),
        ]
        for operation, args in operations:
            for failure in (401, 403, 429, 500, "timeout", "connection"):
                with self.subTest(operation=operation, failure=failure):
                    def handler(request):
                        if failure == "timeout":
                            raise httpx.ReadTimeout("private response", request=request)
                        if failure == "connection":
                            raise httpx.ConnectError("private response", request=request)
                        return httpx.Response(failure, text="private response")

                    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                        gh = GitHub("tok", "samoletovs", client)
                        with self.assertLogs("naurobot.github", level="ERROR") as logs:
                            with self.assertRaises(httpx.HTTPError) as caught:
                                await getattr(gh, operation)("era", 12, *args)
                    self.assertIn("GitHub", str(caught.exception))
                    self.assertNotIn("private response", str(caught.exception))
                    self.assertNotIn("private response", "\n".join(logs.output))

    async def test_assignment_bad_responses_are_logged_api_errors(self):
        for response in (
            httpx.Response(200, text="not JSON"),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"data": None}),
            httpx.Response(200, json={"data": {"repository": None}}),
        ):
            with self.subTest(response=response):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda request: response)
                ) as client:
                    with self.assertLogs("naurobot.github", level="ERROR"):
                        with self.assertRaises(httpx.HTTPError):
                            await GitHub("tok", "samoletovs", client).assign_copilot("era", 12)

    async def test_remove_label_tolerates_404(self):
        def handler(request):
            return httpx.Response(404, json={"message": "Label does not exist"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.remove_label("era", 12, "needs-approval")  # must not raise

    async def test_add_labels_posts_expected(self):
        seen = {}

        def handler(request):
            if request.url.path.endswith("/issues/12/labels"):
                seen["url"] = str(request.url)
                seen["body"] = json.loads(request.content)
            return httpx.Response(201, json=[])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.add_labels("era", 12, ["approved"])
        self.assertIn("/repos/samoletovs/era/issues/12/labels", seen["url"])
        self.assertEqual(seen["body"], {"labels": ["approved"]})

    async def test_add_labels_ensures_repo_label_first(self):
        paths = []

        def handler(request):
            paths.append(request.url.path)
            # Repo-level label already exists → 422; attach succeeds.
            if request.url.path.endswith("/era/labels"):
                return httpx.Response(422, json={"message": "already_exists"})
            return httpx.Response(200, json=[])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.add_labels("era", 12, ["declined"])  # must not raise on 422
        self.assertTrue(any(p.endswith("/era/labels") for p in paths))
        self.assertTrue(any(p.endswith("/issues/12/labels") for p in paths))

    async def test_close_issue_sets_not_planned(self):
        seen = {}

        def handler(request):
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.close_issue("era", 12)
        self.assertEqual(seen["body"], {"state": "closed", "state_reason": "not_planned"})

    async def test_graphql_errors_are_logged_and_typed(self):
        def handler(request):
            return httpx.Response(200, json={"errors": [{"message": "bad"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            with self.assertLogs("naurobot.github", level="ERROR"):
                with self.assertRaisesRegex(GitHubError, "GraphQL returned errors"):
                    await gh.assign_copilot("era", 12)


class PrOpsTests(unittest.IsolatedAsyncioTestCase):
    async def test_merge_transport_failure_is_logged_and_typed(self):
        def handler(request):
            raise httpx.ReadTimeout("private response", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertLogs("naurobot.github", level="ERROR"):
                with self.assertRaisesRegex(GitHubError, "ReadTimeout") as caught:
                    await GitHub("tok", "samoletovs", client).merge_pr("era", 12)
        self.assertNotIn("private response", str(caught.exception))

    async def test_approve_pr_posts_approve_review(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"id": 1})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.approve_pr("era", 12)
        self.assertTrue(seen["path"].endswith("/repos/samoletovs/era/pulls/12/reviews"))
        self.assertEqual(seen["body"]["event"], "APPROVE")

    async def test_merge_pr_success_uses_squash(self):
        seen = {}

        def handler(request):
            seen["method"] = request.method
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"merged": True, "sha": "abc"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            merged, detail = await gh.merge_pr("era", 12)
        self.assertTrue(merged)
        self.assertEqual(detail, "merged")
        self.assertEqual(seen["method"], "PUT")
        self.assertEqual(seen["body"]["merge_method"], "squash")

    async def test_merge_pr_requires_a_positive_receipt_not_just_http_200(self) -> None:
        for receipt in ({"merged": False}, {"merged": "true"}, {}, [], None):
            with self.subTest(receipt=receipt):
                def handler(request: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, json=receipt)

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                    gh = GitHub("fake", "owner", client)
                    merged, detail = await gh.merge_pr("demo", 1, sha="verified")

                self.assertFalse(merged)
                self.assertIn("not confirmed", detail)

    async def test_merge_pr_reports_405(self):
        def handler(request):
            return httpx.Response(405, json={"message": "Pull Request is not mergeable"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            merged, detail = await gh.merge_pr("era", 12)
        self.assertFalse(merged)
        self.assertIn("405", detail)
        self.assertIn("not mergeable", detail)

    async def test_close_pr_sets_closed(self):
        seen = {}

        def handler(request):
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.close_pr("era", 12)
        self.assertEqual(seen["body"], {"state": "closed"})


class CreateIssueTests(unittest.IsolatedAsyncioTestCase):
    """``create_issue`` opens the /evaluate issue in a full ``owner/name`` repo."""

    async def _create(self, response, repo_slug="samoletovs/kiosk"):
        requests = []

        def handler(request):
            requests.append(request)
            if isinstance(response, Exception):
                raise response
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("SECRET-TOKEN-VALUE", "other-owner", client)
            result = await gh.create_issue(repo_slug, "Evaluate: x", "body", ["kiosk:evaluate"])
        return result, requests

    async def test_posts_to_the_slug_and_returns_the_receipt(self):
        issue, requests = await self._create(httpx.Response(201, json={
            "number": 7, "html_url": "https://github.com/samoletovs/kiosk/issues/7",
            "labels": [{"name": "kiosk:evaluate"}, {"id": 1}, "kiosk:bad"],
        }))
        self.assertEqual(issue, CreatedIssue(
            7, "https://github.com/samoletovs/kiosk/issues/7", ("kiosk:evaluate",)
        ))
        self.assertEqual(len(requests), 1)
        # The slug's owner, not the client's default owner.
        self.assertEqual(requests[0].url.path, "/repos/samoletovs/kiosk/issues")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer SECRET-TOKEN-VALUE")
        self.assertEqual(json.loads(requests[0].content), {
            "title": "Evaluate: x", "body": "body", "labels": ["kiosk:evaluate"],
        })

    async def test_a_receipt_without_labels_reads_as_no_labels(self):
        issue, _ = await self._create(httpx.Response(201, json={
            "number": 7, "html_url": "https://github.com/samoletovs/kiosk/issues/7",
        }))
        self.assertEqual(issue.labels, ())

    async def test_failures_raise_a_safe_logged_error(self):
        request = httpx.Request("POST", "https://api.github.com/repos/samoletovs/kiosk/issues")
        for response in (
            httpx.Response(401, text="private response"),
            httpx.Response(403, text="private response"),
            httpx.Response(410, text="private response"),
            httpx.Response(500, text="private response"),
            httpx.ReadTimeout("private response", request=request),
        ):
            with self.subTest(response=response):
                with (
                    self.assertLogs("naurobot.github", level="ERROR") as logs,
                    self.assertRaises(GitHubError) as caught,
                ):
                    await self._create(response)
                self.assertIn("/repos/samoletovs/kiosk/issues", str(caught.exception))
                for text in (str(caught.exception), "\n".join(logs.output)):
                    self.assertNotIn("private response", text)
                    self.assertNotIn("SECRET-TOKEN-VALUE", text)

    async def test_a_receipt_without_number_or_url_is_an_error(self):
        url = "https://github.com/samoletovs/kiosk/issues/7"
        for response in (
            httpx.Response(201, text="not JSON"),
            httpx.Response(201, json=[]),
            httpx.Response(201, json={"html_url": url}),
            httpx.Response(201, json={"number": True, "html_url": url}),
            httpx.Response(201, json={"number": 7, "html_url": "javascript:alert(1)"}),
            httpx.Response(201, json={"number": 7}),
        ):
            with (
                self.subTest(response=response),
                self.assertLogs("naurobot.github", level="ERROR"),
                self.assertRaisesRegex(GitHubError, "issue create returned"),
            ):
                await self._create(response)

    async def test_a_slug_that_is_not_owner_name_sends_nothing(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(201, json={})

        slugs = ("kiosk", "samoletovs/kiosk/issues", "samoletovs/..", "../kiosk", "", "a b/c")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            for slug in slugs:
                with (
                    self.subTest(slug=slug),
                    self.assertLogs("naurobot.github", level="ERROR"),
                    self.assertRaisesRegex(GitHubError, "owner/name"),
                ):
                    await gh.create_issue(slug, "Evaluate: x", "body", [])
        self.assertEqual(requests, [])


class ChecksStateTests(unittest.IsolatedAsyncioTestCase):
    """The CI rollup must resolve to a state, and must never guess 'passing'."""

    async def _state(self, response):
        def handler(request):
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            return await gh.checks_state("era", 12)

    def _rollup(self, state, contexts=None):
        if contexts is None:
            contexts = _contexts(("CheckRun", "SUCCESS"))
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {
                "oid": "c0ffee",
                "statusCheckRollup": {"state": state, "contexts": contexts}}}]}}}}})

    async def test_success_is_passing(self):
        self.assertEqual((await self._state(self._rollup("SUCCESS")))[0], "passing")

    async def test_a_green_rollup_where_nothing_ran_is_not_passing(self):
        # GitHub folds SKIPPED and NEUTRAL into a SUCCESS rollup, so this is the body a
        # PR receives when a path filter or an actor gate skipped every job.
        nothing_ran = _contexts(("CheckRun", "SKIPPED"), ("CheckRun", "NEUTRAL"))
        checks = await self._state(self._rollup("SUCCESS", nothing_ran))
        self.assertEqual(checks.state, "unverified")
        self.assertIn("skipped", checks.detail)

    async def test_one_real_success_among_skips_is_passing(self):
        mixed = _contexts(("CheckRun", "SKIPPED"), ("StatusContext", "SUCCESS"))
        self.assertEqual((await self._state(self._rollup("SUCCESS", mixed))).state, "passing")

    async def test_green_rollup_with_unreadable_checks_is_not_passing(self):
        for contexts in ({}, {"nodes": None, "totalCount": 1}, "SUCCESS",
                         {"nodes": [], "totalCount": 250}):
            with self.subTest(contexts=contexts):
                state = (await self._state(self._rollup("SUCCESS", contexts))).state
                self.assertEqual(state, "unknown")

    async def test_failure_is_failing(self):
        self.assertEqual((await self._state(self._rollup("FAILURE")))[0], "failing")

    async def test_error_is_failing(self):
        self.assertEqual((await self._state(self._rollup("ERROR")))[0], "failing")

    async def test_pending_is_pending(self):
        self.assertEqual((await self._state(self._rollup("PENDING")))[0], "pending")

    async def test_absent_rollup_is_none_not_passing(self):
        resp = httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {
                "oid": "c0ffee", "statusCheckRollup": None}}]}}}}})
        self.assertEqual((await self._state(resp)).state, "none")

    async def test_graphql_errors_are_unknown(self):
        resp = httpx.Response(200, json={"errors": [{"message": "Bad credentials"}]})
        checks = await self._state(resp)
        self.assertEqual(checks.state, "unknown")
        self.assertIn("Bad credentials", checks.detail)

    async def test_errors_beside_green_data_are_unknown(self):
        # GraphQL may return partial `data` *alongside* `errors`. A green-looking rollup
        # next to an error is not a verdict we can trust, so `errors` is checked first.
        resp = httpx.Response(200, json={
            "data": {"repository": {"pullRequest": {"commits": {"nodes": [
                {"commit": {"oid": "c0ffee", "statusCheckRollup": {"state": "SUCCESS"}}}]}}}},
            "errors": [{"message": "Something went wrong while fetching checks"}],
        })
        self.assertEqual((await self._state(resp)).state, "unknown")

    async def test_head_sha_is_returned_for_pinning(self):
        # The merge is pinned to this commit, so a verdict that cannot name the commit
        # it judged is useless. See test_green_without_an_oid_is_not_passing.
        self.assertEqual((await self._state(self._rollup("SUCCESS"))).sha, "c0ffee")

    async def test_green_without_an_oid_is_not_passing(self):
        # Green but unpinnable: the merge could not be tied to the commit we judged, so
        # the only safe reading is `unknown`.
        resp = httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {
                "oid": None, "statusCheckRollup": {"state": "SUCCESS"}}}]}}}}})
        self.assertEqual((await self._state(resp)).state, "unknown")

    async def test_lowercase_success_is_not_passing(self):
        # GraphQL enum members are always upper-case. Case-folding would only ever widen
        # the gate to accept a response GitHub does not send.
        self.assertNotEqual((await self._state(self._rollup("success"))).state, "passing")

    async def test_http_error_is_unknown_not_passing(self):
        self.assertEqual((await self._state(httpx.Response(500, text="boom"))).state, "unknown")

    async def test_missing_pull_request_is_unknown(self):
        # PR deleted, repo renamed, or the PAT lost access: `data` is present, PR is null.
        resp = httpx.Response(200, json={"data": {"repository": {"pullRequest": None}}})
        self.assertEqual((await self._state(resp)).state, "unknown")

    async def test_empty_commit_list_is_unknown(self):
        resp = httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "commits": {"nodes": []}}}}})
        self.assertEqual((await self._state(resp)).state, "unknown")

    async def test_missing_state_key_is_unknown(self):
        resp = httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "commits": {"nodes": [{"commit": {
                "oid": "c0ffee", "statusCheckRollup": {}}}]}}}}})
        self.assertEqual((await self._state(resp)).state, "unknown")

    async def test_non_object_payload_is_unknown_and_does_not_raise(self):
        # Valid JSON that isn't an object. checks_state must *return* a state, never raise:
        # an escaping exception is caught by the webhook's catch-all, so the human's tap
        # would silently do nothing instead of showing a refusal they can act on.
        self.assertEqual((await self._state(httpx.Response(200, json=["nope"]))).state, "unknown")

    async def test_no_payload_shape_can_raise_or_read_green(self):
        """checks_state must *return* a verdict for any body, never raise.

        An exception here does not reach the user: the webhook's catch-all swallows it,
        so the human's tap looks like it did nothing and they tap again. Both properties
        are asserted together because a payload that raises is also a payload that was
        never judged not-green.
        """
        hostile = [
            {"errors": ["a bare string, not an object"]},
            {"errors": [{"no_message_key": 1}]},
            {"errors": "not even a list"},
            {"data": None},
            {"data": {"repository": None}},
            {"data": {"repository": {"pullRequest": {"commits": None}}}},
            {"data": {"repository": {"pullRequest": {
                "commits": {"nodes": [{"commit": {"statusCheckRollup": "SUCCESS"}}]}}}}},
            {"data": {"repository": {"pullRequest": {
                "commits": {"nodes": [{"commit": None}]}}}}},
            {},
        ]
        for body in hostile:
            with self.subTest(body=body):
                checks = await self._state(httpx.Response(200, json=body))
                self.assertNotEqual(checks.state, "passing")
                self.assertTrue(checks.detail)

    async def test_only_success_is_ever_passing(self):
        """The whole guarantee in one test: nothing but an exact SUCCESS reads green.

        This asserts the requirement, not the implementation — it fails if anyone widens
        the state table, including for a GitHub enum member that does not exist yet.

        Note what this does *not* claim. These are `StatusState` values, the layer the
        rollup reports. GitHub folds SKIPPED and NEUTRAL check *conclusions* into a
        SUCCESS rollup; that case is caught one layer down, from the individual checks
        (test_a_green_rollup_where_nothing_ran_is_not_passing).
        """
        never_green = [
            "FAILURE", "ERROR", "PENDING", "EXPECTED",
            "", None, 0, True, [], {}, "success", "Success", "SUCCESS ",
            "SOMETHING_GITHUB_ADDS_IN_2027",
        ]
        for rollup_state in never_green:
            with self.subTest(rollup=rollup_state):
                self.assertNotEqual(
                    (await self._state(self._rollup(rollup_state))).state, "passing"
                )


class MergePinningTests(unittest.IsolatedAsyncioTestCase):
    """The merge must name the commit whose checks were read."""

    async def _merge(self, **kwargs):
        seen = {}

        def handler(request):
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"merged": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            await gh.merge_pr("era", 12, **kwargs)
        return seen["body"]

    async def test_sha_is_sent_so_github_can_refuse_a_moved_head(self):
        # Without `sha` the endpoint merges whatever the head is *now*, which is not
        # necessarily the commit checks_state judged. This is the pin.
        self.assertEqual((await self._merge(sha="c0ffee"))["sha"], "c0ffee")

    async def test_sha_is_omitted_when_not_supplied(self):
        self.assertNotIn("sha", await self._merge())

    async def test_head_moved_409_is_reported_not_merged(self):
        def handler(request):
            return httpx.Response(409, json={"message": "Head branch was modified"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gh = GitHub("tok", "samoletovs", client)
            merged, detail = await gh.merge_pr("era", 12, sha="stale")
        self.assertFalse(merged)
        self.assertIn("409", detail)


if __name__ == "__main__":
    unittest.main()
