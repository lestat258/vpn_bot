# VPN4US V34.4 — unified managed subscriptions

## Non-negotiable scope

- Keep the existing load balancer, server assignments, routing and topology unchanged.
- Adopt the 19 verified YadrenoVPN subscriptions into the existing registry once, without reissuing keys, changing links, identifiers, memberships or paid terms.
- Only registered managed keys authorize bot mutations. Manual panel clients are protected; an email prefix alone does not grant ownership.
- Preserve payments, tax receipts, referral rewards, promotions, balance, backups, updater, archive/restore and idempotency.

## Evidence and work items

- [x] Inventory and read-only ownership preview for all 19 selected keys.
- [x] Shared archive/restore option support; 11 tests passed, isolated real-panel roundtrip passed.
- [x] Adoption rehearsal on a copy of production database: 19 adopted, 26 managed at rehearsal time; identities/protected data unchanged, zero panel writes.
- [x] Common lifecycle and membership, archive, recovery and admin ownership paths: 128 regressions passed.
- [x] Shared paid-renewal intent journal and read-after-write verification: 133 regressions passed.
- [x] Checkout preflight, exact unresolved-payment guard and frozen tariff terms: 104 tests passed.
- [x] Two-step local reconciliation of a fully confirmed paid renewal: 90 tests passed; routes/template parsed. TEST UI acceptance subsequently passed.
- [x] Admin payment review notice, including processing older than 15 minutes: 26 tests passed.
- [x] Retired historical runtime paths; 109 regressions passed, source audit clear. Migration evidence and historical payment provenance retained.
- [x] Hardened renewal/checkout locks: 5 tests passed.
- [x] Production permissions audit: three services active as vpn4us, SQLite quick_check OK, data directory mode 700; 37/39 locks OK.
- [x] Repair validated `.renew-25.lock` and `.renew-27.lock` (root-owned mode 644) during quiesced production deployment. Reaudit at deployment time.
- [x] Admin forms and skip/revise preservation: 124 tests passed. Selected inbound refresh: 68 tests passed. TEST UI acceptance subsequently passed.
- [x] Automatic and manual reconciliation of fully confirmed paid renewal effects, deduplicated administrator notices and post-commit customer card: 73 tests passed. Processing claims without confirmed evidence or partial external effects remain held.
- [x] Full regression: 930/930 main tests on f4a9e4a; additional suite on 7e0614a: 29 passed, 2 explicitly skipped integration tests. All three GitHub Actions workflows succeeded on 7e0614a867d38c86126d66ca21a73f7a1e1940e9.
- [x] Repeat batch adoption on fresh production SQLite copy using the final runtime revision before TEST; compare all protected data and prohibit panel writes.
- [x] TEST install and real provider/panel workflow checks; no production payment or client mutations during TEST.
- [x] Signed STABLE release and deployment with verified backups, quiesced services, refreshed migration inventory, rollback and health checks.
- [x] Audit production after deployment: all eligible managed keys in the shared registry, customer links/terms unchanged, no unresolved paid operations, no load-balancer changes.

Test counts above are results from earlier exact revisions, not a claim that the latest revision has passed the full suite. Production now runs the signed V34.4 revision documented below.

## Production acceptance — 2026-12-09

- TEST: 13/13 practical checks accepted on signed TEST revision `60591bf5664d08563e15a1ea8f09091db41a32ab`.
- STABLE: signed revision `36fafde0d5376e33bc0f244cd80ab9789658cc31`, installed on panel2; 19 adopted, 26 active managed, zero unregistered or unresolved issuance and unfinished verified VPN payments. All three application services healthy. First lifecycle report OK at 18:16:55 UTC: MATCH 24, UNLIMITED_OK 2, 9 protected unlinked clients, no unverified servers. Lifecycle repair remains disabled. No load-balancer changes.
- Paid-renewal intent table is created lazily before the first paid term write; first real STABLE paid renewal still to be observed.
- Backups and migration recovery retained. Ordinary source-only rollback across this migration boundary is unsafe; do not use it. Explicit migration-aware recovery required.
- Routing audit: Incy remote autorouting directive, Happ remote cache matches source and refreshed recently, HTTP 200, profile update interval 1 hour; client-side application of updates not directly verified.
- HTTPS installer 6 MiB upload cap: PR #161 merged, CI passed. V34.4 installer branch `automation/v344-installer-upload-limit` at `4128a8b8eada015f30f9136abdfbf0a0463c2e06`: source and VPN release regressions succeeded after restoring tested fixtures. No production changes.
- TEST visibility roundtrip: ID 9 hidden via Telegram, state reflected in web UI, then restored; both listeners enabled, client counts 22 and 17 unchanged, all four final identity/membership/subscription fingerprints matched baseline. Subscription payload while hidden was not independently audited.
- Migration boundary protected on panel2: archived `last-transaction` to `last-transaction.v344-migration-boundary` under updater locks; committed transaction and backup preserved. Controller confirmed rollbackable=false and recovery_required=false. UI display was not separately confirmed.
- Temporary rehearsal workspace `/var/tmp/vpn4us-v344.fnSu0x` and temporary stage baseline removed; signed package and recovery backups preserved; all three services active after cleanup.
- Remaining: observe first real paid renewal on STABLE and confirm client-side routing update application. Load-balancer optimization stays deferred.
