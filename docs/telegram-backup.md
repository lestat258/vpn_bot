# Telegram database backup

This feature is disabled by default. It sends an encrypted, integrity-checked
SQLite snapshot only to the configured Telegram administrator's private chat.

Before enabling, provision a dedicated Fernet key at
`<VPN4US_DATA_DIR>/telegram-backup.key`, owned by the service account with
mode 0600. Generate it independently of the database encryption key, and keep
a secure offline copy outside this server. Never send the recovery key in the
same Telegram chat or embed it in the database or repository.

Use the Backup page to send a manual test and enable daily delivery after
verifying offline recovery. Default hour is 00:00 UTC (03:00 Moscow).
One automatic attempt is made per UTC day, at or after the selected hour.
Unknown delivery outcomes are not automatically retried that day. A manual
attempt is possible; check Telegram before retrying.
The latest ten encrypted snapshots are retained in data/backups/telegram.
Uploads are capped at 45 MiB encrypted, with a 128 MiB uncompressed DB limit.
The status page distinguishes successful delivery from failure/unconfirmed
delivery. The snapshot itself contains the existing database encryption key
and must remain protected.

Offline recovery (requires Python with cryptography and sqlite3):

    python telegram_backup.py /secure/recovery.key archive.db.gz.fernet recovered.db

The destination must be a new file. Verify the restored copy on an isolated
installation, with payment/fiscal/automatic delivery workers disabled.
Do not restore over a running installation. A database backup does not
replace a full installation and infrastructure backup or restore server-side
3x-ui state. The existing general backup module is audited separately.
