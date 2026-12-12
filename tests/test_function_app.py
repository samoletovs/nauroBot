"""Webhook entry-point tests (offline; mocked Telegram + GitHub clients)."""
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import azure.functions as func

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

import config  # noqa: E402
import function_app  # noqa: E402
from github_ops import GitHub  # noqa: E402
from telegram import Telegram  # noqa: E402

SECRET = "test-webhook-secret"
CHAT_ID = "42"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def _user_function(fn):
    """The coroutine behind ``@app.route``, which wraps it in a FunctionBuilder."""
    build = getattr(fn, "build", None)
    return build().get_user_function() if build else fn


webhook = _user_function(function_app.telegram_webhook)


def _approve_update(chat_id=42, update_id=1001):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb1",
            "data": "arf:era:12:y",
            "message": {"message_id": 7, "chat": {"id": chat_id}, "text": "idea\narf:era:12"},
        },
    }


def _request(update, secret=SECRET):
    headers = {} if secret is None else {SECRET_HEADER: secret}
    return func.HttpRequest(
        method="POST", url="/api/telegram", headers=headers,
        body=json.dumps(update).encode(),
    )


class WebhookTestCase(unittest.IsolatedAsyncioTestCase):
    """Configures a complete app and replaces the Telegram and GitHub clients with mocks."""

    settings = {
        "WEBHOOK_SECRET": SECRET,
        "ALLOWED_CHAT_ID": CHAT_ID,
        "BOT_TOKEN": "bot-token",
        "GITHUB_TOKEN": "gh-token",
    }

    def setUp(self):
        for name, value in self.settings.items():
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tg = AsyncMock(spec=Telegram)
        self.gh = AsyncMock(spec=GitHub)
        self.gh.assign_copilot.return_value = True
        for name, client in (("Telegram", self.tg), ("GitHub", self.gh)):
            patcher = patch.object(function_app, name, MagicMock(return_value=client))
            patcher.start()
            self.addCleanup(patcher.stop)

    def configure(self, **settings):
        for name, value in settings.items():
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_nothing_done(self):
        self.assertEqual(self.gh.mock_calls, [])
        self.assertEqual(self.tg.mock_calls, [])


class WebhookAuthenticationTests(WebhookTestCase):
    async def test_request_without_the_secret_header_is_refused(self):
        response = await webhook(_request(_approve_update(), secret=None))
        self.assertEqual(response.status_code, 403)
        self.assert_nothing_done()

    async def test_request_with_a_wrong_secret_is_refused(self):
        response = await webhook(_request(_approve_update(), secret="guess"))
        self.assertEqual(response.status_code, 403)
        self.assert_nothing_done()

    async def test_every_request_is_refused_while_no_secret_is_configured(self):
        # An unset secret must not mean "no check": the endpoint is anonymous.
        self.configure(WEBHOOK_SECRET="")
        for secret in (None, "", "anything"):
            with self.subTest(secret=secret):
                response = await webhook(_request(_approve_update(), secret=secret))
                self.assertEqual(response.status_code, 403)
        self.assert_nothing_done()

    async def test_no_update_is_processed_while_the_chat_allow_list_is_empty(self):
        self.configure(ALLOWED_CHAT_ID="")
        response = await webhook(_request(_approve_update(chat_id=123)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()), {"ok": False, "error": "config"})
        self.assert_nothing_done()

    async def test_update_from_another_chat_changes_nothing_on_github(self):
        response = await webhook(_request(_approve_update(chat_id=999)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()), {"ok": False, "error": "unauthorised"})
        self.assertEqual(self.gh.mock_calls, [])

    async def test_authenticated_update_from_the_allowed_chat_is_processed(self):
        response = await webhook(_request(_approve_update()))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body())["action"], "approved")
        self.gh.add_labels.assert_awaited_once_with("era", 12, ["approved"])
        self.gh.assign_copilot.assert_awaited_once_with("era", 12)

    async def test_malformed_body_is_rejected(self):
        request = func.HttpRequest(
            method="POST", url="/api/telegram", headers={SECRET_HEADER: SECRET}, body=b"{not json",
        )
        response = await webhook(request)
        self.assertEqual(response.status_code, 400)
        self.assert_nothing_done()


if __name__ == "__main__":
    unittest.main()
