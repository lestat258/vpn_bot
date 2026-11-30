#!/usr/bin/env bash
# One-time bootstrap for the isolated node1 test bot.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
BASE=9787e3f435415a0d5d9174c8dcce1c067955e061
UI=7e1432c7d618f9963590a5d0bed7da6a70ce8cec
DEMO=96922ef86f0c9d8eb9a8bc52187d6c6b21a77cd0
ENGINE=d708e42c46436450d225b8c9039e5b7342996643
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
HELPER=/usr/local/lib/vpn4us-updater
STATE=/var/lib/vpn4us-updater
BOT=vpn4us-test-bot.service
SOCKET=vpn4us-release-control.socket
SERVICE=vpn4us-release-control@.service
HELPERS=(release_manifest.py release_transaction.py release_engine.py release_node1.py release_control.py release_control_worker.py)
DIRS=(handlers templates keyboards)
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for ref in "$BASE" "$UI" "$DEMO" "$ENGINE"; do git -C "$REPO" cat-file -e "$ref^{commit}"; done
git -C "$REPO" merge-base --is-ancestor "$BASE" "$UI"
git -C "$REPO" merge-base --is-ancestor "$UI" "$DEMO"
[[ $(git -C "$REPO" diff --name-only "$UI" "$DEMO") == release_control_client.py ]]
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== PREFLIGHT ==="
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
  [[ -z $(systemctl show "$unit" -p TriggeredBy --value) ]]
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
for unit in vpn4us-test-db-backup.timer vpn4us-test-expiry-reminders.timer vpn4us-release-check.socket; do
  systemctl is-active --quiet "$unit"
