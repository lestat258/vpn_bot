#!/usr/bin/env python3
"""Root-only, one-time normalization of tracked release source permissions.

Never change ownership, content, data, secrets, or unknown paths. Use a
trusted local Git checkout and the independently maintained installed marker.
Default is dry-run. No network, imports from the application, or package code.
"""
import argparse
import errno
import grp
import hashlib
import os
import pwd
import re
import stat
import subprocess
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

SHA=re.compile(r"[0-9a-f]{40}")
NAME=re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
DIRS={"handlers","keyboards","admin_modules","services","utils","templates","static"}
BLOCK={"config.py","settings.py","secrets.py","local_config.py",
       "release_check_worker.py","release_manifest.py","release_transaction.py",
       "release_install_worker.py","release_sign.py","release_build.py",
       "release_engine.py","release_node1.py","release_control.py",
       "release_control_worker.py","release_completion.py","release_completion_notify.py",
       "release_bundle.py","release_download.py"}
MAX_FILE=4*1024*1024
CHANNELS={"test":Path("/opt/vpn4us-test"),"stable":Path("/opt/vpn4us")}
STATE=Path("/var/lib/vpn4us-updater/installed-revision")


def allowed(value):
    p=PurePosixPath(value)
    if not value or len(value)>200 or p.is_absolute() or p.as_posix()!=value or any(
        not NAME.fullmatch(x) or x in (".","..") or x.startswith(("test_","local_","secret","__pycache__")) for x in p.parts):
        return False
    if len(p.parts)==1:
        return p.suffix==".py" and p.name not in BLOCK
    if p.parts[0] not in DIRS:
        return False
    suffixes={".html"} if p.parts[0]=="templates" else {".css",".js"} if p.parts[0]=="static" else {".py"}
    return p.suffix in suffixes


def root_group_exclusive():
    return (not any(p.pw_gid==0 and p.pw_uid!=0 for p in pwd.getpwall())
            and all(pwd.getpwnam(name).pw_uid==0 for name in grp.getgrgid(0).gr_mem))


def no_acl(fd):
    for name in ("system.posix_acl_access","system.posix_acl_default"):
        try:
            os.getxattr(fd,name)
        except OSError as exc:
            if exc.errno not in (errno.ENODATA,errno.ENOTSUP,errno.EOPNOTSUPP):
                raise
        else:
            raise ValueError("Extended ACL refused")


def check(fd,*,directory,owner,group,exclusive):
    st=os.fstat(fd)
    mode=stat.S_IMODE(st.st_mode)
    if st.st_uid!=owner or mode&0o7002 or (not directory and st.st_nlink!=1):
        raise ValueError("Unsafe source ownership or mode")
    if directory and not stat.S_ISDIR(st.st_mode) or not directory and not stat.S_ISREG(st.st_mode):
        raise ValueError("Nonregular source")
    if mode&0o020:
        if st.st_gid!=group or not exclusive:
            raise ValueError("Writable nonexclusive group refused")
        no_acl(fd)
    return mode


def blob(fd):
    st=os.fstat(fd)
    if not 0<=st.st_size<=MAX_FILE:
        raise ValueError("Oversized source")
    with os.fdopen(os.dup(fd),"rb") as stream:
        stream.seek(0)
        data=stream.read(MAX_FILE+1)
    if len(data)!=st.st_size:
        raise ValueError("Source size changed")
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()


