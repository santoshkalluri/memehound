#!/usr/bin/env bash
# stop the background memehound watch (state is saved on shutdown)
cd "$(dirname "$0")"
if [ -s data/watch.pid ] && kill -0 "$(cat data/watch.pid)" 2>/dev/null; then
    pid="$(cat data/watch.pid)"
    kill -- "-$pid" 2>/dev/null || kill "$pid"
    echo "stopped (pid $pid)"
else
    pkill -f "[p]ython.*run.py watch" && echo "stopped (found by name)" || echo "not running"
fi
rm -f data/watch.pid

if [ -s data/trade-watchdog.pid ] \
        && kill -0 "$(cat data/trade-watchdog.pid)" 2>/dev/null; then
    pid="$(cat data/trade-watchdog.pid)"
    kill -- "-$pid" 2>/dev/null || kill "$pid"
    echo "stopped trade watchdog (pid $pid)"
else
    pkill -f "[p]ython.*run.py trade-watchdog" \
        && echo "stopped trade watchdog (found by name)" \
        || echo "trade watchdog not running"
fi
rm -f data/trade-watchdog.pid
