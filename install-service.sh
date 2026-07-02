#!/usr/bin/env bash
# Install memehound as a systemd user service: auto-start, auto-restart on
# crash, survives logouts once lingering is enabled.
set -e
cd "$(dirname "$0")"
./stop.sh 2>/dev/null || true
mkdir -p ~/.config/systemd/user
cp memehound.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now memehound
sleep 2
systemctl --user --no-pager status memehound | head -5
echo
echo "installed. useful commands:"
echo "  systemctl --user status memehound      # service state"
echo "  systemctl --user restart memehound     # restart"
echo "  systemctl --user disable --now memehound   # remove"
echo "  memehound status                       # app-level health"
echo
if ! loginctl show-user "$USER" 2>/dev/null | grep -q "Linger=yes"; then
    echo "⚠️  to keep it running after logout/reboot, run once:"
    echo "    sudo loginctl enable-linger $USER"
fi
