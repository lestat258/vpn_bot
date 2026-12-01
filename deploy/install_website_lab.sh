#!/usr/bin/env bash
# Initial installation ONLY on node1. Does not update the bot or panel.
set -Eeuo pipefail
umask 077
[[ $EUID == 0 && $(hostname -s) == node1 ]]
APP=/opt/vpn4us-web-lab
DATA=/var/lib/vpn4us-test/data
STATE=$DATA/web-lab
CONF=/etc/vpn4us-web-lab
UNIT=vpn4us-test-web-lab.service
UNITFILE=/etc/systemd/system/$UNIT
SITE=/etc/nginx/sites-enabled/vpn4us-test-bot-test.conf
PY=/opt/vpn4us-test/venv/bin/python
REV=ac31736eee63b0785a8fc13005fef35a84f60d71
EXPECTED=bbea7e6707764190055bef50e4e60a1887f18bc1abcd9a72d0b7dcd4078c9683

echo '=== WEB LAB V2.2 PREFLIGHT ==='
for p in "$APP" "$STATE" "$CONF" "$UNITFILE"; do
  [[ ! -e $p && ! -L $p ]] || { echo "Already exists: $p; stop for review"; exit 1; }
done
[[ -d $DATA && ! -L $DATA && -f $DATA/data.db && ! -L $DATA/data.db ]]
[[ -f $SITE && ! -L $SITE && $(stat -c %u "$SITE") == 0 ]]
[[ $(cat /var/lib/vpn4us-updater/installed-revision) == 60a18c8de370cbf3d2a39306a0221aec5a981335 ]]
[[ $(systemctl show vpn4us-test-panel.service -p WorkingDirectory --value) == /opt/vpn4us-test-panel ]]
for s in vpn4us-test-panel vpn4us-test-admin vpn4us-test-webhook vpn4us-test-bot nginx; do systemctl is-active --quiet "$s.service"; done
[[ -z $(ss -H -ltn '( sport = :18082 )') ]]
nginx -t -q
read -r -p 'Enter the SAME allowed email as in smtp-test.json: ' EMAIL </dev/tty
[[ -n $EMAIL ]]
TMP=$(mktemp -d)
BACKUP=''
NEW_SERVICE=0
ROUTE_CHANGED=0
cleanup() {
  rc=$?
  trap - EXIT
  if (( rc != 0 )); then
    if (( ROUTE_CHANGED )); then
      cp -a -- "$BACKUP" "$SITE"
      nginx -t -q && systemctl reload nginx || true
    fi
    if (( NEW_SERVICE )); then
      systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
    fi
    echo 'Installation stopped. Do not retry blindly; send the error output without credentials.' >&2
  fi
  rm -rf -- "$TMP"
  exit "$rc"
}
trap cleanup EXIT
curl -fsS --proto '=https' --tlsv1.2 --max-time 30 \
  "https://raw.githubusercontent.com/lestat258/vpn_bot/$REV/deploy/website_lab_api.py" -o "$TMP/website_lab_api.py"
