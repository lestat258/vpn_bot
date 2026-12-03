"""Fetch and stage a signed release; never execute downloaded code.

The fixed GitHub package branch contains release-bundle.json. The signed
target must match the source release branch. A separate local public key
pins the signer. No shell, checkout, service restart or database writes.
"""
import os
import logging
import subprocess
import tempfile
from pathlib import Path

from release_bundle import MAX_BUNDLE, unpack
from release_control import Controller, trusted_file
from release_engine import locked
from release_manifest import SHA40, require, verify, verify_signature
import release_transaction as tx

ORIGIN="https://github.com/lestat258/vpn_bot"
CHANNELS={"test","stable"}
GIT="/usr/bin/git"


def git(repo,*args):
    return subprocess.run([GIT,"-C",str(repo),"-c","core.hooksPath=/dev/null",
                           "-c","protocol.file.allow=never",*args],
                          stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=90,
                          env={**os.environ,"GIT_TERMINAL_PROMPT":"0"}).stdout


def remote_target(repo,channel):
    ref="refs/heads/releases/"+channel
    output=git(repo,"ls-remote","--exit-code","--refs","origin",ref).decode("ascii").strip()
    parts=output.split("\t")
    require(len(parts)==2 and parts[1]==ref and SHA40.fullmatch(parts[0]),"Invalid remote source revision")
    return parts[0]


def fetch_bundle(repo,channel):
    require(channel in CHANNELS,"Unknown release channel")
    repo=tx.trusted_directory(repo)
    require(git(repo,"rev-parse","--is-bare-repository").strip()==b"true","Dedicated bare repository required")
    require(git(repo,"remote","get-url","origin").strip().decode() in (ORIGIN,ORIGIN+".git"),"Wrong package origin")
    target=remote_target(repo,channel)
    ref="refs/vpn4us/packages/"+channel
    git(repo,"fetch","--depth=1","--no-tags","--no-recurse-submodules",
        "--no-write-fetch-head","origin","+refs/heads/packages/"+channel+":"+ref)
    revision=git(repo,"rev-parse","--verify",ref+"^{commit}").decode().strip()
    require(SHA40.fullmatch(revision),"Invalid package revision")
    spec=revision+":release-bundle.json"
    require(git(repo,"cat-file","-t",spec).strip()==b"blob","Invalid bundle object")
    size=int(git(repo,"cat-file","-s",spec))
    require(0<size<=MAX_BUNDLE,"Bundle exceeds limit")
    data=git(repo,"cat-file","blob",spec)
    require(len(data)==size,"Bundle size mismatch")
    require(remote_target(repo,channel)==target,"Source channel changed during download")
    return target,data


def verify_staged(controller,package,target,installed):
    engine=controller.engine
    trusted_file(engine.public_key)
    manifest=verify_signature(package,engine.public_key)
    require(manifest["channel"]==engine.channel and manifest["base"]==installed
            and manifest["target"]==target,"Release identity differs")
    plan={}
    for entry in manifest["files"]:
        legacy=tx.inspect_legacy_source(engine.app,entry)
        if legacy is not None:
            plan[entry["path"]]=legacy
    checked,changes=verify(package,engine.public_key,engine.app,
                           channel=engine.channel,installed=installed,candidate=target)
    require(checked==manifest,"Manifest changed")
    for path,_,new in changes:
        if path.endswith(".py"):
            compile(new,path,"exec")
    return manifest,changes,plan


def sync_tree(directory):
    for path in directory.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
    for path in sorted((p for p in directory.rglob("*") if p.is_dir()),
                       key=lambda p:len(p.parts),reverse=True):
        tx.sync_directory(path)
    tx.sync_directory(directory)


def stage(controller,target,bundle):
    require(isinstance(target,str) and SHA40.fullmatch(target),"Invalid target")
    engine=controller.engine
    with locked(controller.lock),locked(engine.lock_path):
        engine.refuse_pending()
        result=controller.last_result()
        require(not result or result["state"] not in ("accepted","recovery_required"),"Recovery required")
        installed=engine.revision()
        if target==installed:
            return "current"
        packages=tx.trusted_directory(engine.state/"packages")
        with tempfile.TemporaryDirectory(prefix=".download-",dir=packages) as tmp:
            package=Path(tmp)/"bundle"
            unpack(bundle,package)
            manifest,changes,plan=verify_staged(controller,package,target,installed)
            destination=packages/target
            if destination.exists() or destination.is_symlink():
                existing=controller.package(target)
                existing_manifest,_,_=verify_staged(controller,existing,target,installed)
                require(existing_manifest==manifest,"Conflicting package for revision")
            repaired=tx.normalize_verified_sources(engine.app,manifest,changes,plan)
            if repaired:
                logging.info("Normalized %d verified legacy source files",repaired)
            if not destination.exists():
                sync_tree(package)
                os.rename(package,destination)
                tx.sync_directory(packages)
            # Atomic publication happens last. Invalid downloads leave previous approval untouched.
            tx.atomic_write(controller.approved,(target+"\n").encode())
    return "staged"


def run(controller,repo):
    with locked(controller.state/"download.lock"):
        target,bundle=fetch_bundle(repo,controller.engine.channel)
        return stage(controller,target,bundle)


def main():
    import socket
    from release_engine import Engine
    from release_node1 import APP, STATE, DB, NodeServices
    require(os.geteuid()==0 and socket.gethostname().split(".")[0]=="node1","Test downloader only")
    os.umask(0o077)
    engine=Engine(app=APP,state=STATE,db=DB,public_key=STATE/"test-public.pem",
                  channel="test",services=NodeServices(),lock_path="/run/vpn4us-test-release.lock")
    print("Release download:",run(Controller(engine),STATE/"download-repo.git"))


if __name__=="__main__":
    main()
