#!/bin/sh
set -eu
umask 077
[ "$(id -u)" != 0 ] || { echo "Use a dedicated non-root user" >&2; exit 1; }
case "${1:-}" in /*) ;; *) echo "Absolute new installation directory required" >&2; exit 1;; esac
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
mkdir -m 700 -- "$1"
cd -- "$1"
python3 -c 'import sys; assert sys.version_info >= (3, 11)'
python3 -m venv env
if [ -n "${WHEELHOUSE:-}" ]; then
    env/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" cryptography==50.0.0
elif [ "${VPN4US_LAB_PREINSTALLED:-}" = 1 ]; then
    python3 -m venv --system-site-packages env
    env/bin/python -c 'import cryptography; assert cryptography.__version__=="50.0.0"'
else
    env/bin/python -m pip install --only-binary=:all: cryptography==50.0.0
fi
mkdir vpn4us_next
cp "$src"/*.py "$src"/example.json vpn4us_next/
cp "$src/units.sh" .
cp "$src/../vpn_issue_journal.py" "$src/../subscription_expiry_evidence.py" .
env/bin/python -E -s -m unittest discover -s vpn4us_next
cat > vpn4us2 <<'EOF'
#!/bin/sh
set -eu
cd -- "$(dirname -- "$0")"
exec env/bin/python -B -E -s -m vpn4us_next "$@"
EOF
chmod 700 vpn4us2
