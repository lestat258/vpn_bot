#!/usr/bin/env bash
# Explicit TEST-only helper upgrade. No application, signing-key, package, payment,
# or panel modifications. Must be invoked by the operator on node1 with an exact
# local Git checkout of this repository; refuses drift.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == node1 && $# -eq 1 ]]
REPO=$(realpath -e "$1")
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
OLD=1d27e4bd56421897a4e624a111652a66f4beda95
NEW=ec9895e2aa5acdc9ab7bfdd391f203bf0628305c
BASE=8ede25fbb8eaa231cf76db683c945611afb979d8
APP=/opt/vpn4us-test
DATA=/var/lib/vpn4us-test/data
STATE=/var/lib/vpn4us-updater
HELPER=/usr/local/lib/vpn4us-updater
JOB=vpn4us-test-update-notices
F=$HELPER/release_completion_notify.py
for sha in "$OLD" "$NEW"; do git -C "$REPO" cat-file -e "$sha^{commit}"; done
[[ $(git -C "$REPO" rev-parse "$OLD:release_completion_notify.py") == 92e80bfe998900cd947ffa64f00bf25afa288fdb ]]
[[ $(git -C "$REPO" rev-parse "$NEW:release_completion_notify.py") == 3cdf3ce7b69190c495cf076672e3bfb7d6ee1f5b ]]
for p in "$STATE" "$HELPER" "$APP"; do
  [[ -d "$p" && ! -L "$p" && $(stat -c %u "$p") == 0 ]]
  [[ $((8#$(stat -c %a "$p") & 022)) -eq 0 ]]
done
[[ -f "$F" && ! -L "$F" && $(stat -c %u "$F") == 0 ]]
[[ $((8#$(stat -c %a "$F") & 022)) -eq 0 ]]
[[ -f "$STATE/control.lock" && ! -L "$STATE/control.lock" ]]
[[ -f /run/vpn4us-test-release.lock && ! -L /run/vpn4us-test-release.lock ]]
exec 8<>"$STATE/control.lock"
flock -n 8
exec 9<>/run/vpn4us-test-release.lock
flock -n 9
[[ $(cat "$STATE/installed-revision") == "$BASE" ]]
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
for unit in vpn4us-test-bot.service vpn4us-test-admin.service vpn4us-test-webhook.service; do
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$APP" ]]
done
[[ $(systemctl show "$JOB.service" -p User --value) == vpn4us-test ]]
[[ $(systemctl show "$JOB.service" -p WorkingDirectory --value) == "$APP" ]]
[[ $(systemctl show "$JOB.service" -p ExecStart --value) == *"$APP/venv/bin/python $F"* ]]
systemctl is-active --quiet "$JOB.timer"
if git -C "$REPO" show "$NEW:release_completion_notify.py" | cmp -s - "$F"; then
  echo "Already matches validated TEST notifier"
  exit 0
fi
git -C "$REPO" show "$OLD:release_completion_notify.py" | cmp -s - "$F" || { echo "STOP: installed helper differs from reviewed baseline"; exit 1; }
B=$(mktemp -d /root/vpn4us-test-notifier-v24.XXXXXXXX)
cp -a "$F" "$B/original.py"
git -C "$REPO" show "$NEW:release_completion_notify.py" > "$B/new.py"
"$APP/venv/bin/python" - "$B/new.py" <<'PY'
from pathlib import Path
import sys
compile(Path(sys.argv[1]).read_bytes(), "release_completion_notify.py", "exec")
PY
cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
F=/usr/local/lib/vpn4us-updater/release_completion_notify.py
STATE=/var/lib/vpn4us-updater
JOB=vpn4us-test-update-notices
exec 8<>"$STATE/control.lock"
flock -n 8
exec 9<>/run/vpn4us-test-release.lock
flock -n 9
[[ ! -e "$STATE/operation.json" && ! -L "$STATE/operation.json" ]]
cmp -s "$B/new.py" "$F"
systemctl stop "$JOB.timer"
trap 'systemctl start "$JOB.timer"' EXIT
[[ $(systemctl show "$JOB.service" -p ActiveState --value) == inactive || $(systemctl show "$JOB.service" -p ActiveState --value) == failed ]]
install -o root -g root -m 0644 "$B/original.py" "$F.restore"
mv -T "$F.restore" "$F"
echo "Previous helper restored. Application and journal unchanged."
ROLLBACK
chmod 700 "$B/rollback.sh"
systemctl stop "$JOB.timer"
applied=0
cleanup() {
  local rc=$?
  trap - EXIT
  if ((rc!=0 && applied==1)); then
    install -o root -g root -m 0644 "$B/original.py" "$F.restore"
    mv -T "$F.restore" "$F"
  fi
  systemctl start "$JOB.timer" || rc=1
  exit "$rc"
}
trap cleanup EXIT
[[ $(systemctl show "$JOB.service" -p ActiveState --value) == inactive || $(systemctl show "$JOB.service" -p ActiveState --value) == failed ]] || { echo "STOP: notification job is running"; exit 1; }
install -o root -g root -m 0644 "$B/new.py" "$F.new"
mv -T "$F.new" "$F"
applied=1
cmp -s "$B/new.py" "$F"
echo "TEST notifier replaced with reviewed source; no messages sent by this script."
echo "Rollback: bash $B/rollback.sh"
