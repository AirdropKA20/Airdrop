"""Telegram alerts and controls (Bot API over plain HTTPS, standard library only).

Commands (only from TELEGRAM_CHAT_ID):
  /status    balance, mode, open positions, today's limits
  /positions open positions with take-profit prices
  /pnl       paper/live performance
  /tiers     shadow books: how each edge threshold is doing
  /pause     stop opening new positions (open ones are still managed)
  /resume    allow new positions again
  /scan      run a scan now
  /help      this list
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

from net import UA


class Telegram:
    def __init__(self, token: str, chat_id: str, log):
        self.token, self.chat_id, self.log = token, str(chat_id or ""), log
        self.handlers: dict[str, callable] = {}
        self._offset = 0
        self._last_error = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def _call(self, method: str, payload: dict, timeout: int = 40):
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}",
                                     data=json.dumps(payload).encode(),
                                     headers={**UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def send(self, text: str):
        if not (self.enabled and self.chat_id):
            return
        try:
            for i in range(0, len(text), 3900):
                self._call("sendMessage", {"chat_id": self.chat_id, "text": text[i:i + 3900],
                                           "disable_web_page_preview": True}, timeout=20)
        except Exception as e:
            if time.time() - self._last_error > 600:  # don't spam the log when offline
                self.log({"event": "telegram_error", "error": repr(e)})
                self._last_error = time.time()

    def on(self, command: str, fn):
        self.handlers[command] = fn

    def _handle(self, upd: dict):
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        if not self.chat_id:
            self.log({"event": "telegram_chat_id", "chat_id": chat})
            self._call("sendMessage", {"chat_id": chat, "text": f"Your chat id is {chat}. Put TELEGRAM_CHAT_ID={chat} "
                                                               "in .env and restart the bot."})
            return
        if chat != self.chat_id:
            return  # ignore everyone else
        cmd = text.split()[0].split("@")[0].lower().lstrip("/")
        fn = self.handlers.get(cmd) or self.handlers.get("help")
        try:
            self.send(fn())
        except Exception as e:
            self.send(f"command failed: {e!r}")

    def poll_forever(self):
        while True:
            try:
                r = self._call("getUpdates", {"offset": self._offset, "timeout": 30}, timeout=40)
                for upd in r.get("result", []):
                    self._offset = upd["update_id"] + 1
                    self._handle(upd)
            except Exception:
                time.sleep(15)

    def start(self):
        if self.enabled:
            threading.Thread(target=self.poll_forever, daemon=True).start()
