#!/usr/bin/env python3
"""
DBD DataWarehouse API Client
Reverse-engineered client for datawarehouse.dbd.go.th internal API.

The API uses:
  1. POST /api/refresh -> JWT with encKey claim (ANONYMOUS provider, ~15min expiry)
  2. Cookies set by /api/refresh (__Host-bdw_session etc.)
  3. All data endpoints return AES-GCM-256 encrypted payloads:
     - key = HKDF-SHA256(ikm=encKey, salt=body.salt, info="bdw|v{kid}|{path}", 32 bytes)
     - decrypt(iv=body.iv, ct=body.ct, aad=info)
     - plaintext is gzip-compressed JSON
"""

import json
import base64
import gzip
import os
import zlib
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes


# --- Stop rule (owner decision 2026-11-25) -----------------------------------
# The first 403 / 429 / challenge page from DBD stops ALL DBD traffic from this
# machine for 6 hours: no retry, no second route. The client enforces it itself,
# so every caller (the weekly crawl, a manual probe, a restarted unit) is held off
# by the same marker. Retrying into a block is what turned one refusal into 24
# on 2026-11-29 and 2026-12-06.
#
# The marker's mtime is the moment of the refusal; its text says what was refused.
# dbd_cooldown.sh reads the same file. Delete it to lift a cooldown early.
WAF_EXIT = 75  # EX_TEMPFAIL: what a stage exits with when DBD refused it


def cooldown_file() -> Path:
    return Path(os.environ.get("DBD_COOLDOWN_FILE")
                or Path.home() / "app" / "state" / "dbd-waf-cooldown")


def cooldown_seconds() -> int:
    return int(os.environ.get("DBD_COOLDOWN_SECONDS") or 6 * 3600)


def cooldown_remaining() -> float:
    """Seconds left in the current cooldown, 0 when none is active."""
    try:
        started = cooldown_file().stat().st_mtime
    except OSError:
        return 0.0
    return max(0.0, started + cooldown_seconds() - time.time())


def start_cooldown(reason: str) -> None:
    path = cooldown_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    path.write_text(f"{stamp} {reason}\n", encoding="utf-8")


class SourceRefused(RuntimeError):
    """
    DBD (or the gateway in front of it) refused us. Base class for every refusal
    that triggers the stop rule; callers that must stop catch this one.
    """


class WAFBlocked(SourceRefused):
    """
    Imperva refused the request — the gateway in front of DBD, not DBD itself.

    Worth its own type because the remedy is the opposite of an auth error's: a
    new token cannot help (the request never reached the service that issues
    them), and asking for one makes it worse, since /api/refresh is the endpoint
    Imperva guards most closely. The only cure is to stop for a while, or to
    re-establish a browser session with dbd_bootstrap.py.

    The message keeps the HTTP status in it so existing callers that test for
    "403" in str(exc) keep behaving as they did.
    """


class APIError(RuntimeError):
    """DBD answered, and said no. A token refresh may well fix it."""


class RateLimited(SourceRefused):
    """HTTP 429. Under the stop rule this ends the run; it is not slowed and retried."""


class CooldownActive(SourceRefused):
    """Not sent at all: an earlier refusal on this machine is still cooling down."""


