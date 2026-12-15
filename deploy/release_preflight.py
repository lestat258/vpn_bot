"""Read-only rehearsal of a release. Never execute candidate code or use production keys."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

from release_build import build
from release_bundle import pack, unpack
from release_manifest import require, source_path, unique_object, verify_signature

def preflight(channel, *, rehearsal=False):
    if channel == "test":
        from deploy import sign_test_release as signer
    else:
        from deploy import sign_stable_release as signer
    root = signer.ROOT
    git, revision = signer.git, signer.revision
    request = json.loads((root / ("deploy/release-request-" + channel + ".json")).read_text(),
                         object_pairs_hook=unique_object)
    require(isinstance(request, dict) and set(request) == {"base", "target"}, "Invalid request")
    base, target = map(revision, (request["base"], request["target"]))
    require(base != target, "Unchanged target")
    source_ref = "refs/heads/releases/" + channel
    package_ref = "refs/heads/packages/" + channel
    remote = {}
    for line in git("ls-remote", "--refs", "origin", source_ref, package_ref).decode().splitlines():
        oid, name = line.split("\t")
        require(name in (source_ref, package_ref) and name not in remote, "Unexpected remote ref")
        remote[name] = revision(oid)
    require(set(remote) == {source_ref, package_ref}, "Incomplete release channel")
    previous, parent = remote[source_ref], remote[package_ref]
    already_published = previous == target
    if already_published and not rehearsal:
        print("Already published; no new signing required:", target)
        return False
    git("fetch", "--no-tags", "origin", base, target, previous, parent)
    if not already_published:
        if channel == "stable":
            require(previous == base, "STABLE base differs from published revision")
        else:
            git("merge-base", "--is-ancestor", previous, base)
    git("merge-base", "--is-ancestor", base, target)
    entries = git("diff", "--name-status", "--no-renames", "-z", base, target).split(b"\0")
    require(entries[-1] == b"" and (len(entries) - 1) % 2 == 0, "Invalid diff")
    files = []
    for i in range(0, len(entries) - 1, 2):
        change, path = entries[i].decode("ascii"), entries[i+1].decode("ascii")
        if "/" not in path and path.startswith("test_") and path.endswith(".py"):
            continue
        require(change in ("A", "M"), "Unsupported change: " + path)
        source_path(path)
        files.append(path)
    require(0 < len(files) <= 128, "No eligible source changes")
    require("release_notes_data.py" in files, "Release notes must be updated for every release")
    with tempfile.TemporaryDirectory(prefix="vpn4us-preflight-") as work:
        tmp = Path(work)
        old, new = tmp / "base", tmp / "target"
        old.mkdir()
        new.mkdir()
        for path in files:
            signer.tree_file(base, path, old, False)
            signer.tree_file(target, path, new)
            if path.endswith(".py"):
                compile((new / path).read_bytes(), path, "exec")
        signer.require_release_notes((new / "release_notes_data.py").read_bytes(), base)
        # Rehearse exact package construction with a fresh, disposable Ed25519 key.
        key, pub = tmp / "ephemeral.pem", tmp / "ephemeral.pub"
        subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(key)], check=True, timeout=30)
        key.chmod(0o600)
        subprocess.run(["/usr/bin/openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)], check=True, timeout=30)
        package = build(old, new, tmp / "package", channel=channel, base=base, target=target,
                        files=files, private_key=key)
        verify_signature(package, pub)
        bundle = pack(package)
        unpack(bundle, tmp / "roundtrip")
        verify_signature(tmp / "roundtrip", pub)
        print(f"Preflight passed: {channel}, {len(files)} files, {len(bundle)} bytes, target {target}")
    return not already_published

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", choices=("test", "stable"))
    parser.add_argument("--rehearse-published", action="store_true", help="Validate existing package but never request re-signing")
    args = parser.parse_args()
    require("RELEASE_SIGNING_KEY" not in os.environ, "Preflight must not receive signing secrets")
    os.umask(0o077)
    publish = preflight(args.channel, rehearsal=args.rehearse_published)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("publish=" + str(publish).lower() + "\n")

if __name__ == "__main__":
    main()
