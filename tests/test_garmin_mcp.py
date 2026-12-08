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
from garmin_mcp import series  # noqa: E402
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


# Metric layout as returned by the Personal API for a real run (values here are synthetic).
RUN_KEYS = ["directHeartRate", "directLongitude", "directAirTemperature", "directTimestamp",
            "sumElapsedDuration", "directSpeed", "sumMovingDuration", "sumDistance",
            "directRunCadence", "directElevation", "directDoubleCadence",
            "directFractionalCadence", "directLatitude", "sumDuration", "directVerticalSpeed",
            "directPerformanceCondition"]


def make_details(times, hr=None, speed=None, power=None, keys=RUN_KEYS):
    """Build a /details-shaped response; missing per-sample values are None."""
    keys = list(keys) + (["directPower"] if power is not None and "directPower" not in keys else [])
    idx = {k: i for i, k in enumerate(keys)}
    rows = []
    for n, t in enumerate(times):
        m = [None] * len(keys)
        m[idx["sumDuration"]] = t
        m[idx["directTimestamp"]] = 1.7e12 + t * 1000
        if hr is not None:
            m[idx["directHeartRate"]] = hr[n]
        if speed is not None and "directSpeed" in idx:
            m[idx["directSpeed"]] = speed[n]
            m[idx["sumDistance"]] = sum(speed[:n])
        if "directRunCadence" in idx:
            m[idx["directRunCadence"]] = 80.0
            m[idx["directDoubleCadence"]] = 160.0
        if power is not None:
            m[idx["directPower"]] = power[n]
        rows.append({"metrics": m})
    return {"activityId": 1, "measurementCount": len(keys), "metricsCount": len(rows),
            "metricDescriptors": [{"metricsIndex": i, "key": k, "unit": {"key": "x"}}
                                  for k, i in idx.items()],
            "activityDetailMetrics": rows, "detailsAvailable": True}


class SeriesTests(unittest.TestCase):
    def test_parse_uses_descriptors_and_cleans(self):
        raw = make_details([2.0, 0.0, 1.0], hr=[0, 100, 110], speed=[2.0, 2.0, 2.0])
        s = series.parse_details(raw)
        self.assertEqual(s["t_s"], [0.0, 1.0, 2.0])          # sorted by time
        self.assertEqual(s["hr"], [100.0, 110.0, None])      # 0 bpm -> missing
        self.assertEqual(s["cadence"], [160.0] * 3)          # steps/min, not per leg
        self.assertNotIn("directLatitude", s)
        with self.assertRaises(series.SeriesError):
            series.parse_details({"metricDescriptors": []})

    def test_grid_holds_values_and_marks_long_gaps(self):
        s = {"t_s": [0.0, 3.0, 30.0], "hr": [100.0, 120.0, 130.0]}
        grid = series.to_grid(s)
        self.assertEqual(len(grid["t_s"]), 31)
        self.assertEqual(grid["hr"][:4], [100.0, 100.0, 100.0, 120.0])
        self.assertEqual(grid["hr"][12], 120.0)               # held for MAX_HOLD_S
        self.assertIsNone(grid["hr"][13])                     # gap too long
        self.assertEqual(grid["hr"][30], 130.0)

    def test_resample_means_none_and_pace(self):
        grid = series.derive({"t_s": [0.0, 1.0, 2.0, 3.0], "hr": [100.0, None, 110.0, None],
                              "speed_mps": [2.0, 4.0, None, None]})
        rows = series.resample(grid, ["hr", "pace_s_per_km"], 2)
        self.assertEqual(rows, [[0, 100, 333], [2, 110, None]])   # pace from mean speed 3 m/s
        self.assertEqual(series.nice_step(3600, 300), 15)
        self.assertEqual(series.nice_step(100, 300), 1)

    def test_window(self):
        s = {"t_s": [0.0, 10.0, 20.0, 30.0], "hr": [1.0, 2.0, 3.0, 4.0]}
        self.assertEqual(series.window(s, 10, 30), {"t_s": [10.0, 20.0], "hr": [2.0, 3.0]})

    def test_peaks_and_normalized_power(self):
        power = [100.0] * 1800
        self.assertEqual(series.peaks(power), {"5s": 100, "1m": 100, "5m": 100, "20m": 100})
        self.assertAlmostEqual(series.normalized_power(power), 100.0)
        spiky = [100.0] * 600 + [400.0] * 60 + [100.0] * 600
        p = series.peaks(spiky)
        self.assertEqual(p["5s"], 400.0)
        self.assertEqual(p["1m"], 400.0)
        self.assertAlmostEqual(p["5m"], (60 * 400 + 240 * 100) / 300)
        self.assertGreater(series.normalized_power(spiky), sum(spiky) / len(spiky))
        self.assertEqual(series.peaks([100.0, None] * 10), {})   # no full window

    def test_decoupling_and_drift(self):
        n = 3600
        t = [float(i) for i in range(n)]
        steady_hr = [140.0] * n
        self.assertAlmostEqual(series.decoupling([200.0] * n, steady_hr), 0.0)
        self.assertAlmostEqual(series.hr_drift(t, steady_hr), 0.0)
        rising = [130.0 + i / 360 for i in range(n)]       # +10 bpm per hour
        self.assertAlmostEqual(series.hr_drift(t, rising), 10.0, places=3)
        self.assertGreater(series.decoupling([200.0] * n, rising), 0)
        self.assertIsNone(series.decoupling([200.0] * 100, [140.0] * 100))


