# V34.6 independent watchdog — development candidate

Based on V34.5 development commit and identical stable system_monitor/template blobs.
Production audit: 4 live hosts; panel API and 3 linked nodes already monitored. 16 existing observations, zero active incidents, two opened and two recovered events delivered. Existing worker is inside webhook.

- No new node agents, credentials, API calls or VPN changes.
- Reuse system_monitor journal and transactional claim; do not overwrite existing monitor heartbeat.
- Independent local systemd service/timer (separate deployment after signed runtime installed; run as existing unprivileged application user, never root). TEST profile uses TEST database and TEST bot; production profile uses production database and production bot.
- Fixed allowlisted local units, read-only systemctl show. Three consecutive bad samples, two good for recovery, unknown never means recovered. Watchdog reminder >=60 minutes. Automatic restart counters are baselined, decreases reset baseline.
- Existing daily backup delivery preserved; watchdog detects failure or overdue *known* last completed run (>26h), missing systemd history is unknown. Need verify real property formats on target servers.
- Existing webhook outage explains stale monitor; avoid secondary alert in this case. Watchdog still sends through same configured bot independently of bot polling and webhook. Busy updater controller can defer failure sampling for <=10 minutes; inaccessible socket is not maintenance proof.
- No changes to 3x-ui notification settings, client notifications, balancing, renewal, payment or routes.
- Whole host/DB/Telegram unavailable means local delivery cannot be guaranteed; external check would be separate. No replay of ambiguous sends. Existing monitoring probe health is not proof of tunnel functionality.
- Development tests and TEST service exercise required before production. No direct live service changes in this commit.
