"""Socket-activated worker for the test node; no arbitrary commands."""
import os
import socket
import sys
import time
from pathlib import Path

from release_control import Controller, serve
from release_engine import Engine
from release_manifest import require
from release_node1 import APP, STATE, DB, UNITS, NodeServices, systemctl

TIMERS = ("vpn4us-test-db-backup.timer", "vpn4us-test-expiry-reminders.timer")
JOBS = ("vpn4us-test-db-backup.service", "vpn4us-test-expiry-reminders.service")


class MaintenanceServices(NodeServices):
    paused = False

    def identities(self):
        for unit in (*UNITS, *JOBS):
            require(systemctl("show","-p","WorkingDirectory","--value",unit) == str(APP),
                    "Unexpected application directory")
            require(systemctl("show","-p","User","--value",unit) == "vpn4us-test",
                    "Unexpected service user")
        for unit in UNITS:
            require(not systemctl("show","-p","TriggeredBy","--value",unit), "Unexpected trigger")

    def preflight(self):
        self.identities()
        for timer in TIMERS:
            systemctl("is-active","--quiet",timer)
        super().preflight()

    def stop(self):
        self.identities()
        self.paused = True
        systemctl("stop", *TIMERS)
        deadline = time.monotonic() + 320
        while time.monotonic() < deadline:
            if all(systemctl("show","-p","ActiveState","--value",job) == "inactive" for job in JOBS):
                break
            time.sleep(2)
        else:
            raise RuntimeError("Maintenance job has not finished")
        super().stop()

    def health(self):
        super().health()
        if self.paused:
            systemctl("start", *TIMERS)
            for timer in TIMERS:
                systemctl("is-active","--quiet",timer)
            self.paused = False


def main():
    require(os.geteuid() == 0 and socket.gethostname().split(".")[0] == "node1",
            "Worker is restricted to node1")
    engine = Engine(app=APP,state=STATE,db=DB,public_key=STATE/"test-public.pem",
                    channel="test",services=MaintenanceServices(),
                    lock_path="/run/vpn4us-test-release.lock")
    serve(sys.stdin.buffer,sys.stdout.buffer,Controller(engine))


if __name__ == "__main__":
    main()
