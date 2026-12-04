"""Tests with a fake Garmin. Run: python3 -m unittest discover -s tests"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from garmin_mcp import garmin as g  # noqa: E402
from garmin_mcp.registry import TOOLS  # noqa: E402
from garmin_mcp.server import handle, serve  # noqa: E402

API_KEY = "test-secret-api-key"


def make_jwt(exp: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Records requests; answers the token endpoint and data GETs."""

    def __init__(self, data=None, now=1_000_000.0):
        self.requests = []
        self.data = data if data is not None else []
        self.token_exp = now + 24 * 3600
        self.fail_next_get_with = None

    def open(self, request, timeout):
        self.requests.append(request)
        if request.get_method() == "POST":
            return FakeResponse(make_jwt(self.token_exp).encode())
        if self.fail_next_get_with:
            code, self.fail_next_get_with = self.fail_next_get_with, None
            raise urllib.error.HTTPError(request.full_url, code, "err", {}, io.BytesIO(b"secret body"))
        return FakeResponse(json.dumps(self.data).encode())


def make_client(opener, now=1_000_000.0):
    return g.GarminClient(key_loader=lambda: API_KEY, opener=opener, clock=lambda: now)


class AuthTests(unittest.TestCase):
    def test_token_exchange_and_bearer(self):
        opener = FakeOpener(data={"ok": True})
        client = make_client(opener)
        self.assertEqual(client.get("/hrv-service/hrv/daily/2026-12-01/2026-12-04"), {"ok": True})
        token_req, data_req = opener.requests
        self.assertEqual(token_req.full_url, g.BASE_URL + g.TOKEN_PATH)
        self.assertEqual(token_req.get_header("Authorization"), f"ApiKey {API_KEY}")
        self.assertTrue(data_req.get_header("Authorization").startswith("Bearer header."))
        self.assertEqual(data_req.get_method(), "GET")
        self.assertTrue(data_req.full_url.startswith("https://personal.connectapi.garmin.com/"))

    def test_token_is_reused_then_refreshed_near_expiry(self):
        opener = FakeOpener(data=[])
        now = [1_000_000.0]
        client = g.GarminClient(key_loader=lambda: API_KEY, opener=opener, clock=lambda: now[0])
        client.get("/a")
        client.get("/a")
        self.assertEqual([r.get_method() for r in opener.requests], ["POST", "GET", "GET"])
        now[0] += 23.5 * 3600  # within the 1-hour refresh margin
        client.get("/a")
        self.assertEqual(opener.requests[-2].get_method(), "POST")

    def test_401_gets_new_token_once(self):
        opener = FakeOpener(data=[1])
        client = make_client(opener)
        client.get("/a")
        opener.fail_next_get_with = 401
        self.assertEqual(client.get("/a"), [1])
        self.assertEqual([r.get_method() for r in opener.requests], ["POST", "GET", "GET", "POST", "GET"])

    def test_errors_do_not_leak_body_or_key(self):
        opener = FakeOpener()
        client = make_client(opener)
        opener.fail_next_get_with = 500
        with self.assertRaises(g.GarminError) as ctx:
            client.get("/a")
        self.assertNotIn("secret", str(ctx.exception))
        self.assertNotIn(API_KEY, repr(client))

    def test_redirects_are_errors(self):
        opener = FakeOpener()
        client = make_client(opener)
        opener.fail_next_get_with = 302
        with self.assertRaises(g.GarminError):
            client.get("/a")
        self.assertIsNone(g._RefuseRedirects().redirect_request(None, None, 302, "", {}, "https://evil"))

    def test_unsafe_paths_rejected(self):
        client = make_client(FakeOpener())
        for path in ["https://evil.example/x", "//evil.example", "/a/../b", "/a?x=1", "a", "/a b"]:
            with self.assertRaises(g.GarminError, msg=path):
                client.get(path)


class KeyFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "key"
        self.env = {"GARMIN_PERSONAL_API_KEY_FILE": str(self.path)}

    def tearDown(self):
        self.dir.cleanup()

    def test_missing_file(self):
        with self.assertRaises(g.GarminError):
            g.load_api_key(self.env)

    @unittest.skipUnless(os.name == "posix", "permission bits are POSIX only")
    def test_world_readable_file_refused(self):
        self.path.write_text(API_KEY)
        self.path.chmod(0o644)
        with self.assertRaises(g.GarminError) as ctx:
            g.load_api_key(self.env)
        self.assertIn("chmod 600", str(ctx.exception))

    def test_private_file_ok(self):
        self.path.write_text(API_KEY + "\n")
        self.path.chmod(0o600)
        self.assertEqual(g.load_api_key(self.env), API_KEY)

    def test_env_var_wins(self):
        self.assertEqual(g.load_api_key({"GARMIN_PERSONAL_API_KEY": " k "}), "k")


def rpc(client, method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return handle(client, message)


class ServerTests(unittest.TestCase):
    def test_initialize_and_list(self):
        client = make_client(FakeOpener())
        init = rpc(client, "initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("tools", init["capabilities"])
        names = {t["name"] for t in rpc(client, "tools/list")["result"]["tools"]}
        self.assertTrue({"list_activities", "get_hrv", "get_sleep"} <= names)
        for t in rpc(client, "tools/list")["result"]["tools"]:
            self.assertFalse(t["inputSchema"]["additionalProperties"])
            self.assertTrue(t["annotations"]["readOnlyHint"])

    def test_notifications_get_no_reply(self):
        self.assertIsNone(handle(None, {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_list_activities_summarises(self):
        raw = [{"activityId": 42, "activityName": "Easy run", "activityType": {"typeKey": "running"},
                "duration": 1800.0, "distance": 5000.0, "averageHR": 140, "summaryDTO": None}]
        opener = FakeOpener(data=raw)
        result = rpc(make_client(opener), "tools/call",
                     {"name": "list_activities", "arguments": {"limit": 5}})["result"]
        self.assertNotIn("isError", result)
        self.assertEqual(json.loads(result["content"][0]["text"]),
                         [{"id": 42, "name": "Easy run", "avg_hr": 140, "type": "running",
                           "duration_min": 30.0, "distance_km": 5.0}])
        self.assertIn("limit=5", opener.requests[-1].full_url)

    def test_range_defaults_and_limits(self):
        opener = FakeOpener(data={"hrv": [1, None]})
        client = make_client(opener)
        ok = rpc(client, "tools/call", {"name": "get_hrv", "arguments": {
            "start_date": "2026-11-01", "end_date": "2026-11-30"}})["result"]
        self.assertNotIn("isError", ok)
        self.assertTrue(opener.requests[-1].full_url.endswith("/hrv/daily/2026-11-01/2026-11-30"))
        for args, fragment in [
            ({"start_date": "2026-01-01", "end_date": "2026-03-01"}, "at most 31"),
            ({"start_date": "2026-12-05", "end_date": "2026-12-01"}, "on or before"),
            ({"start_date": "yesterday"}, "date like"),
            ({"bogus": 1}, "Unknown argument"),
        ]:
            result = rpc(client, "tools/call", {"name": "get_hrv", "arguments": args})["result"]
            self.assertTrue(result.get("isError"), args)
            self.assertIn(fragment, result["content"][0]["text"])

    def test_input_validation(self):
        client = make_client(FakeOpener())
        for name, args in [
            ("get_activity", {"activity_id": "1/../../x"}),
            ("get_activity", {}),
            ("list_activities", {"limit": 1000}),
            ("list_activities", {"limit": True}),
            ("list_activities", {"activity_type": "running&x=1"}),
            ("no_such_tool", {}),
        ]:
            result = rpc(client, "tools/call", {"name": name, "arguments": args})["result"]
            self.assertTrue(result.get("isError"), (name, args))

    def test_serve_loop(self):
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "not json",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "nope"}),
        ]) + "\n"
        out = io.StringIO()
        serve(make_client(FakeOpener()), io.StringIO(lines), out)
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, None, 2])
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(replies[2]["error"]["code"], -32601)


class RegistryTests(unittest.TestCase):
    def test_every_tool_has_description_and_schema(self):
        for t in TOOLS.values():
            self.assertTrue(t.description)
            json.dumps(t.describe())


if __name__ == "__main__":
    unittest.main()
