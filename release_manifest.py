"""Strict source-only release manifest; verification never imports release code."""
import hashlib
import json
import re
import stat
import subprocess
from pathlib import Path, PurePosixPath

MAX_MANIFEST = 128 * 1024
MAX_FILE = 4 * 1024 * 1024
MAX_FILES = 128
SHA40 = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
CHANNELS = {"test", "stable"}
SOURCE_DIRS = {"handlers", "keyboards", "admin_modules", "services", "utils", "templates", "static"}
ROOT_BLOCK = {"config.py", "settings.py", "secrets.py", "local_config.py",
              "release_check_worker.py", "release_manifest.py", "release_transaction.py",
              "release_install_worker.py", "release_sign.py", "release_build.py",
              "release_engine.py", "release_node1.py", "release_control.py",
              "release_control_worker.py", "release_completion.py", "release_completion_notify.py",
              "release_bundle.py", "release_download.py", "release_panel2.py", "release_panel2_worker.py"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def source_path(value):
    require(isinstance(value, str) and 0 < len(value) <= 200, "Invalid source path")
    path = PurePosixPath(value)
    require(not path.is_absolute() and path.as_posix() == value
            and all(NAME.fullmatch(p) and p not in (".", "..") for p in path.parts),
            "Unsafe source path")
    require(not any(p.startswith(("test_", "local_", "secret", "__pycache__"))
                    for p in path.parts), "Prohibited source path")
    if len(path.parts) == 1:
        require(path.suffix == ".py" and path.name not in ROOT_BLOCK, "Prohibited root file")
    else:
        require(path.parts[0] in SOURCE_DIRS, "Prohibited source directory")
        suffixes = {".html"} if path.parts[0] == "templates" else (
            {".css", ".js"} if path.parts[0] == "static" else {".py"})
        require(path.suffix in suffixes, "Prohibited file type")
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_regular(root, relative, limit=MAX_FILE):
    """Reject symlinks in every component and refuse nonregular or oversized files."""
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), "Invalid root")
    path = root
    for part in PurePosixPath(relative).parts:
        require(part not in ("/", ".", ".."), "Unsafe relative path")
        path = path / part
        require(not path.is_symlink(), "Symlink refused")
    st = path.stat()
    require(stat.S_ISREG(st.st_mode) and st.st_size <= limit, "Invalid file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, "File exceeds limit")
    return data


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def parse(raw):
    require(isinstance(raw, bytes) and len(raw) <= MAX_MANIFEST, "Invalid manifest size")
    data = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(data, dict) and set(data) == {"format", "channel", "base", "target", "files"},
            "Invalid manifest fields")
    require(type(data["format"]) is int and data["format"] == 1, "Unsupported manifest")
    require(isinstance(data["channel"], str) and data["channel"] in CHANNELS, "Invalid channel")
    for field in ("base", "target"):
        require(isinstance(data[field], str) and SHA40.fullmatch(data[field]), "Invalid revision")
    require(data["base"] != data["target"], "Release has no revision change")
    files = data["files"]
    require(isinstance(files, list) and 0 < len(files) <= MAX_FILES, "Invalid file count")
    seen = set()
    for entry in files:
        require(isinstance(entry, dict) and set(entry) == {"path", "before", "after"}, "Invalid file entry")
        path = source_path(entry["path"]).as_posix()
        require(path not in seen, "Duplicate file")
        seen.add(path)
        require(entry["before"] is None or
                isinstance(entry["before"], str) and SHA256.fullmatch(entry["before"]), "Invalid base digest")
        require(isinstance(entry["after"], str) and SHA256.fullmatch(entry["after"]), "Invalid target digest")
        require(entry["before"] != entry["after"], "Unchanged file")
    require(not any(other.startswith(path + "/") for path in seen for other in seen), "Overlapping file paths")
    return data


def verify_signature(package, public_key):
    """Use a pinned public key outside the package, never a package-supplied key."""
    package = Path(package)
    raw = read_regular(package, "manifest.json", MAX_MANIFEST)
    signature = read_regular(package, "manifest.sig", 64)
    require(len(signature) == 64, "Invalid Ed25519 signature size")
    import tempfile
    with tempfile.TemporaryDirectory(prefix="vpn4us-verify-") as tmp:
        tmp = Path(tmp)
        (tmp / "manifest").write_bytes(raw)
        (tmp / "signature").write_bytes(signature)
        result = subprocess.run(
            ["/usr/bin/openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_key),
             "-rawin", "-in", str(tmp / "manifest"), "-sigfile", str(tmp / "signature")],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
        )
        require(result.returncode == 0, "Invalid release signature")
    return parse(raw)


def verify(package, public_key, app, *, channel, installed, candidate):
    """Return verified bytes; callers must hold deployment lock and protect roots."""
    package, app = Path(package), Path(app)
    manifest = verify_signature(package, public_key)
    require(manifest["channel"] == channel, "Wrong release channel")
    require(manifest["base"] == installed, "Installed revision differs")
    require(manifest["target"] == candidate, "Candidate revision differs")
    payload = package / "payload"
    require(payload.is_dir() and not payload.is_symlink(), "Invalid payload directory")
    expected = {entry["path"] for entry in manifest["files"]}
    actual = set()
    for path in payload.rglob("*"):
        require(not path.is_symlink(), "Payload symlink refused")
        if not path.is_dir():
            require(path.is_file(), "Invalid payload file")
            actual.add(path.relative_to(payload).as_posix())
    require(actual == expected, "Payload file list differs")
    changes = []
    for entry in manifest["files"]:
        path = entry["path"]
        new = read_regular(payload, path)
        require(digest(new) == entry["after"], "Payload digest differs: " + path)
        target = app
        for part in PurePosixPath(path).parts:
            target = target / part
            require(not target.is_symlink(), "Installed symlink refused")
        if entry["before"] is None:
            require(not target.exists(), "New file already exists: " + path)
            previous = None
        else:
            previous = read_regular(app, path)
            require(digest(previous) == entry["before"], "Installed digest differs: " + path)
        changes.append((path, previous, new))
    return manifest, changes
