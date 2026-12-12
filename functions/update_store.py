"""Record of Telegram update ids already handled, so a redelivered update is not re-applied.

Telegram redelivers an update whenever the webhook answers late or not at all — for
example a cold start, or a GitHub call that outlives Telegram's timeout after it already
labelled an issue. Without a record, the retry repeats every side effect.

The record must outlive one worker: the Function App scales out and restarts, so a retry
can land on a different or a fresh instance, where an in-memory set would be empty. It
lives in an Azure Table in the storage account the Function App already has. An insert
that collides with an existing row fails with 409, which makes "first delivery wins"
atomic across instances without a lock.

Plain REST over the shared ``httpx`` client, like ``telegram.py`` and ``github_ops.py``,
rather than adding the Azure SDK for a single insert.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from email.utils import formatdate
from typing import Optional
from urllib.parse import urlsplit

import httpx

TABLE = "telegramupdates"
PARTITION = "telegram"
API_VERSION = "2019-02-02"


class UpdateStoreError(RuntimeError):
    """The table could not say whether an update is new."""


@dataclass(frozen=True)
class StorageAccount:
    name: str
    key: bytes = field(repr=False)
    table_endpoint: str


def parse_connection_string(value: str) -> Optional[StorageAccount]:
    """The account in a storage connection string, or None when it holds no usable key.

    ``UseDevelopmentStorage=true`` and identity-based settings carry no key, so they give
    None, and the caller runs without deduplication.
    """
    parts = {}
    for segment in (value or "").split(";"):
        name, sep, setting = segment.partition("=")
        if sep:
            parts[name.strip().lower()] = setting.strip()
    name, encoded = parts.get("accountname"), parts.get("accountkey")
    if not name or not encoded:
        return None
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    endpoint = parts.get("tableendpoint") or (
        f"{parts.get('defaultendpointsprotocol', 'https')}://{name}.table."
        f"{parts.get('endpointsuffix', 'core.windows.net')}"
    )
    return StorageAccount(name=name, key=key, table_endpoint=endpoint.rstrip("/"))


class UpdateStore:
    def __init__(self, account: StorageAccount, client: httpx.AsyncClient, table: str = TABLE):
        self._account = account
        self._client = client
        self._table = table

    async def claim(self, update_id: int) -> bool:
        """True for the first delivery of ``update_id``; False for a redelivery.

        Raises ``UpdateStoreError`` when the table gives no answer either way.
        """
        entity = {"PartitionKey": PARTITION, "RowKey": str(update_id)}
        status = await self._post(self._table, entity)
        if status == 404:
            await self._create_table()
            status = await self._post(self._table, entity)
        if status in (201, 204):
            return True
        if status == 409:
            return False
        raise UpdateStoreError(f"insert into table {self._table} returned HTTP {status}")

    async def _create_table(self) -> None:
        status = await self._post("Tables", {"TableName": self._table})
        # 409: another instance created it first, which is just as good.
        if status not in (201, 204, 409):
            raise UpdateStoreError(f"creating table {self._table} returned HTTP {status}")

    async def _post(self, resource: str, body: dict[str, str]) -> int:
        url = f"{self._account.table_endpoint}/{resource}"
        date = formatdate(usegmt=True)
        headers = {
            "Authorization": self._authorization(date, urlsplit(url).path),
            "x-ms-date": date,
            "x-ms-version": API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json;odata=nometadata",
            "Prefer": "return-no-content",
            "DataServiceVersion": "3.0;NetFx",
            "MaxDataServiceVersion": "3.0;NetFx",
        }
        try:
            response = await self._client.post(url, content=json.dumps(body).encode(), headers=headers)
        except httpx.HTTPError as exc:
            raise UpdateStoreError(f"table service unreachable: {type(exc).__name__}") from None
        return response.status_code

    def _authorization(self, date: str, path: str) -> str:
        # Shared Key for the Table service: no canonicalized headers, and the date is the
        # x-ms-date value. Path-style endpoints (Azurite) keep the account in the path too.
        string_to_sign = f"POST\n\napplication/json\n{date}\n/{self._account.name}{path}"
        digest = hmac.new(self._account.key, string_to_sign.encode(), hashlib.sha256).digest()
        return f"SharedKey {self._account.name}:{base64.b64encode(digest).decode()}"
