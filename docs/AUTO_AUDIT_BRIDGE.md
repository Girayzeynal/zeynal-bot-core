# ZEYNAL AUTO AUDIT BRIDGE

Status: implementation candidate, not yet accepted on UserLAnd/Fly.

Separate sidecar; does not restart the bot, ingest results, refit, change forecasts,
or contact sports providers. Uses existing verified archive readers. Every 30 minutes
it stores an allowlisted latest JSON under ~/.zeynal-audit-state/ (0700).
The first 80 recent forecast rows per league and all available model-cohort metrics
are included. European legacy archive is not included in this version.
All unmatched checks are explicitly reported; local evidence is not independent
source attestation. Raw documents, URLs, player names, credentials, Telegram
identifiers, arbitrary exception texts and archives are not exported.

The optional vault is exactly Girayzeynal/zeynal-audit-vault, a separate PRIVATE
repository initialized with main. Do not put evidence in the public source repo.
Create a fine-grained PAT limited to that single repository, Contents read/write,
Metadata read, with expiry. Store it locally as ~/.config/zeynal-audit/token (0600);
never paste into chat, commit, CLI arguments or logs. Verify the ChatGPT GitHub
connection is granted read access to the private vault. Repository administrators
must keep the vault private. The bridge checks visibility before writes, refuses
redirects and verifies the bytes by readback; it cannot protect against later
visibility changes by the owner.

In a dedicated checkout of this branch, with the existing bot Python environment:

    python -B -m hybrid_engine.auto_audit_bridge --data-directory "$HOME/zeynal-test-isolated/data" --once

Without the token, only local state is produced. Run without --once in a separate
tmux session for periodic local collection and optional publication. No automatic
startup after Android process death is provided. Fly deployment requires separate
authorized release and persistent process supervision; not included in this change.
Do not run two writers for the same instance. On failures the loop retries after
five minutes. Reports are deduplicated with a six-hour heartbeat. The vault's Git
history preserves changed snapshots. Stop only the audit session to disable it.

Acceptance: offline tests, actual collector output for three leagues, private vault
readback, connector read of the same bytes, normal Telegram bot operation, process
restart survival in the eventual supervised runtime. No automatic model promotion.
