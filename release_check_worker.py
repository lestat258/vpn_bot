"""Systemd socket-activated, read-only release checker."""
import argparse
import json
import sys
from release_check import discover


def serve(source, destination, repo, installed_file, channel):
    if source.readline(16) != b"CHECK\n":
        return 2
    try:
        result = discover(repo, installed_file, channel)
    except (OSError, ValueError, RuntimeError, TimeoutError):
        return 1
    destination.write(json.dumps(result, separators=(",", ":")).encode() + b"\n")
    destination.flush()
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--installed-file", required=True)
    parser.add_argument("--channel", choices=("test", "stable"), required=True)
    args = parser.parse_args()
    return serve(sys.stdin.buffer, sys.stdout.buffer, args.repo, args.installed_file, args.channel)


if __name__ == "__main__":
    raise SystemExit(main())