class DBDClient:
    BASE = "https://datawarehouse.dbd.go.th"

    # requests waits forever by default. Without this the crawler does not
    # crash when a connection goes unanswered — it hangs, which is worse:
    # systemd still reports the service active while every worker thread sits
    # blocked on a socket. That cost 5h24m of silent nothing on 2026-08-09.
    # (connect timeout, read timeout)
    REQUEST_TIMEOUT = (10, 30)
    UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

    def __init__(self, cookies: "str | Path | list | None" = None):
        """
        `cookies` accepts a path to a file written by dbd_bootstrap.py, or the
        list it contains. Passing them lets requests continue a session Imperva
        has already cleared in a real browser; omitting them keeps the previous
        behaviour exactly.
        """
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.UA,
            "Accept": "application/json",
            "Origin": self.BASE,
            "Referer": f"{self.BASE}/",
        })
        if cookies is not None:
            self.load_cookies(cookies)
        self.token: Optional[str] = None
        self.enc_key: Optional[bytes] = None
        self.token_exp: float = 0
        self._refresh_token()

    def load_cookies(self, cookies) -> int:
        """Adopt browser cookies. Returns how many were loaded."""
        if isinstance(cookies, (str, Path)):
            cookies = json.loads(Path(cookies).read_text(encoding="utf-8"))
        loaded = 0
        for c in cookies or []:
            name, value = c.get("name"), c.get("value")
            if not name or value is None:
                continue
            self.session.cookies.set(
                name, value,
                domain=c.get("domain", ""),
                path=c.get("path", "/"),
            )
            loaded += 1
        # The browser's user agent has to travel with the browser's cookies:
        # Imperva ties a cleared session to the client that cleared it.
        for c in cookies or []:
            if c.get("userAgent"):
                self.session.headers["User-Agent"] = c["userAgent"]
                break
        return loaded

    @classmethod
    def classify_response(cls, status_code: int, content_type: str, path: str) -> None:
        """
        Decide what a non-200 actually means, and raise accordingly.

        A 401/403 carrying JSON came from DBD: the token is stale or absent, and
        refreshing it is the right response. The same status carrying HTML came
        from Imperva's block page — no token will help. Treating those two the
        same is why a WAF block used to look like an ordinary auth failure and
        get "fixed" by hammering /api/refresh.
        """
        if status_code == 200:
            return
        if status_code == 429:
            raise RateLimited(f"429 Client Error: Too Many Requests on {path}")
        is_json = "application/json" in content_type or "application/problem+json" in content_type
        if status_code in (401, 403):
            if is_json:
                raise APIError(f"{status_code} Client Error: auth rejected for {path}")
            raise WAFBlocked(
                f"{status_code} Client Error: Imperva WAF block on {path} "
                f"(content-type={content_type[:60] or 'none'})"
            )

    @staticmethod
    def _b64d(s: str) -> bytes:
        s += '=' * (-len(s) % 4)
        return base64.urlsafe_b64decode(s)

    def _send(self, method: str, path: str, **kwargs) -> requests.Response:
        """
        Every request to DBD goes through here, so the stop rule cannot be skipped:
        nothing is sent during a cooldown, and the first refusal starts one.
        """
        left = cooldown_remaining()
        if left > 0:
            raise CooldownActive(
                f"not sent: DBD cooldown active for another {left / 60:.0f} min "
                f"({cooldown_file()})"
            )
        kwargs.setdefault("timeout", self.REQUEST_TIMEOUT)
        r = self.session.request(method, f"{self.BASE}{path}", **kwargs)
        try:
            self.classify_response(r.status_code, r.headers.get("content-type", ""), path)
            # Imperva can also answer 200 with its challenge page instead of data.
            if r.status_code == 200 and "text/html" in r.headers.get("content-type", "") \
                    and b"_Incapsula_Resource" in r.content:
                raise WAFBlocked(f"200 challenge page: Imperva WAF block on {path}")
        except SourceRefused as exc:
            start_cooldown(str(exc))
            raise
        return r

    def _refresh_token(self):
        r = self._send("POST", "/api/refresh")
        r.raise_for_status()
        data = r.json()
        self.token = data["idToken"]
        payload = json.loads(self._b64d(self.token.split('.')[1]))
        self.enc_key = self._b64d(payload["encKey"])
        self.token_exp = payload.get("exp", 0)
        self.session.headers["Authorization"] = f"Bearer {self.token}"

    def _ensure_token(self):
        if time.time() > self.token_exp - 30:
            self._refresh_token()

    def _decrypt(self, obj: dict, path: str) -> bytes:
        salt = self._b64d(obj["salt"])
        iv = self._b64d(obj["iv"])
        ct = self._b64d(obj["ct"])
        kid = obj["kid"]
        info = f"bdw|v{kid}|{path}".encode()
        hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info)
        key = hkdf.derive(self.enc_key)
        pt = AESGCM(key).decrypt(iv, ct, info)
        if pt[:2] == b'\x1f\x8b':
            return gzip.decompress(pt)
        try:
            return zlib.decompress(pt, -15)
        except zlib.error:
            return pt

    def _request(self, method: str, path: str, **kwargs) -> dict:
        self._ensure_token()
        r = self._send(method, path, **kwargs)
        r.raise_for_status()
        obj = r.json()
        if "ct" in obj:
            pt = self._decrypt(obj, path)
            return json.loads(pt)
        return obj

    # === Search ===
    def search(self, keyword: str, sort_by: str = "jpName", page: int = 1,
               search_type: str = "", filters: Optional[dict] = None) -> dict:
        body = {"keyword": keyword, "type": search_type, "sortBy": sort_by, "currentPage": page}
        if filters:
            body.update(filters)
        return self._request("POST", "/api/v1/company-profiles/infos", json=body)

    # === Company profile ===
    def get_profile(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/info/{jp_type}/{jp_no}")

    def get_committees(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/committees/{jp_type}/{jp_no}")

    def get_sign_committees(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/committee-signs/{jp_type}/{jp_no}")

    def get_descriptions(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/descriptions/{jp_type}/{jp_no}")

    def get_partners(self, jp_type: str, jp_no: str) -> dict:
        """Shareholders / partners list."""
        return self._request("GET", f"/api/v1/company-profiles/partners/{jp_type}/{jp_no}")

    def get_mergers(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/mergers/{jp_type}/{jp_no}")

    def get_liquidators(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/liquidators/{jp_type}/{jp_no}")

    def get_name_history(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/names/{jp_type}/{jp_no}")

    def get_capital_history(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/capitals/{jp_type}/{jp_no}")

    def get_nations(self, jp_type: str, jp_no: str) -> dict:
        return self._request("GET", f"/api/v1/company-profiles/nations/{jp_type}/{jp_no}")

    # === Commons ===
    def get_params(self) -> list:
        return self._request("GET", "/api/v1/commons/params")


if __name__ == "__main__":
    import sys
    dbd = DBDClient()

    if len(sys.argv) > 1:
        keyword = sys.argv[1]
    else:
        keyword = "SCB"

    print(f"=== Searching: {keyword} ===")
    results = dbd.search(keyword)
    contents = results.get("contents", [])
    meta = results.get("meta", {})
    print(f"Total: {meta.get('totalItems')} | Pages: {meta.get('totalPages')}\n")

    for c in contents[:5]:
        print(f"  {c['jpName']} ({c.get('jpNameE','')})")
        print(f"    jpNo={c['jpNo']} jpTypeCode={c['jpTypeCode']} status={c['jpStatus']['jpStatDescE']}")
        print(f"    capital={c.get('capAmt')} province={c['locationProvince']['pvDescE']}")
        print()

    if contents:
        first = contents[0]
        print(f"=== Profile: {first['jpName']} ===")
        profile = dbd.get_profile(first["jpTypeCode"], first["jpNo"])
        print(json.dumps({k: v for k, v in profile.items() if not isinstance(v, dict)},
                         ensure_ascii=False, indent=2)[:2000])