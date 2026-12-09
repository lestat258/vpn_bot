# VPN4US V34.5 — remaining agreed work

Baseline: signed production V34.4 `36fafde0d5376e33bc0f244cd80ab9789658cc31`; development source includes the verified installer fix and tested fixtures. No production deployment until TEST acceptance and signed release.

- [ ] Integrate existing receipt attachment from automation/v342-receipt-link-audit without losing V34.4 renewal reconciliation. Only confirmed paid fulfilled live orders with tax review, no refund or receipt; independent read-only provider and fiscal checks; manual explicit confirmation of association (same amount does not establish order identity); unique receipt; local transaction; separate resend. No creation/cancellation of receipts. Test with mocks, never actual fiscal writes in TEST.
- [ ] Audit existing technical notifications through one production bot; leave built-in 3x-ui bot disabled; no new bot.
- [ ] Audit existing three administrative API tokens without printing credentials or creating new tokens; 2FA only after verifying bot authorization. MCP stays off.
- [ ] Observe first real paid renewal on STABLE; verify application-side routing updates and rollback UI display. No artificial live payment required.
- [x] Dynamic membership independent of general repair; visibility roundtrip tested, final fingerprints unchanged.
- [x] Installer upload fix, server routing audit, migration rollback protection and cleanup.
- Deferred: balancing, user assignments, 50/50, mutual reserve and topology changes; keep existing load balancer unchanged until explicitly agreed.
