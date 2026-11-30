"""Fixed service adapter for the isolated node1 test bot.

Run as root from a trusted copy outside the application. This is a CLI
bootstrap, not a Telegram command endpoint.
"""
import argparse
import http.client
import os
import socket
import subprocess
import time
from pathlib import Path

from release_engine import Engine
from release_manifest import require, SHA40
from release_transaction import trusted_directory, destination

APP = Path("/opt/vpn4us-test")
STATE = Path("/var/lib/vpn4us-updater")
DB = Path("/var/lib/vpn4us-test/data/data.db")
UNITS = ("vpn4us-test-admin.service", "vpn4us-test-webhook.service", "vpn4us-test-bot.service")


def systemctl(*args):
    return subprocess.run(["/usr/bin/systemctl", *args], check=True, capture_output=True,
                          text=True, timeout=90).stdout.strip()


def http_ok(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class NodeServices:
    def preflight(self):
        for unit in UNITS:
            require(systemctl("show", "-p", "WorkingDirectory", "--value", unit) == str(APP),
                    "Unexpected application directory")
            require(systemctl("show", "-p", "User", "--value", unit) == "vpn4us-test",
                    "Unexpected service user")
            require(not systemctl("show", "-p", "TriggeredBy", "--value", unit),
                    "Service has external trigger")
        self.health()

    def stop(self):
        # Stop the bot first; no live service name is ever accepted as input.
        systemctl("stop", UNITS[2], UNITS[1], UNITS[0])

    def start(self):
        systemctl("start", UNITS[0], UNITS[1])
        systemctl("start", UNITS[2])

    def health(self):
        deadline = time.monotonic() + 40
        consecutive = 0
        while time.monotonic() < deadline:
            try:
                for unit in UNITS:
                    systemctl("is-active", "--quiet", unit)
                healthy = http_ok(18000) and http_ok(18081)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                healthy = False
            consecutive = consecutive + 1 if healthy else 0
            if consecutive >= 3:
                return
            time.sleep(2)
        raise RuntimeError("Test services did not become healthy")

    def invalidate_cache(self, manifest):
        for entry in manifest["files"]:
            if not entry["path"].endswith(".py"):
                continue
            path = destination(APP, entry["path"])
            cache = path.parent / "__pycache__"
            if cache.is_symlink():
                raise ValueError("Cache directory symlink refused")
            if cache.exists():
                trusted_directory(cache)
                for compiled in cache.glob(path.stem + ".*.pyc"):
                    compiled.unlink()


def main():
    require(os.geteuid() == 0 and socket.gethostname().split(".")[0] == "node1",
            "This adapter is for node1 only")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "rollback", "recover"))
    parser.add_argument("revision", nargs="?")
    args = parser.parse_args()
    state = trusted_directory(STATE)
    require(args.revision is None if args.action == "recover" else
            isinstance(args.revision, str) and SHA40.fullmatch(args.revision), "Invalid revision")
    engine = Engine(app=APP, state=state, db=DB, public_key=state / "test-public.pem",
                    channel="test", services=NodeServices(),
                    lock_path="/run/vpn4us-test-release.lock")
    if args.action == "install":
        packages = trusted_directory(state / "packages")
        package = trusted_directory(packages / args.revision)
        transaction = engine.install(package, args.revision)
    elif args.action == "rollback":
        transaction = engine.rollback(args.revision)
    else:
        # Recovery must check fixed service identity even if services are down.
        for unit in UNITS:
            require(systemctl("show", "-p", "WorkingDirectory", "--value", unit) == str(APP),
                    "Unexpected application directory")
            require(systemctl("show", "-p", "User", "--value", unit) == "vpn4us-test",
                    "Unexpected service user")
            require(not systemctl("show", "-p", "TriggeredBy", "--value", unit),
                    "Service has external trigger")
        transaction = engine.recover()
    print("Transaction:", transaction.name)
    print("Installed:", engine.revision())


if __name__ == "__main__":
    main()
