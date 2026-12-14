#!/bin/sh
# Generate user unit files only. No systemctl, no privilege escalation.
set -eu
umask 077
app=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
[ -x "$app/vpn4us2" ]
case "$app" in *[!a-zA-Z0-9_./-]*) exit 1 ;; esac
mkdir -m 700 "$app/units"
for name in serve worker; do
    args="serve --port 9082"
    access="ReadOnlyPaths=%h/vpn4us2-state"
    if [ "$name" = worker ]; then
        args="worker --key %h/vpn4us2-keys/archive.key --destination %h/vpn4us2-backups"
        access="ReadWritePaths=%h/vpn4us2-state %h/vpn4us2-backups"
    fi
    cat > "$app/units/vpn4us2-$name.service" <<EOF
[Unit]
Description=VPN4US 2 test $name
After=network-online.target
ConditionPathExists=%h/vpn4us2-state/service.enc

[Service]
Type=simple
ExecStart=$app/vpn4us2 --home %h/vpn4us2-state $args
Restart=on-failure
RestartSec=10
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
$access
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=yes
Environment=PYTHONDONTWRITEBYTECODE=1

[Install]
WantedBy=default.target
EOF
done
