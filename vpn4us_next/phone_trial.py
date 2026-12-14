"""One-hour isolated phone test. Runs unprivileged under a transient systemd unit."""
from contextlib import ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path
import base64
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import re
import stat
import hashlib
import time
import urllib.parse
import uuid

HOST = "node2.vpn4us.ru"
PORT = 19443
XRAY = "/usr/local/x-ui/bin/xray-linux-amd64"
NGINX = "/usr/sbin/nginx"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def configs(folder, credentials, bind, hostname, port, upstream, peer, resume=None):
    """The subscription contains only a short-lived, trial-specific identity."""
    bind = str(ipaddress.IPv4Address(bind))
    peer = str(ipaddress.IPv4Address(peer))
    sid = str(uuid.uuid4())
    path = "/ws/" + secrets.token_urlsafe(24)
    endpoint = "/s/" + secrets.token_urlsafe(32)
    if resume is not None:
        sid, path, endpoint = resume
        if (str(uuid.UUID(sid)) != sid or not re.fullmatch(r"/ws/[a-zA-Z0-9_-]{32}", path)
                or not re.fullmatch(r"/s/[a-zA-Z0-9_-]{43}", endpoint)):
            raise ValueError("Invalid trial identity")
    opts = dict(encryption="none", type="ws", security="tls", host=hostname,
                sni=hostname, path=path, alpn="http/1.1")
    uri = f"vless://{sid}@{hostname}:{port}?{urllib.parse.urlencode(opts)}#VPN4US2-Test"
    (folder / "subscription").write_bytes(base64.b64encode(uri.encode()))
    # Keep all administrative, private, link-local and host addresses out of the trial.
    denied = ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
              "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16",
              "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3", "::/0"]
    if bind != "127.0.0.1":
        denied.append(bind + "/32")
    data = dict(dns=dict(queryStrategy="UseIPv4", servers=["localhost"]),
                log=dict(loglevel="none"),
                inbounds=[dict(listen="127.0.0.1", port=upstream, protocol="vless",
                               settings=dict(clients=[dict(id=sid)], decryption="none"),
                               streamSettings=dict(network="ws", wsSettings=dict(path=path)))],
                outbounds=[dict(tag="deny", protocol="blackhole", settings={}),
                           dict(tag="resolver", protocol="dns", settings=dict(nonIPQuery="drop")),
                           dict(tag="web", protocol="freedom", settings=dict(targetStrategy="ForceIPv4"))],
                routing=dict(domainStrategy="IPOnDemand", rules=[
                    dict(type="field", ip=denied, outboundTag="deny"),
                    dict(type="field", network="tcp,udp", port="53", outboundTag="resolver"),
                    dict(type="field", network="tcp", port="80,443", outboundTag="web")]))
    (folder / "trial.json").write_text(json.dumps(data))
    conf = f"""daemon off;
worker_processes 1;
pid {folder}/nginx.pid;
error_log /dev/null crit;
events {{ worker_connections 128; }}
http {{
    access_log off;
    client_body_temp_path {folder}/body;
    proxy_temp_path {folder}/proxy;
    fastcgi_temp_path {folder}/fast;
    scgi_temp_path {folder}/scgi;
    uwsgi_temp_path {folder}/uwsgi;
    limit_conn_zone $binary_remote_addr zone=trial:1m;
    server {{
        listen {bind}:{port} ssl;
        server_name {hostname};
        ssl_certificate {credentials}/cert;
        ssl_certificate_key {credentials}/key;
        ssl_protocols TLSv1.2 TLSv1.3;
        ssl_session_tickets off;
        allow {peer};
        deny all;
        limit_conn trial 32;
        client_max_body_size 1k;
        add_header Cache-Control "no-store" always;
        location = {endpoint} {{
            limit_except GET {{ deny all; }}
            alias {folder}/subscription;
            default_type text/plain;
        }}
        location = {path} {{
            proxy_pass http://127.0.0.1:{upstream};
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
            proxy_set_header Host $host;
            proxy_read_timeout 120s;
        }}
        location / {{ return 404; }}
    }}
}}
"""
    (folder / "nginx.conf").write_text(conf)
    return f"https://{hostname}:{port}{endpoint}", uri


def start(stack, args, folder):
    proc = stack.enter_context(subprocess.Popen(args, cwd=folder, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL))
    stack.callback(stop, proc)
    return proc


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def wait_for(port, proc):
    for _ in range(80):
        if proc.poll() is not None:
            raise RuntimeError("START_FAILED")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except ConnectionRefusedError:
            time.sleep(.05)
    raise RuntimeError("START_TIMEOUT")


