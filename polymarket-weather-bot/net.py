"""Tiny HTTP helpers (standard library only, so they run on Termux without compiling anything)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "polymarket-weather-bot/1.0"}


def get_json(url: str, tries: int = 4, timeout: int = 30, headers: dict | None = None):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404):
                return None
        except Exception:
            pass
        time.sleep(min(2 ** i, 10))
    return None


def post_json(url: str, payload: dict, timeout: int = 30):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def stream_lines(url: str, timeout: int = 120):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for b in r:
            yield b.decode("ascii", "replace")


def q(s: str) -> str:
    return urllib.parse.quote(s, safe="")