class TimeseriesToolTests(unittest.TestCase):
    def call(self, data, **args):
        opener = FakeOpener(data=data)
        result = rpc(make_client(opener), "tools/call",
                     {"name": "get_activity_timeseries", "arguments": {"activity_id": "7", **args}})
        return opener, result["result"]

    def test_irregular_run(self):
        times = [float(t) for t in range(0, 3600, 3)]                 # one sample every 3 s
        raw = make_details(times, hr=[150.0] * len(times), speed=[3.0] * len(times))
        opener, result = self.call(raw, metrics="hr,pace,power,cadence", max_points=100)
        self.assertNotIn("isError", result)
        url = opener.requests[-1].full_url
        self.assertIn("/activity-service/activity/7/details?", url)
        self.assertIn("maxPolylineSize=0", url)
        out = json.loads(result["content"][0]["text"])
        self.assertEqual(out["columns"], ["t_s", "hr", "pace_s_per_km", "cadence"])
        self.assertEqual(out["unavailable"], ["power"])
        self.assertEqual(out["step_s"], 60)
        self.assertEqual(len(out["rows"]), 60)
        self.assertEqual(out["rows"][1], [60, 150, 333, 160])
        summary = out["summary"]
        self.assertEqual(summary["avg"]["pace_s_per_km"], 333)
        self.assertEqual(summary["best_pace_s_per_km"]["20m"], 333)
        self.assertEqual(summary["decoupling_basis"], "speed:hr")
        self.assertAlmostEqual(summary["decoupling_pct"], 0.0)

    def test_window_and_size(self):
        n = 5 * 3600
        times = [float(t) for t in range(n)]
        raw = make_details(times, hr=[140.0] * n, speed=[8.0] * n, power=[200.0] * n)
        _, result = self.call(raw, metrics="hr,power,pace,speed,cadence,elev,dist", max_points=2000)
        self.assertNotIn("isError", result)
        self.assertLess(len(result["content"][0]["text"]), 200_000)
        self.assertNotIn("truncated", result["content"][0]["text"])
        _, result = self.call(raw, start_s=600, end_s=660, metrics="power")
        out = json.loads(result["content"][0]["text"])
        self.assertEqual(out["step_s"], 1)
        self.assertEqual(out["rows"][0], [600, 200])
        self.assertEqual(len(out["rows"]), 60)

    def test_bad_input(self):
        for args in [{"metrics": "hr;power"}, {"metrics": "heart"}, {"start_s": 10, "end_s": 5},
                     {"max_points": 5}, {"activity_id": "7/../x"}]:
            _, result = self.call({}, **args)
            self.assertTrue(result.get("isError"), args)
        _, result = self.call({"unexpected": True})
        self.assertTrue(result.get("isError"))
        self.assertIn("no time series", result["content"][0]["text"])
        _, result = self.call(make_details([0.0, 1.0], hr=[1, 2]), start_s=100)
        self.assertIn("No samples", result["content"][0]["text"])


class RegistryTests(unittest.TestCase):
    def test_every_tool_has_description_and_schema(self):
        for t in TOOLS.values():
            self.assertTrue(t.description)
            json.dumps(t.describe())


if __name__ == "__main__":
    unittest.main()
