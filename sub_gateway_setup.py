"""Root-operated STABLE subscription gateway cutover, separate from notices.

Keep the public HTTPS address and native TLS upstream. Only three panel
settings change while x-ui is stopped. Existing subscription/client rows are
never edited. Automatic rollback restores only those settings, not live DB
contents. This procedure restarts x-ui and can briefly interrupt connections.
"""
import argparse
from contextlib import closing
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

HOST = "panel2.vpn4us.ru"
PUBLIC = 2096
LOCAL = 18296
PANEL_DB = Path("/etc/x-ui/x-ui.db")
BOT_DB = Path("/var/lib/vpn4us/data/data.db")
CONF = Path("/etc/nginx/conf.d/vpn4us-sub-gateway.conf")
BACKUPS = Path("/root/vpn4us-sub-gateway-backups")
KEYS = ("subListen", "subPort", "subURI")
SERVICES = ("vpn-bot", "vpn-admin", "vpn-webhook", "x-ui", "nginx")


def require(ok, label):
    if not ok:
        raise RuntimeError(label)


def run(*args, stdin=None, timeout=100):
    proc = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=timeout)
    require(proc.returncode == 0, "Command failed: " + args[0])
    return proc.stdout


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def read_settings():
    with closing(readonly(PANEL_DB)) as db:
        rows = db.execute("SELECT key,value FROM settings").fetchall()
    result = {}
    for key, value in rows:
        require(key not in result, "Duplicate settings")
        result[key] = value
    return result


def settings_subset(settings):
    return {key: settings.get(key) for key in KEYS}


def target_settings(path):
    return {"subListen": "127.0.0.1", "subPort": str(LOCAL),
            "subURI": f"https://{HOST}:{PUBLIC}{path}"}


def valid_path(path):
    return isinstance(path, str) and bool(re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)+", path))


def parse_panel(settings):
    path = settings.get("subPath", "/sub/")
    require(valid_path(path), "Unsupported subscription path")
    cert, key = settings.get("subCertFile", ""), settings.get("subKeyFile", "")
    for value in (cert, key):
        require(bool(re.fullmatch(r"/[A-Za-z0-9_./-]+", value)) and Path(value).is_file(),
                "Certificate path unavailable")
    for name in ("subJsonEnable", "subClashEnable", "subHwidRejectWithConfig"):
        require(settings.get(name, "false") == "false", "Unexpected subscription format")
    require(settings.get("subEnable", "true") == "true", "Subscriptions disabled")
    require(settings.get("subDomain", "") in ("", HOST), "Unexpected subscription domain")
    trusted = settings.get("trustedProxyCIDRs", "127.0.0.1/32,::1/128")
    networks = [ipaddress.ip_network(v.strip(), strict=False) for v in trusted.split(",") if v.strip()]
    require(any(ipaddress.ip_address("127.0.0.1") in n for n in networks), "Loopback is not trusted")
    return path, cert, key


def origin_matches(url, path, *, base=False):
    if not isinstance(url, str):
        return False
    try:
        u = urlsplit(url)
        if (u.scheme, u.hostname, u.port) != ("https", HOST, PUBLIC):
            return False
        if u.username is not None or u.password is not None or u.query or u.fragment:
            return False
        if base:
            return u.path.rstrip("/") + "/" == path
        return u.path.startswith(path) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,250}", u.path[len(path):]))
    except ValueError:
        return False


def inventory(path):
    with closing(readonly(BOT_DB)) as db:
        servers = db.execute("SELECT id,sub_url FROM servers WHERE is_active=1").fetchall()
        require(len(servers) == 1 and origin_matches(servers[0][1],path,base=True),
                "Assigned server base differs")
        rows = db.execute("""SELECT id,server_id,xui_subid,sub_url FROM subscriptions
            WHERE is_active=1 AND managed_by_vpn4us=1""").fetchall()
        require(rows and all(server == servers[0][0] and origin_matches(url,path)
                and urlsplit(url).path == path + (sid or "") for _,server,sid,url in rows),
                "Stored subscription origin differs")
        probe = [sid for ident,_,sid,_ in rows if ident == 33]
        require(len(probe) == 1, "Operator probe key unavailable")
    return len(rows), probe[0]


def listener(port):
    return run("ss", "-H", "-ltnp", "sport", "=", ":" + str(port), timeout=10)


def wait_listener(port, owner=None, attempts=20):
    for _ in range(attempts):
        out = listener(port)
        if (not out if owner is None else owner in out):
            return
        time.sleep(0.5)
    raise RuntimeError("Unexpected listener")


def local_listener_ok():
    lines = listener(LOCAL).splitlines()
    return bool(lines) and all(len(line.split()) >= 5 and line.split()[3] == f"127.0.0.1:{LOCAL}"
                               and '"x-ui"' in line for line in lines)


