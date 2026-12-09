"""Behaviour tests for margin_watch.py. Run: python3 -m unittest -v"""

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import margin_watch as mw  # noqa: E402

H = 3600


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        mw.STATE_FILE = Path(self.tmp.name) / "state.json"
        self.sent = []
        self.values = {}  # symbol -> str value or Exception
        self.clock = 1_000_000.0
        self.telegram_down = False
        self.pings = []
        os.environ.pop("HEALTHCHECK_URL", None)

        def fake_read(sym):
            v = self.values[sym]
            if isinstance(v, Exception):
                raise v
            return v

        def fake_send(text):
            if self.telegram_down:
                raise RuntimeError("telegram down")
            self.sent.append(text)

        patches = [
            mock.patch.object(mw, "SYMBOLS", ["IBIT", "BOT"]),
            mock.patch.object(mw, "read_ratio", fake_read),
            mock.patch.object(mw, "send_telegram", fake_send),
            mock.patch.object(mw, "now_ts", lambda: self.clock),
            mock.patch("time.sleep", lambda s: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self, hours=1):
        self.clock += hours * H
        return mw.run()

    def state(self):
        return json.loads(mw.STATE_FILE.read_text())


class TestRules(Harness):
    def test_first_run_baseline_only(self):
        self.values = {"IBIT": "0.3000", "BOT": "0.2500"}
        self.run_once()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.state()["symbols"]["IBIT"]["value"], "0.3000")

    def test_up_alerts_same_and_down_do_not(self):
        self.values = {"IBIT": "0.3000", "BOT": "0.2500"}
        self.run_once()
        self.run_once()  # unchanged
        self.values["IBIT"] = "0.2500"
        self.run_once()  # down
        self.assertEqual(self.sent, [])
        self.values["IBIT"] = "0.4000"
        self.run_once()  # up vs stored 0.2500
        self.assertEqual(self.sent, [
            "IBIT maintenance ratio in Robinhood's feed went up: 0.2500 to 0.4000. Check the app."])
        self.run_once()  # stays at 0.4000 -> no repeat
        self.assertEqual(len(self.sent), 1)

    def test_numeric_not_string_compare(self):
        self.values = {"IBIT": "0.30", "BOT": "0.25"}
        self.run_once()
        self.values["IBIT"] = "0.3000"  # same number, different string
        self.run_once()
        self.assertEqual(self.sent, [])

    def test_failed_send_retries_next_run(self):
        self.values = {"IBIT": "0.3000", "BOT": "0.2500"}
        self.run_once()
        self.values["IBIT"] = "0.5000"
        self.telegram_down = True
        self.run_once()
        self.assertEqual(self.state()["symbols"]["IBIT"]["value"], "0.3000")
        self.telegram_down = False
        self.run_once()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("0.3000 to 0.5000", self.sent[0])

    def test_stale_after_24h_once_then_recovered(self):
        self.values = {"IBIT": "0.3000", "BOT": "0.2500"}
        self.run_once()
        self.values["IBIT"] = RuntimeError("HTTP 503")
        for _ in range(23):
            self.run_once()
        self.assertEqual(self.sent, [])  # 23h without a read: quiet
        self.run_once()  # 24h
        self.assertEqual(len(self.sent), 1)
        self.assertIn("IBIT", self.sent[0])
        self.assertIn("0.3000", self.sent[0])
        self.assertIn("HTTP 503", self.sent[0])
        for _ in range(30):
            self.run_once()
        self.assertEqual(len(self.sent), 1)  # not repeated
        self.values["IBIT"] = "0.3000"
        self.run_once()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recovered", self.sent[1])
        self.run_once()
        self.assertEqual(len(self.sent), 2)

    def test_never_read_symbol_also_alerts_after_24h(self):
        self.values = {"IBIT": "0.3000", "BOT": RuntimeError("empty results")}
        for _ in range(24):  # first_seen is run 1, so this is 23h
            self.run_once()
        self.assertEqual(self.sent, [])
        self.run_once()  # 24h
        self.assertEqual(len(self.sent), 1)
        self.assertIn("BOT", self.sent[0])
        self.assertIn("none", self.sent[0])


