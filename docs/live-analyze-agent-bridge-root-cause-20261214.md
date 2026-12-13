# Live /analyze source-bridge root-cause audit — 2026-12-14

## Scope and safety

This audit is based on the current production main commit `4954f879bd5914d6d556a1315d97ba0dbb2cdfaf` (PR #204). It does not deploy, access Fly.io, read or write `/data`, alter SQLite or V1/V3 archives, invoke providers, change credentials, or modify the shared quota/cache/cooldown state. No V2 is introduced.

## Finding: the presumed 16-agent live pool is not present in the current /analyze execution graph

The number 16 in `hybrid_engine/evidence_consensus.py` is `MAX_EVIDENCE_SOURCES`: a ceiling on distinct source labels accepted into a diagnostic inventory. It is not a declaration that 16 agents are registered, scheduled, or connected to the live `VerifiedAnalyzeService.analyze` path. A repository-wide code search at this release found no `hybrid_engine/agent_pool.py` or source-registry module.

The live request has two explicit evidence collection branches:

1. Roster: `VerifiedAnalyzeService.analyze` -> `_collect_roster_evidence` -> `CurrentRosterReview.review`. The normalization currently admits ESPN and the official NBA PDF receipt. It groups exact fixture/team/player/status observations through `summarize_observations`. API-Basketball's current `ProviderBridge` path does not supply player availability rows to this collector.
2. Market: `VerifiedAnalyzeService.analyze` -> `_collect_market_evidence` -> `ProviderBridge.collect` plus the IDDAA bulletin fallback. The current Odds API bridge can produce admitted quote observations; IDDAA can produce quote observations. API-Basketball in this bridge currently supplies fixture cross-check/statistics, not a second bookmaker quote stream or injury report.

The code explicitly documents a separate boundary: `MarketSnapshotStore` is used by the legacy `main.py` market path and is not called by the current `_collect_market_evidence` path. Its manual screenshot observations are explicitly marked user-transcribed and unverified; they cannot be promoted into native verified prices.

## Why the UI can look like a multi-source system while the live evidence remains single-source

`_source_inventory_summaries` combines source labels from historical model pins, current roster receipts, market provider receipts and history `agent_sources`. This is an inventory across different evidence domains. It is not proof that two sources independently confirmed the same injury, player status, market, period, line or fixture.

The generic `source_inventory` helper returns `MULTI_SOURCE` whenever more than one distinct source label is present. That label describes inventory breadth only. The actual entity-level gate is `summarize_observations`: it counts distinct publishers for the same exact entity, reports `CONSENSUS` only when at least two independent sources agree, and returns `CONFLICT` when values disagree. Market coverage is a separate exact fixture/period/market/line grouping and does not average bookmaker prices or infer a consensus probability.

Consequently, sources such as ESPN, NBA_OFFICIAL_PDF, THE_ODDS_API and IDDAA appearing in the same overall inventory do not establish cross-source confirmation. They may refer to entirely different data types. Historical `agent_sources` are labels appended to the inventory; the current code shown here does not turn those labels into fresh, fixture-bound roster or market observations.

## Root-cause classification

- **(b) Missing module/state bridge:** no unified 16-agent pool/registry is wired into `VerifiedAnalyzeService.analyze`; the current code has explicit roster and market collectors only.
- **(a) Evidence-contract boundary:** each adapter exposes a different data product. API-Basketball fixture/statistics cannot vote on an injury or bookmaker line; manual screenshot transcriptions cannot vote as native API quotes; historical source labels cannot vote as current observations.
- **(d) Diagnostic semantics:** the overall source inventory's `MULTI_SOURCE` status is a source-count label, not entity-level consensus. It can overstate what has actually been corroborated if rendered without the domain-level consensus state.

No evidence found in this source review supports classifying the issue as a time-zone-only defect. The current roster and market paths already carry explicit UTC timestamps and exact fixture binding checks; those checks must remain fail-closed.

## Safe implementation boundary

A real bridge can only admit an additional agent when that agent exposes a typed, pinned observation containing:
- canonical league/season/fixture ID and exact home/away team IDs;
- evidence domain and entity key (for example player ID + team ID, or bookmaker + period + market + line);
- source identity and native receipt/document hash;
- publication, observation, ingestion and availability timestamps in UTC;
- an adapter-specific verification status and provenance URL.

The bridge must reject missing/ambiguous fixture identity, stale or post-cutoff data, future clocks, source alias collisions, duplicate observations from the same publisher, unverified manual inputs, and conflicting values. It must enforce the existing 16-source cap and consume only observations already collected under their existing budgets. It must not trigger new polling, enable dormant workers, increase requests, or read arbitrary background state.

The existing consensus functions are suitable for the final entity-level agreement check once a real adapter supplies the contract above. They are not themselves a source collector or an agent scheduler.

## What this audit does not claim

- It does not claim that 16 live agents exist or are active.
- It does not claim that API-Basketball currently provides NBA injuries or sportsbook odds through the live bridge.
- It does not claim that a source label, cached file, P0 review or manual screenshot is a fresh, verified /analyze observation.
- It does not promote `UNVERIFIED_NO_PLAYER_INPUTS`, change `model_input=False`, admit unverified markets, weaken `FIXTURE_NOT_UNIQUELY_VERIFIED`, change `NOT_CALIBRATED`, or create a confidence/PLAY signal.

## Required follow-up before implementing the actual bridge

The next code change must be based on the concrete producer interfaces and their already-existing isolated storage paths for every source claimed as active. The current repository evidence does not provide a common durable read contract for a 16-agent pool. Inventing one, guessing paths, enabling agents, or polling more providers would violate the user's no-mutation/no-budget-change constraints. Therefore this PR records the verified root cause and the fail-closed integration contract; it intentionally does not pretend that an unimplemented collector bridge has been completed.


## Code integration added on PR #205

The follow-up implementation corrects two semantic leaks in the live analysis path:

1. `source_inventory` now always reports `SOURCE_INVENTORY_ONLY`; source-name count can no longer imply `MULTI_SOURCE` corroboration.
2. Roster maturity now requires the exact player's `summarize_observations` result to be `CONSENSUS` from at least two distinct source identities, as well as the existing verified official report clock. A lone official PDF row remains `SINGLE_SOURCE_UNCONFIRMED`; a conflict remains `CONFLICT`. The player-input/model gate remains unchanged.
3. Market maturity now distinguishes broad multi-provider coverage from exact same-fixture, same-period, same-market, same-line agreement. Only the latter emits `VERIFIED_MULTI_SOURCE_LINE` / `ÇOKLU KAYNAK DOĞRULANDI`. Different lines across two providers remain `MULTI_SOURCE_COVERAGE_NO_EXACT_LINE_CONSENSUS`.
4. The live premium UI consumes the new entity-level market consensus field. Legacy aggregate `MULTI_SOURCE_QUOTES` and source inventories are not reinterpreted as line corroboration.

## Confirmed adapter/storage boundaries (unchanged)

- `ProviderBridge._basketball` currently requests API-Basketball league/game/statistics only and explicitly returns `injuries_verified=False`, `lineups_verified=False`; it has no existing injury observation producer to bridge. Adding an API request to an injury endpoint would spend provider quota and is intentionally not done under the zero-budget-mutation constraint.
- `market_observations.ObservationStore` currently stores manual screenshot transcriptions only and hard-codes `USER_TRANSCRIPTION_NOT_INDEPENDENTLY_VERIFIED`; those records are not admitted as native market quotes.
- `market_snapshot_store.py` is a separate SQLite history with no exact canonical fixture/team/time/source attestation contract in its row schema. It is not read or modified by live verified analysis.
- No dormant worker is enabled, no provider polling added, and no production storage path is traversed.

The integration therefore fixes the existing false-consensus semantics and strengthens regression coverage, but does not claim an API-Basketball injury feed or a new native bookmaker source exists. The existing ESPN/NBA official injury and The Odds API/IDDAA quote collectors remain the only live admitted producers until an approved producer contract exists.


## Existing ESPN market receipt bridge

The live fixture preflight already fetches ESPN NBA scoreboard documents through `VerifiedAnalyzeService.fetch` and retains their full, positive-cache receipt for the existing 240-second cache window. The updated market collector may read only those already-cached ESPN scoreboard receipts; it does not make an ESPN request or alter the cache budget. The existing `observed_markets.observe_espn` adapter parses native ESPN scoreboard odds, then the new admission gate binds each row to the exact canonical fixture, ESPN provider fixture ID, home/away team IDs, season, start time, source URL, document hash and pre-publication observation/ingestion clocks. It preserves `settlement_scope=UNKNOWN` and `closing_time_verified=False`; no CLV, fair probability or settlement claim is inferred.

This creates an actual third market-observation path when the already-fetched scoreboard contains native odds. It contributes one provider identity (`ESPN`) regardless of how many bookmakers the ESPN document contains. A quote is not assumed present: absent, stale, mismatched or malformed scoreboard odds remain absent/rejected. No additional API call, quota use, or cache/cooldown mutation is introduced.