def normalize(app,entries,*,apply=False,owner=0,group=0,exclusive=False):
    """Testable FD-based preflight; chmod only after ALL source hashes match."""
    if not entries or any(not allowed(path) or not SHA.fullmatch(oid) for path,oid in entries.items()):
        raise ValueError("Invalid source inventory")
    with ExitStack() as stack:
        def opened(path,flags,dir_fd=None):
            fd=os.open(path,flags|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=dir_fd)
            stack.callback(os.close,fd)
            return fd
        dirs={():opened(app,os.O_RDONLY|os.O_DIRECTORY)}
        verified=[]
        checked={}
        for path,expected in sorted(entries.items()):
            parts=PurePosixPath(path).parts
            for n in range(len(parts)):
                key=parts[:n]
                if key not in dirs:
                    dirs[key]=opened(key[-1],os.O_RDONLY|os.O_DIRECTORY,dirs[key[:-1]])
                fd=dirs[key]
                if key not in checked:
                    mode=check(fd,directory=True,owner=owner,group=group,exclusive=exclusive)
                    checked[key]=mode
                    if mode&0o020:
                        verified.append(("/".join(key) or ".",fd,mode,None))
            fd=opened(parts[-1],os.O_RDONLY,dirs[parts[:-1]])
            mode=check(fd,directory=False,owner=owner,group=group,exclusive=exclusive)
            if blob(fd)!=expected:
                raise ValueError("Source content differs: "+path)
            if mode&0o020:
                verified.append((path,fd,mode,expected))
        # Verify again before touching any permission. Never chmod a path name.
        for path,fd,mode,expected in verified:
            if check(fd,directory=expected is None,owner=owner,group=group,exclusive=exclusive)!=mode:
                raise ValueError("Mode changed: "+path)
            if expected is not None and blob(fd)!=expected:
                raise ValueError("Content changed: "+path)
        if apply:
            for path,fd,mode,expected in verified:
                os.fchmod(fd,mode&~0o020)
                if expected is not None and blob(fd)!=expected:
                    raise ValueError("Content changed after normalization: "+path)
        return [(path,mode,mode&~0o020) for path,_,mode,_ in verified]


def trusted(path):
    p=Path(path).absolute()
    for part in [p,*p.parents]:
        st=part.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=0 or st.st_mode&0o022:
            raise ValueError("Untrusted Git repository or ancestor")
    return p


def inventory(repo,revision):
    if not SHA.fullmatch(revision):
        raise ValueError("Invalid installed revision")
    raw=subprocess.check_output(
        ["/usr/bin/git","-c","core.hooksPath=/dev/null","-c","core.fsmonitor=false","-C",str(repo),
         "ls-tree","-r","-z",revision],env={"PATH":"/usr/bin:/bin","HOME":"/root",
         "GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_OPTIONAL_LOCKS":"0"},timeout=30)
    entries={}
    for line in raw.split(b"\0"):
        if not line:
            continue
        meta,path=line.split(b"\t",1)
        path=path.decode("utf-8")
        if not allowed(path):
            continue
        mode,kind,oid=meta.decode("ascii").split()
        if mode not in ("100644","100755") or kind!="blob" or not SHA.fullmatch(oid):
            raise ValueError("Nonregular tracked source: "+path)
        entries[path]=oid
    return entries


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel",choices=CHANNELS,required=True)
    parser.add_argument("--repo",required=True)
    parser.add_argument("--revision",required=True)
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--lock",help="Exact deployment lock from the trusted installed adapter; required for STABLE")
    args=parser.parse_args()
    if os.geteuid()!=0 or not root_group_exclusive():
        raise SystemExit("Root-only group required")
    expected_host={"test":"node1","stable":"panel2"}[args.channel]
    if os.uname().nodename.split(".")[0]!=expected_host:
        raise SystemExit("Unexpected host")
    trusted(STATE.parent)
    st=STATE.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or st.st_mode&0o022 or STATE.read_text().strip()!=args.revision:
        raise SystemExit("Installed revision does not match approval")
    repo=trusted(args.repo)
    if (repo/".git").exists():
        trusted(repo/".git")
    entries=inventory(repo,args.revision)
    # Root-owned updater lock: do not race a release installation or download.
    # This utility is intended for a maintenance window, with update timers idle.
    import fcntl
    lock=args.lock or ("/run/vpn4us-test-release.lock" if args.channel=="test" else "")
    if not re.fullmatch(r"/run/vpn4us-[A-Za-z0-9_-]+release\.lock",lock):
        raise SystemExit("Exact trusted deployment lock required")
    fd=os.open(lock,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"a") as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:
            raise SystemExit("Untrusted deployment lock")
        fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if STATE.read_text().strip()!=args.revision:
            raise SystemExit("Installed revision changed")
        result=normalize(CHANNELS[args.channel],entries,apply=args.apply,exclusive=True)
    for path,before,after in result:
        print(f"{path}: {before:04o} -> {after:04o}")
    print(f"{'APPLIED' if args.apply else 'DRY RUN'}: {len(result)} modes; {len(entries)} hashes verified")


if __name__=="__main__":
    main()
