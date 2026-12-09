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
- [ ] Finish audit and retirement of obsolete historical key paths; retain only migration evidence and rollback compatibility. Do not remove historical payment provenance.
- [ ] Confirm hardened lock code; audit deployment lock owners and repair only validated regular files offline before release.
- [ ] Unify admin bot/web forms, skip preserves value, progressively filled key card and selected-inbound forced refresh; verify existing implementation before changing.
- [ ] Validate automatic recovery of verified but unresolved payment effects; never repeat an uncertain external mutation. Manual admin completion currently covers fully confirmed recorded renewal effects only.
- [ ] Full regression including renewal, checkout, ledger, reconciliation, notifications, migration and admin UI; ensure CI includes these tests.
- [ ] TEST install and real provider/panel workflow checks; no production payment or client mutations during TEST.
- [ ] Signed STABLE release and deployment with verified backups, quiesced services, refreshed migration inventory, rollback and health checks.
- [ ] Audit production after deployment: all eligible managed keys in the shared registry, customer links/terms unchanged, no unresolved paid operations, no load-balancer changes.

Test counts above are results from earlier exact revisions, not a claim that the latest revision has passed the full suite. Production remains on its current runtime including the incident hotfix until a separately verified release.