def probe(path, sid, port):
    require(bool(re.fullmatch(r"[A-Za-z0-9_-]{1,250}", sid)), "Invalid probe identifier")
    # Keep the secret subscription URL out of process arguments and output.
    url = f"https://{HOST}:{PUBLIC}{path}{sid}/hwid-status"
    body = run("curl", "--config", "-", "--noproxy", "*", "-fsS", "--max-time", "5",
               "--connect-to", f"{HOST}:{PUBLIC}:127.0.0.1:{port}",
               stdin=f'url = "{url}"\n', timeout=8)
    data = json.loads(body)
    require(isinstance(data, dict) and set(data) == {"active","limit","registered","remaining","full"}
            and data["active"] is True and data["limit"] == 5
            and type(data["registered"]) is int and 1 <= data["registered"] <= 5,
            "Probe key state differs")
    return data


def wait_probe(path, sid, port, expected, attempts=15):
    for _ in range(attempts):
        try:
            require(probe(path, sid, port) == expected, "Probe counters differ")
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError("HTTPS verification failed")


def health():
    run("systemctl", "is-active", *SERVICES, timeout=15)
    require(run("curl", "-sS", "--max-time", "5", "-o", "/dev/null", "-w", "%{http_code}",
                "http://127.0.0.1:8000/", timeout=8).strip() == "200", "Admin unavailable")
    require(any(v.startswith("xray") for v in run("ps","-eo","comm",timeout=10).splitlines()),
            "Xray process unavailable")


def nginx_config(cert, key):
    # Both public address families remain bound. Never cache or log subscription
    # credentials. The upstream certificate is checked, as in the rehearsal.
    return f"""# VPN4US STABLE subscription gateway; managed by sub_gateway_setup.py
server {{
    listen 0.0.0.0:{PUBLIC} ssl;
    listen [::]:{PUBLIC} ssl;
    server_name {HOST};
    ssl_certificate {cert};
    ssl_certificate_key {key};
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log off;
    error_log /dev/null emerg;
    error_page 497 =301 https://{HOST}:{PUBLIC}$request_uri;
    location / {{
        proxy_pass https://127.0.0.1:{LOCAL};
        proxy_ssl_server_name on;
        proxy_ssl_name {HOST};
        proxy_ssl_verify on;
        proxy_ssl_verify_depth 4;
        proxy_ssl_trusted_certificate /etc/ssl/certs/ca-certificates.crt;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host {HOST}:{PUBLIC};
        proxy_set_header X-Forwarded-Host {HOST}:{PUBLIC};
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Forwarded "";
        proxy_buffering off;
        proxy_redirect off;
        proxy_intercept_errors off;
    }}
}}
"""


def change_settings(expected, desired, *, db_path=None):
    db_path = PANEL_DB if db_path is None else db_path
    # x-ui must be stopped before invoking this function. Do not write client
    # or other settings rows, or restore a stale whole database over live data.
    with closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for key in KEYS:
            rows = db.execute("SELECT id,value FROM settings WHERE key=?", (key,)).fetchall()
            require(len(rows) <= 1, "Duplicate changed setting")
            current = rows[0][1] if rows else None
            require(current == expected[key], "Panel settings changed")
            value = desired[key]
            if value is None:
                db.execute("DELETE FROM settings WHERE key=?", (key,))
            elif rows:
                db.execute("UPDATE settings SET value=? WHERE id=?", (value, rows[0][0]))
            else:
                db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key,value))


def preflight():
    s = read_settings()
    path, cert, key = parse_panel(s)
    old = settings_subset(s)
    require(old["subListen"] in (None,"") and old["subPort"] in (None,str(PUBLIC))
            and old["subURI"] in (None,""), "Unexpected existing listener settings")
    require(not CONF.exists() and not CONF.is_symlink(), "Gateway config already exists")
    require('"x-ui"' in listener(PUBLIC) and not listener(LOCAL), "Unexpected port ownership")
    require(Path("/proc/sys/net/ipv6/conf/all/disable_ipv6").read_text().strip() == "0",
            "IPv6 unavailable")
    count, sid = inventory(path)
    health()
    direct = probe(path,sid,PUBLIC)
    run("nginx","-t",timeout=20)
    print("Preflight: OK; matching subscriptions:",count,flush=True)
    return path, cert, key, old, target_settings(path), sid, direct


