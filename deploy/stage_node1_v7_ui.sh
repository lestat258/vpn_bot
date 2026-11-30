#!/usr/bin/env bash
# Node1 only. Stage locally signed V7; never install application files directly.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
BASE=d7713b8b077ed52b3eb3942acf0f0d6cb7317b04
TARGET=70b1d3bd2a81252135dd3767cc0a9f0ca60896b7
ENGINE=146b3259355f0e4024702ce90073d6e11e233bbd
NOTIFY=a62b2d4eaeab140987361cfb6b6895bf803f57c2
APP=/opt/vpn4us-test
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
DATA=/var/lib/vpn4us-test/data
FILES=(admin_form_navigation.py admin_modules/analytics.py admin_modules/dashboard.py
  admin_modules/promocodes.py admin_modules/users.py automation.py bot.py callback_navigation.py
  date_display.py form_navigation.py handlers/admin.py handlers/profile.py keyboards/keyboards.py
  notification_manager.py referral_screen.py release_watch.py templates/analytics.html
  templates/dashboard.html templates/edit_promocode.html templates/user_detail.html
  templates/users.html update_notice_ui.py)
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
for ref in "$BASE" "$TARGET" "$ENGINE" "$NOTIFY"; do git -C "$REPO" cat-file -e "$ref^{commit}"; done
git -C "$REPO" merge-base --is-ancestor "$BASE" "$TARGET"
echo "=== V6 ACCEPTANCE ==="
if [[ $(cat "$STATE/installed-revision") != "$BASE" ]]; then
  echo "STOP: complete V6 (d7713b8b077e) via the Telegram notice first; no live changes."
  exit 1
