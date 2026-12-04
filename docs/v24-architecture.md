# V24 — architecture optimization

Baseline: 8ede25fbb8eaa231cf76db683c945611afb979d8 (installed TEST V23). No user-facing feature expansion. The signed TEST/STABLE branches and independent updater are not modified by this development branch.

## Invariants
- Preserve paid orders, existing subscription identifiers, tariff terms, balances, refund journals and manual/unmanaged clients.
- Keep TEST isolated, YooKassa only, exact source signatures, explicit approval and source rollback without losing financial history.
- No unrestricted sync, no automatic destructive repair, no retries of unconfirmed external writes.
- All existing public callbacks and routes stay compatible unless a migration is tested.

## Stages
1. Release UI correctness: remove stale download prompts on a current release, use the common icon skin, normalize product branding. Verify existing authorization, exact revision and rollback controls.
2. One-message release lifecycle: persist an operation-bound bot/chat/message reference before the request; reconcile the actual updater result; prevent separate routine restart notices for a verified matching operation. Keep independent durable completion delivery as a fallback if the interactive screen was removed, superseded or cannot be edited. Never infer completion from bot startup. Do not retry an uncertain installation request. Review separate notification worker deployment, including its current on-host version; no privilege escalation or trust-policy weakening. Cover concurrent navigation, rejected/ambiguous requests, update/rollback, restart, duplicate event and fallback scenarios.
3. Inventory callers of both XUIClient implementations, compare method contracts and payload shapes; consolidate shared transport and identity/read semantics first, then migrate callers gradually. Keep no-retry writes and panel-side identity checks.
4. Extract shared admin business operations (tariffs, servers, keys) from handlers and HTTP routes. Keep authorization at each interface and enforce data invariants in the shared service.
5. Inventory SQLite access and transaction boundaries; unify ownership without changing ledger atomicity or weakening cross-process locks.
6. Audit scheduler and backups on host (TEST and STABLE provenance, timers, retention). Design encrypted panel backups with restore drill; distinguish backups by channel.
7. Only then consider directory moves. Current signed source-only release format rejects source removals and new unapproved directories; separate trusted migration procedure needed. Do not broaden manifest or bypass checks simply for cosmetic reorganization.

## Release gates
Run existing CI plus targeted regression tests at every phase. Full offline application tests, exact baseline package/migration/rollback checks, isolated TEST runtime checks, user acceptance and separate production approval are required before promotion.

## Stage 3 — credential boundary
Both compatibility clients now use the same token resolution and session setup. Existing method contracts, read caches, timeouts and write endpoints remain unchanged. The root client's old fallback to sending ciphertext and global TLS warning suppression are removed. A missing credential is still accepted by the historical root constructor only. Contract migration of panel operations remains separate.

## Stage 3 — read boundary
One snapshot decoder accepts list/envelope shapes, rejects malformed list members, and distinguishes an unverified result from an empty list internally. Legacy public list-returning methods retain their empty-list fallback; sensitive workflows still require a nonempty verified snapshot. Root read cache uses monotonic time and detached copies, is cleared on failed refresh and before any POST, including uncertain writes. Compatibility client remains uncached. Do not merge mutation methods until callers and exact endpoint contracts are verified.

## Stage 3 — retire unsafe legacy write paths
Exact-checkout AST inventory in workflow run 47275624587 found no direct callers of the legacy client mutation methods outside the two old implementations, except utils/helpers.py's legacy renewal. That helper now delegates to subscription_renewal.renew_subscription instead of updating SQLite first and selecting the best server. Remove unused full-inbound rewrite / partial-success methods from both clients. services.xui_client is now a thin subclass with mandatory authentication, 12-second timeout, one attempt, fresh reads; its private request format is canonical (no tracked caller used the legacy unwrapped form). Active issuance, renewal, admin edits, deletion, archive, guarded synchronization and their journals remain unchanged. No guarantee for external scripts not in this checkout; validate them before rollout.

## Stage 4 — tariff catalog
Telegram and web use catalog_admin.create_tariff/update_tariff with a shared validated transaction. Reuse payment precision and existing manual issuance bounds (100000 RUB, 36500 days, 1000000 GB, 100000 IP); ordinary tariff duration must be positive, zero price/traffic/IP remains supported. Admin Tariff is reserved and immutable through normal catalog interfaces. Web edits carry the initial row snapshot to prevent lost updates and use existing session CSRF validation for create/edit/archive. Existing orders and subscriptions are not rewritten. Existing tariff data is not automatically normalized.

## Stage 4 — server catalog
Shared creation, URL/token validation, duplicate detection and transactional deletion. New panel endpoints require HTTPS, subscription URL uses the existing link validator. Editor carries a keyed configuration revision without exposing API tokens; stale settings are rejected. Changing an address with historical key/journal references requires a separate migration. Token rotation and names remain editable. Web add/check/delete use session CSRF; the existing edit double-submit CSRF is retained. Existing server rows are not migrated and activation defaults remain unchanged. Legacy server_manager health routines need a separate audit.

## Stage 4 — administrative key issuance
Reuse the existing web_key_issue module as a shared manual-grant service rather than introducing another business layer. Both interfaces validate recipient/tariff snapshots, call the same issuance service and render one shared recipient notice; bot/session ownership and UI confirmation stores stay separate. Existing admin_key_edit already serves both interfaces; retain its journal and identity checks. Telegram removal stays guarded and web removal remains disabled. No changes to subscription schemas, payment handling or panel write protocols. Revalidation precedes issuance; the existing journal remains the final write guard, not an atomic lock on UI catalog snapshots.

## Stage 2 — release screen handoff
Persist a request bound to the exact active callback generation before contacting the unchanged independent installer. Reconcile only a matching root-published event (action, SHA, timestamp; ambiguous multiple matches fall back) and edit under the existing navigation lock. Share the independent notifier's delivery journal to avoid duplicate sends; a definite missing screen releases the claim, an ambiguous edit is recorded and never replayed. Routine startup/shutdown notices are suppressed only during a recent local request (not a proof of installer acceptance). The independent notifier needs a separately installed grace-period change so it gives the running app first opportunity to edit; old notifier can win the claim and send its ordinary notice. Rollback to older application versions may fall back to independent delivery. No change to signed installer protocol or trust boundary.

Independent TEST notifier candidate: automation/v24-notifier-handoff (ec9895e2aa5acdc9ab7bfdd391f203bf0628305c). A read-only check defers a matching active generation for at most 45 seconds after event creation; the existing minute timer remains the fallback. Install that unprivileged helper separately only after checking the actual on-host version, service identity, exact hash and rollback copy. First installation from V23 cannot retroactively register a V24 screen; verify the next V24-to-V24 update and rollback to a version with the handoff. Older target/source versions may send separate lifecycle notices. Production notifier not yet prepared/verified.
