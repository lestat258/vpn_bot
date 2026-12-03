# V23 release gates

Published bases (not proof of installed revisions):
- TEST: 5c644d3960ef4541be91be2ade39ab3cc2a24fb4.
- STABLE V22: adf407b6a2f80d0a9521b0a85663f37db659bf2a.

CI checks both exact base checkouts, synthetic DB migrations, and the full source-only delta with disposable Ed25519 keys and fake services. No CI smoke package is published or usable by a real installed updater. The seven missing historical installer modules remain explicitly excluded from the general app regression run. Test migration smoke guards Python network calls, uses a temporary data directory and no real credentials.

Before an actual TEST release:
1. Read the actual node1 updater's installed marker, pending state, trusted helper versions, application identity, source hashes and directory/file permissions. Published SHA is not proof of installation. If marker or source differs, stop and resolve via independently verified source; never rewrite marker or weaken trust checks.
2. Review exact TEST delta against actual installed baseline. Preserve its runtime configuration, service identities, test payment mode and isolated panel. Write V23 release_notes_data.py with that exact base and tested changes in a channel-specific source candidate; re-run tests on the final candidate.
3. Deploy the independent root helper through a separate trusted procedure, with backup and rollback. Never bundle root helpers in the normal app release. The signed delta can repair verified legacy file modes only; writable directories need independent full-tree verification.
4. Sign using the established TEST signing process, verify signature/base/channel before installation, and approve only after explicit TEST checks. Verify actual 3X-UI telemetry, Telegram delivery/checkout, migration on a local copy of actual test DB, and application health. A full live payment, website proxy, and actual Telegram callback test are not covered by synthetic CI.
5. STABLE is a separate base and package. Review actual production helper, run isolated TEST checks and obtain explicit production approval. Source rollback never overwrites live payment history; V23-only queued work must be reviewed before rollback.
6. Website V3.4 price patch requires an exact HTTPS proxy route and public tariff selection; no public admin exposure. No price schedule, promotion or real broadcast is activated by release installation.

## Node1 actual installed baseline — 2026-12-03
Administrator's full read-only audit found 201/201 application source files, exact aggregate SHA256 64d71194bb8b3ea3d93bb1f62c77e08a5ba712164945dc025477046694d9c094, matching e4a286f3c55a490d1037d382e96cdeb02612e135. Updater marker still 5c644d3960ef4541be91be2ade39ab3cc2a24fb4. TEST CI matrix now uses the actual verified source baseline. Do not publish a package for the old marker or change it blindly. Audit/backup root-owned state under updater locks, verify source tree again and normalize only verified root-owned legacy permissions, then reconcile the marker through a separate documented local administrative operation. Preserve old approvals/transactions for review. Actual signing and publication remain pending.
