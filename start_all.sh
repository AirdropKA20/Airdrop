#!/usr/bin/env bash
# One command for all bots (Termux):  bash ~/weather_no/start_all.sh   [start|stop|status|logs]
cd "$(dirname "$0")" || exit 1
D="$HOME/weather_no_data"; mkdir -p "$D"
case "${1:-start}" in
  stop)   pkill -f live.py; pkill -f crypto.py; echo "all bots stopped"; exit 0 ;;
  status) pgrep -fa 'live.py|crypto.py' || echo "no bot is running"; exit 0 ;;
  logs)   for f in ask maker crypto; do echo "--- $f"; tail -n 5 "$D/$f.log" 2>/dev/null; done; exit 0 ;;
esac
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock   # keep the phone awake
pkill -f live.py; pkill -f crypto.py; sleep 2                     # no double copies
# weather ask: variant A (ask 0.30-0.70, >=85% sure, your city list from .env). It already contains the
# 1st setup (0.45-0.70) and variant B (later start), so those are not run again: a second copy would
# only buy the same market twice.
BOT_TAG=ask BOTX_ASK_MIN=0.45 BOTX_ASK_P=0.90 nohup python live.py >> "$D/ask.log" 2>&1 &
# weather maker: variant C, maker (limit orders) on the 32 stable cities
BOT_TAG=maker BOTX_STRATEGY=maker BOTX_CITIES=stable BOTX_MAKER_MIN=0.45 BOTX_MAKER_YES=0.90 BOTX_MAKER_NO=0.90 nohup python live.py >> "$D/maker.log" 2>&1 &
[ -f "$D/NO_CRYPTO" ] || nohup python crypto.py >> "$D/crypto.log" 2>&1 &   # skipped while NO_CRYPTO exists
sleep 8
echo "Running:"; pgrep -fa 'live.py|crypto.py'
for f in ask maker crypto; do echo "--- $f.log"; tail -n 4 "$D/$f.log"; done
echo "Stop: bash start_all.sh stop   |   Look: bash start_all.sh logs   |   Is it up: bash start_all.sh status"
