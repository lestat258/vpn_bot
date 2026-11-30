#!/usr/bin/env bash
# Stage independent STABLE infrastructure. Never installs the application or stops its services.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == panel2 ]]
REPO=/root/vpn4us-setup
ENGINE=f8bf8ca9614b3971862bdcca661e324103c1b2e0
BASE=3af39f8ac2e6da41e4db51c51a6ad76fc2d775a2
TARGET=833bfe34f1aac1d2ae6f222419ac545fd09441dc
APP=/opt/vpn4us
DATA=/var/lib/vpn4us/data
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
UNITS=(vpn4us-release-check.socket vpn4us-release-check@.service
 vpn4us-release-control.socket vpn4us-release-control@.service
 vpn4us-release-download.service vpn4us-release-download.timer
 vpn4us-release-watch.service vpn4us-release-watch.timer
 vpn4us-update-notices.service vpn4us-update-notices.timer)
HELPERS=(release_manifest.py release_transaction.py release_engine.py release_control.py
 release_completion.py release_completion_notify.py release_bundle.py release_download.py
 release_panel2.py release_panel2_worker.py release_check.py release_check_worker.py)
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for p in "$STATE" "$HELPER" /run/vpn4us-updater; do [[ ! -e "$p" && ! -L "$p" ]]; done
for u in "${UNITS[@]}"; do
 [[ ! -e "/etc/systemd/system/$u" && ! -L "/etc/systemd/system/$u" ]]
 if systemctl cat "$u" >/dev/null 2>&1; then echo "STOP: existing unit $u"; exit 1; fi
done
exec 9<>/run/vpn4us-release.lock
flock -n 9 || { echo "STOP: deployment busy"; exit 1; }
B=$(mktemp -d /root/vpn4us-stable-infrastructure.XXXXXXXX)
echo "Work directory: $B"
mkdir "$B/engine" "$B/units"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$B/engine"
cat > "$B/stable-public.pem" <<'KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAKTqDuWQQ5am/MtSGv2O+cRfyJuvzfHx2pw+Py927pzo=
-----END PUBLIC KEY-----
KEY
(
 cd "$B/engine"
 /usr/bin/python3 -m py_compile "${HELPERS[@]}"
 PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -c 'from release_panel2 import require_host,StableServices; require_host(); StableServices().preflight()'
)
for name in check control; do
cat > "$B/units/vpn4us-release-$name.socket" <<UNIT
[Unit]
Description=VPN4US STABLE $name socket
[Socket]
ListenStream=/run/vpn4us-updater/$name.sock
Accept=yes
SocketUser=root
SocketGroup=vpn4us
SocketMode=0660
DirectoryMode=0755
RemoveOnStop=yes
MaxConnections=4
[Install]
WantedBy=sockets.target
UNIT
done
cat > "$B/units/vpn4us-release-check@.service" <<'UNIT'
[Unit]
Description=VPN4US STABLE read-only release discovery
[Service]
Type=exec
User=root
Group=root
Environment=HOME=/root
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 /usr/local/lib/vpn4us-updater/release_check_worker.py --repo /var/lib/vpn4us-updater/download-repo.git --installed-file /var/lib/vpn4us-updater/installed-revision --channel stable
StandardInput=socket
StandardOutput=socket
StandardError=journal
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=read-only
ProtectSystem=strict
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0077
RuntimeMaxSec=45s
UNIT
cat > "$B/units/vpn4us-release-control@.service" <<'UNIT'
[Unit]
Description=VPN4US independent STABLE signed release executor
[Service]
Type=exec
User=root
Group=root
ExecStart=/usr/bin/python3 /usr/local/lib/vpn4us-updater/release_panel2_worker.py control
StandardInput=socket
StandardOutput=socket
StandardError=journal
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/opt/vpn4us /var/lib/vpn4us-updater /var/lib/vpn4us/data /run
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0077
RuntimeMaxSec=20min
TimeoutStopSec=30s
UNIT
cat > "$B/units/vpn4us-release-download.service" <<'UNIT'
[Unit]
Description=VPN4US STABLE signed package download only
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=root
Group=root
Environment=HOME=/root
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 /usr/local/lib/vpn4us-updater/release_panel2_worker.py download
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=read-only
ProtectSystem=strict
ReadWritePaths=/var/lib/vpn4us-updater /run
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
UMask=0077
TimeoutStartSec=360
UNIT
cat > "$B/units/vpn4us-release-download.timer" <<'UNIT'
[Unit]
Description=Hourly STABLE signed package download
[Timer]
OnCalendar=*-*-* *:55:00
Persistent=true
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
cat > "$B/units/vpn4us-release-watch.service" <<'UNIT'
[Unit]
Description=VPN4US STABLE release advisory notices
After=network-online.target
Wants=network-online.target
ConditionPathExists=/opt/vpn4us/release_watch.py
[Service]
Type=oneshot
User=vpn4us
Group=vpn4us
WorkingDirectory=/opt/vpn4us
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us/data
Environment=VPN4US_PAYMENT_MODE=live
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/vpn4us/venv/bin/python /opt/vpn4us/release_watch.py
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/vpn4us/data
UMask=0077
TimeoutStartSec=180
UNIT
cat > "$B/units/vpn4us-release-watch.timer" <<'UNIT'
[Unit]
Description=Hourly STABLE release advisory notices
[Timer]
OnCalendar=*-*-* *:00:00
Persistent=true
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
cat > "$B/units/vpn4us-update-notices.service" <<'UNIT'
[Unit]
Description=VPN4US STABLE release completion notices
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
User=vpn4us
Group=vpn4us
WorkingDirectory=/opt/vpn4us
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us/data
Environment=VPN4US_PAYMENT_MODE=live
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/vpn4us/venv/bin/python /usr/local/lib/vpn4us-updater/release_completion_notify.py
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/vpn4us/data
UMask=0077
TimeoutStartSec=180
UNIT
cat > "$B/units/vpn4us-update-notices.timer" <<'UNIT'
[Unit]
Description=Deliver queued STABLE completion notices
[Timer]
OnCalendar=*-*-* *:*:00
Persistent=true
AccuracySec=5s
[Install]
WantedBy=timers.target
UNIT
systemd-analyze verify "$B/units/"*
# Record exact original running processes; no application restart is permitted at this step.
for u in vpn-bot vpn-admin vpn-webhook; do
 systemctl show "$u.service" -p MainPID --value