def launch(stack, folder, upstream):
    xray = start(stack, [XRAY, "run", "-c", str(folder / "trial.json")], folder)
    wait_for(upstream, xray)
    nginx = start(stack, [NGINX, "-e", "/dev/null", "-p", str(folder), "-c",
                          str(folder / "nginx.conf")], folder)
    return xray, nginx


def run_trial():
    if os.getuid() == 0:
        raise RuntimeError("UNPRIVILEGED_ONLY")
    os.umask(0o077)
    folder = Path(os.environ["RUNTIME_DIRECTORY"])
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    peer = str(ipaddress.IPv4Address(sys.argv[1]))
    bind = str(ipaddress.IPv4Address(sys.argv[2]))
    if not ipaddress.ip_address(peer).is_global or not ipaddress.ip_address(bind).is_global:
        raise RuntimeError("PUBLIC_IPV4_REQUIRED")
    upstream = free_port()
    prior = credentials / "identity"
    resume = json.loads(prior.read_bytes()) if prior.exists() else None
    url, _ = configs(folder, credentials, bind, HOST, PORT, upstream, peer, resume)
    with ExitStack() as stack:
        processes = launch(stack, folder, upstream)
        time.sleep(1)
        if any(p.poll() is not None for p in processes):
            raise RuntimeError("NOT_READY")
        (folder / "pending").write_text(url)
        (folder / "pending").rename(folder / "ready")
        deadline = time.monotonic() + 3570
        while time.monotonic() < deadline:
            if any(p.poll() is not None for p in processes):
                raise RuntimeError("TRIAL_STOPPED")
            time.sleep(2)


def unit_text(name, peer, bind, expiry, program):
    certificate = "/etc/letsencrypt/live/" + HOST
    rule = (f"ufw-user-input -p tcp -s {peer}/32 -d {bind}/32 --dport {PORT} "
            f"-m time --datestop {expiry} -m comment --comment {name} -j ACCEPT")
    return f"""[Unit]
Description=VPN4US temporary phone test
[Service]
Type=exec
DynamicUser=yes
RuntimeDirectory={name}
RuntimeDirectoryMode=0700
RuntimeMaxSec=3600
TimeoutStopSec=5
KillMode=control-group
Restart=no
UMask=0077
LoadCredential=cert:{certificate}/fullchain.pem
LoadCredential=key:{certificate}/privkey.pem
LoadCredential=trial.py:{program}
ExecStartPre=+/usr/sbin/iptables -w 5 -A {rule}
ExecStart=/usr/bin/python3 -I -B %d/trial.py {peer} {bind}
ExecStopPost=+/usr/sbin/iptables -w 5 -D {rule}
ExecStopPost=+/usr/bin/unlink {program}
ExecStopPost=+/usr/bin/unlink /run/systemd/system/{name}.service
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_UNIX AF_NETLINK
RestrictSUIDSGID=yes
LockPersonality=yes
LimitCORE=0
MemoryMax=128M
CPUQuota=20%
Nice=15
TasksMax=48
StandardOutput=null
StandardError=null
"""