def write_private(path, data):
    with path.open("x", encoding="utf-8") as f:
        os.chmod(path,0o600)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def install_conf(conf):
    # Exclusive publication of a complete file: nginx never sees partial text.
    fd, name = tempfile.mkstemp(prefix=".vpn4us-sub-gateway-",dir=CONF.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            f.write(conf)
            f.flush()
            os.fsync(f.fileno())
        os.link(name,CONF)
    finally:
        os.unlink(name)


def backup(old,new,conf,path,direct):
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(BACKUPS.is_dir() and not BACKUPS.is_symlink()
            and BACKUPS.stat().st_uid == 0 and BACKUPS.stat().st_mode & 0o077 == 0,
            "Backup directory is not private")
    folder = Path(tempfile.mkdtemp(prefix="cutover-",dir=BACKUPS))
    write_private(folder/"state.json",json.dumps({"old":old,"new":new,"path":path,"probe":direct}))
    write_private(folder/"nginx.conf",conf)
    with closing(readonly(PANEL_DB)) as src, closing(sqlite3.connect(folder/"x-ui.db")) as dst:
        os.chmod(folder/"x-ui.db",0o600)
        src.backup(dst)
        require(dst.execute("PRAGMA quick_check").fetchone()[0] == "ok", "Backup integrity failed")
    print("Backup:",folder,flush=True)
    return folder


def restore(folder):
    folder = Path(folder)
    require(folder.resolve().parent == BACKUPS and folder.is_dir() and not folder.is_symlink()
            and folder.stat().st_uid == 0 and folder.stat().st_mode & 0o077 == 0,
            "Unverified backup")
    state = json.loads((folder/"state.json").read_text())
    old,new,path = state["old"],state["new"],state["path"]
    require(valid_path(path) and set(old) == set(KEYS) and new == target_settings(path)
            and old["subListen"] in (None,"") and old["subPort"] in (None,str(PUBLIC))
            and old["subURI"] in (None,""), "Backup settings differ")
    current = settings_subset(read_settings())
    require(all(current[k] in (old[k],new[k]) for k in KEYS), "Unexpected current settings")
    require(not CONF.is_symlink(),"Unexpected gateway symlink")
    if CONF.exists():
        require(not CONF.is_symlink() and CONF.read_text() == (folder/"nginx.conf").read_text(),
                "Gateway configuration changed; manual review required")
        CONF.unlink()
        run("nginx","-t",timeout=20)
        run("systemctl","reload","nginx")
    if current != old or '"x-ui"' not in listener(PUBLIC):
        run("systemctl","stop","x-ui")
        wait_listener(PUBLIC)
        change_settings(current,old)
        run("systemctl","start","x-ui")
    wait_listener(PUBLIC,'"x-ui"')
    wait_listener(LOCAL)
    _,sid = inventory(path)
    wait_probe(path,sid,PUBLIC,state["probe"])
    health()
    print("ROLLBACK VERIFIED",flush=True)


def apply():
    path,cert,key,old,new,sid,direct = preflight()
    conf = nginx_config(cert,key)
    folder = backup(old,new,conf,path,direct)
    try:
        install_conf(conf)
        run("nginx","-t",timeout=20)
        print("Permanent nginx config validated; switching x-ui listener",flush=True)
        run("systemctl","stop","x-ui")
        wait_listener(PUBLIC)
        change_settings(old,new)
        run("systemctl","start","x-ui")
        wait_listener(LOCAL,'"x-ui"')
        require(local_listener_ok(), "Upstream is not loopback-only")
        wait_probe(path,sid,LOCAL,direct)
        run("systemctl","reload","nginx")
        wait_listener(PUBLIC,'"nginx"')
        wait_probe(path,sid,PUBLIC,direct)
        require(settings_subset(read_settings()) == new, "New settings differ")
        inventory(path)
        health()
    except BaseException as exc:
        print("CUTOVER FAILED:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__,flush=True)
        try:
            restore(folder)
        except BaseException as rollback_error:
            print("ROLLBACK NEEDS ROOT REVIEW:",str(rollback_error) if isinstance(rollback_error,RuntimeError) else type(rollback_error).__name__,flush=True)
            print("Backup:",folder,flush=True)
        return 1
    print("Local upstream HTTPS: OK",flush=True)
    print("Public port via nginx HTTPS: OK; HWID counters unchanged",flush=True)
    print("All services and Xray: OK",flush=True)
    print("STABLE GATEWAY CUTOVER COMPLETE; notices unchanged",flush=True)
    return 0


def main():
    os.umask(0o077)
    require(os.geteuid() == 0 and Path(__file__).resolve().parent == Path("/opt/vpn4us"),
            "Installed STABLE root only")
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check",action="store_true")
    group.add_argument("--apply",action="store_true")
    group.add_argument("--rollback",type=Path)
    args = parser.parse_args()
    if args.check:
        preflight()
        print("CHECK ONLY; no changes")
        return 0
    if args.rollback:
        restore(args.rollback)
        return 0
    return apply()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("GATEWAY HELD:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)
        raise SystemExit(1) from None
