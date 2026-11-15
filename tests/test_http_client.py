"""HTTP adapter checks independent of databases and the NiceGUI runtime."""

import json
import unittest

import httpx

from frontend.client import ApiError, MemoryClient, api_url


class HTTPClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_remote_prefix_project_mapping_and_edit_fingerprint(self):
        requests = []
        def receive(request):
            requests.append(request)
            return httpx.Response(200, json={"id": "fact-test"})
        async with MemoryClient("https://memory.example/space/") as client:
            await client.http.aclose()
            client.http = httpx.AsyncClient(base_url=client.url, transport=httpx.MockTransport(receive))
            await client.call("save_project", {"project_id": "projRegId-test", "title": "经验"})
            await client.call("update", {"id": "fact-test", "changes": {"title": "新标题"}, "expected_record_hash": "fingerprint"})
            await client.detail("event-test", message_ids=["m-1", "m-2"])
        self.assertEqual(str(requests[0].url), "https://memory.example/space/api/v1/projects/projRegId-test/records")
        self.assertEqual(json.loads(requests[0].content), {"title": "经验"})
        self.assertEqual(json.loads(requests[1].content)["expected_record_hash"], "fingerprint")
        self.assertEqual(requests[2].url.params.get_list("message_ids"), ["m-1", "m-2"])

    async def test_write_connection_failure_is_not_retried(self):
        attempts = []
        def disconnect(request):
            attempts.append(request)
            raise httpx.ReadError("lost response", request=request)
        async with MemoryClient() as client:
            await client.http.aclose()
            client.http = httpx.AsyncClient(base_url=client.url, transport=httpx.MockTransport(disconnect))
            with self.assertRaises(ApiError):
                await client.call("save_fact", {"title": "保留草稿"})
        self.assertEqual(len(attempts), 1)

    async def test_conflict_details_and_address_validation(self):
        def conflict(request):
            return httpx.Response(409, json={"error": {"code": "RECORD_CHANGED", "message": "需要合并", "details": {"id": "x"}}})
        async with MemoryClient() as client:
            await client.http.aclose()
            client.http = httpx.AsyncClient(base_url=client.url, transport=httpx.MockTransport(conflict))
            with self.assertRaises(ApiError) as raised:
                await client.call("update", {"id": "x", "changes": {}})
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.details, {"id": "x"})
        for value in ("file:///tmp/x", "https://user:pass@example.com", "http://example.com/?token=x"):
            with self.assertRaises(ValueError):
                api_url(value)
        async with MemoryClient() as client:
            await client.http.aclose()
            client.http = httpx.AsyncClient(base_url=client.url, transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])))
            with self.assertRaises(ApiError):
                await client.status()
