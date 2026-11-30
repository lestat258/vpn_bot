"""Fixed STABLE adapter for panel2. Never touches VPN nodes or arbitrary services."""
import http.client
import os
import socket
import subprocess
import time
from pathlib import Path

from release_engine import Engine
from release_manifest import require
from release_transaction import trusted_directory, destination

APP=Path("/opt/vpn4us")
DATA=Path("/var/lib/vpn4us/data")
STATE=Path("/var/lib/vpn4us-updater")
DB=DATA/"data.db"
LOCK="/run/vpn4us-release.lock"
UNITS=("vpn-admin.service","vpn-webhook.service","vpn-bot.service")
PATHS=("vpn-bot.path","vpn-webhook.path")
TIMERS=("vpn4us-db-backup.timer","vpn4us-expiry-reminders.timer")
JOBS=("vpn4us-db-backup.service","vpn4us-expiry-reminders.service")
TRIGGERS=PATHS+TIMERS
EXPECTED_TRIGGER={UNITS[0]:"",UNITS[1]:PATHS[1],UNITS[2]:PATHS[0]}

def systemctl(*args):
    return subprocess.run(["/usr/bin/systemctl",*args],check=True,capture_output=True,
                          text=True,timeout=90).stdout.strip()

def prop(unit,name):
    return systemctl("show","-p",name,"--value",unit)

def require_host():
    require(os.geteuid()==0 and socket.gethostname().split(".")[0]=="panel2","STABLE panel2 only")

def http_ok(port):
    c=http.client.HTTPConnection("127.0.0.1",port,timeout=2)
    try:
        c.request("GET","/health")
        response=c.getresponse()
        return response.status==200
    except (OSError,http.client.HTTPException):
        return False
    finally:
        c.close()

def live_environment(unit):
    pid=int(prop(unit,"MainPID"))
    require(pid>0,"Service has no main process")
    env=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    require(b"VPN4US_DATA_DIR="+os.fsencode(DATA) in env and
            b"VPN4US_PAYMENT_MODE=live" in env,"Unexpected production runtime identity")

class StableServices:
    paused=False

    def identities(self):
        for unit in (*UNITS,*JOBS):
            require(prop(unit,"WorkingDirectory")==str(APP),"Unexpected app directory: "+unit)
            require(prop(unit,"User")=="vpn4us","Unexpected service user: "+unit)
        for unit,trigger in EXPECTED_TRIGGER.items():
            require(prop(unit,"TriggeredBy")==trigger,"Unexpected service trigger: "+unit)
        for path,unit in zip(PATHS,(UNITS[2],UNITS[1])):
            require(prop(path,"Triggers")==unit,"Unexpected path target")
            require(prop(path,"Paths")==str(DATA/"services.enabled")+" (PathExists)","Unexpected path condition")
        for timer,job in zip(TIMERS,JOBS):
            require(prop(timer,"Triggers")==job,"Unexpected maintenance timer target")

    def preflight(self):
        self.identities()
        require((DATA/"services.enabled").is_file() and not (DATA/"services.enabled").is_symlink(),"Service enable marker missing")
        for trigger in TRIGGERS:
            systemctl("is-active","--quiet",trigger)
        for job in JOBS:
            require(prop(job,"ActiveState") in ("inactive","active","activating","deactivating"),"Maintenance job failed")
        self.health()

    def stop(self):
        self.identities()
        self.paused=True
        # Paths must be stopped before their services or they may immediately re-launch.
        systemctl("stop",*TRIGGERS)
        for trigger in TRIGGERS:
            require(prop(trigger,"ActiveState")=="inactive","Trigger not stopped")
        deadline=time.monotonic()+320
        while time.monotonic()<deadline:
            states=[prop(job,"ActiveState") for job in JOBS]
            if all(state=="inactive" for state in states):
                break
            if any(state=="failed" for state in states):
                raise RuntimeError("Maintenance job failed; inspect before recovery")
            time.sleep(2)
        else:
            raise RuntimeError("Maintenance job still running")
        systemctl("stop",UNITS[2],UNITS[1],UNITS[0])
        for unit in UNITS:
            require(prop(unit,"ActiveState")=="inactive","Application service not stopped")

    def start(self):
        self.identities()
        systemctl("start",UNITS[0],UNITS[1])
        systemctl("start",UNITS[2])

    def health(self):
        deadline=time.monotonic()+45
        consecutive=0
        while time.monotonic()<deadline:
            try:
                for unit in UNITS:
                    systemctl("is-active","--quiet",unit)
                    live_environment(unit)
                healthy=http_ok(8000) and http_ok(8081)
            except (OSError,ValueError,subprocess.SubprocessError):
                healthy=False
            consecutive=consecutive+1 if healthy else 0
            if consecutive>=3:
                if self.paused:
                    systemctl("start",*TRIGGERS)
                    for trigger in TRIGGERS:
                        systemctl("is-active","--quiet",trigger)
                    self.paused=False
                return
            time.sleep(2)
        raise RuntimeError("STABLE services did not become healthy")

    def invalidate_cache(self,manifest):
        for entry in manifest["files"]:
            if entry["path"].endswith(".py"):
                path=destination(APP,entry["path"])
                cache=path.parent/"__pycache__"
                require(not cache.is_symlink(),"Cache directory symlink refused")
                if cache.exists():
                    trusted_directory(cache)
                    for compiled in cache.glob(path.stem+".*.pyc"):
                        compiled.unlink()

def make_engine():
    require_host()
    return Engine(app=APP,state=STATE,db=DB,public_key=STATE/"stable-public.pem",
                  channel="stable",services=StableServices(),lock_path=LOCK)
