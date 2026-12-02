#!/usr/bin/env bash
# Read-only host/DB/API checks; no changes to VPN clients or systemd.
set -euo pipefail
umask 077
[[ $EUID == 0 && $(hostname -s) == node1 ]] || { echo "Run on node1 as root"; exit 1; }
app=/opt/vpn4us-test
data=/var/lib/vpn4us-test/data
for unit in vpn4us-test-admin.service vpn4us-test-bot.service vpn4us-test-webhook.service; do
    [[ $(systemctl show "$unit" -p User --value) == vpn4us-test ]]
    [[ $(systemctl show "$unit" -p WorkingDirectory --value) == "$app" ]]
    systemctl is-active --quiet "$unit"
    printf '%s: active\n' "$unit"
    pid=$(systemctl show "$unit" -p MainPID --value)
    [[ $pid =~ ^[1-9][0-9]*$ ]]
    python3 - "$pid" <<'PY'
import sys
from pathlib import Path
values=dict(item.split(b"=",1) for item in Path("/proc/"+sys.argv[1]+"/environ").read_bytes().split(b"\0") if b"=" in item)
assert values.get(b"VPN4US_DATA_DIR")==b"/var/lib/vpn4us-test/data", "Unexpected service database"
assert values.get(b"VPN4US_PAYMENT_MODE")==b"test", "Unexpected payment mode"
for key in (b"VPN4US_LIFECYCLE_REPAIR_ACTIVATED",b"VPN4US_LIFECYCLE_ARCHIVE_ACTIVATED",b"VPN4US_ORPHAN_REMOVE_ACTIVATED",b"VPN4US_MISSING_RESTORE_ACTIVATED"):
    assert values.get(key,b"0")!=b"1", "Mutation gate active"
PY
done
panel=vpn4us-test-panel.service
[[ $(systemctl show "$panel" -p User --value) == vpn4us-test-panel ]]
[[ $(systemctl show "$panel" -p WorkingDirectory --value) == /opt/vpn4us-test-panel ]]
[[ $(systemctl show "$panel" -p PrivateNetwork --value) == yes ]]
systemctl is-active --quiet "$panel"
echo "Isolated panel service: active, private network"
cd "$app"
runuser -u vpn4us-test -- env VPN4US_DATA_DIR="$data" VPN4US_PAYMENT_MODE=test PYTHONDONTWRITEBYTECODE=1 "$app/venv/bin/python" - <<'PY'
import logging,sqlite3,sys
# Do not emit exception details from HTTP clients: a Telegram URL contains a token.
def safe_error(kind, error, traceback):
    if kind is AssertionError:
        print("BLOCKED: "+str(error),file=sys.stderr)
    else:
        print("BLOCKED: "+kind.__name__,file=sys.stderr)
sys.excepthook=safe_error
from contextlib import closing
from runtime_config import DB_PATH
from encryption import decrypt
import requests
logging.disable(logging.CRITICAL)
assert DB_PATH=="/var/lib/vpn4us-test/data/data.db"
with closing(sqlite3.connect("file:"+DB_PATH+"?mode=ro",uri=True)) as db:
    assert db.execute("PRAGMA quick_check").fetchone()==("ok",), "DB integrity"
    servers=db.execute("SELECT id,url,api_token,is_active FROM servers").fetchall()
    assert len(servers)==1 and servers[0][1].rstrip("/")=="http://127.0.0.1:18253/vpn4us-lab" and servers[0][3]==1, "Unexpected panel configuration"
    settings=dict(db.execute("SELECT key,value FROM settings WHERE key IN ('lifecycle_repair_enabled','expired_archive_enabled','bot_token')"))
    assert not any(settings.get(k)=="true" for k in ("lifecycle_repair_enabled","expired_archive_enabled")), "DB mutation gate enabled"
    print("Test database: OK; subscriptions:",db.execute("SELECT count(*) FROM subscriptions").fetchone()[0])
    token=decrypt(servers[0][2])
    bot_token=decrypt(settings["bot_token"])
with requests.Session() as session:
    session.trust_env=False
    me=session.get("https://api.telegram.org/bot"+bot_token+"/getMe",timeout=10,allow_redirects=False)
    assert me.status_code==200 and me.json().get("result",{}).get("username","").casefold()=="lestat258_bot", "Unexpected Telegram bot"
    print("Telegram: test identity confirmed")
    session.headers["Authorization"]="Bearer "+token
    for endpoint in ("/panel/api/server/status","/panel/api/inbounds/list"):
        response=session.get(servers[0][1].rstrip("/")+endpoint,timeout=8,allow_redirects=False)
        assert response.status_code==200 and response.json().get("success") is True, "Lab API unavailable"
        obj=response.json()["obj"]
        if endpoint.endswith("/status"):
            version=obj.get("panelVersion")
            print("Panel version:",version if version in ("3.11.0","v3.11.0","3.12.0","v3.12.0") else "unconfirmed")
            if version not in ("3.12.0","v3.12.0"):
                print("BLOCKER: V22 mutating lifecycle tests require 3.12.0")
        else:
            assert isinstance(obj,list) and len(obj)==1, "Unexpected lab inbound count"
            row=obj[0]
            assert row.get("protocol")=="vless" and row.get("listen")=="127.0.0.1" and row.get("port")==18444, "Unexpected lab inbound"
            print("Lab inbound:",row["id"],"loopback VLESS")
print("=== TEST PREFLIGHT COMPLETE (READ ONLY) ===")
PY
