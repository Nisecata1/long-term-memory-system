"""HTTP adapter checks independent of databases and the NiceGUI runtime."""

import json
import os
import socket
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import httpx

import frontend.__main__ as frontend_main
from frontend.client import ApiError, MemoryClient, api_url


class HTTPClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_remote_prefix_conversation_mapping_and_edit_fingerprint(self):
        requests = []

        def receive(request):
            requests.append(request)
            return httpx.Response(200, json={"id": "conv-test"})

        async with MemoryClient("https://memory.example/space/") as client:
            await client.http.aclose()
            client.http = httpx.AsyncClient(base_url=client.url, transport=httpx.MockTransport(receive))
            await client.call("save_conversation", {"title": "会话"})
            await client.call(
                "update",
                {"id": "conv-test", "changes": {"title": "新标题"}, "expected_record_hash": "fingerprint"},
            )
            await client.detail("conv-test", message_ids=["m-1", "m-2"])
        self.assertEqual(str(requests[0].url), "https://memory.example/space/api/v1/conversations")
        self.assertEqual(json.loads(requests[0].content), {"title": "会话"})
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
                await client.call("save_conversation", {"title": "保留草稿"})
        self.assertEqual(len(attempts), 1)

    async def test_conflict_details_and_address_validation(self):
        def conflict(request):
            return httpx.Response(
                409, json={"error": {"code": "RECORD_CHANGED", "message": "需要合并", "details": {"id": "x"}}}
            )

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
            client.http = httpx.AsyncClient(
                base_url=client.url,
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])),
            )
            with self.assertRaises(ApiError):
                await client.status()


class _HealthHandler(BaseHTTPRequestHandler):
    service_payload = {"status": "ok", "service": "memory-rag-frontend"}

    def do_GET(self):
        if self.path == "/health" and self.service_payload is not None:
            body = json.dumps(self.service_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return


def _start_stub_server(payload):
    class Handler(_HealthHandler):
        service_payload = payload

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class FrontendLauncherTests(unittest.TestCase):
    def test_existing_frontend_opens_browser_only_when_show_enabled(self):
        server, thread = _start_stub_server({"status": "ok", "service": "memory-rag-frontend"})
        port = server.server_address[1]
        try:
            with (
                mock.patch("frontend.__main__.webbrowser.open") as open_browser,
                mock.patch("frontend.__main__.time.sleep") as sleep_mock,
            ):
                self.assertEqual(frontend_main.main(["--port", str(port), "--show"]), 0)
                open_browser.assert_called_once_with(f"http://127.0.0.1:{port}/")
                sleep_mock.assert_called_once()

            with mock.patch("frontend.__main__.webbrowser.open") as open_browser:
                self.assertEqual(frontend_main.main(["--port", str(port)]), 1)
                open_browser.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_occupied_non_frontend_port_and_invalid_backend_url_fail(self):
        server, thread = _start_stub_server(None)
        port = server.server_address[1]
        try:
            with mock.patch("frontend.__main__.webbrowser.open") as open_browser:
                self.assertEqual(frontend_main.main(["--port", str(port), "--show"]), 1)
                open_browser.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        with mock.patch.dict(os.environ, {}, clear=False):
            self.assertEqual(frontend_main.main(["--backend-url", "file:///tmp/bad"]), 1)

    def test_free_port_launches_frontend_with_show_and_backend_url(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        started = []

        def fake_start(host, listen_port, show=False):
            started.append((host, listen_port, show, os.environ.get("MEMORY_API_URL")))

        fake_app = types.SimpleNamespace(start=fake_start)
        with (
            mock.patch.dict(sys.modules, {"frontend.app": fake_app}),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            os.environ.pop("MEMORY_API_URL", None)
            code = frontend_main.main(
                ["--port", str(port), "--backend-url", "http://127.0.0.1:19999", "--show"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(started, [("127.0.0.1", port, True, "http://127.0.0.1:19999")])
