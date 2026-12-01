#!/usr/bin/env bash
# Deploy a version of Tripwire on the server.
# Usage (as root): deploy.sh [branch-or-tag]   (default: main)
set -euo pipefail

APP_DIR=/home/bot/tripwire
REF="${1:-main}"

as_bot() { sudo -u bot -H bash -c "cd '$APP_DIR' && $1"; }

echo "==> Backing up the database"
if [ -f "$APP_DIR/data/tripwire.db" ]; then
    as_bot "mkdir -p data/backups && sqlite3 data/tripwire.db \".backup data/backups/tripwire-\$(date +%Y%m%d-%H%M%S).db\" \
        && ls -1t data/backups/*.db | tail -n +8 | xargs -r rm --"
fi

if [ -f "$APP_DIR/data/private.enc" ]; then
    as_bot "mkdir -p data/backups && cp -p data/private.enc data/backups/private-\$(date +%Y%m%d-%H%M%S).enc \
        && ls -1t data/backups/private-*.enc | tail -n +8 | xargs -r rm --"
fi

echo "==> Fetching $REF"
as_bot "git fetch --quiet --tags --force origin"
if as_bot "git rev-parse --quiet --verify 'refs/remotes/origin/$REF'" >/dev/null; then
    target="origin/$REF"
else
    target="$REF"
fi
as_bot "git checkout --quiet --detach '$target'"

echo "==> Installing dependencies"
as_bot "[ -d .venv ] || python3 -m venv .venv"
as_bot ".venv/bin/pip install --quiet --disable-pip-version-check -e ."
as_bot "mkdir -p data"

echo "==> Checking sources from this server"
as_bot ".venv/bin/tripwire check-sources" || echo "(some sources failed, see above; the bot skips them and retries)"

echo "==> Restarting the bot"
cp "$APP_DIR/deploy/tripwire.service" /etc/systemd/system/tripwire.service
systemctl daemon-reload
systemctl enable --quiet tripwire
systemctl restart tripwire
sleep 8

if ! (systemctl is-active --quiet tripwire && as_bot ".venv/bin/tripwire healthcheck"); then
    echo "!!! Tripwire is NOT healthy. Last log lines:"
    journalctl -u tripwire -n 30 --no-pager
    exit 1
fi

echo "==> Analytics page and its 10-minute update"
for unit in tripwire-analytics.service tripwire-analytics-update.service tripwire-analytics-update.timer; do
    cp "$APP_DIR/deploy/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --quiet tripwire-analytics tripwire-analytics-update.timer
systemctl restart tripwire-analytics
systemctl start tripwire-analytics-update.timer
if [ ! -f "$APP_DIR/data/analytics.db" ]; then
    echo "(no data/analytics.db yet: build it with python -m analytics.build and copy it, docs/ANALYTICS.md)"
fi
sleep 3
if ! curl -sf -o /dev/null http://127.0.0.1:8090/analytics/api/health; then
    echo "!!! Analytics page is NOT healthy (stale data or not running):"
    curl -s http://127.0.0.1:8090/analytics/api/health || true
    journalctl -u tripwire-analytics -u tripwire-analytics-update -n 20 --no-pager
    exit 1
fi
echo "==> Deployed $(as_bot 'git describe --tags --always') - bot and analytics are running and healthy"
