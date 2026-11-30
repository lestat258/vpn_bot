#!/usr/bin/env bash
# Read-only with respect to live app, database, systemd and updater state.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $(hostname -s) == panel2 ]]
REPO=/root/vpn4us-setup
ENGINE=f8bf8ca9614b3971862bdcca661e324103c1b2e0
BASE=3af39f8ac2e6da41e4db51c51a6ad76fc2d775a2
TARGET=833bfe34f1aac1d2ae6f222419ac545fd09441dc
BUNDLE=c1be89b215763e85533972e3afe164d5650dbe15
[[ $(git -C "$REPO" remote get-url origin) =~ ^https://github\.com/lestat258/vpn_bot(\.git)?$ ]]
git -C "$REPO" fetch --no-tags origin "$ENGINE" "$BASE" "$TARGET" "$BUNDLE"
[[ $(git -C "$REPO" ls-remote --refs origin refs/heads/releases/stable | cut -f1) == "$TARGET" ]]
[[ $(git -C "$REPO" ls-remote --refs origin refs/heads/packages/stable | cut -f1) == "$BUNDLE" ]]
T=$(mktemp -d /root/vpn4us-stable-preflight.XXXXXXXX)
trap 'rm -rf -- "$T"' EXIT
mkdir "$T/engine"
git -C "$REPO" archive "$ENGINE" | tar -x --no-same-owner -C "$T/engine"
git -C "$REPO" show "$BUNDLE:release-bundle.json" > "$T/bundle.json"
cat > "$T/stable-public.pem" <<'KEY'
-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAKTqDuWQQ5am/MtSGv2O+cRfyJuvzfHx2pw+Py927pzo=
-----END PUBLIC KEY-----
KEY
cd "$T/engine"
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$T" "$BASE" "$TARGET" <<'PY'
import os,stat,sys
from pathlib import Path
from release_panel2 import APP,DATA,STATE,StableServices,require_host
from release_manifest import verify
from release_bundle import unpack
import release_transaction as tx
t=Path(sys.argv[1]); base,target=sys.argv[2:]
require_host()
StableServices().preflight()
print("Production identity, triggers and HTTP health: OK",flush=True)
package=t/"package"
unpack((t/"bundle.json").read_bytes(),package)
manifest,changes=verify(package,t/"stable-public.pem",APP,channel="stable",installed=base,candidate=target)
print("Signed package and all installed base hashes: OK",flush=True)
print("Payload files:",len(changes))
bad=set()
for path,_,new in changes:
    if path.endswith(".py"):
        compile(new,path,"exec")
    p=APP/path
    for d in (APP,*[q for q in p.parents if APP in q.parents]):
        try: tx.trusted_directory(d)
        except (OSError,ValueError): bad.add(d)
    if p.exists() or p.is_symlink():
        try: tx.metadata(p)
        except (OSError,ValueError): bad.add(p)
    cache=p.parent/"__pycache__"
    if path.endswith(".py") and (cache.exists() or cache.is_symlink()):
        try: tx.trusted_directory(cache)
        except (OSError,ValueError): bad.add(cache)
for p in sorted(bad):
    s=p.lstat()
    print("UNTRUSTED:",oct(stat.S_IMODE(s.st_mode)),s.st_uid,s.st_gid,s.st_nlink,str(p))
for p in (STATE,Path("/usr/local/lib/vpn4us-updater"),Path("/run/vpn4us-updater")):
    print("UPDATER PATH:",str(p),"EXISTS" if p.exists() or p.is_symlink() else "ABSENT")
if bad:
    raise SystemExit("STOP: source permissions need review; no live changes")
print("Source permissions and compilation: OK")
PY
echo "=== STABLE PREFLIGHT PASSED; NO LIVE CHANGES ==="
