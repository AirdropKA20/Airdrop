#!/usr/bin/env python3
"""Fast-look copy of the crypto late rule: a SEPARATE process. crypto.py (the main bot) is not changed and keeps running.

The rule, the limits and the keys are exactly the ones in .env (they are read through crypto.py). Only the moments at
which it looks differ: every 5 seconds in the last 75 seconds of a 5-minute window, except the seconds at which the main
bot looks (CRYPTO_LATE_AT, 60,45,30 by default). So the two bots never look at the same second, and a window gets about
13 looks instead of 3.

    python crypto_fast.py            # run (real orders only if CRYPTO_LATE_LIVE=yes in .env, like the main bot)
    python crypto_fast.py check      # same as crypto.py check

Shared with the main bot on purpose (the same ledger crypto_orders.jsonl):
  * "already bought in this window" - the two bots never buy the same window twice (one tiny exception: an order that is
    still being sent while the other bot looks 5 s later);
  * the daily bet limit, the daily loss stop and the open-bet limit count BOTH bots together;
  * the STOP file in ~/weather_no_data/ stops both.
Own: the lock file (crypto_fast.lock) and the log you redirect to (crypto_fast.log). Looks and bets are written to the
same crypto_late.jsonl / crypto_orders.jsonl, so `python crypto.py report` shows both bots together.

Settings (optional, in .env):  CRYPTO_FAST_AT=75,70,65,55,50,40,35,25,20,15   (seconds before the end at which it looks)
Looks earlier than 75 s are not used: the win-chance table is only checked from about 60 s before the end.
"""
from __future__ import annotations

import os
import signal
import sys
import time

import crypto as C

DEFAULT_AT = "75,70,65,60,55,50,45,40,35,30,25,20,15"


def fast_looks(env):
    """Every 5 s from 75 s to 15 s before the end, minus the moments at which the main bot looks."""
    main = {int(x) for x in str(env.get("CRYPTO_LATE_AT", "60,45,30")).split(",") if x.strip()}
    mine = [int(x) for x in str(env.get("CRYPTO_FAST_AT", DEFAULT_AT)).split(",") if x.strip()]
    return sorted({x for x in mine if x not in main and x > 5}, reverse=True)


def make_fast_cfg(env=None):
    env = dict(C.load_env() if env is None else env)
    env["CRYPTO_LATE_AT"] = ",".join(map(str, fast_looks(env)))
    return C.make_cfg(env)


_LOCK = None


def single_instance():
    """Its own lock file, so it can run next to crypto.py (which holds crypto.lock)."""
    global _LOCK
    import fcntl
    os.makedirs(C.HOME, exist_ok=True)
    f = os.fdopen(os.open(os.path.join(C.HOME, "crypto_fast.lock"), os.O_RDWR | os.O_CREAT, 0o600), "r+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another copy of crypto_fast.py is already running. To restart it:  bash start_fast.sh stop   then start it again.")
        sys.exit(1)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _LOCK = f


def main_loop(cfg):
    def _term(*_):
        raise KeyboardInterrupt

    def _too_long(*_):
        raise TimeoutError("took too long (slow network?) - skipped")
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGHUP, _term)
    signal.signal(signal.SIGALRM, _too_long)
    print("FAST LOOKS (separate from crypto.py): " + C.late_banner(cfg), flush=True)
    if cfg.late and cfg.late_live:
        print("*** LATE rule LIVE (fast looks): real money, same limits as the main bot, counted together with it. ***", flush=True)
    else:
        print("Watching only (CRYPTO_LATE_LIVE is not yes): every look is logged, nothing is ordered.", flush=True)
    try:
        print(f"Clock offset {C.sync_clock():+.1f} s", flush=True)
        bot = C.make_bot(cfg)
        if bot.broker:
            print(f"Balance ${bot.broker.balance():.2f}", flush=True)
        print("Warming up the indicators...", flush=True)
        try:
            C.warm_all(bot, int(C.now()) // 60 * 60 + 60)
        except Exception as e:
            print("warm-up incomplete:", str(e)[:100], flush=True)
        done, last_beat = set(), 0
        never = 10 ** 12                                   # no regular minute rounds here: late looks only
        while True:
            due, kind, data = C.next_event(C.now(), never, done, cfg)
            if kind != "late":                             # this window has no looks left: wait for the next window
                time.sleep(max(0.5, min(5.0, 300 - C.now() % 300 + 0.5)))
                continue
            time.sleep(max(0.0, due - C.now()))
            done.add(data)
            tf, end, L = data
            if C.now() - (end - L) > C.LATE_GRACE + 1:     # a look that is too far behind schedule is dropped
                continue
            try:
                signal.alarm(25)
                bot.late_round(tf, end, L)
            except KeyboardInterrupt:
                raise
            except BaseException as e:
                print("late look failed:", str(e)[:150], flush=True)
            finally:
                signal.alarm(0)
            done = {k for k in done if k[1] > C.now() - 600}
            T = int(C.now()) // 60 * 60
            if T - last_beat >= 600:
                last_beat = T
                print(f"{C.iso(T)[11:16]} alive: {bot.late_looks} looks, {bot.late_logged} rows logged, "
                      f"{bot.late_cands} would-buy, {bot.late_bets} real bets", flush=True)
    except (KeyboardInterrupt, BrokenPipeError):
        print("Fast bot stopped.", flush=True)


if __name__ == "__main__":
    CFG = make_fast_cfg()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if cmd == "check":
        C.check(CFG)
    else:
        single_instance()
        main_loop(CFG)
