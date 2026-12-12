"""In-memory stand-in for the Azure Table endpoints the update store calls (create table,
insert entity), with the status codes Azure returns. Used through httpx.MockTransport."""
import base64
import json

import httpx

ACCOUNT = "teststore"
# Built at runtime so the repo holds no AccountKey=<value> literal for leak scanners.
CONNECTION = (
    f"DefaultEndpointsProtocol=https;AccountName={ACCOUNT};"
    f"AccountKey={base64.b64encode(b'not-a-real-key').decode()};EndpointSuffix=core.windows.net"
)


class FakeTableService:
    def __init__(self, fail_with=None):
        self.fail_with = fail_with
        # Another instance creates the table between our 404 and our create.
        self.race_on_create = False
        self.tables = set()
        self.rows = set()
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with)
        body = json.loads(request.content)
        resource = request.url.path.rsplit("/", 1)[1]
        if resource == "Tables":
            if self.race_on_create:
                self.tables.add(body["TableName"])
            if body["TableName"] in self.tables:
                return httpx.Response(409, json={"odata.error": {"code": "TableAlreadyExists"}})
            self.tables.add(body["TableName"])
            return httpx.Response(204)
        if resource not in self.tables:
            return httpx.Response(404, json={"odata.error": {"code": "TableNotFound"}})
        key = (resource, body["PartitionKey"], body["RowKey"])
        if key in self.rows:
            return httpx.Response(409, json={"odata.error": {"code": "EntityAlreadyExists"}})
        self.rows.add(key)
        return httpx.Response(204)
