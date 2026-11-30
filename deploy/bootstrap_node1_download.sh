#!/usr/bin/env bash
# Bootstrap signed GitHub download on node1 only. Does not install V4.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
REV=146b3259355f0e4024702ce90073d6e11e233bbd
OLD=f0fc14d421c3bb7e223b3fe542cc8945cac0ea37
BASE=bdb0cac82df674e31d065de5e7e601e96314da6b
TARGET=4fbd54e0428415546e5a7b933de0b3b0c86824bc
APP=/opt/vpn4us-test
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
SOCKET=vpn4us-release-control.socket
JOB=vpn4us-test-release-download
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" cat-file -e "$REV^{commit}"
exec 8>"$STATE/control.lock"
flock -n 8
exec 9>/run/vpn4us-test-release.lock
flock -n 9

echo "=== PREFLIGHT ==="
[[ $(cat "$STATE/installed-revision") == "$BASE" && $(cat "$STATE/approved-revision") == "$BASE" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
/usr/bin/python3 - "$STATE/control-result.json" "$BASE" <<'PY'
import json,sys
assert json.load(open(sys.argv[1]))=={"action":"install","revision":sys.argv[2],"state":"succeeded"}
PY
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in "$SOCKET" vpn4us-release-check.socket vpn4us-test-db-backup.timer \
    vpn4us-test-expiry-reminders.timer vpn4us-test-update-notices.timer vpn4us-test-release-watch.timer; do
  systemctl is-active --quiet "$unit"
done
for dir in "$STATE" "$STATE/packages" "$HELPER" "$APP"; do
  [[ -d "$dir" && ! -L "$dir" && $(stat -c %u "$dir") == 0 ]]
  [[ $((8#$(stat -c %a "$dir") & 022)) -eq 0 ]]
done
for f in release_manifest.py release_control.py release_control_worker.py release_engine.py release_transaction.py release_node1.py release_completion.py release_completion_notify.py; do
  [[ -f "$HELPER/$f" && ! -L "$HELPER/$f" ]]
  git -C "$REPO" show "$OLD:$f" | cmp -s - "$HELPER/$f"
done
for p in "$STATE/download-repo.git" "$STATE/download.lock" "$STATE/packages/$TARGET" "$APP/release_probe.py" \
  "$HELPER/release_bundle.py" "$HELPER/release_download.py" "/etc/systemd/system/$JOB.service" "/etc/systemd/system/$JOB.timer"; do
  [[ ! -e "$p" && ! -L "$p" ]]
done
for unit in "$JOB.service" "$JOB.timer"; do
  if systemctl cat "$unit" >/dev/null 2>&1; then echo "STOP: existing unit $unit"; exit 1; fi
done
[[ -f "$STATE/test-public.pem" && ! -L "$STATE/test-public.pem" ]]
B=$(mktemp -d /root/vpn4us-test-github-download.XXXXXXXX)
mkdir -p "$B/source" "$B/test-data" "$B/original"
git -C "$REPO" archive "$REV" | tar -x --no-same-owner -C "$B/source"
cp -a "$HELPER/release_manifest.py" "$STATE/test-public.pem" "$STATE/approved-revision" "$STATE/control-result.json" "$B/original/"

echo "=== OFFLINE TESTS ==="
(
  cd "$B/source"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" \
    VPN4US_PAYMENT_MODE=live PYTHONDONTWRITEBYTECODE=1 \
    "$APP/venv/bin/python" -m unittest -v test_signed_release test_release_check test_release_engine \
      test_release_control test_release_completion test_release_download
  /usr/bin/python3 -m py_compile release_manifest.py release_bundle.py release_download.py
)
# Public half only. The disposable private key was destroyed after signing off-node.
cat > "$B/test-public.pem" <<'KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA522X2auIWLhY+9asOvqqy8SU54A4WWLGdCAdj41hF14=
-----END PUBLIC KEY-----
KEY
/usr/bin/openssl pkey -pubin -in "$B/test-public.pem" -noout
/usr/bin/git init --bare "$B/download-repo.git" >/dev/null
/usr/bin/git -C "$B/download-repo.git" remote add origin https://github.com/lestat258/vpn_bot
# Check transport and pinned signature before touching the installed updater.
echo "=== REMOTE PACKAGE VERIFICATION ==="
(
  cd "$B/source"
  /usr/bin/python3 - "$B/download-repo.git" "$B/test-public.pem" "$APP" "$BASE" "$TARGET" <<'PY'
import tempfile,sys
from pathlib import Path
from release_download import fetch_bundle
from release_bundle import unpack
from release_manifest import verify
repo,key,app,base,target=sys.argv[1:]
actual,bundle=fetch_bundle(repo,"test")
assert actual==target,"Unexpected published revision"
with tempfile.TemporaryDirectory() as tmp:
    package=Path(tmp)/"package"
    unpack(bundle,package)
    verify(package,key,app,channel="test",installed=base,candidate=target)
print("GitHub transport, Ed25519 signature and installed sources: OK")
PY
)
cat > "$B/$JOB.service" <<'UNIT'
[Unit]
Description=VPN4US test signed GitHub package download
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=root
Group=root
WorkingDirectory=/usr/local/lib/vpn4us-updater
Environment=HOME=/root
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=GIT_TERMINAL_PROMPT=0
ExecStart=/usr/bin/python3 /usr/local/lib/vpn4us-updater/release_download.py
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/vpn4us-updater /run
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
TimeoutStartSec=360
UNIT
cat > "$B/$JOB.timer" <<'UNIT'
[Unit]
Description=Download signed VPN4US test packages hourly
[Timer]
OnCalendar=*-*-* *:55:00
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
HELPER=/usr/local/lib/vpn4us-updater
if [[ $# -eq 0 ]]; then
  exec 8>"$STATE/control.lock"
  flock -n 8
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
fi
[[ $(cat "$STATE/installed-revision") == bdb0cac82df674e31d065de5e7e601e96314da6b ]]
[[ ! -e "$STATE/operation.json" ]]
cmp -s "$STATE/control-result.json" "$B/original/control-result.json"
systemctl stop vpn4us-release-control.socket
systemctl disable --now vpn4us-test-release-download.timer 2>/dev/null || true
systemctl stop vpn4us-test-release-download.service 2>/dev/null || true
cp -a "$B/original/release_manifest.py" "$HELPER/"
rm -f "$HELPER/release_bundle.py" "$HELPER/release_download.py"
cp -a "$B/original/test-public.pem" "$B/original/approved-revision" "$STATE/"
if [[ -d "$STATE/packages/4fbd54e0428415546e5a7b933de0b3b0c86824bc" ]]; then
  mv "$STATE/packages/4fbd54e0428415546e5a7b933de0b3b0c86824bc" "$B/package.recovered"
fi
if [[ -d "$STATE/download-repo.git" ]]; then mv "$STATE/download-repo.git" "$B/repo.recovered"; fi
rm -f "$STATE/download.lock" /etc/systemd/system/vpn4us-test-release-download.service /etc/systemd/system/vpn4us-test-release-download.timer
systemctl daemon-reload
systemctl start vpn4us-release-control.socket
echo "DOWNLOADER BOOTSTRAP ROLLBACK COMPLETED"
ROLLBACK
chmod 700 "$B/rollback.sh"

echo "=== INSTALL DOWNLOADER ==="
systemctl stop "$SOCKET"
if systemctl list-units 'vpn4us-release-control@*.service' --state=active,activating,deactivating --no-legend --plain | grep -q vpn4us-release-control@; then
  systemctl start "$SOCKET"
  echo "STOP: socket worker still active; retry after it exits"
  exit 1
fi
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" --automatic || echo "ROLLBACK REFUSED: inspect updater state"; fi; exit "$rc"' EXIT
for f in release_manifest.py release_bundle.py release_download.py; do install -m 0644 "$B/source/$f" "$HELPER/$f"; done
install -m 0644 "$B/test-public.pem" "$STATE/test-public.pem"
mv "$B/download-repo.git" "$STATE/download-repo.git"
install -m 0644 "$B/$JOB.service" "/etc/systemd/system/$JOB.service"
install -m 0644 "$B/$JOB.timer" "/etc/systemd/system/$JOB.timer"
systemctl daemon-reload
flock -u 8
flock -u 9
trap 'rc=$?; trap - EXIT; if (( rc != 0 )); then bash "$B/rollback.sh" || echo "ROLLBACK REFUSED: inspect updater state"; fi; exit "$rc"' EXIT
echo "=== FIRST REAL DOWNLOAD ==="
systemctl start "$JOB.service"
journalctl -u "$JOB.service" -n 8 --no-pager -o cat
[[ $(cat "$STATE/approved-revision") == "$TARGET" ]]
[[ $(cat "$STATE/installed-revision") == "$BASE" ]]
systemctl enable --now "$JOB.timer"
systemctl is-active "$JOB.timer"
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
echo "=== FIRST READY-RELEASE NOTIFICATION ==="
systemctl start vpn4us-test-release-watch.service
journalctl -u vpn4us-test-release-watch.service -n 8 --no-pager -o cat
echo "=== GITHUB DOWNLOAD READY; V4 NOT INSTALLED ==="
echo "Approved: $TARGET"
echo "Backup: $B"
echo "Bootstrap rollback before V4 installation: bash $B/rollback.sh"
