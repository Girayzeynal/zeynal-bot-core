# Live evidence diagnosis and natural accumulation contract — 2026-12-12

## Scope and invariants

This note describes the existing V1/V3 production path and the isolated PR fixes. It does not enable a worker, call a provider, change an allowlist, or alter any live Fly machine, `/data` archive, or SQLite database. The source ceiling remains 16. Existing provider quota/cache/cooldown policy is unchanged. V1 snapshots and result records remain immutable. No V2 path is introduced.

## 1. Live report: root causes and exact boundaries

### Market: zero accepted and zero rejected is an event-binding failure, not a price rejection

The production request path is `VerifiedAnalyzeService.analyze` in `verified_analysis.py` -> `_collect_market_evidence` -> `ProviderBridge.collect` in `hybrid_engine/provider_bridge.py` -> native event identity binding in `hybrid_engine/provider_identity.py` -> quote admission in `_admit_market_quotes`.

- `_collect_market_evidence` uses the existing shared provider access object, the current non-extended bridge, and the existing IDDAA fallback concurrently. No new adapter or provider is added.
- The native NBA event must bind to the exact fixture. The permitted fallback is a unique same-order NBA candidate at exactly the existing +600-second allowance. Team reversal, ambiguity, wrong league, or clock disagreement is not accepted.
- The 20:31 diagnostic `EXACT_OR_UNIQUE_NBA_PLUS600_MATCH_REQUIRED` with `accepted=0, rejected=0` means event discovery/binding failed before any quote entered `_admit_market_quotes`. It does **not** mean that a real price was parsed and then rejected. The supplied Telegram output does not contain the raw provider candidate list, so it cannot prove whether the provider returned no event, a reversed event, or ambiguous candidates.
- The previous reversed-event check occurred after candidate-cardinality validation and could be hidden by the generic error. This PR checks for a reversed-only candidate before the generic refusal and surfaces the candidate's team order and UTC delta. It remains a refusal; no reversed event is converted into a quote.
- No-vig is computed only from an admitted two-sided quote. A current observed price is not a verified closing quote, not a settlement rule, and not a calibrated event probability.

### Roster: successful review was rendered as not recorded; zero rotation candidates is a separate evidence gate

The path is `VerifiedAnalyzeService.analyze` -> `_collect_roster_evidence` in `verified_analysis.py` -> `CurrentRosterReview.review` in `hybrid_engine/current_roster.py` -> official PDF/ESPN normalization and `assess_roster_evidence` -> `assess_player_input_eligibility`.

- The 20:31 `NOT_RECORDED` was a presentation/diagnostic contract defect: a successful review packet did not always contain `diagnostics.outcome`, while the Telegram view defaulted the missing field to `NOT_RECORDED`. The packet's official extraction status, parsed rows, fixture rows, report clock and candidate block reason are now retained and displayed. Successful review defaults to `COMPLETED`; exceptions remain explicit errors.
- `UNVERIFIED_NO_PLAYER_INPUTS` / `0 -> 0` does not by itself prove the PDF parser failed. The score-impact gate requires exact fixture/team/player identity, verified publication and observation clocks, eligible official OUT/DOUBTFUL status and the required historical minute/rotation evidence. A status-only record or a PDF with an unverified clock cannot be promoted into a player adjustment.
- The frozen forecast carries the roster review and its diagnostics. The temporary review directory is scratch/cache, not the durable archive. The persisted evidence is the immutable `roster_evidence` member of the live snapshot.

### Sources: fixture provider and evidence inventory are different concepts

- `snapshot.provider` identifies the provider that bound the fixture/history archive (ESPN in the supplied report). It must not be labelled as the complete source inventory.
- `model_sources` counts only providers represented in the score/history model's frozen input pins and model series.
- `sources` counts the bounded evidence inventory, including separately collected roster and market observations. A source collected after model generation is not retrospectively called a model input.
- The PR makes these two inventories separate and deterministic, with the existing 16-source cap. `SINGLE_SOURCE_UNCONFIRMED` remains a refusal state; source count alone is not consensus.

### Confidence and risk

- `NOT_CALIBRATED` is correct until the exact model/market/line cohort has at least 100 past fit fixtures and 100 later, disjoint out-of-sample audit fixtures, with the existing day-cluster and quality gates in `hybrid_engine/calibration_guard.py` and `hybrid_engine/markets.py`.
- Raw historical period variance, signal/noise and stored P05–P95 width are descriptive risk diagnostics only. They are not confidence percentages, calibrated coverage, or a betting probability.
- The PR exposes these raw diagnostics without changing the calibration or PLAY gates.

