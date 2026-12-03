#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
app=/opt/vpn4us-test
data=/var/lib/vpn4us-test/data
rev=069529506785bd779321486511847c90d6e46e48
units=(vpn4us-test-admin.service vpn4us-test-webhook.service vpn4us-test-bot.service)
[[ $EUID == 0 && $(hostname -s) == node1 ]]
exec 9>/run/vpn4us-test-release.lock
flock -n 9
for p in "$app" "$data"; do [[ -d "$p" && $(realpath "$p") == "$p" ]]; done
for u in "${units[@]}"; do
  [[ $(systemctl show "$u" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$u" -p WorkingDirectory --value) == "$app" ]]
  systemctl is-active --quiet "$u"
  p=$(systemctl show "$u" -p MainPID --value)
  [[ $p =~ ^[1-9][0-9]*$ ]]
  python3 - "$p" <<'PY'
import sys
from pathlib import Path
lines=Path("/proc/"+sys.argv[1]+"/status").read_text().splitlines()
for name in ("Uid","Gid","Groups"):
    values=next(line.split(":",1)[1].split() for line in lines if line.startswith(name+":"))
    if "0" in values:
        raise SystemExit("BLOCKED: test service has root UID or GID")
PY
done
prod=$(systemctl show x-ui.service -p MainPID --value)
lab=$(systemctl show vpn4us-test-panel.service -p MainPID --value)
[[ $prod =~ ^[1-9][0-9]*$ && $lab =~ ^[1-9][0-9]*$ && $prod != "$lab" ]]
B=$(mktemp -d /root/vpn4us-test-v22.XXXXXXXX)
echo "Backup: $B"
mkdir "$B/stage" "$B/original" "$B/test-data" "$B/migration"
git init -q "$B/repo"
git -C "$B/repo" -c credential.helper= fetch -q --depth=1 https://github.com/lestat258/vpn_bot.git "$rev"
[[ $(git -C "$B/repo" rev-parse FETCH_HEAD) == "$rev" ]]
git -C "$B/repo" archive "$rev" | tar -x --no-same-owner -C "$B/stage"
bash "$B/stage/deploy/v22_test_preflight.sh" | tee "$B/preflight.txt"
grep -Eq '^Panel version: v?3\.12\.0$' "$B/preflight.txt"
! grep -q '^BLOCKER:' "$B/preflight.txt"
cmp -s "$app/requirements.txt" "$B/stage/requirements.txt" || { echo "BLOCKED: dependency manifest differs"; exit 1; }
"$app/venv/bin/python" -m pip check
cat > "$B/source.py" <<'PY'
import errno,grp,hashlib,json,os,pwd,shutil,stat,sys,tempfile
from pathlib import Path
# Existing source modes may grant group write to GID 0. Permit that
# legacy layout only when no non-root account is a member of that group.
root_members=set(grp.getgrgid(0).gr_mem)
if any(p.pw_uid!=0 and (p.pw_gid==0 or p.pw_name in root_members) for p in pwd.getpwall()):
    raise SystemExit("BLOCKED: non-root account belongs to GID 0")
if any(pwd.getpwnam(name).pw_uid!=0 for name in root_members):
    raise SystemExit("BLOCKED: non-root supplementary member of GID 0")

B=Path(__file__).resolve().parent
app=Path("/opt/vpn4us-test")
stage=B/"stage"
original=B/"original"
manifest=B/"manifest.json"
def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()
def allowed(p):
    a=p.parts
    if not a or p.is_absolute() or any(x.startswith(".") for x in a) or len(a)>5:return False
    if len(a)==1:return p.suffix==".py" and not p.name.startswith(("test_","apply_","patch_"))
    if a[0] in ("services","admin_modules","handlers","keyboards","utils","middleware"):return p.suffix==".py"
    if a[0]=="templates":return p.suffix in (".html",".jinja2")
    if a[0]=="static":return p.suffix in (".css",".js",".png",".svg",".ico",".webp")
    return False
def safe(p,root):
    for q in (p,*p.parents):
        if q.is_symlink():raise ValueError("Symlink in source path")
        if q.exists():
            st=q.stat()
            if q==p and (not q.is_file() or st.st_nlink!=1):raise ValueError("Unsafe source")
            if q!=p and not q.is_dir():raise ValueError("Unsafe parent")
            if st.st_uid!=0 or st.st_gid!=0 or stat.S_IMODE(st.st_mode)&0o002:
                raise ValueError("Non-root ownership or world write: "+str(q))
            for attr in ("system.posix_acl_access","system.posix_acl_default"):
                try:
                    acl=os.getxattr(q,attr,follow_symlinks=False)
                except OSError as exc:
                    if exc.errno not in (errno.ENODATA,errno.ENOTSUP,errno.EOPNOTSUPP):
                        raise
                else:
                    if acl:raise ValueError("Extended ACL requires review: "+str(q))
        if q==root and root!=app:break
        if q==Path("/"):break
def put(src,dst,row):
    for parent in reversed(dst.parents):
        if parent==app or app not in parent.parents:
            continue
        if not parent.exists():
            parent.mkdir(mode=0o755)
            parent.chmod(0o755)
    safe(dst,app)
    fd,tmp=tempfile.mkstemp(prefix=".v22-",dir=dst.parent)
    try:
        with os.fdopen(fd,"wb") as w:
            w.write(src.read_bytes());w.flush()
            os.fchmod(w.fileno(),row["mode"]);os.fchown(w.fileno(),row["uid"],row["gid"])
            os.fsync(w.fileno())
        os.replace(tmp,dst)
    finally:
        Path(tmp).unlink(missing_ok=True)
def current(p):return digest(p) if p.exists() else None
action=sys.argv[1]
if action=="prepare":
    rows=[]
    for src in sorted(stage.rglob("*")):
        if not src.is_file():continue
        rel=src.relative_to(stage)
        if not allowed(rel):continue
        dst=app/rel
        safe(src,stage);safe(dst,app)
        old,new=current(dst),digest(src)
        if old==new:continue
        if old is not None:
            st=dst.stat()
            mode,uid,gid=stat.S_IMODE(st.st_mode),st.st_uid,st.st_gid
            if uid!=0 or gid!=0 or mode&0o002:raise ValueError("Unsafe source ownership: "+str(rel))
            backup=original/rel;backup.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(dst,backup)
        else:mode,uid,gid=0o644,0,0
        rows.append(dict(path=str(rel),old=old,new=new,mode=mode,uid=uid,gid=gid))
    manifest.write_text(json.dumps(rows,indent=2))
    print("Source changes:",len(rows))
elif action in ("apply","rollback"):
    rows=json.loads(manifest.read_text())
    for r in rows:
        rel=Path(r["path"])
        if not allowed(rel):raise ValueError("Invalid path")
        dst=app/rel;safe(dst,app)
        actual=current(dst)
        if actual not in ((r["old"],) if action=="apply" else (r["old"],r["new"])):
            raise ValueError("Source changed: "+str(rel))
        src=(stage if action=="apply" else original)/rel
        expected=r["new" if action=="apply" else "old"]
        safe(src,stage if action=="apply" else original)
        if expected is not None and current(src)!=expected:raise ValueError("Source checksum mismatch")
    for r in rows:
        rel=Path(r["path"]);dst=app/rel
        expected=r["new" if action=="apply" else "old"]
        if expected is None:dst.unlink(missing_ok=True)
        else:
            # Newly deployed files have group/world write removed. Rollback
            # restores exactly the original mode saved in the manifest.
            metadata={**r,"mode":r["mode"]&~0o022} if action=="apply" else r
            put((stage if action=="apply" else original)/rel,dst,metadata)
        if current(dst)!=expected:raise ValueError("Write not verified")
    print("Source "+action+": OK")
else:raise ValueError("Unknown action")
PY
python3 "$B/source.py" prepare
echo "=== OFFLINE TESTS ==="
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/test-data" VPN4US_PAYMENT_MODE=test PYTHONDONTWRITEBYTECODE=1 \
   "$app/venv/bin/python" -m unittest test_key_inventory test_manual_key_terms test_admin_form_navigation test_web_key_issue test_admin_key_edit test_admin_key_removal test_subscription_renewal test_expired_key_restore test_payment_fulfillment test_lifecycle_sync test_expired_key_archive test_orphan_key_removal test_missing_key_restore test_batch_key_recovery test_historical_attestation test_refund_recovery_guard test_bot_icons test_balance_screen test_promo_broadcast_menu test_menu_structure test_sync_admin test_ui_wiring test_navigation_route_order test_persistent_navigation test_callback_navigation test_promo_form_navigation test_deposit_form_navigation test_admin_balance_navigation test_renewal_checkout >"$B/tests.log" 2>&1 || { tail -n 25 "$B/tests.log"; exit 1; }
  tail -n 5 "$B/tests.log"
)
cat > "$B/check_db.py" <<'PY'
import sqlite3,sys
from pathlib import Path
from contextlib import closing
with closing(sqlite3.connect(Path(sys.argv[1]).as_uri()+"?mode=ro",uri=True)) as db:
    assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
    required={"manual_subscription_terms","admin_key_edits","expired_key_archives","lifecycle_sync_reports","lifecycle_sync_edits","expired_archive_history","expired_archive_reports","orphan_key_removals","active_key_snapshots","missing_key_restores","historical_key_attestations"}
    assert required<=set(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    assert not db.execute("SELECT 1 FROM settings WHERE key IN ('lifecycle_repair_enabled','expired_archive_enabled') AND value='true'").fetchone()
    count=db.execute("SELECT count(*) FROM subscriptions").fetchone()[0]
    assert count==int(sys.argv[2])
    print("V22 DB: OK; subscriptions:",count)
PY
cat > "$B/rollback.sh" <<'ROLLBACK'
#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID == 0 && $(hostname -s) == node1 ]]
B=$(dirname "$(readlink -f "$0")")
units=(vpn4us-test-admin.service vpn4us-test-webhook.service vpn4us-test-bot.service)
if [[ ${1:-} != --automatic ]]; then
  exec 9>/run/vpn4us-test-release.lock
  flock -n 9
fi
for u in "${units[@]}"; do
  [[ $(systemctl show "$u" -p User --value) == vpn4us-test ]]
  [[ $(systemctl show "$u" -p WorkingDirectory --value) == /opt/vpn4us-test ]]
done
systemctl stop "${units[@]}"
python3 "$B/source.py" rollback
systemctl start "${units[@]}"
for u in "${units[@]}"; do systemctl is-active "$u"; done
echo "=== SOURCE ROLLBACK COMPLETE; DB PRESERVED ==="
ROLLBACK
chmod 700 "$B/rollback.sh"
stopped=0;changed=0;migrated=0;activated=0
cleanup() {
  rc=$?
  trap - EXIT INT TERM
  if (( rc!=0 && stopped )); then
    echo "Installation interrupted. Backup: $B" >&2
    if (( changed )); then
      if (( migrated && !activated )); then
        systemctl stop "${units[@]}" || exit 1
        cp -a "$data/data.db" "$B/failed-db" || exit 1
        rm -f "$data/data.db-wal" "$data/data.db-shm" "$data/data.db-journal"
        install -o vpn4us-test -g vpn4us-test -m 0600 "$B/data.db" "$data/data.db.restore"
        mv -f "$data/data.db.restore" "$data/data.db"
      fi
      bash "$B/rollback.sh" --automatic || { echo "ROLLBACK FAILED: $B" >&2; exit 1; }
    else
      systemctl start "${units[@]}" || exit 1
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
echo "=== STOP TEST SERVICES AND SNAPSHOT ==="
stopped=1
systemctl stop "${units[@]}"
for u in "${units[@]}"; do [[ $(systemctl show "$u" -p MainPID --value) == 0 ]]; done
[[ -f "$data/data.db" && ! -L "$data/data.db" && $(stat -c %h "$data/data.db") == 1 ]]
count=$(python3 - "$data/data.db" "$B/data.db" <<'PY'
import sqlite3,sys
from pathlib import Path
from contextlib import closing
with closing(sqlite3.connect(Path(sys.argv[1]).as_uri()+"?mode=ro",uri=True)) as src,closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
    assert dst.execute("PRAGMA integrity_check").fetchone()==("ok",)
    print(dst.execute("SELECT count(*) FROM subscriptions").fetchone()[0])
PY
)
echo "DB snapshot: OK; subscriptions: $count"
# Preserve the separate navigation registry; V22 UI upgrades never erase it.
if [[ -f "$data/navigation.db" ]]; then
    [[ ! -L "$data/navigation.db" && $(stat -c %h "$data/navigation.db") == 1 ]]
    python3 - "$data/navigation.db" "$B/navigation.db" <<'PY'
import sqlite3,sys
from pathlib import Path
from contextlib import closing
with closing(sqlite3.connect(Path(sys.argv[1]).as_uri()+"?mode=ro",uri=True)) as src,closing(sqlite3.connect(sys.argv[2])) as dst:
    src.backup(dst)
    assert dst.execute("PRAGMA integrity_check").fetchone()==("ok",)
print("Navigation DB snapshot: OK")
PY
fi
cp "$B/data.db" "$B/migration/data.db"
(
  cd "$B/stage"
  unshare --net -- env -i PATH=/usr/bin:/bin HOME="$B" VPN4US_DATA_DIR="$B/migration" VPN4US_PAYMENT_MODE=test PYTHONDONTWRITEBYTECODE=1 \
   "$app/venv/bin/python" -c 'from database import init_db; assert init_db()' >"$B/migration.log" 2>&1
)
python3 "$B/check_db.py" "$B/migration/data.db" "$count"
echo "=== APPLY TEST V22 ==="
changed=1
python3 "$B/source.py" apply
migrated=1
(
  cd "$app"
  unshare --net -- runuser -u vpn4us-test -- env -i PATH=/usr/bin:/bin HOME=/tmp VPN4US_DATA_DIR="$data" VPN4US_PAYMENT_MODE=test PYTHONDONTWRITEBYTECODE=1 \
   "$app/venv/bin/python" -c 'from database import init_db; assert init_db()' >"$B/actual-migration.log" 2>&1
)
python3 "$B/check_db.py" "$data/data.db" "$count"
# Once services can accept new events, rollback source only, not the database.
activated=1
systemctl start vpn4us-test-admin.service
for port in 18000 18081; do
  if [[ $port == 18081 ]]; then systemctl start vpn4us-test-webhook.service; fi
  ready=0
  for i in {1..20}; do
    if curl --noproxy '*' -fs --max-time 2 "http://127.0.0.1:$port/health" >/dev/null; then ready=1;break;fi
    sleep 1
  done
  (( ready ))
done
systemctl start vpn4us-test-bot.service
sleep 3
for u in "${units[@]}"; do systemctl is-active "$u"; done
[[ $(systemctl show x-ui.service -p MainPID --value) == "$prod" ]]
[[ $(systemctl show vpn4us-test-panel.service -p MainPID --value) == "$lab" ]]
echo "Production and lab panel PIDs unchanged"
echo "Installed source: $rev"
echo "Rollback: bash $B/rollback.sh"
echo "=== TEST V22 INSTALLED ==="
