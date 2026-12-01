#!/usr/bin/env bash
# Node1 only: attach completion notifications, then stage signed status UI v2.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
OLD_ENGINE=d708e42c46436450d225b8c9039e5b7342996643
ENGINE=f0fc14d421c3bb7e223b3fe542cc8945cac0ea37
BASE=7e1432c7d618f9963590a5d0bed7da6a70ce8cec
OLD_DEMO=96922ef86f0c9d8eb9a8bc52187d6c6b21a77cd0
TARGET=205810b326b8f3b1f2a5dab1e2f56cfabc87491c
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
SOCKET=vpn4us-release-control.socket
JOB=vpn4us-test-update-notices
CHANGED=(release_control.py release_control_worker.py release_manifest.py)
ADDED=(release_completion.py release_completion_notify.py)

[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for ref in "$OLD_ENGINE" "$ENGINE" "$BASE" "$TARGET"; do git -C "$REPO" cat-file -e "$ref^{commit}"; done
git -C "$REPO" merge-base --is-ancestor "$BASE" "$TARGET"
exec 8>"$STATE/control.lock"
flock -n 8
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== PREFLIGHT ==="
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
  pid=$(systemctl show "$unit" -p MainPID --value)
  /usr/bin/python3 - "$pid" "$DATA" <<'PY'
import sys
from pathlib import Path
pid, data = sys.argv[1:]
assert int(pid) > 0
env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
assert b"VPN4US_DATA_DIR=" + data.encode() in env
assert b"VPN4US_PAYMENT_MODE=test" in env
PY
done
for unit in vpn4us-test-db-backup.timer vpn4us-test-expiry-reminders.timer vpn4us-release-check.socket "$SOCKET"; do
  systemctl is-active --quiet "$unit"
done
for p in "$STATE" "$STATE/packages" "$HELPER" "$APP" "$APP/handlers"; do
  [[ -d "$p" && ! -L "$p" && $(stat -c %u "$p") == 0 ]]
  [[ $((8#$(stat -c %a "$p") & 022)) -eq 0 ]]
done
[[ $(cat "$STATE/installed-revision") == "$BASE" ]]
[[ $(cat "$STATE/approved-revision") == "$OLD_DEMO" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
[[ ! -e "$STATE/last-transaction" && ! -L "$STATE/last-transaction" ]]
/usr/bin/python3 - "$STATE/control-result.json" "$OLD_DEMO" <<'PY'
import json,sys
assert json.load(open(sys.argv[1]))=={"action":"rollback","revision":sys.argv[2],"state":"succeeded"}
PY
for f in handlers/admin.py release_control_client.py; do
  [[ -f "$APP/$f" && ! -L "$APP/$f" ]]
  git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
done
for f in "${CHANGED[@]}" release_engine.py release_transaction.py release_node1.py; do
  [[ -f "$HELPER/$f" && ! -L "$HELPER/$f" ]]
  git -C "$REPO" show "$OLD_ENGINE:$f" | cmp -s - "$HELPER/$f"
done
for f in "${ADDED[@]}"; do [[ ! -e "$HELPER/$f" && ! -L "$HELPER/$f" ]]; done
for p in "$STATE/notice-outbox" "$STATE/packages/$TARGET" "/etc/systemd/system/$JOB.service" "/etc/systemd/system/$JOB.timer"; do
  [[ ! -e "$p" && ! -L "$p" ]]
done
for unit in "$JOB.service" "$JOB.timer"; do
  if systemctl cat "$unit" >/dev/null 2>&1; then echo "STOP: existing unit $unit"; exit 1; fi
done
B=$(mktemp -d /root/vpn4us-test-update-notices.XXXXXXXX)
mkdir -p "$B/engine" "$B/base" "$B/target" "$B/original" "$B/test-data"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$B/engine"
git -C "$REPO" archive "$BASE" | tar -x --no-same-owner -C "$B/base"
git -C "$REPO" archive "$TARGET" | tar -x --no-same-owner -C "$B/target"
for f in "${CHANGED[@]}"; do cp -a "$HELPER/$f" "$B/original/$f"; done
cp -a "$STATE/test-public.pem" "$STATE/approved-revision" "$STATE/control-result.json" "$B/original/"

echo "=== OFFLINE TESTS ==="
(
  cd "$B/engine"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_signed_release test_release_check test_release_engine test_release_control test_release_completion
  /usr/bin/python3 -m py_compile "${CHANGED[@]}" "${ADDED[@]}"
)
(
  cd "$B/target"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_release_control_client test_callback_navigation \
      test_admin_form_navigation test_persistent_navigation test_expiry_reminders test_renewal_checkout
  "$APP/venv/bin/python" -m py_compile handlers/admin.py release_control_client.py
)

echo "=== SIGN TEST PACKAGE V2 ==="
KEYDIR=$(mktemp -d /root/vpn4us-test-sign.XXXXXXXX)
trap 'rm -rf -- "$KEYDIR"' EXIT
/usr/bin/openssl genpkey -algorithm ED25519 -out "$KEYDIR/private.pem"
/usr/bin/openssl pkey -in "$KEYDIR/private.pem" -pubout -out "$B/test-public.pem"
(
  cd "$B/engine"
  /usr/bin/python3 release_build.py --base-dir "$B/base" --target-dir "$B/target" \
    --destination "$B/package" --channel test --base "$BASE" --target "$TARGET" \
    --private-key "$KEYDIR/private.pem" handlers/admin.py release_control_client.py
  /usr/bin/python3 - "$B/package" "$B/test-public.pem" "$APP" "$BASE" "$TARGET" <<'PY'
import sys
from release_manifest import verify
p,k,a,b,t=sys.argv[1:]
verify(p,k,a,channel="test",installed=b,candidate=t)
print("Signed package verified against installed sources")
PY
)
rm -rf -- "$KEYDIR"
trap - EXIT

cat > "$B/$JOB.service" <<'UNIT'
[Unit]
Description=VPN4US test update completion notices
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=vpn4us-test
Group=vpn4us-test
WorkingDirectory=/opt/vpn4us-test
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us-test/data
Environment=VPN4US_PAYMENT_MODE=test
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/vpn4us-test/venv/bin/python /usr/local/lib/vpn4us-updater/release_completion_notify.py
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/vpn4us-test/data
TimeoutStartSec=180
UNIT
cat > "$B/$JOB.timer" <<'UNIT'
[Unit]
Description=Retry pending VPN4US test update completion notices
[Timer]
OnCalendar=*-*-* *:*:00
Persistent=true
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
systemd-analyze verify "$B/$JOB.service" "$B/$JOB.timer"

cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
if [[ $# -eq 0 ]]; then
  exec 8>"$STATE/control.lock"
  flock -n 8
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
fi
[[ $(cat "$STATE/installed-revision") == 7e1432c7d618f9963590a5d0bed7da6a70ce8cec ]]
[[ ! -e "$STATE/operation.json" ]]
cmp -s "$STATE/control-result.json" "$B/original/control-result.json"
systemctl stop vpn4us-release-control.socket
systemctl disable --now vpn4us-test-update-notices.timer 2>/dev/null || true
systemctl stop vpn4us-test-update-notices.service 2>/dev/null || true
for f in release_control.py release_control_worker.py release_manifest.py; do
  cp -a "$B/original/$f" "$HELPER/$f"
done
rm -f "$HELPER/release_completion.py" "$HELPER/release_completion_notify.py"
cp -a "$B/original/test-public.pem" "$B/original/approved-revision" "$STATE/"
if [[ -d "$STATE/packages/205810b326b8f3b1f2a5dab1e2f56cfabc87491c" ]]; then
  mv "$STATE/packages/205810b326b8f3b1f2a5dab1e2f56cfabc87491c" "$B/package.recovered"
fi
rmdir "$STATE/notice-outbox" 2>/dev/null || true
rm -f /etc/systemd/system/vpn4us-test-update-notices.service /etc/systemd/system/vpn4us-test-update-notices.timer
systemctl daemon-reload
systemctl start vpn4us-release-control.socket
echo "NOTICE BOOTSTRAP ROLLBACK COMPLETED"
ROLLBACK
chmod 700 "$B/rollback.sh"

echo "=== INSTALL COMPLETION SERVICE ==="
systemctl stop "$SOCKET"
# Existing socket workers must finish; never kill an active updater operation.
if systemctl list-units 'vpn4us-release-control@*.service' --state=active,activating,deactivating --no-legend --plain | grep -q vpn4us-release-control@; then
  systemctl start "$SOCKET"
  echo "STOP: socket worker still active; retry after it exits"
  exit 1
fi
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK REFUSED: inspect updater state"; fi; exit "$rc"' EXIT
for f in "${CHANGED[@]}" "${ADDED[@]}"; do
  install -m 0644 "$B/engine/$f" "$HELPER/$f"
done
install -d -o root -g vpn4us-test -m 0750 "$STATE/notice-outbox"
mv "$B/package" "$STATE/packages/$TARGET"
install -m 0644 "$B/test-public.pem" "$STATE/test-public.pem"
printf '%s\n' "$TARGET" > "$STATE/approved-revision"
install -m 0644 "$B/$JOB.service" "/etc/systemd/system/$JOB.service"
install -m 0644 "$B/$JOB.timer" "/etc/systemd/system/$JOB.timer"
systemctl daemon-reload
systemctl start "$JOB.service"
systemctl enable --now "$JOB.timer"
systemctl is-active "$JOB.timer"
flock -u 8
flock -u 9
systemctl start "$SOCKET"
(
  cd "$APP"
  runuser -u vpn4us-test -- env PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - "$BASE" "$TARGET" <<'PY'
import asyncio,sys
import release_control_client as client
data=asyncio.run(client.query())
assert data["state"]=="ready",data
assert data["installed"]==sys.argv[1] and data["candidate"]==sys.argv[2]
assert data["installable"] and not data["recovery_required"]
print(client.describe(data))
PY
)
trap - EXIT
echo "=== UPDATE NOTICES AND SIGNED V2 READY ==="
echo "Approved: $TARGET"
echo "Backup: $B"
echo "Bootstrap rollback before v2 installation: bash $B/rollback.sh"
