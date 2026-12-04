"""Expiry-aware Hawk credentials; only read-only balance GETs may reauthenticate/retry."""

import base64
import hashlib
import json
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime

import httpx
from common import V3, load

API = "https://api.hawk.hawk.generalitylabs.ai"
GATEWAY = "https://middleman.hawk.generalitylabs.ai/openai/v1/chat/completions"


def now():
    return datetime.now(UTC).isoformat()


def cli_token():
    executable = shutil.which("hawk")
    if not executable:
        raise ValueError("Hawk executable unavailable; no credential fallback")
    return subprocess.check_output(
        [executable, "auth", "access-token"], text=True, stderr=subprocess.DEVNULL, timeout=45
    ).strip()


class HawkAuth:
    def __init__(self, expected, get=httpx.get, fetch=cli_token, clock=time.time):
        self.expected, self.get, self.fetch, self.clock = expected, get, fetch, clock
        self.lock = threading.Lock()
        self.token, self.deadline = None, 0.0
        self.balance_lock = threading.Lock()
        self.balance_cached, self.balance_at = None, 0.0

    def headers(self):
        with self.lock:
            if self.token is None or self.clock() >= self.deadline:
                token = self.fetch()
                try:
                    claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
                    expiry = float(claims["exp"])
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise ValueError("Cannot establish Hawk token expiry") from exc
                if expiry <= self.clock():
                    raise ValueError("Hawk CLI returned an expired token")
                response = self.get(
                    API + "/auth/me", headers={"Authorization": "Bearer " + token}, timeout=30
                )
                response.raise_for_status()
                principal = hashlib.sha256(response.json()["sub"].encode()).hexdigest()
                if principal != self.expected:
                    raise ValueError("Hawk account identity changed; dispatch prohibited")
                self.token = token
                # CLI can return a previously issued token: never give it a fresh fixed TTL.
                self.deadline = min(self.clock() + 300, expiry - 60)
            return {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}

    def invalidate(self, used):
        with self.lock:
            # An older concurrent 401 must not evict another thread's fresh credential.
            if used.get("Authorization") == "Bearer " + str(self.token):
                self.token, self.deadline = None, 0.0

    def balance(self, force=False):
        with self.balance_lock:
            if not force and self.balance_cached is not None and self.clock() - self.balance_at < 5:
                return {
                    **self.balance_cached,
                    "verified_epoch": self.balance_at,
                    "cache_age_seconds": self.clock() - self.balance_at,
                }
            data = self._fetch_balance()
            self.balance_cached, self.balance_at = data, self.clock()
            return {**data, "verified_epoch": self.balance_at, "cache_age_seconds": 0.0}

    def _fetch_balance(self):
        for attempt in range(2):
            auth = self.headers()
            response = self.get(API + "/usage/balance", headers=auth, timeout=30)
            if response.status_code == 401 and attempt == 0:
                self.invalidate(auth)
                continue
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "available" or not isinstance(
                data.get("remaining_usd"), (float, int)
            ):
                raise ValueError("Authenticated allowance unavailable")
            return data
        raise ValueError("Bounded read-only reauthentication exhausted")


_AUTH = {"client": None}
_AUTH_LOCK = threading.Lock()


def auth():
    with _AUTH_LOCK:
        if _AUTH["client"] is None:
            expected = load(V3 / "account_route_verification.json")[
                "stable_current_principal_sha256"
            ]
            _AUTH["client"] = HawkAuth(expected)
        return _AUTH["client"]


def headers():
    """Return identity-verified credentials; never retries or sends inference."""
    return auth().headers()


def balance(force=False):
    return auth().balance(force=force)
