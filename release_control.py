"""Bounded local updater command protocol.

A separate, trusted systemd worker will call serve(). No shell, file paths,
URLs, service names or package commands are accepted from the client.
Only a locally staged, signed and explicitly approved release is installable.
"""
import json
import logging
import time
import re
from uuid import uuid4
from pathlib import Path

from release_engine import locked
from release_manifest import SHA40, require, read_regular, verify
import release_transaction as tx

COMMAND = re.compile(rb"(INSTALL|ROLLBACK) ([0-9a-f]{40})\n")
MAX_REQUEST = 64
MAX_REPLY = 1024


def parse_request(raw):
    if raw == b"STATUS\n":
        return "status", None
    if raw == b"REFRESH\n":
        return "refresh", None
    match = COMMAND.fullmatch(raw)
    if not match:
        raise ValueError("Invalid request")
    return match[1].decode().lower(), match[2].decode()


def trusted_file(path):
    path = Path(path)
    tx.trusted_directory(path.parent)
    tx.metadata(path)
    return path


class Controller:
    """Root-owned state, fixed package directory and independently pinned key.

    control.lock is held across admission and execution. Engine additionally
    holds its deployment lock, shared with manual maintenance.
    """
    def __init__(self, engine, *, completion=None, refresh=None):
        self.engine = engine
        self.completion = completion
        self.refresh = refresh
        self.state = tx.trusted_directory(engine.state)
        self.approved = self.state / "approved-revision"
        self.result = self.state / "control-result.json"
        self.lock = self.state / "control.lock"

    def candidate(self):
        if not self.approved.exists() and not self.approved.is_symlink():
            return None
        trusted_file(self.approved)
        target = read_regular(self.state, self.approved.name, 64).decode().strip()
        require(SHA40.fullmatch(target), "Invalid approval")
        return target

    def package(self, target):
        require(isinstance(target, str) and SHA40.fullmatch(target), "Invalid revision")
        package = tx.trusted_directory(tx.trusted_directory(self.state / "packages") / target)
        for item in package.rglob("*"):
            if item.is_dir() and not item.is_symlink():
                tx.trusted_directory(item)
            else:
                tx.metadata(item)
        return package

    def verify_candidate(self, target):
        require(self.candidate() == target, "Candidate not approved")
        package = self.package(target)
        trusted_file(self.engine.public_key)
        manifest, changes = verify(package, self.engine.public_key, self.engine.app,
                                   channel=self.engine.channel, installed=self.engine.revision(),
                                   candidate=target)
        for entry in manifest["files"]:
            require(tx.current(self.engine.app, entry["path"])[0] == entry["before"], "Source drift")
        for path, _, new in changes:
            if path.endswith(".py"):
                compile(new, path, "exec")
        return package

    def rollback_ready(self, installed):
        if not self.engine.last.exists():
            return False
        trusted_file(self.engine.last)
        transaction = self.engine.lookup(read_regular(self.state, self.engine.last.name, 200).decode().strip())
        manifest, _ = tx.load(transaction)
        if (manifest["channel"] != self.engine.channel or manifest["target"] != installed
                or tx.read_phase(transaction) != "committed"):
            return False
        self.engine.check_sources(transaction, "after")
        return True

    def last_result(self):
        if not self.result.exists():
            return None
        data = json.loads(read_regular(self.state, self.result.name, MAX_REPLY))
        require(isinstance(data, dict) and set(data) == {"action","revision","state"}, "Invalid status")
        require(data["action"] in ("install","rollback") and SHA40.fullmatch(data["revision"])
                and data["state"] in ("accepted","succeeded","failed","recovery_required"), "Invalid status")
        return data

    def save_result(self, action, revision, state):
        tx.atomic_write(self.result, json.dumps({"action":action,"revision":revision,"state":state},
                                               separators=(",",":")).encode())

    def status(self):
        installed = self.engine.revision()
        result = self.last_result()
        pending = self.engine.pending.exists() or self.engine.pending.is_symlink()
        # A worker killed after acceptance must not silently retry.
        interrupted = bool(result and result["state"] in ("accepted", "recovery_required"))
        recovery = pending or interrupted
        candidate = None
        installable = rollbackable = False
        if not recovery:
            try:
                candidate = self.candidate()
                if candidate and candidate != installed:
                    self.verify_candidate(candidate)
                    installable = True
            except (OSError, ValueError, RuntimeError, SyntaxError):
                installable = False
            try:
                rollbackable = self.rollback_ready(installed)
            except (OSError, ValueError, RuntimeError):
                rollbackable = False
        return {"state":"ready","installed":installed,"candidate":candidate,
                "installable":installable,"rollbackable":rollbackable,
                "recovery_required":recovery,"last":result}

    def request_refresh(self):
        """Schedule the fixed trusted downloader; no target or install action."""
        if self.refresh is None:
            return {"state":"rejected"}
        try:
            with locked(self.state/"refresh.lock"):
                with locked(self.lock):
                    result=self.last_result()
                    if (self.engine.pending.exists() or self.engine.pending.is_symlink()
                            or (result and result["state"] in ("accepted","recovery_required"))):
                        return {"state":"rejected"}
                    marker=self.state/"refresh-requested-at"
                    now=int(time.time())
                    if marker.exists() or marker.is_symlink():
                        trusted_file(marker)
                        raw=read_regular(self.state,marker.name,32).decode().strip()
                        require(raw.isascii() and raw.isdigit() and len(raw)<=16,"Invalid refresh marker")
                        if now-int(raw)<30:
                            return {"state":"busy"}
                    tx.atomic_write(marker,(str(now)+"\n").encode())
                # The downloader takes control.lock itself. Never launch while
                # holding it, and never wait for download completion here.
                self.refresh()
                return {"state":"refresh_requested"}
        except BlockingIOError:
            return {"state":"busy"}
        except Exception as exc:
            logging.warning("Trusted refresh request refused: %s",type(exc).__name__)
            return {"state":"rejected"}

    def handle(self, raw, reply):
        try:
            action, revision = parse_request(raw)
        except ValueError:
            reply({"state":"rejected"})
            return
        if action=="refresh":
            reply(self.request_refresh())
            return
        admitted = False
        try:
            with locked(self.lock):
                if action == "status":
                    reply(self.status())
                    return
                status = self.status()
                if action == "install":
                    require(status["installable"] and status["candidate"] == revision, "Release not admitted")
                    package = self.verify_candidate(revision)
                else:
                    require(status["rollbackable"] and status["installed"] == revision, "Rollback not admitted")
                operation_id = uuid4().hex
                self.save_result(action, revision, "accepted")
                admitted = True
                # A disconnected client must not cancel an accepted operation.
                try:
                    reply({"state":"accepted","action":action,"revision":revision})
                except OSError:
                    pass
                try:
                    if action == "install":
                        self.engine.install(package, revision)
                    else:
                        self.engine.rollback(revision)
                except Exception:
                    pending = self.engine.pending.exists() or self.engine.pending.is_symlink()
                    outcome = "recovery_required" if pending else "failed"
                else:
                    outcome = "succeeded"
                self.save_result(action, revision, outcome)
                if self.completion is not None:
                    try:
                        self.completion(operation_id, action, revision, outcome, self.engine.revision())
                    except Exception:
                        # Notification trouble must not rewrite a completed transaction.
                        logging.exception("Updater completion event could not be published")
        except BlockingIOError:
            if not admitted:
                reply({"state":"busy"})
        except (ValueError, OSError, RuntimeError, SyntaxError):
            if not admitted:
                reply({"state":"rejected"})



def serve(source, destination, controller):
    sent = False
    def reply(payload):
        nonlocal sent
        if sent:
            return
        data = json.dumps(payload, separators=(",",":")).encode() + b"\n"
        require(len(data) <= MAX_REPLY, "Reply too large")
        sent = True
        destination.write(data)
        destination.flush()
    controller.handle(source.readline(MAX_REQUEST + 1), reply)
