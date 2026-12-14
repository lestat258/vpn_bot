"""Run from the installed directory. No external requests or service credentials."""
import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit


def fetch(root, home, url, expected):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = [str(root / "vpn4us2"), "--home", str(home), "serve", "--port", str(port)]
    server = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                conn.request("GET", urlsplit(url).path)
                response = conn.getresponse()
                assert response.status == expected
                return base64.b64decode(response.read())
            except ConnectionRefusedError:
                time.sleep(0.03)
            finally:
                conn.close()
        raise RuntimeError("START_TIMEOUT")
    finally:
        server.terminate()
        out, err = server.communicate(timeout=5)
        assert not out and not err


def drill(root, tmp):
    key, dest = tmp / "key", tmp / "external"
    dest.mkdir()
    flags = ["--key", str(key), "--destination", str(dest)]
    home = tmp / "original"

    def run(*args, ok=True):
        result = subprocess.run([str(root / "vpn4us2"), "--home", str(home), *args],
                                capture_output=True, timeout=15, text=True)
        if (result.returncode == 0) != ok:
            raise RuntimeError(args[0], result.stderr)
        return result.stdout.strip()

    example = root / "vpn4us_next/example.json"
    run("setup", "--config", example, "--key", key)
    run("diagnose")
    run("activate", *flags)
    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(lambda i: run("simulate", "same", "777", "month", "15001",
                                          tmp / f"link{i}"), range(4)))
    assert len(set(ids)) == 1
    links = list(tmp.glob("link*"))
    assert len(links) == 1
    url = links[0].read_text()
    run("worker", "--once", *flags)
    original = fetch(root, home, url, 200)
    assert original.count(b"vless://") == 2
    archive = run("backup", *flags)
    snapshot = json.loads(run("status"))["last_backup"]
    home.rename(tmp / "offline")
    started = time.monotonic()
    age = time.time_ns() // 1000000 - snapshot
    home = tmp / "replacement"
    run("restore", archive, "--key", key)
    fetch(root, home, url, 404)
    run("sync", ok=False)
    run("activate", *flags, ok=False)
    infra = json.loads(example.read_text())["profile"]["infrastructure"]
    infra["panels"][0]["instance_id"] = "replacement"
    for r in infra["routes"]:
        r["panel_instance_id"] = "replacement"
    path = tmp / "infra.json"
    path.write_text(json.dumps(infra))
    proposal = run("plan", path, "de", "nl")
    path.write_text(proposal)
    run("apply", path, "--isolated", json.loads(proposal)["hash"])
    audit = json.loads(run("audit"))
    assert len(audit["ledger"]) == 1 and audit["ledger"]["same"]["sid"] == ids[0]
    run("activate", *flags, "--reconciled", audit["reconciliation"])
    assert fetch(root, home, url, 200) == original
    elapsed = time.monotonic() - started
    assert run("simulate", "same", "777", "month", "15001", tmp / "again") == ids[0]
    assert not (tmp / "again").exists()
    print(f"PASS: snapshot age {age} ms, recovery {elapsed:.3f} s, lost events 0")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    with tempfile.TemporaryDirectory() as work:
        drill(Path(__file__).resolve().parents[1], Path(work))