## 2. Natural accumulation: what is automatic today and what is not

### A. Pregame forecast and roster/market evidence

1. `VerifiedAnalyzeService.analyze` binds one canonical fixture, reads its existing history, and performs the current bounded roster and market review.
2. The payload freezes model digest, provider fixture IDs, source pins/clocks, score/period projection, market quote observations, roster evidence and diagnostics.
3. `LiveAnalysisLedger.commit` in `live_analysis_ledger.py` writes the immutable `live_analysis_snapshots` record and commit receipt before the five-minute publication cutoff. Existing hash/clock checks reject late, stale, conflicting or uncommitted records.
4. Repeating the same fixture/model-digest request returns the existing snapshot; it does not silently rewrite the first forecast or refresh its evidence in place.

This gives an auditable first pregame evidence snapshot. It does **not** create an independent time-series of roster updates or opening-to-closing market observations.

### B. Market history and CLV

- `MarketSnapshotStore` in `market_snapshot_store.py` is an append-only store used by the legacy `main.py` market path. It is not called by the current `_collect_market_evidence` path; the existing orchestration regression explicitly verifies this separation.
- The current verified-analysis path stores the admitted market observations in the immutable forecast snapshot. It does not run a periodic market observer or append repeated same-fixture quotes.
- `hybrid_engine/observed_markets.py::observe_espn` explicitly marks ESPN's provider field named `close` as `closing_time_verified=False` and `settlement_scope='UNKNOWN'`. A provider field named “close” is not proof of a bookmaker's closing timestamp or settlement rules.
- `evaluate_clv_pair` requires pinned opening and closing payloads with identical fixture, market, line, bookmaker and settlement scope; both closing clocks must be verified; observation/closing timestamps must be ordered. If those facts are absent, CLV is `CLV_UNAVAILABLE`, never zero or an estimate.
- Therefore CLV will not naturally become available from the current single pregame observation alone. A separate, explicitly budgeted observation schedule and bookmaker/source clock evidence are prerequisites. This PR does not enable such polling or spend additional provider quota.

### C. Final scores and result reconciliation

1. During later NBA history retrieval, `verified_analysis.py` calls `nba_history(..., result_sink=ledger.reconcile)`.
2. `LiveAnalysisLedger.reconcile` accepts only a trusted, hashed native catalog whose fixture IDs, team IDs, scheduled start and completed period scores agree with the frozen forecast. It appends to `verified_analysis_results`; conflicting finals abort rather than overwrite.
3. `hybrid_engine/production_results.py::run` is a separate 300-second background poller. `main.py` starts it only when `ZEYNAL_VERIFIED_RESULT_POLL=1`; default is off. This repository inspection does not establish the actual Fly environment value or recent production worker success. No claim is made that production polling is currently active.
4. The worker does not create or revise forecasts. It only attempts native final reconciliation for already-started, still-pending frozen forecasts.

### D. Calibration and Brier / Log-Loss

- Verified result rows are paired with the exact frozen prediction, model digest, fixture identity, pregame cutoff and settlement scope.
- Evaluation is a read-only offline step. Binary home-win Brier and log-loss require a valid stored probability and decisive result; score/total MAE and RMSE are separate diagnostics. A missing probability remains missing.
- Calibration fitting is a later, separate operation. The 100-fit + 100 later-disjoint-audit requirement remains in force. Until the candidate has the required exact cohort and passes its audit, production status remains `NOT_CALIBRATED`, confidence index unavailable, and decision `LEAN — PLAY DEĞİL`.
- No result is used to modify the original V1 forecast, and no post-tipoff record can enter the prematch fit cohort.

## 3. Explicit non-goals in this PR

- No new scheduled market or injury polling; no extra API calls or quota/cache/cooldown changes.
- No automatic calibration fit, profile publication, confidence index or PLAY authorization.
- No relaxation of `closing_time_verified=False`, `CONFLICT`, `SINGLE_SOURCE_UNCONFIRMED`, exact fixture identity, five-minute cutoff, or 100 + 100 calibration gates.
- No production Fly, volume, SQLite, V1/V3 archive, or environment-variable mutation.

## 4. Regression coverage

The PR's tests cover reversed-only market fixture refusal, successful roster review outcome retention, fixture/source diagnostics, model-source versus total-evidence inventory separation, and raw uncalibrated risk visibility. Existing suites additionally cover immutable snapshot/commit receipts, idempotent native final reconciliation, quote hash/clock/settlement identity, CLV refusal without verified close time, and calibration sample thresholds.