printf '%s  %s\n' "$EXPECTED" "$TMP/website_lab_api.py" | sha256sum -c -
"$PY" - "$TMP/website_lab_api.py" <<'PYTHON'
import sys
from pathlib import Path
import aiohttp, requests
p=Path(sys.argv[1]);compile(p.read_bytes(),str(p),'exec')
PYTHON
printf '%s' "$EMAIL" | python3 -c 'import sys,re; e=sys.stdin.read().strip().lower(); assert 3<=len(e)<=254 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",e),"Invalid email"'
install -d -o root -g root -m 755 "$APP"
install -d -o root -g root -m 700 "$CONF"
install -d -o vpn4us-test -g "$(id -gn vpn4us-test)" -m 700 "$STATE"
install -o root -g root -m 644 "$TMP/website_lab_api.py" "$APP/website_lab_api.py"
printf '%s' "$EMAIL" | python3 -c 'import sys,hashlib,secrets,json; e=sys.stdin.read().strip().lower(); p=sys.argv[1]; f=open(p,"x"); json.dump({"secret":secrets.token_hex(32),"recipient_sha256":hashlib.sha256(e.encode()).hexdigest()},f); f.close()' "$CONF/web-lab.json"
chmod 600 "$CONF/web-lab.json"
cat > "$UNITFILE" <<'UNITFILE'
[Unit]
Description=VPN4US isolated website lab API
After=network.target vpn4us-test-panel.service
Requires=vpn4us-test-panel.service
[Service]
Type=simple
User=vpn4us-test
WorkingDirectory=/opt/vpn4us-web-lab
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us-test/data
Environment=VPN4US_PAYMENT_MODE=test
Environment=PYTHONPATH=/opt/vpn4us-test
Environment=PYTHONDONTWRITEBYTECODE=1
LoadCredential=web-lab.json:/etc/vpn4us-web-lab/web-lab.json
ExecStart=/opt/vpn4us-test/venv/bin/python /opt/vpn4us-web-lab/website_lab_api.py
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ReadWritePaths=/var/lib/vpn4us-test/data/web-lab
InaccessiblePaths=-/etc/x-ui -/usr/local/x-ui -/opt/vpn4us -/var/lib/vpn4us
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
IPAddressDeny=any
IPAddressAllow=localhost
[Install]
WantedBy=multi-user.target
UNITFILE
chmod 644 "$UNITFILE"
systemctl daemon-reload
NEW_SERVICE=1
systemctl start "$UNIT"
for i in {1..10}; do curl -fsS --max-time 2 http://127.0.0.1:18082/health > /dev/null && break; sleep 1; done
curl -fsS --max-time 5 http://127.0.0.1:18082/health; echo
printf '%s' "$EMAIL" | python3 -c '
import sys,json,time,secrets,hashlib,hmac,urllib.request,urllib.error
from pathlib import Path
c=json.loads(Path(sys.argv[1]).read_text()); email=sys.stdin.read().strip().lower()
raw=json.dumps({"email":email,"operation":"probe"},separators=(",",":")).encode()
stamp=str(int(time.time())); nonce=secrets.token_hex(16)
sig=hmac.new(bytes.fromhex(c["secret"]),stamp.encode()+b"\n"+nonce.encode()+b"\n"+raw,hashlib.sha256).hexdigest()
url="http://127.0.0.1:18082/web-trial-v22/issue"
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    opener.open(urllib.request.Request(url,data=raw,headers={"Content-Type":"application/json"}),timeout=10)
except urllib.error.HTTPError as e:
    assert e.code==403,"Unsigned request not rejected"
else:
    raise SystemExit("Unsigned request accepted")
headers={"Content-Type":"application/json","X-VPN4US-Time":stamp,"X-VPN4US-Nonce":nonce,"X-VPN4US-Signature":sig}
with opener.open(urllib.request.Request(url,data=raw,headers=headers),timeout=15) as r:
    assert json.load(r)=={"success":True,"lab":True,"inbound":1,"mode":"test"},"Unexpected lab probe"
print("Unsigned request: rejected; signed lab probe: OK")
' "$CONF/web-lab.json"
unset EMAIL
BACKUP_DIR=$(mktemp -d /root/vpn4us-web-v22-nginx.XXXXXX)
BACKUP=$BACKUP_DIR/site.conf
cp -a -- "$SITE" "$BACKUP"
ROUTE_CHANGED=1
python3 - "$SITE" <<'PYTHON'
import os,sys,stat,tempfile
from pathlib import Path
p=Path(sys.argv[1]); s=p.lstat(); raw=p.read_text()
anchor='    location = /webhook/ { proxy_pass http://127.0.0.1:18081; }'
if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022 or raw.count(anchor)!=1 or 'server_name bot-test.vpn4us.ru;' not in raw or 'proxy_pass http://127.0.0.1:18000;' not in raw or '/web-trial-v22/' in raw:
    raise SystemExit('Unexpected test nginx configuration')
route='''    location = /web-trial-v22/issue {
        client_max_body_size 1k;
        proxy_connect_timeout 3s;
        proxy_read_timeout 45s;
        proxy_pass http://127.0.0.1:18082;
        access_log off;
    }'''
fd,tmp=tempfile.mkstemp(prefix='.vpn4us-web-',dir=p.parent)
try:
    with os.fdopen(fd,'w') as f:
        os.fchmod(f.fileno(),stat.S_IMODE(s.st_mode));os.fchown(f.fileno(),s.st_uid,s.st_gid)
        f.write(raw.replace(anchor,anchor+'\n'+route,1))
    os.replace(tmp,p)
finally:
    Path(tmp).unlink(missing_ok=True)
PYTHON
nginx -t -q
systemctl reload nginx
systemctl enable "$UNIT"
echo "Nginx backup: $BACKUP"
echo '=== WEB LAB V2.2 API READY ==='
for s in vpn4us-test-web-lab vpn4us-test-admin vpn4us-test-webhook vpn4us-test-bot; do echo -n "$s: "; systemctl is-active "$s.service"; done
echo 'No trial has been issued. Credential remains in root-only configuration.'