done > "$B/pids.before"
echo "=== STAGE INDEPENDENT UPDATER ==="
install -d -o root -g root -m 0755 "$STATE" "$HELPER"
install -d -o root -g root -m 0700 "$STATE/packages" "$STATE/download-repo.git"
install -d -o root -g vpn4us -m 0750 "$STATE/notice-outbox"
for f in "${HELPERS[@]}"; do install -o root -g root -m 0644 "$B/engine/$f" "$HELPER/$f"; done
install -m 0644 "$B/stable-public.pem" "$STATE/stable-public.pem"
printf '%s\n' "$BASE" > "$B/installed-revision"
install -m 0644 "$B/installed-revision" "$STATE/installed-revision"
git init --bare "$STATE/download-repo.git"
git -C "$STATE/download-repo.git" remote add origin https://github.com/lestat258/vpn_bot
for u in "${UNITS[@]}"; do install -o root -g root -m 0644 "$B/units/$u" "/etc/systemd/system/$u"; done
systemctl daemon-reload
flock -u 9
echo "=== DOWNLOAD AND VERIFY STABLE ==="
systemctl start vpn4us-release-download.service
systemctl start vpn4us-release-check.socket
(
 cd "$HELPER"
 PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$BASE" "$TARGET" <<'PY'
import sys
from release_panel2 import make_engine,StableServices
from release_control import Controller
s=Controller(make_engine()).status()
assert s["state"]=="ready" and s["installed"]==sys.argv[1] and s["candidate"]==sys.argv[2],s
assert s["installable"] and not s["recovery_required"] and not s["rollbackable"],s
print("Signed STABLE package staged:",s["candidate"])
StableServices().preflight()
PY
)
runuser -u vpn4us -- env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$BASE" "$TARGET" <<'PY'
import json,socket,sys
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(30)
    s.connect("/run/vpn4us-updater/check.sock")
    s.sendall(b"CHECK\n")
    r=json.loads(s.makefile("rb").readline(1024))
assert r=={"channel":"stable","installed":sys.argv[1],"candidate":sys.argv[2]},r
print("Read-only STABLE socket: OK")
PY
for u in vpn-bot vpn-admin vpn-webhook; do
 systemctl show "$u.service" -p MainPID --value
done > "$B/pids.after"
cmp "$B/pids.before" "$B/pids.after"
! systemctl is-active --quiet vpn4us-release-control.socket
for u in vpn4us-release-download.timer vpn4us-release-watch.timer vpn4us-update-notices.timer; do
 ! systemctl is-active --quiet "$u"
done
echo "=== STABLE INFRASTRUCTURE READY; APP NOT UPDATED ==="
echo "Work directory: $B"
