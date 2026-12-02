#!/usr/bin/env bash
# Upgrade only the isolated node1 panel. Never invoke the upstream installer.
set -Eeuo pipefail
umask 077
app=/opt/vpn4us-test-panel
state=/var/lib/vpn4us-test-panel
botapp=/opt/vpn4us-test
data=/var/lib/vpn4us-test/data
panel=vpn4us-test-panel.service
units=(vpn4us-test-bot.service vpn4us-test-webhook.service vpn4us-test-admin.service)
fail() { echo "BLOCKED: $*" >&2; exit 1; }
[[ $EUID == 0 && $(hostname -s) == node1 && $(uname -m) == x86_64 ]] || fail "Expected root on amd64 node1"
exec 9>/run/vpn4us-test-panel-upgrade.lock
flock -n 9 || fail "Another test panel upgrade is running"
[[ $(systemctl show "$panel" -p User --value) == vpn4us-test-panel ]]
[[ $(systemctl show "$panel" -p WorkingDirectory --value) == "$app" ]]
[[ $(systemctl show "$panel" -p PrivateNetwork --value) == yes ]]
systemctl is-active --quiet "$panel"
pid=$(systemctl show "$panel" -p MainPID --value)
[[ $pid =~ ^[1-9][0-9]*$ && $(readlink -f "/proc/$pid/exe") == "$app/x-ui" ]] || fail "Unexpected test panel binary"
for path in "$app" "$state" "$app/bin" "$state/db" "$botapp" "$data"; do
    [[ -d "$path" && ! -L "$path" && $(realpath "$path") == "$path" ]] || fail "Unexpected directory: $path"
done
for path in "$app" "$state"; do
    [[ -z $(find "$path" -type l -print -quit) ]] || fail "Symlink in test panel directory"
    [[ -z $(find "$path" -type f -links +1 -print -quit) ]] || fail "Hard link in test panel directory"
done
python3 - "$pid" <<'PY'
import sys
from pathlib import Path
env=dict(x.split(b"=",1) for x in Path("/proc/"+sys.argv[1]+"/environ").read_bytes().split(b"\0") if b"=" in x)
# Both 3.11.0 and 3.12.0 default to SQLite when XUI_DB_TYPE is unset.
# Accept only that documented default or explicit sqlite, never a DSN.
if env.get(b"XUI_DB_TYPE",b"").strip().lower() not in (b"",b"sqlite") or env.get(b"XUI_DB_DSN",b"").strip():
    raise SystemExit("BLOCKED: unexpected DB backend or DSN")
expected={b"XUI_DB_FOLDER":b"/var/lib/vpn4us-test-panel/db",
          b"XUI_BIN_FOLDER":b"/opt/vpn4us-test-panel/bin",b"XUI_LOG_FOLDER":b"/var/lib/vpn4us-test-panel/log",
          b"XUI_ENABLE_FAIL2BAN":b"false"}
for k,v in expected.items():
    if env.get(k)!=v:
        raise SystemExit("BLOCKED: unexpected test panel environment: "+k.decode())
# Prove the running process actually holds the isolated SQLite file, and
# that no SQLite file outside the lab DB directory is open.
import os
root=Path("/var/lib/vpn4us-test-panel/db").resolve(strict=True)
opened=set()
for fd in Path("/proc/"+sys.argv[1]+"/fd").iterdir():
    try:
        name=os.readlink(fd)
    except FileNotFoundError:
        continue
    if not name.startswith("/"):
        continue
    if name.endswith(" (deleted)"):
        name=name.removesuffix(" (deleted)")
        if name.endswith((".db",".db-wal",".db-shm")):
            raise SystemExit("BLOCKED: deleted SQLite file still open")
    if name.endswith((".db",".db-wal",".db-shm")):
        path=Path(name).resolve(strict=True)
        if path.parent!=root:
            raise SystemExit("BLOCKED: SQLite file outside isolated DB folder")
        opened.add(path)
if not any(p.name=="x-ui.db" for p in opened):
    raise SystemExit("BLOCKED: isolated x-ui.db not confirmed among open files")
