"""Loopback acceptance. Only the public HTTPS example site receives a test HEAD."""
from contextlib import ExitStack
from pathlib import Path
import base64
import http.client
import json
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from vpn4us_next.phone_trial import XRAY, configs, free_port, launch, start, wait_for


def check():
    host = "127.0.0.1"
    with tempfile.TemporaryDirectory() as work, ExitStack() as stack:
        f = Path(work)
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                        "-days", "1", "-subj", "/CN=localhost", "-addext",
                        "subjectAltName=IP:127.0.0.1,DNS:localhost", "-keyout", str(f / "key"),
                        "-out", str(f / "cert")], check=True, capture_output=True)
        upstream, port, local = free_port(), free_port(), free_port()
        if len({upstream, port, local}) != 3:
            raise RuntimeError("PORT_COLLISION")
        url, expected = configs(f, f, host, host, port, upstream, host)
        xray, nginx = launch(stack, f, upstream)
        wait_for(port, nginx)
        c = http.client.HTTPSConnection(host, port, timeout=5,
                                        context=ssl.create_default_context(cafile=f / "cert"))
        c.request("GET", urlsplit(url).path)
        r = c.getresponse()
        uri = base64.b64decode(r.read()).decode()
        if r.status != 200 or uri != expected or r.getheader("Cache-Control") != "no-store":
            raise RuntimeError("BAD_SUBSCRIPTION")
        c.request("GET", "/invalid")
        if c.getresponse().status != 404:
            raise RuntimeError("INVALID_URL_ACCEPTED")
        c.close()
        link = urlsplit(uri)
        options = parse_qs(link.query)
        client = dict(log=dict(loglevel="none"),
                      inbounds=[dict(listen=host, port=local, protocol="tunnel",
                                     settings=dict(address="example.com", port=443, network="tcp"))],
                      outbounds=[dict(protocol="vless", settings=dict(vnext=[
                         dict(address=link.hostname, port=link.port,
                              users=[dict(id=link.username, encryption="none")])]),
                         streamSettings=dict(network=options["type"][0], security=options["security"][0],
                              wsSettings=dict(path=options["path"][0], host=options["host"][0]),
                              tlsSettings=dict(serverName=options["sni"][0], alpn=["http/1.1"],
                                  disableSystemRoot=True, certificates=[
                                      dict(certificateFile=str(f / "cert"), usage="verify")])))])
        path = f / "client.json"
        path.write_text(json.dumps(client))
        cli = start(stack, [XRAY, "run", "-c", str(path)], f)
        time.sleep(.5)
        if any(p.poll() is not None for p in (cli, nginx, xray)):
            raise RuntimeError("PROCESS_EXITED")
        with socket.create_connection((host, local), timeout=10) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname="example.com") as https:
                https.sendall(b"HEAD / HTTP/1.1\r\nHost: example.com\r\nConnection: close\r\n\r\n")
                if not https.makefile("rb").readline(128).startswith(b"HTTP/1.1 200"):
                    raise RuntimeError("WEB_CHECK_FAILED")
    print("PASS HTTPS subscription, invalid URL 404, WebSocket VLESS and verified HTTPS HEAD 200")


if __name__ == "__main__":
    check()
