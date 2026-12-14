"""Root-operated setup for the passive observer on panel2 STABLE only.

Only the exact installed gateway configuration is modified. Existing TLS,
upstream, and other services remain untouched. Back up nginx and roll back
on validation/reload failure. Do not change panel settings or notice flags.
"""
import argparse
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from sub_gateway_setup import BOT_DB, CONF, HOST, PUBLIC, LOCAL, read_settings, parse_panel, settings_subset, target_settings, nginx_config, local_listener_ok, listener, health
from stable_hwid_observer import assigned_server

SITE=CONF
MAP=Path("/etc/nginx/conf.d/vpn4us-sub-gateway-hwid.conf")
UNIT=Path("/etc/systemd/system/vpn4us-hwid-observer.service")
SERVICE=UNIT.name
APP=Path("/opt/vpn4us")
SOCKET=Path("/run/vpn4us-hwid/events.sock")
OLD="        proxy_pass https://127.0.0.1:18296;"
NEW=OLD+"""
        access_log syslog:server=unix:/run/vpn4us-hwid/events.sock,facility=local7,tag=vpn4us_hwid_stable,nohostname vpn4us_hwid_event if=$vpn4us_hwid_denial;"""
MAP_TEXT="""# STABLE upstream denial telemetry. No request headers or query strings.
map "$upstream_status:$upstream_http_x_hwid_active:$upstream_http_x_hwid_max_devices_reached:$upstream_http_x_hwid_blocked:$upstream_http_x_hwid_not_supported" $vpn4us_hwid_denial {
    default 0;
    "~^404:true:true:(?:false|-|):(?:false|-|)$" 1;
}
log_format vpn4us_hwid_event escape=json
    '{"uri":"$uri","status":"$upstream_status","active":"$upstream_http_x_hwid_active","max":"$upstream_http_x_hwid_max_devices_reached","blocked":"$upstream_http_x_hwid_blocked","unsupported":"$upstream_http_x_hwid_not_supported"}';
"""
UNIT_TEXT="""[Unit]
Description=VPN4US STABLE passive HWID rejection observer
After=network.target
[Service]
Type=simple
User=vpn4us
Group=www-data
WorkingDirectory=/opt/vpn4us
Environment=VPN4US_DATA_DIR=/var/lib/vpn4us/data
Environment=VPN4US_PAYMENT_MODE=live
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
RuntimeDirectory=vpn4us-hwid
RuntimeDirectoryMode=0750
UMask=0077
ExecStart=/opt/vpn4us/venv/bin/python /opt/vpn4us/stable_hwid_observer.py
Restart=on-failure
RestartSec=3s
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/vpn4us/data /run/vpn4us-hwid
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


def rewrite(text,install,expected):
    if expected.count(OLD)!=1 or NEW in expected:
        raise ValueError("Unexpected baseline")
    updated=expected.replace(OLD,NEW,1)
    if text!=(expected if install else updated):
        raise ValueError("Unexpected STABLE gateway configuration")
    return updated if install else expected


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
        raise ValueError("Use installed STABLE package as root")
    for p in (APP,APP.parent,SITE.parent,MAP.parent,UNIT.parent):
        s=p.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022:
            raise ValueError("Unsafe system path")
    secure_file(APP/"stable_hwid_observer.py")
    health()
    for service in ("vpn-bot","vpn-admin","vpn-webhook","x-ui","nginx"):
        run("systemctl","is-active",service)
    if not local_listener_ok() or '"nginx"' not in listener(PUBLIC):
        raise ValueError("Gateway listener ownership differs")
    settings=read_settings()
    path,cert,key=parse_panel(settings)
    if settings_subset(settings)!=target_settings(path) or assigned_server(BOT_DB)[1]!=path:
        raise ValueError("Gateway settings differ")
    run("nginx","-t")
    return nginx_config(cert,key)


def backup(site):
    root=Path("/root/vpn4us-hwid-backups")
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
    expected=verify_setup()
    original=secure_file(SITE)
    if NEW in original:
        if original!=rewrite(expected,True,expected) or secure_file(MAP)!=MAP_TEXT or secure_file(UNIT)!=UNIT_TEXT:
            raise ValueError("Existing installation differs; inspect manually")
        run("systemctl","restart",SERVICE)
        ready()
        print("STABLE observer already installed and active")
        return
    updated=rewrite(original,True,expected)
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
        atomic(SITE,updated,0o600)
        run("nginx","-t")
        reload_attempted=True
        run("systemctl","reload","nginx")
        run("systemctl","is-active","nginx")
    except BaseException:
        atomic(SITE,original,0o600)
        MAP.unlink(missing_ok=True)
        if reload_attempted:
            if run("nginx","-t",check=False)==0:
                run("systemctl","reload","nginx",check=False)
        run("systemctl","disable","--now",SERVICE,check=False)
        UNIT.unlink(missing_ok=True)
        run("systemctl","daemon-reload",check=False)
        raise
    print("STABLE observer active; nginx upstream unchanged; conditional event logging enabled")


def remove():
    expected=verify_setup()
    original=secure_file(SITE)
    updated=rewrite(original,False,expected)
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
    print("STABLE observer removed; original nginx route restored")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--remove",action="store_true")
    args=parser.parse_args()
    try:
        remove() if args.remove else setup()
    except Exception as exc:
        print("STABLE setup held:",type(exc).__name__,"; inspect nginx -t and service status locally")
        raise SystemExit(1) from None
