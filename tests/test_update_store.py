"""Update-store tests: Azure Table create-if-absent semantics over a fake service (offline)."""
import base64
import hashlib
import hmac
import os
import sys
import unittest

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

from fake_table import ACCOUNT, CONNECTION, FakeTableService  # noqa: E402
from update_store import UpdateStore, UpdateStoreError, parse_connection_string  # noqa: E402

KEY = base64.b64encode(b"not-a-real-key").decode()


class UpdateStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.table = FakeTableService()
        self.store = self._store(self.table)

    def _store(self, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return UpdateStore(parse_connection_string(CONNECTION), client)

    async def test_first_claim_wins_and_a_repeat_loses(self):
        self.assertTrue(await self.store.claim(1001))
        self.assertFalse(await self.store.claim(1001))
        self.assertTrue(await self.store.claim(1002))

    async def test_table_is_created_on_first_use_only(self):
        await self.store.claim(1001)
        await self.store.claim(1002)
        created = [r for r in self.table.requests if r.url.path.endswith("/Tables")]
        self.assertEqual(len(created), 1)

    async def test_a_table_created_concurrently_elsewhere_is_not_an_error(self):
        self.table.race_on_create = True
        self.assertTrue(await self.store.claim(1001))
        self.assertFalse(await self.store.claim(1001))

    async def test_unexpected_status_raises(self):
        self.table.fail_with = 403
        with self.assertRaises(UpdateStoreError):
            await self.store.claim(1001)

    async def test_transport_failure_raises(self):
        def unreachable(request):
            raise httpx.ConnectError("no route", request=request)

        with self.assertRaises(UpdateStoreError):
            await self._store(unreachable).claim(1001)

    async def test_request_is_signed_with_the_account_key(self):
        await self.store.claim(1001)
        insert = self.table.requests[-1]
        string_to_sign = "\n".join([
            "POST", "", "application/json", insert.headers["x-ms-date"],
            f"/{ACCOUNT}{insert.url.path}",
        ])
        expected = base64.b64encode(
            hmac.new(base64.b64decode(KEY), string_to_sign.encode(), hashlib.sha256).digest()
        ).decode()
        self.assertEqual(insert.headers["Authorization"], f"SharedKey {ACCOUNT}:{expected}")
        self.assertEqual(str(insert.url), f"https://{ACCOUNT}.table.core.windows.net/telegramupdates")


class ConnectionStringTests(unittest.TestCase):
    def test_table_endpoint_is_derived_from_the_suffix(self):
        account = parse_connection_string(CONNECTION)
        self.assertEqual(account.name, ACCOUNT)
        self.assertEqual(account.table_endpoint, f"https://{ACCOUNT}.table.core.windows.net")

    def test_explicit_table_endpoint_wins(self):
        account = parse_connection_string(
            f"AccountName=devstoreaccount1;AccountKey={KEY};"
            "TableEndpoint=http://127.0.0.1:10002/devstoreaccount1/"
        )
        self.assertEqual(account.table_endpoint, "http://127.0.0.1:10002/devstoreaccount1")

    def test_unusable_values_give_no_account(self):
        for value in ("", "UseDevelopmentStorage=true", f"AccountName={ACCOUNT}",
                      f"AccountName={ACCOUNT};AccountKey=%%%"):
            with self.subTest(value=value):
                self.assertIsNone(parse_connection_string(value))

    def test_key_is_kept_out_of_repr(self):
        self.assertNotIn(KEY, repr(parse_connection_string(CONNECTION)))


if __name__ == "__main__":
    unittest.main()
