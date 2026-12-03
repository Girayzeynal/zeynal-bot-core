## Merkezi ajan ön denetimi
Base: 955300b9c752a7f8c30853f98187d28cabaff4ba

- adaptive_v2: AdaptiveWorker.tick; native history and candidate stages, called by ResearchCycle.once.
- player_shadow: readiness, fit_pair, capture_pair exist; serial cycle calls readiness, not an independent continuous trained player-serving process.
- current_assessment: CurrentAssessments.tick and refresh_fixture; actual separate candidate writes, not a pure critic.
- player_history: HistoricalPlayerReview.tick; read-only historical fit, not live availability.
- issue90: Research.tick and ObservedResearch; actual admission, fit, capture and paired metrics.
- collector: LiveDataAgent._native, _euro_task, nba_p0_history, nba_p0_rosters invoked by P0AutomaticSources and EuroLeagueForwardPlayers. Separate standalone run is not launched by staging ready().
- ResearchCycle already serializes current assessment, readiness, V2, readiness, issue90, player history.

Other protected writers: prematch, settlement, model renewal, rotation, market capture. Not migrated. This is central audit/cache orchestration, not global single-writer producer migration. Existing owners and quotas unchanged. Timeout discards late results and drains the thread; does not forcibly kill Python code. No new native or paid requests. The append-only directory has a 8192-cycle / 256 MiB limit; stops instead of deleting evidence. Live device acceptance and migration of all producer writes remain open.

Recovery protocol: existing incomplete cycle directories are preserved and included in byte accounting. New generation directories use immutable commit.json published last after all stage seals are reopened in their final location; readers do not select uncommitted new generations. No directory rename. Previously complete legacy cycles remain readable. An incomplete generation is not proof of a filesystem defect; actual device cause remains unverified.

Permission recovery: central-only exclusive create (0600) replaces hard-link staging; generation/root owner access is ensured, legacy known JSON receives only missing owner-read permission, writer lock receives only missing owner read/write bits. No foreign-owner chmod, symlinks, chown or content rewrites. All readers take nonblocking shared flock on the existing lock; active writer means WAITING rather than racing a file creation. Central I/O errors report exact operation, path, errno and owner/mode metadata. Device-level triggering permission path remains unobserved until actual device evidence. This does not change shared boxes.publish_json or forecast writers.

EPERM/EACCES recovery (device witness: ENTRY_LSTAT on cycle-1796294466971926737/verified_input_bundle.json, parent UID=EUID=2000, mode 0700): true file ownership and kernel/PRoot reason not observable. Confirmed code flaw: per-entry metadata refusal aborted all scans. Denied or foreign-owned generation is excluded without deletion, move or content rewrite; current owner root and lock remain mandatory. Current valid sealed generation is displayed with explicit partial fallback warning; no valid generation means no card. Other I/O failures and hash/schema failures remain fail closed. Each inaccessible generation reserves 96 MiB + 32 KiB of logical budget; physical bytes unknown. No root relocation or new paid/native source requests. The actual UserLAnd recovery remains to be observed.
