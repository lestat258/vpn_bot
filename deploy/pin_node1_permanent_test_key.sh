#!/usr/bin/env bash
# One-time TEST trust rotation. Does not install or restart the application.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
APP=/opt/vpn4us-test
BASE=1ef52796da5a1e5b29231018b9f47972754ee2c0
TARGET=c56734deac2979304aef0107f87a2338a1fb7525
[[ $(cat "$STATE/installed-revision") == "$BASE" ]]
[[ $(cat "$STATE/approved-revision") == "$BASE" ]]
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
 systemctl is-active --quiet "$unit"
 [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
 [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in vpn4us-test-release-download.timer vpn4us-test-release-watch.timer \
 vpn4us-release-control.socket vpn4us-release-check.socket; do
 systemctl is-active --quiet "$unit"
done
B=$(mktemp -d /root/vpn4us-test-permanent-pin.XXXXXXXX)
cat > "$B/new-public.pem" <<'KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAYd59o2avWdMYIcrEz5x2cxGaXWkOvFykSn97lxLCYas=
-----END PUBLIC KEY-----
KEY
exec 7<>"$STATE/download.lock"
flock -n 7 || { echo "STOP: downloader busy"; exit 1; }
exec 8<>"$STATE/control.lock"
flock -n 8 || { echo "STOP: controller busy"; exit 1; }
exec 9<>/run/vpn4us-test-release.lock
flock -n 9 || { echo "STOP: deployment busy"; exit 1; }
(
 cd "$HELPER"
 PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$B" "$BASE" "$TARGET" <<'PY'
import sys,tempfile
from pathlib import Path
from release_node1 import APP,STATE,DB,NodeServices
from release_engine import Engine
from release_control import Controller,trusted_file
from release_download import fetch_bundle,verify_staged
from release_bundle import unpack
from release_manifest import require
import release_transaction as tx

b=Path(sys.argv[1]); base,target=sys.argv[2:]
pin=trusted_file(STATE/"test-public.pem")
engine=Engine(app=APP,state=STATE,db=DB,public_key=b/"new-public.pem",channel="test",
              services=NodeServices(),lock_path="/run/vpn4us-test-release.lock")
controller=Controller(engine)
engine.refuse_pending()
require(engine.revision()==base and controller.candidate()==base,"V9 not current")
require(controller.last_result()=={"action":"install","revision":base,"state":"succeeded"},"V9 not confirmed")
actual,bundle=fetch_bundle(STATE/"download-repo.git","test")
require(actual==target,"Unexpected published revision")
with tempfile.TemporaryDirectory(prefix="verify-",dir=b) as tmp:
    package=Path(tmp)/"package"
    unpack(bundle,package)
    manifest=verify_staged(controller,package,target,base)
    require([e["path"] for e in manifest["files"]]==["release_probe.py"],"Unexpected package contents")
    tx.atomic_write(b/"old-public.pem",pin.read_bytes())
    tx.atomic_write(pin,(b/"new-public.pem").read_bytes(),0o644)
print("Permanent TEST public key pinned; V10 signature and installed source verified")
PY
)
flock -u 9
flock -u 8
flock -u 7
echo "Previous pin backup: $B/old-public.pem"
echo "=== AUTOMATIC DOWNLOAD ==="
systemctl start vpn4us-test-release-download.service
echo "=== AUTOMATIC NOTIFICATION ==="
systemctl start vpn4us-test-release-watch.service
(
 cd "$APP"
 runuser -u vpn4us-test -- env PYTHONDONTWRITEBYTECODE=1 "$APP/venv/bin/python" - "$BASE" "$TARGET" <<'PY'
import asyncio,sys
import release_control_client as client
s=asyncio.run(client.query())
assert s["state"]=="ready" and s["installed"]==sys.argv[1] and s["candidate"]==sys.argv[2],s
assert s["installable"] and not s["recovery_required"],s
print(client.describe(s))
PY
)
echo "=== PERMANENT TEST SIGNING ACTIVE; V10 READY FOR TELEGRAM ==="