class TestCrashAndPing(Harness):
    def test_crash_alert_at_most_once_per_24h(self):
        with mock.patch.object(mw, "run", side_effect=ValueError("boom")), \
             mock.patch.object(sys, "argv", ["margin_watch.py"]), \
             mock.patch.object(mw, "setup_logging", lambda: None):
            self.assertEqual(mw.main(), 1)
            self.clock += 23 * H
            mw.main()
            self.assertEqual(len(self.sent), 1)
            self.assertIn("boom", self.sent[0])
            self.clock += 2 * H
            mw.main()
            self.assertEqual(len(self.sent), 2)

    def test_ping_skipped_when_empty_sent_when_set_withheld_on_send_failure(self):
        calls = []
        real_urlopen = mw.urllib.request.urlopen

        class Ctx:
            def __enter__(s): return s
            def __exit__(s, *a): return False

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            return Ctx()

        self.values = {"IBIT": "0.3000", "BOT": "0.2500"}
        with mock.patch.object(mw.urllib.request, "urlopen", fake_urlopen):
            self.run_once()
            self.assertEqual(calls, [])
            os.environ["HEALTHCHECK_URL"] = "https://hc-ping.com/abc"
            self.run_once()
            self.assertEqual(calls, ["https://hc-ping.com/abc"])
            self.values["IBIT"] = "0.9000"
            self.telegram_down = True
            self.run_once()
            self.assertEqual(len(calls), 1)
        os.environ.pop("HEALTHCHECK_URL")
        self.assertIs(mw.urllib.request.urlopen, real_urlopen)


class TestRealHttp(unittest.TestCase):
    """read_ratio and send_telegram against a local fake HTTP server."""

    @classmethod
    def setUpClass(cls):
        cls.posts = []
        cls.routes = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                sym = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["symbol"][0]
                code, body = cls.routes[sym]
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self):
                n = int(self.headers["Content-Length"])
                cls.posts.append((self.path, urllib.parse.parse_qs(self.rfile.read(n).decode())))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_read_ratio_cases(self):
        r = lambda d: json.dumps({"results": d})
        self.routes.update({
            "OK": (200, r([{"symbol": "OK", "maintenance_ratio": "0.3000"}])),
            "EMPTY": (200, r([])),
            "MISS": (200, r([{"symbol": "MISS"}])),
            "NAN": (200, r([{"symbol": "NAN", "maintenance_ratio": "abc"}])),
            "ERR": (500, "{}"),
        })
        with mock.patch.object(mw, "INSTRUMENTS_URL", self.base + "/i/?symbol={symbol}"):
            self.assertEqual(mw.read_ratio("OK"), "0.3000")
            for sym, frag in [("EMPTY", "empty"), ("MISS", "missing"),
                              ("NAN", "not numeric"), ("ERR", "HTTP 500")]:
                with self.assertRaisesRegex(RuntimeError, frag):
                    mw.read_ratio(sym)

    def test_send_telegram_uses_env(self):
        env = {"TELEGRAM_BOT_TOKEN": "123:XYZ", "TELEGRAM_CHAT_ID": "42"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(mw, "TELEGRAM_API_BASE", self.base):
            mw.send_telegram("hello")
        path, form = self.posts[-1]
        self.assertEqual(path, "/bot123:XYZ/sendMessage")
        self.assertEqual(form["chat_id"], ["42"])
        self.assertEqual(form["text"], ["hello"])

    def test_send_telegram_refuses_placeholders(self):
        env = {"TELEGRAM_BOT_TOKEN": "123456789:REPLACE_ME", "TELEGRAM_CHAT_ID": "REPLACE_ME"}
        with mock.patch.dict(os.environ, env), self.assertRaises(RuntimeError):
            mw.send_telegram("x")


if __name__ == "__main__":
    unittest.main()