done
for p in /opt "$APP" "$HELPER" "$STATE"; do
  [[ -d "$p" && ! -L "$p" && $(stat -c %u "$p") == 0 ]]
  [[ $(( 8#$(stat -c %a "$p") & 022 )) -eq 0 ]]
done
for d in "${DIRS[@]}"; do
  [[ -d "$APP/$d" && ! -L "$APP/$d" && $(stat -c %u "$APP/$d") == 0 && $(stat -c %g "$APP/$d") == 0 ]]
done
[[ -f "$STATE/installed-revision" && ! -L "$STATE/installed-revision" && $(cat "$STATE/installed-revision") == "$BASE" ]]
[[ -f "$DATA/data.db" && ! -L "$DATA/data.db" ]]
[[ -f "$APP/handlers/admin.py" && ! -L "$APP/handlers/admin.py" && $(stat -c %u "$APP/handlers/admin.py") == 0 ]]
git -C "$REPO" show "$BASE:handlers/admin.py" | cmp -s - "$APP/handlers/admin.py"
git -C "$REPO" show "$BASE:release_check.py" | cmp -s - "$APP/release_check.py"
for p in "$APP/release_control_client.py" "$STATE/packages" "$STATE/test-public.pem" \
  "$STATE/approved-revision" "$STATE/control-result.json" "$STATE/control.lock" \
  "$STATE/last-transaction" "$STATE/operation.json" "/run/vpn4us-updater/control.sock" \
  "/etc/systemd/system/$SOCKET" "/etc/systemd/system/$SERVICE"; do
  [[ ! -e "$p" && ! -L "$p" ]]
done
for f in "${HELPERS[@]}"; do
  [[ ! -e "$HELPER/$f" && ! -L "$HELPER/$f" ]]
done
for unit in "$SOCKET" "$SERVICE"; do
  if systemctl cat "$unit" >/dev/null 2>&1; then echo "STOP: existing unit $unit"; exit 1; fi
done

B=$(mktemp -d /root/vpn4us-test-updater-bootstrap.XXXXXXXX)
mkdir -p "$B/ui" "$B/engine" "$B/demo" "$B/original" "$B/test-data"
git -C "$REPO" archive "$UI" | tar -x --no-same-owner -C "$B/ui"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$B/engine"
git -C "$REPO" show "$DEMO:release_control_client.py" > "$B/demo/release_control_client.py"
cp -a "$APP/handlers/admin.py" "$B/original/admin.py"
cp -a "$STATE/installed-revision" "$B/original/installed-revision"
for d in "${DIRS[@]}"; do stat -c '%a %n' "$APP/$d"; done > "$B/original/directory-modes"

echo "=== OFFLINE ENGINE AND UI TESTS ==="
(
  cd "$B/engine"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_signed_release test_release_check test_release_engine test_release_control
  /usr/bin/python3 -m py_compile "${HELPERS[@]}"
)
(
  cd "$B/ui"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_release_control_client test_callback_navigation \
      test_admin_form_navigation test_persistent_navigation test_expiry_reminders test_renewal_checkout
  "$APP/venv/bin/python" -m py_compile handlers/admin.py release_control_client.py
)
 /usr/bin/python3 -m py_compile "$B/demo/release_control_client.py"

echo "=== BUILD ONE-TIME TEST PACKAGE ==="
# A disposable key signs only this local test package, not production releases.
KEYDIR=$(mktemp -d /root/vpn4us-test-sign.XXXXXXXX)
trap 'rm -rf -- "$KEYDIR"' EXIT
/usr/bin/openssl genpkey -algorithm ED25519 -out "$KEYDIR/private.pem"
/usr/bin/openssl pkey -in "$KEYDIR/private.pem" -pubout -out "$B/test-public.pem"
(
  cd "$B/engine"
  /usr/bin/python3 release_build.py --base-dir "$B/ui" --target-dir "$B/demo" \
    --destination "$B/package" --channel test --base "$UI" --target "$DEMO" \
    --private-key "$KEYDIR/private.pem" release_control_client.py
)
rm -rf -- "$KEYDIR"
trap - EXIT

cat > "$B/$SOCKET" <<'UNIT'
[Unit]
Description=VPN4US test signed release control
[Socket]
ListenStream=/run/vpn4us-updater/control.sock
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
cat > "$B/$SERVICE" <<'UNIT'
[Unit]
Description=VPN4US independent test release executor
[Service]
Type=exec
User=root
Group=root
ExecStart=/usr/bin/python3 /usr/local/lib/vpn4us-updater/release_control_worker.py
StandardInput=socket
StandardOutput=socket
StandardError=journal
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/opt/vpn4us-test /var/lib/vpn4us-updater /var/lib/vpn4us-test/data /run
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0077
RuntimeMaxSec=20min
TimeoutStopSec=30s
UNIT
systemd-analyze verify "$B/$SOCKET" "$B/$SERVICE"

cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
APP=/opt/vpn4us-test
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
if [[ $# -eq 0 ]]; then
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
  [[ $(cat "$STATE/installed-revision") == 7e1432c7d618f9963590a5d0bed7da6a70ce8cec ]]
  [[ ! -e "$STATE/operation.json" && ! -e "$STATE/control-result.json" ]]
  cmp -s "$APP/handlers/admin.py" "$B/ui/handlers/admin.py"
  cmp -s "$APP/release_control_client.py" "$B/ui/release_control_client.py"
fi
systemctl disable --now vpn4us-release-control.socket 2>/dev/null || true
systemctl stop 'vpn4us-release-control@*.service' 2>/dev/null || true
systemctl stop vpn4us-test-bot.service
cp -a "$B/original/admin.py" "$APP/handlers/admin.py"
rm -f "$APP/release_control_client.py"
for f in "$APP/handlers/__pycache__" "$APP/__pycache__"; do
  if [[ -d "$f" && ! -L "$f" ]]; then
    find "$f" -maxdepth 1 -type f \( -name 'admin.*.pyc' -o -name 'release_control_client.*.pyc' \) -delete
  fi
done
install -m 0644 "$B/original/installed-revision" "$STATE/installed-revision"
while read -r mode path; do chmod "$mode" "$path"; done < "$B/original/directory-modes"
rm -f /etc/systemd/system/vpn4us-release-control.socket \
  /etc/systemd/system/vpn4us-release-control@.service \
  "$STATE/test-public.pem" "$STATE/approved-revision" "$STATE/control.lock"
for f in release_manifest.py release_transaction.py release_engine.py release_node1.py release_control.py release_control_worker.py; do rm -f "$HELPER/$f"; done
if [[ -d "$STATE/packages/96922ef86f0c9d8eb9a8bc52187d6c6b21a77cd0" ]]; then
  mv "$STATE/packages/96922ef86f0c9d8eb9a8bc52187d6c6b21a77cd0" "$B/package.recovered"
fi
rmdir "$STATE/packages" 2>/dev/null || true
systemctl daemon-reload
systemctl start vpn4us-test-bot.service
systemctl is-active vpn4us-test-bot.service vpn4us-release-check.socket
echo "BOOTSTRAP ROLLBACK COMPLETED"
ROLLBACK
chmod 700 "$B/rollback.sh"
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK FAILED"; fi; exit "$rc"' EXIT

echo "=== INSTALL TEST UPDATER ==="
systemctl stop "$BOT"
for d in "${DIRS[@]}"; do chmod g-w "$APP/$d"; done
for f in "${HELPERS[@]}"; do install -m 0644 "$B/engine/$f" "$HELPER/$f"; done
install -m 0644 "$B/ui/handlers/admin.py" "$APP/handlers/admin.py"
install -m 0644 "$B/ui/release_control_client.py" "$APP/release_control_client.py"
for cache in "$APP/handlers/__pycache__" "$APP/__pycache__"; do
  if [[ -d "$cache" && ! -L "$cache" ]]; then
    find "$cache" -maxdepth 1 -type f \( -name 'admin.*.pyc' -o -name 'release_control_client.*.pyc' \) -delete
  fi
done
install -d -m 0700 "$STATE/packages"
mv "$B/package" "$STATE/packages/$DEMO"
install -m 0644 "$B/test-public.pem" "$STATE/test-public.pem"
printf '%s\n' "$DEMO" > "$STATE/approved-revision"
printf '%s\n' "$UI" > "$B/new-revision"
install -m 0644 "$B/new-revision" "$STATE/installed-revision"
install -m 0644 "$B/$SOCKET" "/etc/systemd/system/$SOCKET"
install -m 0644 "$B/$SERVICE" "/etc/systemd/system/$SERVICE"
systemctl daemon-reload
systemctl enable --now "$SOCKET"

echo "=== CHECK AS UNPRIVILEGED BOT USER ==="
(
  cd "$APP"
  runuser -u vpn4us-test -- env PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - "$UI" "$DEMO" <<'PY'
import asyncio,sys
import release_control_client as client
data=asyncio.run(client.query())
assert data["state"]=="ready", data
assert data["installed"]==sys.argv[1]
assert data["candidate"]==sys.argv[2]
assert data["installable"] and not data["rollbackable"] and not data["recovery_required"]
print(client.describe(data))
PY
)
systemctl start "$BOT"
sleep 5
for unit in "$BOT" vpn4us-test-admin.service vpn4us-test-webhook.service \
  vpn4us-test-db-backup.timer vpn4us-test-expiry-reminders.timer vpn4us-release-check.socket "$SOCKET"; do
  systemctl is-active "$unit"
done
trap - EXIT
echo "=== TELEGRAM TEST UPDATER READY ==="
echo "Installed: $UI"
echo "Approved demo: $DEMO"
echo "Backup: $B"
echo "Bootstrap rollback (before first update): bash $B/rollback.sh"
