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
- [x] Two-step local reconciliation of a fully confirmed paid renewal: 90 tests passed; routes/template parsed. Actual web UI interaction still needs TEST verification.
- [x] Admin payment review notice, including processing older than 15 minutes: 26 tests passed.
- [x] Retired historical runtime paths; 109 regressions passed, source audit clear. Migration evidence and historical payment provenance retained.
- [x] Hardened renewal/checkout locks: 5 tests passed.
- [x] Production permissions audit: three services active as vpn4us, SQLite quick_check OK, data directory mode 700; 37/39 locks OK.
- [ ] Repair validated `.renew-25.lock` and `.renew-27.lock` (root-owned mode 644) during quiesced production deployment. Reaudit at deployment time.
- [x] Admin forms and skip/revise preservation: 124 tests passed. Selected inbound refresh: 68 tests passed. TEST UI acceptance pending.
- [x] Automatic and manual reconciliation of fully confirmed paid renewal effects, deduplicated administrator notices and post-commit customer card: 73 tests passed. Processing claims without confirmed evidence or partial external effects remain held.
- [x] Full regression: 930/930 main tests on f4a9e4a; additional suite on 7e0614a: 29 passed, 2 explicitly skipped integration tests. All three GitHub Actions workflows succeeded on 7e0614a867d38c86126d66ca21a73f7a1e1940e9.
- [ ] Repeat batch adoption on fresh production SQLite copy using the final runtime revision before TEST; compare all protected data and prohibit panel writes.
- [ ] TEST install and real provider/panel workflow checks; no production payment or client mutations during TEST.
- [ ] Signed STABLE release and deployment with verified backups, quiesced services, refreshed migration inventory, rollback and health checks.
- [ ] Audit production after deployment: all eligible managed keys in the shared registry, customer links/terms unchanged, no unresolved paid operations, no load-balancer changes.

Test counts above are results from earlier exact revisions, not a claim that the latest revision has passed the full suite. Production remains on its current runtime including the incident hotfix until a separately verified release.
