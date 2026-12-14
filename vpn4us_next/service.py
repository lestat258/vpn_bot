"""Local WSGI endpoint and scheduled service operations."""
import base64
import hashlib
from pathlib import Path
from urllib.parse import urlsplit
import re
import ssl
from wsgiref.simple_server import make_server, WSGIRequestHandler

from vpn4us_next.orders import check_accounts, verify, provider
from vpn4us_next.panels import discover, sync, check_tls
from vpn4us_next.registry import resolve, validate
from vpn4us_next.vault import canonical, now, require, Vault, read


def application(home):
    def handle(env, respond):
        headers = [("Cache-Control", "private, no-store"), ("Referrer-Policy", "no-referrer"),
                   ("Content-Type", "text/plain"), ("X-Content-Type-Options", "nosniff")]
        try:
            match = re.fullmatch(r"/s/([A-Za-z0-9_-]{43})", env["PATH_INFO"])
            require(match and env["REQUEST_METHOD"] == "GET" and not env.get("QUERY_STRING"))
            with Vault(home).locked(False) as v:
                body = base64.b64encode("\n".join(resolve(v.data, match[1])).encode())
        except Exception:
            respond("404 Not Found", headers)
            return [b""]
        respond("200 OK", headers)
        return [body]
    return handle


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def serve(home, port, cert=None, key=None):
    require(bool(cert) == bool(key), "TLS_PAIR_REQUIRED")
    with Vault(home).locked(False) as v:
        if v.data["backend"] == "xui-local":
            origin = urlsplit(v.data["profile"]["service"]["subscription_origin"])
            require(cert and origin.port == port, "LOCAL_TLS_REQUIRED")
    with make_server("127.0.0.1", port, application(home), handler_class=Quiet) as server:
        if cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def reconciliation(d):
    return hashlib.sha256(canonical([d["instance"], d["snapshot"], d["ledger"], d["orders"],
                                     d["revision"], d["history"]])).hexdigest()


def backup(v, directory, keyfile, force=False):
    d = v.data
    fingerprint = hashlib.sha256(read(keyfile)).hexdigest()
    require(d.get("archive_key_id", fingerprint) == fingerprint, "ARCHIVE_KEY_CHANGED")
    require(not Path(keyfile).resolve().is_relative_to(v.home.resolve()))
    d["archive_key_id"] = fingerprint
    interval = d["profile"]["backup"]["interval_hours"] * 3600000
    if not force and 0 <= now() - d["last_backup"] < interval:
        return
    path = Path(directory) / f'{d["instance"]}-{now()}.v4backup'
    require(not Path(keyfile).resolve().is_relative_to(Path(directory).resolve()))
    v.backup(path, keyfile, validate)
    d["last_backup"] = now()
    v.commit()
    return path


def diagnose(v):
    d = v.data
    validate(d)
    check_accounts(d)
    if d["backend"] == "xui":
        for name in ("admin_origin", "subscription_origin"):
            origin = urlsplit(d["profile"]["service"][name])
            check_tls(origin.hostname, origin.port or 443)
    discover(d, v.home)


def activate(v, directory, keyfile, confirmation=None):
    d = v.data
    require(d["phase"] in ("setup", "recovery"))
    diagnose(v)
    if d["phase"] == "recovery":
        require(confirmation == reconciliation(d), "RECONCILE_FIRST")
        for ref, order in d["orders"].items():
            require(order["state"] in ("paid", "canceled"), "UNSETTLED_ORDER")
            if d["backend"] == "xui":
                obj = provider(d, "payments/" + order["payment"])
                paid = verify(d, ref, obj)
                require(paid if order["state"] == "paid" else obj["status"] == "canceled")
        require(not sync(v, recovery_verified=True) and all(op["state"] == "verified" for op in d["operations"].values()))
    backup(v, directory, keyfile, True)
    d["phase"] = "active"
    d["history"].append(dict(activated=now(), reconciliation=confirmation))
    v.commit()
