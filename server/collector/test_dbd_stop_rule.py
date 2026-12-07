"""
The DBD stop rule inside the resolver (owner decision 2026-11-25).

The first refusal (403 WAF block, 429, challenge page) must end the crawl: no
retry, no further operator, and nothing recorded as a *settled* outcome — a
gateway block says nothing about the name. Before this, a block cost one
refused request per queued operator and stored each as ``source_blocked``,
which the resolver then never retried (one operator on 2026-11-29).

No network: the DBD client is replaced by a fake that counts what would have
been sent.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

import dbd_resolve
from dbd_client import SourceRefused, WAFBlocked


class _FakeClient:
    def __init__(self, refuse: bool):
        self.refuse = refuse
        self.queries: list[str] = []
        self.lock = threading.Lock()

    def search(self, query: str) -> dict:
        with self.lock:
            self.queries.append(query)
        if self.refuse:
            raise WAFBlocked("403 Client Error: Imperva WAF block on /api/refresh (content-type=text/html)")
        return {"contents": []}


class ResolverStopRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._saved = (dbd_resolve.ARCHIVE, dbd_resolve.RAW, dbd_resolve.MATCHES,
                       dbd_resolve.client_for_thread)
        dbd_resolve.ARCHIVE = root
        dbd_resolve.RAW = root / "raw"
        dbd_resolve.MATCHES = root / "matches.jsonl"
        dbd_resolve.STOP.clear()

    def tearDown(self):
        (dbd_resolve.ARCHIVE, dbd_resolve.RAW, dbd_resolve.MATCHES,
         dbd_resolve.client_for_thread) = self._saved
        dbd_resolve.STOP.clear()
        self.tmp.cleanup()

    def _use(self, client: _FakeClient) -> None:
        dbd_resolve.client_for_thread = lambda: client

    def _lines(self) -> list[dict]:
        if not dbd_resolve.MATCHES.exists():
            return []
        return [json.loads(l) for l in dbd_resolve.MATCHES.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_first_refusal_stops_the_whole_crawl(self):
        fake = _FakeClient(refuse=True)
        self._use(fake)
        rows = [(f"บริษัท ทดสอบหยุด{i} จำกัด", "เชียงใหม่", 1) for i in range(200)]
        with self.assertRaises(SourceRefused):
            dbd_resolve.resolve(rows, limit=None, refresh=False, rate=1000.0, workers=3)
        # At most the requests already in flight on the 3 workers, not 200+.
        self.assertLessEqual(len(fake.queries), 3)
        # Nothing settled: every operator is still to do after the cooldown.
        self.assertEqual(self._lines(), [])

    def test_gateway_refusal_recorded_by_the_old_code_is_retried(self):
        waf = "บริษัท ถูกบล็อกที่เกตเวย์ จำกัด"
        name_403 = "บริษัท ชื่อต้องห้าม จำกัด"
        exact = "บริษัท พบแล้ว จำกัด"
        dbd_resolve.MATCHES.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
            {"oname": waf, "outcome": "source_blocked",
             "error": "403 Client Error: Imperva WAF block on /api/refresh (content-type=text/html)"},
            {"oname": name_403, "outcome": "source_blocked",
             "error": "403 Client Error: Forbidden for url: https://datawarehouse.dbd.go.th/api/v1/x"},
            {"oname": exact, "outcome": "exact", "jp_no": "0105500000000"},
        ]) + "\n", encoding="utf-8")
        fake = _FakeClient(refuse=False)
        self._use(fake)
        rows = [(n, "", 1) for n in (waf, name_403, exact)]
        dbd_resolve.resolve(rows, limit=None, refresh=False, rate=1000.0, workers=3)
        searched = " ".join(fake.queries)
        self.assertIn("ถูกบล็อกที่เกตเวย์", searched)
        self.assertNotIn("ชื่อต้องห้าม", searched)   # a genuine name 403 stays settled
        self.assertNotIn("พบแล้ว", searched)
        new = self._lines()[3:]
        self.assertEqual([r["oname"] for r in new], [waf])

    def test_failure_outcome_never_settles_a_gateway_block(self):
        f = dbd_resolve.failure_outcome
        self.assertEqual(f("403 Client Error: Imperva WAF block on /api/refresh (content-type=text/html)"), "error")
        self.assertEqual(f("not sent: DBD cooldown active for another 300 min"), "error")
        self.assertEqual(f("403 Client Error: Forbidden for url: https://x"), "source_blocked")
        self.assertEqual(f("400 Client Error: Bad Request"), "invalid_name")


if __name__ == "__main__":
    unittest.main()