print("DB backend: SQLite; isolated x-ui.db confirmed")
PY
for unit in "${units[@]}"; do
    [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
    [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$botapp" ]]
    systemctl is-active --quiet "$unit"
    p=$(systemctl show "$unit" -p MainPID --value)
    python3 - "$p" <<'PY'
import sys
from pathlib import Path
env=dict(x.split(b"=",1) for x in Path("/proc/"+sys.argv[1]+"/environ").read_bytes().split(b"\0") if b"=" in x)
assert env.get(b"VPN4US_DATA_DIR")==b"/var/lib/vpn4us-test/data", "Unexpected DB"
assert env.get(b"VPN4US_PAYMENT_MODE")==b"test", "Unexpected payment mode"
assert all(env.get(k,b"0")!=b"1" for k in (b"VPN4US_LIFECYCLE_REPAIR_ACTIVATED",b"VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED")), "Mutation gate active"
PY
done
prod_pid=$(systemctl show x-ui.service -p MainPID --value)
[[ $prod_pid =~ ^[1-9][0-9]*$ && $prod_pid != "$pid" ]]
systemctl is-active --quiet x-ui.service

probe() {
    (cd "$botapp"; runuser -u vpn4us-test -- env VPN4US_DATA_DIR="$data" VPN4US_PAYMENT_MODE=test PYTHONDONTWRITEBYTECODE=1 "$botapp/venv/bin/python" - "$1" <<'PY'
import logging,sqlite3,sys
from contextlib import closing
logging.disable(logging.CRITICAL)
def safe_error(kind,error,traceback):
    print("Panel check failed: "+kind.__name__,file=sys.stderr)
sys.excepthook=safe_error
from encryption import decrypt
import requests
with closing(sqlite3.connect("file:/var/lib/vpn4us-test/data/data.db?mode=ro",uri=True)) as db:
    rows=db.execute("SELECT url,api_token,is_active FROM servers").fetchall()
    assert len(rows)==1 and rows[0][0].rstrip("/")=="http://127.0.0.1:18253/vpn4us-lab" and rows[0][2]==1
    assert not db.execute("SELECT 1 FROM settings WHERE key IN ('lifecycle_repair_enabled','expired_archive_enabled') AND value='true'").fetchone()
    token=decrypt(rows[0][1])
with requests.Session() as s:
    s.trust_env=False
    s.headers["Authorization"]="Bearer "+token
    def get(endpoint):
        r=s.get(rows[0][0].rstrip("/")+endpoint,timeout=5,allow_redirects=False)
        assert r.status_code==200 and r.json().get("success") is True
        return r.json()["obj"]
    version=get("/panel/api/server/status").get("panelVersion")
    assert version in (sys.argv[1],"v"+sys.argv[1])
    inbounds=get("/panel/api/inbounds/list")
    assert isinstance(inbounds,list) and len(inbounds)==1
    row=inbounds[0]
    assert row["listen"]=="127.0.0.1" and row["port"]==18444 and row["protocol"]=="vless"
    print("Isolated panel API: "+sys.argv[1]+" OK")
PY
    )
}
probe 3.11.0
backup=$(mktemp -d /root/vpn4us-test-panel-v312.XXXXXXXX)
stage=$(mktemp -d /opt/.vpn4us-test-panel-stage.XXXXXXXX)
echo "Backup directory: $backup"
stopped=0
changed=0
complete=0
cleanup() {
    rc=$?
    trap - EXIT INT TERM
    if (( rc != 0 && stopped )); then
        echo "Update failed; restoring isolated services." >&2
        if (( changed )); then
            systemctl stop "${units[@]}" "$panel" || { echo "ROLLBACK BLOCKED: stop failed" >&2; exit 1; }
            # Retain failed version for diagnosis; never touch production paths.
            mv "$app" "$app.failed.$(basename "$backup")" &&
            mv "$state" "$state.failed.$(basename "$backup")" &&
            cp -a "$backup/app" "$app" &&
            cp -a "$backup/state" "$state" || { echo "ROLLBACK FAILED: $backup" >&2; exit 1; }
        fi
        systemctl start "$panel" || { echo "ROLLBACK PANEL START FAILED: $backup" >&2; exit 1; }
        systemctl start "${units[@]}" || { echo "ROLLBACK BOT START FAILED: $backup" >&2; exit 1; }
        echo "Rollback services started; verify 3.11.0 with preflight." >&2
    fi
    rm -rf -- "$stage"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
curl -fL --retry 3 --connect-timeout 15 --max-time 600 \
    https://github.com/MHSanaei/3x-ui/releases/download/v3.12.0/x-ui-linux-amd64.tar.gz \
    -o "$stage/release.tar.gz"
echo "1ec662ba9339c97e827e8f6ddf6f3487421203dc95151bb587f68399416bafd2  $stage/release.tar.gz" | sha256sum -c -
mkdir "$stage/unpack"
tar -xzf "$stage/release.tar.gz" --no-same-owner -C "$stage/unpack"
[[ -f "$stage/unpack/x-ui/x-ui" && -f "$stage/unpack/x-ui/bin/xray-linux-amd64" ]]
[[ -z $(find "$stage/unpack/x-ui" -type l -print -quit) ]]
# Stop only test components. Preserve the SQLite DB and WAL together.
stopped=1
systemctl stop "${units[@]}" "$panel"
for unit in "${units[@]}" "$panel"; do
    [[ $(systemctl show "$unit" -p MainPID --value) == 0 ]] || fail "Test process still running"
done
cp -a "$app" "$backup/app"
cp -a "$state" "$backup/state"
sync
echo "Test panel backup: complete"
changed=1
# Copy new binary and vendor assets into the isolated installation.
# Existing runtime config and custom files not in the archive remain in place.
install -o "$(stat -c %u "$app/x-ui")" -g "$(stat -c %g "$app/x-ui")" -m 0755 \
    "$stage/unpack/x-ui/x-ui" "$app/x-ui.new"
mv -f "$app/x-ui.new" "$app/x-ui"
bin_uid=$(stat -c %u "$app/bin")
bin_gid=$(stat -c %g "$app/bin")
bin_mode=$(stat -c %a "$app/bin")
cp -a "$stage/unpack/x-ui/bin/." "$app/bin/"
chown "$bin_uid:$bin_gid" "$app/bin"
chmod "$bin_mode" "$app/bin"
chmod +x "$app/bin/xray-linux-amd64"
systemctl start "$panel"
ready=0
for attempt in {1..20}; do
    if probe 3.12.0; then ready=1; break; fi
    sleep 2
done
(( ready )) || fail "New test panel failed API health"
[[ $(systemctl show x-ui.service -p MainPID --value) == "$prod_pid" ]] || fail "Production PID changed; investigate"
# Restart test bot only once the isolated panel is verified.
systemctl start "${units[@]}"
for unit in "${units[@]}" "$panel"; do
    systemctl is-active --quiet "$unit"
    printf '%s: active\n' "$unit"
done
echo "Production x-ui PID unchanged"
echo "Rollback backup (panel files and data): $backup"
echo "=== TEST PANEL 3.12.0 UPGRADE COMPLETE ==="
