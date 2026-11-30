"""Independent STABLE control socket worker and read-only downloader entry."""
import grp
import logging
import sys
from release_control import Controller,serve
from release_completion import publish
from release_download import run
from release_panel2 import STATE,make_engine,systemctl

def completion(event_id,action,revision,outcome,installed):
    publish(STATE/"notice-outbox",grp.getgrnam("vpn4us").gr_gid,
            event_id,action,revision,outcome,installed)
    try:
        systemctl("--no-block","start","vpn4us-update-notices.service")
    except Exception:
        logging.warning("Completion notification queued for timer delivery")

def main():
    engine=make_engine()
    controller=Controller(engine,completion=completion)
    if sys.argv[1:]==["download"]:
        print("Release download:",run(controller,STATE/"download-repo.git"))
    elif sys.argv[1:]==["control"]:
        serve(sys.stdin.buffer,sys.stdout.buffer,controller)
    else:
        raise ValueError("Invalid STABLE worker mode")

if __name__=="__main__":
    main()