fi
[[ $(cat "$STATE/approved-revision") == "$BASE" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
for unit in vpn4us-release-control.socket vpn4us-release-check.socket \
    vpn4us-test-update-notices.timer vpn4us-test-release-watch.timer \
    vpn4us-test-release-download.timer vpn4us-test-db-backup.timer \
    vpn4us-test-expiry-reminders.timer; do
  systemctl is-active --quiet "$unit"
done
for f in release_manifest.py release_build.py; do git -C "$REPO" cat-file -e "$ENGINE:$f"; done
for f in release_manifest.py release_control.py release_engine.py release_transaction.py \
    release_node1.py release_bundle.py release_download.py release_completion_notify.py; do
  [[ -f "$HELPER/$f" && ! -L "$HELPER/$f" ]]
  git -C "$REPO" show "$ENGINE:$f" | cmp -s - "$HELPER/$f" || { echo "STOP: unexpected helper source $f"; exit 1; }
done
B=$(mktemp -d /root/vpn4us-test-v7.XXXXXXXX)
mkdir -p "$B/engine" "$B/base" "$B/target" "$B/notify"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$B/engine"
git -C "$REPO" archive "$BASE" | tar -x --no-same-owner -C "$B/base"
git -C "$REPO" archive "$TARGET" | tar -x --no-same-owner -C "$B/target"
git -C "$REPO" archive "$NOTIFY" | tar -x --no-same-owner -C "$B/notify"

echo "=== BUILD DISPOSABLE TEST PACKAGE ==="
K=$(mktemp -d /root/vpn4us-v7-sign.XXXXXXXX)
trap 'rm -rf -- "$K"' EXIT
openssl genpkey -algorithm ED25519 -out "$K/key.pem"
openssl pkey -in "$K/key.pem" -pubout -out "$B/new-public.pem"
(
 cd "$B/engine"
 /usr/bin/python3 release_build.py --base-dir "$B/base" --target-dir "$B/target" \
 --destination "$B/package" --channel test --base "$BASE" --target "$TARGET" \
 --private-key "$K/key.pem" "${FILES[@]}"
)
rm -rf -- "$K"
trap - EXIT

echo "=== LOCK AND VERIFY V7 ==="
exec 7<>"$STATE/download.lock"
flock -n 7 || { echo "STOP: downloader busy"; exit 1; }
exec 8<>"$STATE/control.lock"
flock -n 8 || { echo "STOP: updater busy"; exit 1; }
exec 9<>/run/vpn4us-test-release.lock
flock -n 9 || { echo "STOP: deployment busy"; exit 1; }
(
 cd "$HELPER"
 PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$B" "$BASE" "$TARGET" <<'PY'
import os,json,sqlite3,sys,stat,shutil
from pathlib import Path
from contextlib import closing
from release_engine import Engine
from release_node1 import APP,STATE,DB,NodeServices
from release_control import Controller,trusted_file
from release_manifest import verify,require
from release_download import verify_staged,sync_tree
import release_transaction as tx

b=Path(sys.argv[1]); base,target=sys.argv[2:]
app=Path(APP); state=Path(STATE)
helper=Path("/usr/local/lib/vpn4us-updater")
pin=trusted_file(state/"test-public.pem")
approval=trusted_file(state/"approved-revision")
notify=trusted_file(helper/"release_completion_notify.py")
engine=Engine(app=APP,state=STATE,db=DB,public_key=b/"new-public.pem",channel="test",
              services=NodeServices(),lock_path="/run/vpn4us-test-release.lock")
controller=Controller(engine)
engine.refuse_pending()
require(engine.revision()==base and controller.candidate()==base,"V6 not installed")
require(controller.last_result()=={"action":"install","revision":base,"state":"succeeded"},"V6 install not confirmed")
events=[]
for p in (state/"notice-outbox").glob("*.json"):
    event=json.loads(p.read_bytes())
    if event["action"]=="install" and event["revision"]==base and event["installed"]==base and event["outcome"]=="succeeded":
        events.append(event)
require(bool(events),"V6 completion event missing")
event=max(events,key=lambda e:e["at"])
data=Path("/var/lib/vpn4us-test/data")
with closing(sqlite3.connect((data/"updater-notices.db").as_uri()+"?mode=ro",uri=True)) as db:
    require(db.execute("SELECT state FROM deliveries WHERE id=?",(event["id"],)).fetchone()==("sent",),"V6 completion notice not confirmed")
with closing(sqlite3.connect((data/"updater-watch.db").as_uri()+"?mode=ro",uri=True)) as db:
    require(db.execute("SELECT state FROM watch_notices WHERE channel='test' AND revision=? AND kind='ready'",(base,)).fetchone()==("sent",),"V6 availability notice not confirmed")
print("V6 install and both Telegram deliveries confirmed")

packages=tx.trusted_directory(state/"packages")
destination=packages/target
require(not destination.exists() and not destination.is_symlink(),"V7 package already exists")
manifest,changes=verify(b/"package",b/"new-public.pem",app,channel="test",installed=base,candidate=target)
# Collect every permission issue before changing anything.
# No automatic chmod or ownership changes: report all rejected paths together.
issues=[]
for entry in manifest["files"]:
    p=app
    for part in Path(entry["path"]).parts[:-1]:
        p=p/part
        try: tx.trusted_directory(p)
        except (OSError,ValueError): issues.append(str(p))
    try: tx.current(app,entry["path"])
    except (OSError,ValueError): issues.append(str(app/entry["path"]))
if issues:
    for path in sorted(set(issues)):
        print("UNTRUSTED:",path,flush=True)
    raise SystemExit("STOP: source permissions need repair; no live changes")
verify_staged(controller,b/"package",target,base)
new_notify=(b/"notify"/"release_completion_notify.py").read_bytes()
compile(new_notify,str(notify),"exec")
old_pin=pin.read_bytes(); old_approval=approval.read_bytes(); old_notify=notify.read_bytes()
require(old_notify==(b/"engine"/"release_completion_notify.py").read_bytes(),"Notification helper changed")
tx.atomic_write(b/"old-public.pem",old_pin)
tx.atomic_write(b/"old-approval",old_approval)
tx.atomic_write(b/"old-notify.py",old_notify)
sync_tree(b/"package")
moved=False
try:
    # Copy to the state filesystem first; os.rename is atomic within it.
    import tempfile
    with tempfile.TemporaryDirectory(prefix=".v7-",dir=packages) as tmp:
        staged=Path(tmp)/"package"
        shutil.copytree(b/"package",staged)
        sync_tree(staged)
        os.rename(staged,destination)
        moved=True
        tx.sync_directory(packages)
    tx.atomic_write(notify,new_notify,0o644)
    tx.atomic_write(pin,(b/"new-public.pem").read_bytes(),0o644)
    tx.atomic_write(approval,(target+"\n").encode())
except BaseException:
    tx.atomic_write(notify,old_notify,0o644)
    tx.atomic_write(pin,old_pin,0o644)
    tx.atomic_write(approval,old_approval)
    if moved:
        shutil.rmtree(destination)
        tx.sync_directory(packages)
    raise
print("V7 staged; application unchanged")
PY
)
flock -u 9
flock -u 8
flock -u 7
echo "=== APPROVED V7 ==="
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
echo "=== V7 READY FOR TELEGRAM INSTALL ==="
echo "Backup: $B"
echo "Signed package: $B/package"
echo "Test-only local signing key destroyed; no private key retained."