def existing_trial(name, peer, bind, run):
    if not re.fullmatch(r"vpn4us2-phone-[0-9a-f]{10}", name):
        raise SystemExit("Unexpected trial name")
    path = Path("/run/systemd/system") / (name + ".service")
    program = Path("/run") / (name + ".py")
    if not path.is_file() or run("systemctl", "is-active", path.name).strip() != "active":
        raise SystemExit("Trial expired")
    text = path.read_text()
    stamp = re.search(r"--datestop ([0-9T:-]+) ", text)
    if not stamp or text != unit_text(name, peer, bind, stamp[1], program):
        raise SystemExit("Trial configuration or SSH address changed")
    expiry = datetime.strptime(stamp[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    if not 90 < remaining <= 3600:
        raise SystemExit("Trial outside repair window")

    def read_small(filename):
        fd = os.open(Path("/run") / name / filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SystemExit("Invalid file")
            return f.read(2048)

    url = read_small("ready").decode("ascii")
    link = urllib.parse.urlsplit(base64.b64decode(read_small("subscription"), validate=True).decode("ascii"))
    route = urllib.parse.parse_qs(link.query)["path"][0]
    endpoint = urllib.parse.urlsplit(url).path
    if (url != f"https://{HOST}:{PORT}{endpoint}" or link.hostname != HOST or link.port != PORT
            or not re.fullmatch(r"/s/[A-Za-z0-9_-]{43}", endpoint)
            or not re.fullmatch(r"/ws/[A-Za-z0-9_-]{32}", route)
            or str(uuid.UUID(link.username)) != link.username):
        raise SystemExit("Invalid prior identity")
    return expiry, (link.username, route, endpoint)


def install(source, connection, replace=None):
    """Run only as a verified, in-memory copy from the operator's SSH terminal."""
    if os.getuid() != 0 or not sys.stdout.isatty():
        raise SystemExit("Root SSH terminal required")
    os.environ.clear()
    os.environ.update(PATH="/usr/sbin:/usr/bin:/sbin:/bin", LC_ALL="C")
    os.chdir("/")
    os.umask(0o077)
    if socket.gethostname().split(".")[0] != "node2":
        raise SystemExit("Expected node2")
    fields = connection.split()
    if len(fields) != 4:
        raise SystemExit("Use an IPv4 SSH session directly from the phone")
    peer, bind = (ipaddress.IPv4Address(fields[i]) for i in [0, 2])
    if not peer.is_global or not bind.is_global or peer == bind or socket.gethostbyname(HOST) != str(bind):
        raise SystemExit("SSH client or domain mismatch. Disconnect VPN and use direct mobile IPv4.")
    if hashlib.sha256(Path(XRAY).read_bytes()).hexdigest() != "e87bce586acdb9136aa5b1f1d9c8db9f1ea1d145b6d86368c7f6f662f9f6a66d":
        raise SystemExit("Xray build changed")
    for path in [XRAY, NGINX]:
        info = os.stat(path)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise SystemExit("Invalid executable permissions")
    if not replace:
        with socket.socket() as test:
            test.bind((str(bind), PORT))
    if bind != ipaddress.IPv4Address("31.76.63.188"):
        raise SystemExit("Unexpected node2 address")
    def run(*cmd):
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True).stdout
    cert = "/etc/letsencrypt/live/" + HOST + "/fullchain.pem"
    run("openssl", "x509", "-in", cert, "-noout", "-checkend", "3700")
    import ssl
    if not re.search(r"DNS:node2[.]vpn4us[.]ru(?:,|\s|$)", run("openssl","x509","-in",cert,"-noout","-ext","subjectAltName")):
        raise SystemExit("Wrong certificate")
    if "Status: active" not in run("ufw", "status"):
        raise SystemExit("Expected active UFW")
    run("iptables", "-w", "5", "-S", "ufw-user-input")
    name = "vpn4us2-phone-" + secrets.token_hex(5)
    program = Path("/run") / (name + ".py")
    unit = Path("/run/systemd/system") / (name + ".service")
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    identity = program.with_suffix(".identity")
    if replace:
        expiry, resume = existing_trial(replace, peer, bind, run)
    text = unit_text(name, peer, bind, expiry.strftime("%Y-%m-%dT%H:%M:%S"), program)
    if replace:
        seconds = int((expiry - datetime.now(timezone.utc)).total_seconds()) - 10
        text = text.replace("RuntimeMaxSec=3600", f"RuntimeMaxSec={seconds}")
        text += f"LoadCredential=identity:{identity}\nExecStopPost=+/usr/bin/unlink {identity}\n"
        with identity.open("xb") as f:
            f.write(json.dumps(resume).encode())
    with program.open("xb") as file:
        file.write(source)
    with unit.open("x") as file:
        file.write(text)
    started = False
    try:
        run("systemd-analyze", "verify", str(unit))
        run("systemctl", "daemon-reload")
        if replace:
            run("systemctl", "stop", replace + ".service")
        run("systemctl", "start", unit.name)
        started = True
        ready = Path("/run") / name / "ready"
        for _ in range(60):
            if ready.is_file():
                break
            time.sleep(.25)
        fd = os.open(ready, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RuntimeError("Bad output")
            url = stream.read(180).decode("ascii")
        prefix = f"https://{HOST}:{PORT}/s/"
        if not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9_-]{43}", url):
            raise RuntimeError("Invalid trial link")
        with socket.create_connection((str(bind), PORT), timeout=5) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST):
                pass
        print("VPN4US 2.0 / TCP 80,443 / only current phone IP")
        if replace:
            if url != f"https://{HOST}:{PORT}{resume[2]}":
                raise RuntimeError("Address changed")
            print("DNS FIX OK - same subscription")
        else:
            print(url)
        print("Stop early: systemctl stop " + unit.name)
        print("Expires by", expiry.astimezone(timezone(timedelta(hours=3))).strftime("%H:%M MSK"))
    except BaseException:
        if started:
            run("systemctl", "stop", unit.name)
        raise
    finally:
        if not started:
            if replace:
                identity.unlink(missing_ok=True)
            program.unlink(missing_ok=True)
            unit.unlink(missing_ok=True)


if __name__ == "__main__":
    run_trial()
