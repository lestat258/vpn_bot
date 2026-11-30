#!/usr/bin/env bash
# First bootstrap: read-only checker, isolated test bot only.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 2 ]]
REPO=$(realpath -e "$1")
REV=$2
BASE=0087d5801affdf9c744f7a5aef9e5ab22501186e
APP=/opt/vpn4us-test
BOT=vpn4us-test-bot.service
SOCKET=vpn4us-release-check.socket
SERVICE=vpn4us-release-check@.service
HELPER=/usr/local/lib/vpn4us-updater
STATE=/var/lib/vpn4us-updater

[[ "$REV" =~ ^[a-f0-9]{40}$ && "$REPO" =~ ^/[a-zA-Z0-9_./-]+$ ]]
[[ -d "$REPO/.git" && -x "$APP/venv/bin/python" ]]
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for p in "$REPO/.git/config" "$REPO/.git" "$REPO"; do
  [[ ! -L "$p" && $(stat -c %u "$p") == 0 ]]
  [[ $(( 8#$(stat -c %a "$p") & 022 )) -eq 0 ]]
done
p=$(dirname "$REPO")
while [[ "$p" != / ]]; do
  [[ $(stat -c %u "$p") == 0 ]]
  [[ $(( 8#$(stat -c %a "$p") & 022 )) -eq 0 ]]
  p=$(dirname "$p")
done

exec 9>/run/vpn4us-test-release.lock
flock -n 9
[[ $(systemctl show "$BOT" -p WorkingDirectory --value) == "$APP" ]]
[[ $(systemctl show "$BOT" -p User --value) == vpn4us-test ]]
[[ -z $(systemctl show "$BOT" -p TriggeredBy --value) ]]
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
done
for p in "$HELPER" "$STATE" /run/vpn4us-updater "/etc/systemd/system/$SOCKET" "/etc/systemd/system/$SERVICE"; do
  [[ ! -e "$p" && ! -L "$p" ]]
done
for unit in "$SOCKET" "$SERVICE"; do
  if systemctl cat "$unit" >/dev/null 2>&1; then
    echo "STOP: existing checker unit: $unit"
    exit 1
  fi
done

git -C "$REPO" merge-base --is-ancestor "$BASE" "$REV"
B=$(mktemp -d /root/vpn4us-test-checker.XXXXXXXX)
mkdir -p "$B/stage" "$B/original" "$B/test-data"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$B/stage"

echo "=== SOURCE CHECK ==="
for f in handlers/admin.py keyboards/keyboards.py; do
  [[ -f "$APP/$f" && ! -L "$APP/$f" ]]
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
  mkdir -p "$B/original/$(dirname "$f")"
  cp -a "$APP/$f" "$B/original/$f"
  echo "$f: OK"
done
[[ ! -e "$APP/release_check.py" && ! -L "$APP/release_check.py" ]]

echo "=== ISOLATED TESTS ==="
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_release_check test_callback_navigation \
      test_admin_form_navigation test_persistent_navigation test_payment_admin_view
  "$APP/venv/bin/python" -m py_compile handlers/admin.py keyboards/keyboards.py release_check.py release_check_worker.py
)

cat > "$B/$SOCKET" <<'UNIT'
[Unit]
Description=VPN4US read-only release discovery socket
[Socket]
ListenStream=/run/vpn4us-updater/check.sock
Accept=yes
SocketUser=root
SocketGroup=vpn4us-test
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes
MaxConnections=4
[Install]
WantedBy=sockets.target
UNIT

cat > "$B/$SERVICE" <<UNIT
[Unit]
Description=VPN4US read-only release discovery
[Service]
Type=exec
User=root
Group=root
ExecStart=/usr/bin/python3 $HELPER/release_check_worker.py --repo $REPO --installed-file $STATE/installed-revision --channel test
StandardInput=socket
StandardOutput=socket
StandardError=journal
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
UMask=0077
RuntimeMaxSec=25s
TimeoutStopSec=5s
UNIT

cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
APP=/opt/vpn4us-test
if [[ $# -eq 0 ]]; then
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
  for f in handlers/admin.py keyboards/keyboards.py release_check.py; do
    cmp -s "$APP/$f" "$B/stage/$f" || { echo "STOP: later source changes"; exit 1; }
  done
  for unit in vpn4us-release-check.socket vpn4us-release-check@.service; do
    cmp -s "/etc/systemd/system/$unit" "$B/$unit" || { echo "STOP: later checker changes"; exit 1; }
  done
fi
systemctl stop vpn4us-test-bot.service
systemctl disable --now vpn4us-release-check.socket 2>/dev/null || true
systemctl stop 'vpn4us-release-check@*.service' 2>/dev/null || true
for f in handlers/admin.py keyboards/keyboards.py; do
  cp -a "$B/original/$f" "$APP/$f"
done
rm -f "$APP/release_check.py" /etc/systemd/system/vpn4us-release-check.socket \
  /etc/systemd/system/vpn4us-release-check@.service \
  /usr/local/lib/vpn4us-updater/release_check.py \
  /usr/local/lib/vpn4us-updater/release_check_worker.py \
  /var/lib/vpn4us-updater/installed-revision
rmdir /usr/local/lib/vpn4us-updater /var/lib/vpn4us-updater /run/vpn4us-updater 2>/dev/null || true
systemctl daemon-reload
systemctl start vpn4us-test-bot.service
systemctl is-active vpn4us-test-bot.service
echo "ROLLBACK COMPLETED"
ROLLBACK
chmod 700 "$B/rollback.sh"
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK FAILED"; fi; exit "$rc"' EXIT

echo "=== INSTALL READ-ONLY CHECKER ==="
systemctl stop "$BOT"
install -d -m 0755 "$HELPER" "$STATE"
for f in release_check.py release_check_worker.py; do
  install -m 0644 "$B/stage/$f" "$HELPER/$f"
done
printf '%s\n' "$REV" > "$STATE/installed-revision"
chmod 0644 "$STATE/installed-revision"
for f in handlers/admin.py keyboards/keyboards.py release_check.py; do
  if [[ -f "$APP/$f" ]]; then
    cp "$B/stage/$f" "$APP/$f"
  else
    install -m 0644 "$B/stage/$f" "$APP/$f"
  fi
  cmp -s "$APP/$f" "$B/stage/$f"
done
install -m 0644 "$B/$SOCKET" "/etc/systemd/system/$SOCKET"
install -m 0644 "$B/$SERVICE" "/etc/systemd/system/$SERVICE"
systemctl daemon-reload
systemctl enable --now "$SOCKET"

echo "=== CHECK AS UNPRIVILEGED BOT USER ==="
(
  cd "$APP"
  runuser -u vpn4us-test -- env PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - <<'PY'
import asyncio
from release_check import query, describe
data = asyncio.run(query())
assert data["channel"] == "test"
print(describe(data))
PY
)
systemctl start "$BOT"
sleep 4
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service "$SOCKET"; do
  systemctl is-active "$unit"
done
trap - EXIT
echo "=== TEST CHECKER INSTALLED ==="
echo "Commit: $REV"
echo "Backup: $B"
echo "Rollback: bash $B/rollback.sh"
