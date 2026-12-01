"""Build a source-only package on a trusted release-signing workstation.

Private signing keys must not be stored in GitHub or on a VPN node.
"""
import argparse
import json
import subprocess
from pathlib import Path

from release_manifest import digest, parse, read_regular, require, source_path


def build(base_dir, target_dir, destination, *, channel, base, target, files, private_key):
    base_dir, target_dir, destination = map(Path, (base_dir, target_dir, destination))
    require(not destination.exists() and not destination.is_symlink(), "Output already exists")
    entries, contents = [], {}
    for value in files:
        path = source_path(value).as_posix()
        require(path not in contents, "Duplicate file")
        old_path = base_dir / path
        if old_path.exists() or old_path.is_symlink():
            before = digest(read_regular(base_dir, path))
        else:
            before = None
        new = read_regular(target_dir, path)
        entries.append({"path": path, "before": before, "after": digest(new)})
        contents[path] = new
    raw = json.dumps({"format": 1, "channel": channel, "base": base,
                      "target": target, "files": entries},
                     sort_keys=True, separators=(",", ":")).encode()
    parse(raw)
    destination.mkdir(mode=0o700)
    for path, data in contents.items():
        out = destination / "payload" / path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    (destination / "manifest.json").write_bytes(raw)
    result = subprocess.run(
        ["/usr/bin/openssl", "pkeyutl", "-sign", "-inkey", str(private_key),
         "-rawin", "-in", str(destination / "manifest.json"), "-out", str(destination / "manifest.sig")],
        stdin=None, timeout=60,
    )
    require(result.returncode == 0 and (destination / "manifest.sig").stat().st_size == 64,
            "Release signing failed")
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--target-dir", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--channel", choices=("test", "stable"), required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--private-key", required=True)
    parser.add_argument("files", nargs="+")
    args = parser.parse_args()
    build(args.base_dir, args.target_dir, args.destination, channel=args.channel,
          base=args.base, target=args.target, files=args.files, private_key=args.private_key)


if __name__ == "__main__":
    main()
