#!/usr/bin/env bash
# One command for both bots (Termux):  bash ~/weather_no/start_all.sh   [start|stop|status|logs]
cd "$(dirname "$0")" || exit 1
D="$HOME/weather_no_data"; mkdir -p "$D"
case "${1:-start}" in
  stop)   pkill -f live.py; pkill -f crypto.py; echo "both bots stopped"; exit 0 ;;
  status) pgrep -fa 'live.py|crypto.py' || echo "no bot is running"; exit 0 ;;
  logs)   echo "--- weather"; tail -n 8 "$D/bot.log"; echo "--- crypto"; tail -n 8 "$D/crypto.log"; exit 0 ;;
esac
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock   # keep the phone awake
pkill -f live.py; pkill -f crypto.py; sleep 2                     # no double copies
nohup python live.py   >> "$D/bot.log"    2>&1 &
nohup python crypto.py >> "$D/crypto.log" 2>&1 &
sleep 6
echo "Running:"; pgrep -fa 'live.py|crypto.py'
echo "--- weather (bot.log)";  tail -n 6 "$D/bot.log"
echo "--- crypto (crypto.log)"; tail -n 6 "$D/crypto.log"
echo "Stop: bash start_all.sh stop   |   Look: bash start_all.sh logs   |   Is it up: bash start_all.sh status"
