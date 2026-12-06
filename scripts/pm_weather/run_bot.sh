#!/usr/bin/env bash
# Start the weather bot. Usage: scripts/pm_weather/run_bot.sh [paper|live]
# Restarts automatically after a crash; stop with Ctrl-C (or `touch data/pm_weather/STOP`
# to only block new entries while open positions keep being managed).
set -u
cd "$(dirname "$0")/../.."
MODE="${1:-paper}"
ARGS=()
if [ "$MODE" = "live" ]; then
  python3 -m scripts.pm_weather.bot --check --live || { echo "Preflight failed: not starting live."; exit 1; }
  ARGS=(--live)
fi
while true; do
  python3 -m scripts.pm_weather.bot "${ARGS[@]}"
  echo "bot exited ($?); restarting in 60s"; sleep 60
done
