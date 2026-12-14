"""Loopback-only test of a VLESS/TLS client and server using ephemeral credentials."""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


def loop_socket():
    sock = socket.socket()
    sock.settimeout(5)
    sock.bind(("127.0.0.1", 0))
    return sock


@contextmanager
def process(binary, folder, name, config):
    path = folder / (name + ".json")
    path.write_text(json.dumps(config))
    with subprocess.Popen([binary, "run", "-c", str(path)], cwd=folder,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
        try:
            yield p
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()


def check(binary):
    host = "127.0.0.1"
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        cert, key = str(folder / "tls.crt"), str(folder / "tls.key")
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                        "-days", "1", "-subj", "/CN=localhost", "-addext",
                        "subjectAltName=IP:127.0.0.1,DNS:localhost", "-keyout", key, "-out", cert],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with loop_socket() as a, loop_socket() as b:
            port, local = a.getsockname()[1], b.getsockname()[1]
        user = dict(id=str(uuid4()), flow="xtls-rprx-vision")
        stream = dict(network="tcp", security="tls")
        server = dict(inbounds=[dict(listen=host, port=port, protocol="vless",
                      settings=dict(clients=[user], decryption="none"),
                      streamSettings=dict(stream, tlsSettings=dict(certificates=[
                          dict(certificateFile=cert, keyFile=key)])))],
                      outbounds=[dict(protocol="blackhole", settings=dict(response=dict(type="http")))])
        client = dict(inbounds=[dict(listen=host, port=local, protocol="tunnel",
                      settings=dict(address="example.invalid", port=80, network="tcp"))],
                      outbounds=[dict(protocol="vless", settings=dict(vnext=[
                          dict(address=host, port=port, users=[dict(user, encryption="none")])]),
                          streamSettings=dict(stream, tlsSettings=dict(serverName="localhost",
                              disableSystemRoot=True, certificates=[dict(certificateFile=cert, usage="verify")])))])
        with process(binary, folder, "server", server) as srv, process(binary, folder, "client", client) as cli:
            for _ in range(60):
                if srv.poll() is not None or cli.poll() is not None:
                    raise RuntimeError("XRAY_START_FAILED")
                try:
                    sender = socket.create_connection((host, local), timeout=5)
                    break
                except ConnectionRefusedError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("CLIENT_TIMEOUT")
            with sender:
                sender.sendall(b"GET / HTTP/1.1\r\nHost: example.invalid\r\nConnection: close\r\n\r\n")
                status = sender.makefile("rb").readline(128)
                if not status.startswith(b"HTTP/1.1 403"):
                    raise RuntimeError("EXPECTED_LOCAL_DENIAL")
    print("PASS loopback VLESS TLS Vision: local HTTP 403 received, no egress")


if __name__ == "__main__":
    check(str(Path(sys.argv[1]).resolve(strict=True)))
