"""Root-operated setup for the passive observer on node1 TEST only.

Only the exact lab subscription location is modified. Existing upstream,
TLS, other locations and services remain untouched. Back up before changing
nginx and roll back on failed validation/reload. Never write production DB.
"""
import argparse
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

SITE=Path("/etc/nginx/sites-enabled/vpn4us-test-bot-test.conf")
MAP=Path("/etc/nginx/conf.d/vpn4us-test-hwid-observer.conf")
UNIT=Path("/etc/systemd/system/vpn4us-test-hwid-observer.service")
SERVICE=UNIT.name
APP=Path("/opt/vpn4us-test")
SOCKET=Path("/run/vpn4us-test-hwid/events.sock")
OLD="    location ^~ /vpn4us-lab-sub/ { proxy_pass http://127.0.0.1:18296; }"
NEW="""    location ^~ /vpn4us-lab-sub/ {
        proxy_pass http://127.0.0.1:18296;
        access_log syslog:server=unix:/run/vpn4us-test-hwid/events.sock,facility=local7,tag=vpn4us_hwid_test,nohostname vpn4us_test_hwid_event if=$vpn4us_test_hwid_denial;
    }"""
MAP_TEXT="""# TEST-only upstream denial telemetry. No request headers or query strings.
map "$upstream_status:$upstream_http_x_hwid_active:$upstream_http_x_hwid_max_devices_reached:$upstream_http_x_hwid_blocked:$upstream_http_x_hwid_not_supported" $vpn4us_test_hwid_denial {
    default 0;
    "~^404:true:true:(?:false|-|):(?:false|-|)$" 1;
}
log_format vpn4us_test_hwid_event escape=json
    '{"uri":"$uri","status":"$upstream_status","active":"$upstream_http_x_hwid_active","max":"$upstream_http_x_hwid_max_devices_reached","blocked":"$upstream_http_x_hwid_blocked","unsupported":"$upstream_http_x_hwid_not_supported"}';
"""
UNIT_TEXT="""[Unit]
Description=VPN4US TEST passive HWID rejection observer
After=network.target
[Service]
Type=simple
User=vpn4us-test
Group=www-data
WorkingDirectory=/opt/vpn4us-test
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us-test/data
Environment=VPN4US_PAYMENT_MODE=test
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
RuntimeDirectory=vpn4us-test-hwid
RuntimeDirectoryMode=0750
UMask=0077
ExecStart=/opt/vpn4us-test/venv/bin/python /opt/vpn4us-test/lab_hwid_observer.py
Restart=on-failure
RestartSec=3s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/vpn4us-test/data /run/vpn4us-test-hwid
RestrictAddressFamilies=AF_UNIX
[Install]
WantedBy=multi-user.target
"""


def run(*args,check=True):
    return subprocess.run(args,check=check,timeout=25,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode


def secure_file(path):
    item=path.lstat()
    if not stat.S_ISREG(item.st_mode) or item.st_uid!=0 or item.st_mode&0o022:
        raise ValueError("Unexpected file ownership or permissions")
    return path.read_text()


def rewrite(text,install):
    a,b=(OLD,NEW) if install else (NEW,OLD)
    if text.count(a)!=1 or b in text or "server_name bot-test.vpn4us.ru;" not in text or "listen 8443 ssl;" not in text:
        raise ValueError("Unexpected TEST nginx configuration")
    return text.replace(a,b,1)


def atomic(path,text,mode=0o644):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode="w",encoding="utf-8") as f:
        name=Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(),mode)
            os.fchown(f.fileno(),0,0)
        except Exception:
            name.unlink(missing_ok=True)
            raise
    try:
        os.replace(name,path)
    finally:
        name.unlink(missing_ok=True)


def verify_setup():
    if os.geteuid()!=0 or Path(__file__).resolve().parent!=APP:
        raise ValueError("Use installed TEST package as root")
    for p in (APP,APP.parent,SITE.parent,MAP.parent,UNIT.parent):
        s=p.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022:
            raise ValueError("Unsafe system path")
    secure_file(APP/"lab_hwid_observer.py")
    run("systemctl","is-active","vpn4us-test-panel.service")
    run("systemctl","is-active","vpn4us-test-proxy-18296.service")
    run("nginx","-t")


def backup(site):
    root=Path("/root/vpn4us-hwid-test-backups")
    root.mkdir(mode=0o700,exist_ok=True)
    s=root.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode&0o077:
        raise ValueError("Unsafe backup directory")
    folder=Path(tempfile.mkdtemp(prefix="nginx-",dir=root))
    atomic(folder/"site.conf",site,0o600)
    print("Backup:",folder,flush=True)


def ready():
    for _ in range(50):
        if SOCKET.is_socket() and run("systemctl","is-active",SERVICE,check=False)==0:
            return
        time.sleep(0.1)
    raise RuntimeError("Observer socket not ready")


def setup():
    verify_setup()
    original=secure_file(SITE)
    if NEW in original:
        if original.count(NEW)!=1 or secure_file(MAP)!=MAP_TEXT or secure_file(UNIT)!=UNIT_TEXT:
            raise ValueError("Existing installation differs; inspect manually")
        run("systemctl","restart",SERVICE)
        ready()
        print("TEST observer already installed and active")
        return
    updated=rewrite(original,True)
    if MAP.exists() or MAP.is_symlink() or UNIT.exists() or UNIT.is_symlink():
        raise ValueError("Observer configuration already exists")
    backup(original)
    reload_attempted=False
    try:
        atomic(UNIT,UNIT_TEXT)
        run("systemctl","daemon-reload")
        run("systemctl","enable","--now",SERVICE)
        ready()
        atomic(MAP,MAP_TEXT)
        atomic(SITE,updated)
        run("nginx","-t")
        reload_attempted=True
        run("systemctl","reload","nginx")
        run("systemctl","is-active","nginx")
    except Exception:
        atomic(SITE,original)
        MAP.unlink(missing_ok=True)
        if reload_attempted:
            if run("nginx","-t",check=False)==0:
                run("systemctl","reload","nginx",check=False)
        run("systemctl","disable","--now",SERVICE,check=False)
        UNIT.unlink(missing_ok=True)
        run("systemctl","daemon-reload",check=False)
        raise
    print("TEST observer active; nginx upstream unchanged; conditional event logging enabled")


def remove():
    verify_setup()
    original=secure_file(SITE)
    updated=rewrite(original,False)
    if secure_file(MAP)!=MAP_TEXT or secure_file(UNIT)!=UNIT_TEXT:
        raise ValueError("Observer configuration differs; inspect manually")
    backup(original)
    try:
        atomic(SITE,updated)
        MAP.unlink()
        run("nginx","-t")
        run("systemctl","reload","nginx")
    except Exception:
        atomic(SITE,original)
        atomic(MAP,MAP_TEXT)
        if run("nginx","-t",check=False)==0:
            run("systemctl","reload","nginx",check=False)
        raise
    run("systemctl","disable","--now",SERVICE)
    UNIT.unlink()
    run("systemctl","daemon-reload")
    print("TEST observer removed; original nginx route restored")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--remove",action="store_true")
    args=parser.parse_args()
    try:
        remove() if args.remove else setup()
    except Exception as exc:
        print("TEST setup held:",type(exc).__name__,"; inspect nginx -t and service status locally")
        raise SystemExit(1) from None
