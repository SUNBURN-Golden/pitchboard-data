"""DeepSeek balance check for the shadow extraction.

DeepSeek stays the primary. When its balance endpoint reports it unavailable, or a call fails with HTTP 402 /
insufficient balance, the runner sends the same request through Qwen (owner order 2026-12-14 01:50 KST: Qwen only,
no Codex). This module only answers "is DeepSeek available".
"""
from __future__ import annotations

import time
import urllib.request

from .common import loads
from ..net import NoRedirect

BALANCE_ENDPOINT = "https://api.deepseek.com/user/balance"
BALANCE_TTL_SECONDS = 600


def deepseek_balance_available(key, timeout=15, *, opener=None):
    """True/False from DeepSeek /user/balance; None when the check itself fails.

    No proxy, no redirects, verified TLS; the key is sent only as the bearer.
    """
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    req = urllib.request.Request(BALANCE_ENDPOINT, method="GET",
                                 headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = loads(resp.read(65537)[:65536])
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("is_available"), bool):
        return None
    return data["is_available"]


class BalanceGate:
    """Cache the balance answer so a batch checks it about once per 10 minutes."""

    def __init__(self, check=deepseek_balance_available, ttl=BALANCE_TTL_SECONDS, clock=time.monotonic):
        self.check, self.ttl, self.clock = check, ttl, clock
        self.value, self.at = None, None

    def available(self, key):
        now = self.clock()
        if self.at is None or now - self.at >= self.ttl:
            self.value, self.at = self.check(key), now
        # Unknown is treated as available; a real 402 still routes to Qwen.
        return self.value is not False

    def mark_unavailable(self):
        self.value, self.at = False, self.clock()
