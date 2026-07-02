#!/usr/bin/env bash
# stop the background memehound watch (state is saved on shutdown)
cd "$(dirname "$0")"
if [ -s data/watch.pid ] && kill -0 "$(cat data/watch.pid)" 2>/dev/null; then
    kill "$(cat data/watch.pid)"
    echo "stopped (pid $(cat data/watch.pid))"
else
    pkill -f "run.py watch" && echo "stopped (found by name)" || echo "not running"
fi
rm -f data/watch.pid
