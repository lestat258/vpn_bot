#!/usr/bin/env bash
# Stage the V3 test release and hourly watcher. No source installation here.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
BASE=205810b326b8f3b1f2a5dab1e2f56cfabc87491c
TARGET=bdb0cac82df674e31d065de5e7e601e96314da6b
ENGINE=f0fc14d421c3bb7e223b3fe542cc8945cac0ea37
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
STATE=/var/lib/vpn4us-updater
SOCKET=vpn4us-release-control.socket
JOB=vpn4us-test-release-watch
FILES=(handlers/admin.py release_control_client.py release_history.py release_watch.py)

[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for ref in "$BASE" "$TARGET" "$ENGINE"; do git -C "$REPO" cat-file -e "$ref^{commit}"; done
git -C "$REPO" merge-base --is-ancestor "$BASE" "$TARGET"
exec 8>"$STATE/control.lock"
flock -n 8
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== TEST V2 ACCEPTANCE ==="
if [[ $(cat "$STATE/installed-revision") != "$BASE" ]]; then
  echo "STOP: install V2 (205810b326b8) via Telegram first; no changes made."
  exit 1
fi
[[ $(cat "$STATE/approved-revision") == "$BASE" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
/usr/bin/python3 - "$STATE" "$DATA" "$BASE" <<'PY'
import json,sqlite3,sys
from pathlib import Path
from contextlib import closing
state,data,base=map(Path,sys.argv[1:])
base=str(base)
result=json.loads((state/"control-result.json").read_text())
assert result=={"action":"install","revision":base,"state":"succeeded"}, "V2 installation not confirmed"
events=[]
for p in (state/"notice-outbox").glob("*.json"):
    event=json.loads(p.read_bytes())
    if event["action"]=="install" and event["revision"]==base and event["installed"]==base and event["outcome"]=="succeeded":
        events.append(event)
assert events, "V2 completion event missing"
event=max(events,key=lambda e:e["at"])
journal=data/"updater-notices.db"
with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True)) as db:
    delivery=db.execute("SELECT state FROM deliveries WHERE id=?",(event["id"],)).fetchone()
assert delivery==("sent",), "V2 Telegram delivery not confirmed"
print("V2 installed and completion notification delivered")
PY

echo "=== PREFLIGHT ==="
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in "$SOCKET" vpn4us-release-check.socket vpn4us-test-db-backup.timer \
    vpn4us-test-expiry-reminders.timer vpn4us-test-update-notices.timer; do
  systemctl is-active --quiet "$unit"
done
for dir in "$STATE" "$STATE/packages" "$STATE/notice-outbox" "$APP" "$APP/handlers"; do
  [[ -d "$dir" && ! -L "$dir" && $(stat -c %u "$dir") == 0 ]]
  [[ $((8#$(stat -c %a "$dir") & 022)) -eq 0 ]]
done
for f in "${FILES[@]}"; do
  [[ ! -L "$APP/$f" ]]
  if git -C "$REPO" cat-file -e "$BASE:$f" 2>/dev/null; then
    git -C "$REPO" show "$BASE:$f" | cmp -s - "$APP/$f"
  else
    [[ ! -e "$APP/$f" ]]
  fi
done
for f in release_control.py release_control_worker.py release_manifest.py release_completion.py release_completion_notify.py; do
  git -C "$REPO" show "$ENGINE:$f" | cmp -s - "/usr/local/lib/vpn4us-updater/$f"
done
for p in "$STATE/packages/$TARGET" "/etc/systemd/system/$JOB.service" "/etc/systemd/system/$JOB.timer"; do
  [[ ! -e "$p" && ! -L "$p" ]]
done
for unit in "$JOB.service" "$JOB.timer"; do
  if systemctl cat "$unit" >/dev/null 2>&1; then echo "STOP: existing unit $unit"; exit 1; fi
done
B=$(mktemp -d /root/vpn4us-test-release-watch.XXXXXXXX)
mkdir -p "$B/engine" "$B/base" "$B/target" "$B/original" "$B/test-data"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$B/engine"
git -C "$REPO" archive "$BASE" | tar -x --no-same-owner -C "$B/base"
git -C "$REPO" archive "$TARGET" | tar -x --no-same-owner -C "$B/target"
cp -a "$STATE/test-public.pem" "$STATE/approved-revision" "$STATE/control-result.json" "$B/original/"

echo "=== OFFLINE TESTS ==="
(
  cd "$B/target"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_release_watch_history test_release_control_client \
      test_release_check test_callback_navigation test_admin_form_navigation test_persistent_navigation \
      test_expiry_reminders test_renewal_checkout
  "$APP/venv/bin/python" -m py_compile "${FILES[@]}"
)

echo "=== SIGN TEST PACKAGE V3 ==="
KEYDIR=$(mktemp -d /root/vpn4us-test-sign.XXXXXXXX)
trap 'rm -rf -- "$KEYDIR"' EXIT
/usr/bin/openssl genpkey -algorithm ED25519 -out "$KEYDIR/private.pem"
/usr/bin/openssl pkey -in "$KEYDIR/private.pem" -pubout -out "$B/test-public.pem"
(
  cd "$B/engine"
  /usr/bin/python3 release_build.py --base-dir "$B/base" --target-dir "$B/target" \
    --destination "$B/package" --channel test --base "$BASE" --target "$TARGET" \
    --private-key "$KEYDIR/private.pem" "${FILES[@]}"
  /usr/bin/python3 - "$B/package" "$B/test-public.pem" "$APP" "$BASE" "$TARGET" <<'PY'
import sys
from release_manifest import verify
p,k,a,b,t=sys.argv[1:]
verify(p,k,a,channel="test",installed=b,candidate=t)
print("Signed V3 package verified against installed sources")
PY
)
rm -rf -- "$KEYDIR"
trap - EXIT

cat > "$B/$JOB.service" <<'UNIT'
[Unit]
Description=VPN4US test hourly release discovery
ConditionPathExists=/opt/vpn4us-test/release_watch.py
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
ExecStart=/opt/vpn4us-test/venv/bin/python /opt/vpn4us-test/release_watch.py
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
Description=Check VPN4US test releases every hour
[Timer]
OnCalendar=hourly
Persistent=true
AccuracySec=30s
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
if [[ $# -eq 0 ]]; then
  exec 8>"$STATE/control.lock"
  flock -n 8
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
fi
[[ $(cat "$STATE/installed-revision") == 205810b326b8f3b1f2a5dab1e2f56cfabc87491c ]]
[[ ! -e "$STATE/operation.json" ]]
cmp -s "$STATE/control-result.json" "$B/original/control-result.json"
systemctl stop vpn4us-release-control.socket
systemctl disable --now vpn4us-test-release-watch.timer 2>/dev/null || true
systemctl stop vpn4us-test-release-watch.service 2>/dev/null || true
cp -a "$B/original/test-public.pem" "$B/original/approved-revision" "$STATE/"
if [[ -d "$STATE/packages/bdb0cac82df674e31d065de5e7e601e96314da6b" ]]; then
  mv "$STATE/packages/bdb0cac82df674e31d065de5e7e601e96314da6b" "$B/package.recovered"
fi
rm -f /etc/systemd/system/vpn4us-test-release-watch.service /etc/systemd/system/vpn4us-test-release-watch.timer
systemctl daemon-reload
systemctl start vpn4us-release-control.socket
echo "V3 STAGING ROLLBACK COMPLETED"
ROLLBACK
chmod 700 "$B/rollback.sh"

echo "=== STAGE V3 AND WATCH TIMER ==="
systemctl stop "$SOCKET"
if systemctl list-units 'vpn4us-release-control@*.service' --state=active,activating,deactivating --no-legend --plain | grep -q vpn4us-release-control@; then
  systemctl start "$SOCKET"
  echo "STOP: socket worker still active; retry after it exits"
  exit 1
fi
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK REFUSED: inspect updater state"; fi; exit "$rc"' EXIT
mv "$B/package" "$STATE/packages/$TARGET"
install -m 0644 "$B/test-public.pem" "$STATE/test-public.pem"
printf '%s\n' "$TARGET" > "$STATE/approved-revision"
install -m 0644 "$B/$JOB.service" "/etc/systemd/system/$JOB.service"
install -m 0644 "$B/$JOB.timer" "/etc/systemd/system/$JOB.timer"
systemctl daemon-reload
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
echo "=== SIGNED V3 AND HOURLY TIMER READY ==="
echo "Approved: $TARGET"
echo "Backup: $B"
echo "Staging rollback before V3 installation: bash $B/rollback.sh"
echo "Watcher will run only after V3 source installation."
