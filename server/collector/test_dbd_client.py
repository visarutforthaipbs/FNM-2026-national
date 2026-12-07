"""
Telling an Imperva block apart from a DBD auth rejection.

Both arrive as 403. They need opposite responses: an auth rejection is cured by
a new token, while a WAF block is made worse by asking for one, because
/api/refresh is the endpoint Imperva guards most closely. Conflating them is how
a block came to be treated as ordinary token expiry and answered with more
refreshes — which is what kept us blocked on 2026-08-12.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from dbd_client import (APIError, CooldownActive, DBDClient, RateLimited,
                        SourceRefused, WAFBlocked, cooldown_remaining)


class _FakeResponse:
    def __init__(self, status: int, content_type: str, body: bytes = b"{}"):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self.content = body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} Client Error")

    def json(self):
        return json.loads(self.content)


class _FakeSession:
    """Counts what would have gone over the wire; answers from a script."""

    def __init__(self, *responses: _FakeResponse):
        self.responses = list(responses)
        self.sent = 0
        self.headers = {}

    def request(self, method, url, **kwargs):
        self.sent += 1
        return self.responses.pop(0)


class StopRuleTests(unittest.TestCase):
    """The first refusal stops every later request from this machine for 6 h."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.marker = Path(self.tmp.name) / "state" / "dbd-waf-cooldown"
        self._env = {k: os.environ.get(k) for k in ("DBD_COOLDOWN_FILE", "DBD_COOLDOWN_SECONDS")}
        os.environ["DBD_COOLDOWN_FILE"] = str(self.marker)
        os.environ.pop("DBD_COOLDOWN_SECONDS", None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _client(self, *responses) -> DBDClient:
        client = DBDClient.__new__(DBDClient)  # no token refresh, no network
        client.session = _FakeSession(*responses)
        return client

    def test_waf_block_writes_the_marker_and_holds_every_later_request(self):
        client = self._client(_FakeResponse(403, "text/html"))
        with self.assertRaises(WAFBlocked):
            client._send("POST", "/api/refresh")
        self.assertTrue(self.marker.exists())
        self.assertIn("Imperva WAF block on /api/refresh", self.marker.read_text())
        self.assertGreater(cooldown_remaining(), 6 * 3600 - 60)
        # A second client (a restarted unit, a manual probe) sends nothing.
        other = self._client(_FakeResponse(200, "application/json"))
        with self.assertRaises(CooldownActive):
            other._send("POST", "/api/refresh")
        self.assertEqual(other.session.sent, 0)
        self.assertEqual(client.session.sent, 1)

    def test_429_also_starts_the_cooldown(self):
        client = self._client(_FakeResponse(429, "text/html"))
        with self.assertRaises(RateLimited):
            client._send("GET", "/api/v1/x")
        self.assertTrue(self.marker.exists())

    def test_200_challenge_page_is_a_block(self):
        page = b"<html><script src='/_Incapsula_Resource?x=1'></script></html>"
        client = self._client(_FakeResponse(200, "text/html; charset=utf-8", page))
        with self.assertRaises(WAFBlocked):
            client._send("GET", "/api/v1/x")
        self.assertTrue(self.marker.exists())

    def test_cooldown_expires_after_six_hours(self):
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text("old refusal\n")
        old = time.time() - 6 * 3600 - 5
        os.utime(self.marker, (old, old))
        self.assertEqual(cooldown_remaining(), 0)
        client = self._client(_FakeResponse(200, "application/json"))
        self.assertEqual(client._send("GET", "/api/v1/x").status_code, 200)
        self.assertEqual(client.session.sent, 1)

    def test_auth_error_does_not_start_a_cooldown(self):
        # A JSON 403 is DBD saying "token stale" — curable, not a refusal.
        client = self._client(_FakeResponse(403, "application/json"))
        with self.assertRaises(APIError):
            client._send("GET", "/api/v1/x")
        self.assertFalse(self.marker.exists())

    def test_server_errors_do_not_start_a_cooldown(self):
        client = self._client(_FakeResponse(502, "text/html"))
        response = client._send("GET", "/api/v1/x")
        self.assertEqual(response.status_code, 502)
        self.assertFalse(self.marker.exists())


class ClassifyResponseTests(unittest.TestCase):
    def test_html_403_is_a_waf_block(self):
        with self.assertRaises(WAFBlocked):
            DBDClient.classify_response(403, "text/html; charset=UTF-8", "/api/refresh")

    def test_json_403_is_an_auth_error(self):
        with self.assertRaises(APIError):
            DBDClient.classify_response(403, "application/json", "/api/v1/x")

    def test_problem_json_is_also_an_auth_error(self):
        with self.assertRaises(APIError):
            DBDClient.classify_response(401, "application/problem+json", "/api/v1/x")

    def test_missing_content_type_is_treated_as_a_block(self):
        # Imperva's block page has been seen without a usable content-type.
        # Guessing "auth error" there would send us back at /api/refresh.
        with self.assertRaises(WAFBlocked):
            DBDClient.classify_response(403, "", "/api/refresh")

    def test_200_passes(self):
        self.assertIsNone(DBDClient.classify_response(200, "application/json", "/api/v1/x"))

    def test_other_statuses_are_left_to_the_caller(self):
        # 5xx keeps flowing to raise_for_status.
        for status in (500, 502):
            self.assertIsNone(DBDClient.classify_response(status, "text/html", "/api/v1/x"))

    def test_429_is_a_refusal_under_the_stop_rule(self):
        # Owner decision 2026-11-25: the first 429 stops DBD traffic for 6 hours,
        # it is no longer slowed down and retried. The message keeps "429" for
        # callers that still test for it.
        with self.assertRaises(RateLimited) as ctx:
            DBDClient.classify_response(429, "text/html", "/api/v1/x")
        self.assertIn("429", str(ctx.exception))
        self.assertIsInstance(ctx.exception, SourceRefused)

    def test_waf_block_is_a_source_refusal(self):
        with self.assertRaises(SourceRefused):
            DBDClient.classify_response(403, "text/html", "/api/refresh")

    def test_messages_stay_matchable_by_existing_callers(self):
        """Callers test `"403" in str(exc)`; both branches must keep saying so."""
        for content_type in ("text/html", "application/json"):
            with self.subTest(content_type=content_type):
                try:
                    DBDClient.classify_response(403, content_type, "/api/refresh")
                except Exception as exc:
                    self.assertIn("403", str(exc))
                else:
                    self.fail("expected a raise")


class CookieLoadingTests(unittest.TestCase):
    def _client(self) -> DBDClient:
        # Build one without touching the network: __init__ refreshes a token.
        return DBDClient.__new__(DBDClient)

    def test_cookies_load_from_a_list(self):
        import requests
        client = self._client()
        client.session = requests.Session()
        loaded = client.load_cookies([
            {"name": "incap_ses_1", "value": "abc", "domain": ".dbd.go.th", "path": "/"},
            {"name": "visid_incap", "value": "def", "domain": ".dbd.go.th", "path": "/"},
        ])
        self.assertEqual(loaded, 2)
        self.assertEqual(client.session.cookies.get("incap_ses_1", domain=".dbd.go.th"), "abc")

    def test_cookies_load_from_a_file_and_carry_the_user_agent(self):
        import requests
        client = self._client()
        client.session = requests.Session()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies.json"
            path.write_text(json.dumps([
                {"name": "a", "value": "1", "domain": ".dbd.go.th", "path": "/",
                 "userAgent": "TestBrowser/1.0"},
            ]), encoding="utf-8")
            self.assertEqual(client.load_cookies(path), 1)
        # The UA must travel with the cookies — Imperva ties a cleared session
        # to the client that cleared it.
        self.assertEqual(client.session.headers["User-Agent"], "TestBrowser/1.0")

    def test_malformed_entries_are_skipped_not_fatal(self):
        import requests
        client = self._client()
        client.session = requests.Session()
        loaded = client.load_cookies([{"value": "no name"}, {"name": "ok", "value": "1"}, {}])
        self.assertEqual(loaded, 1)


if __name__ == "__main__":
    unittest.main()
