"""Loopback acceptance. Only the public HTTPS example site receives a test HEAD."""
from contextlib import ExitStack
from pathlib import Path
import base64
import http.client
import json
import socket
import secrets
import struct
import ssl
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from vpn4us_next.phone_trial import XRAY, configs, free_port, launch, start, wait_for


def dns_check(host, port, proto):
    ident = secrets.token_bytes(2)
    query = ident + bytes.fromhex("01000001000000000000") + b"\x07example\x03com\x00\x00\x01\x00\x01"
    with socket.socket(socket.AF_INET, proto) as sock:
        sock.settimeout(4)
        sock.connect((host, port))
        if proto == socket.SOCK_DGRAM:
            sock.send(query)
            result = sock.recv(4096)
        else:
            sock.sendall(struct.pack("!H", len(query)) + query)
            length = sock.recv(2, socket.MSG_WAITALL)
            if len(length) != 2:
                raise RuntimeError("DNS_STREAM_CLOSED")
            result = sock.recv(struct.unpack("!H", length)[0], socket.MSG_WAITALL)
        if (len(result) < 12 or result[:2] != ident or not result[2] & 128 or
                result[3] & 15 or result[6:8] == bytes(2)):
            raise RuntimeError("BAD_DNS_ANSWER")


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
        ip_port = free_port()
        dns_port = free_port()
        client["inbounds"].extend([
            dict(listen=host, port=ip_port, protocol="tunnel",
                 settings=dict(address=socket.gethostbyname("example.com"), port=443, network="tcp")),
            dict(listen=host, port=dns_port, protocol="tunnel",
                 settings=dict(address="1.1.1.1", port=53, network="tcp,udp"))])
        path = f / "client.json"
        path.write_text(json.dumps(client))
        cli = start(stack, [XRAY, "run", "-c", str(path)], f)
        time.sleep(.5)
        if any(p.poll() is not None for p in (cli, nginx, xray)):
            raise RuntimeError("PROCESS_EXITED")
        for target in (local, ip_port):
            with socket.create_connection((host, target), timeout=10) as raw:
                with ssl.create_default_context().wrap_socket(raw, server_hostname="example.com") as https:
                    https.sendall(b"HEAD / HTTP/1.1\r\nHost: example.com\r\nConnection: close\r\n\r\n")
                    if not https.makefile("rb").readline(128).startswith(b"HTTP/1.1 200"):
                        raise RuntimeError("WEB_CHECK_FAILED")
            print("HTTPS domain OK" if target == local else "HTTPS direct IPv4 OK")
        for proto in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
            dns_check(host, dns_port, proto)
            print("DNS UDP OK" if proto == socket.SOCK_DGRAM else "DNS TCP OK")
    print("PASS HTTPS subscription, invalid URL 404, WebSocket VLESS and verified HTTPS HEAD 200")


if __name__ == "__main__":
    check()
