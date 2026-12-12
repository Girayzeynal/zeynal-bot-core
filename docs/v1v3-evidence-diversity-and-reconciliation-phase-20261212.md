# V1/V3 evidence diversity and reconciliation audit — 2026-12-12

## Safety boundary

This branch is additive and isolated. It does not deploy, call live providers, change Fly machine 830932f77d2598, mount or write volume vol_4581deoz3xjnp594 at /data, edit production SQLite, rewrite V1/V3 archives, expand the 16-source ceiling, or alter shared provider quota/cache/cooldown policy. No V2 architecture is introduced.

The branch deliberately does not enable periodic workers or add provider polling. A new polling cadence would consume quota and change production behaviour; that requires a separate, measured operational approval.

## 1. Market event discovery and canonical fixture binding

The live path uses ProviderBridge._odds and the shared ProviderAccess singleton. Event discovery is requested in a target-centred UTC window (15 minutes either side); native event binding still requires the exact ordered team pair and exact start, or the already documented unique same-order NBA +600-second exception. Reversed pairs, ambiguous candidates, wrong competition, stale receipts, and quote timestamps missing or outside the freshness gate remain refused.

This branch tightens the receipt contract: the discovery URL itself must carry the exact expected commenceTimeFrom and commenceTimeTo values. A response with no window or a wider/different window can no longer be presented as evidence that the provider searched the target fixture window. This does not change the provider request count, pagination, markets, quota budget, or event acceptance rules.

The supplied 21:25:12 Telegram text does not contain the raw native event document or provider receipt. Therefore it cannot prove whether the 02:10–03:10 UTC candidates were returned by a broad request, a stale cached response, or a different fixture query. The strict receipt check prevents an unproven query window from being accepted; a provider-side root cause still requires the exact source URL, response document hash, event IDs, and observation clock.

IDDAA_UNAVAILABLE_OR_NO_EXACT_FIXTURE is not enough to distinguish network denial, cooldown, no bulletin, no exact fixture, or fixture conflict. The existing adapter diagnostics classify these separately where evidence exists. This branch does not manufacture an İddaa match or relax exact team/time binding.

## 2. Market microstructure and Open → Close

The repository already has:
- native bookmaker quote parsing in hybrid_engine/provider_bridge.py;
- full-game and selected period market keys in the Odds API adapter;
- immutable current-review records in hybrid_engine/current_market_review.py;
- an append-only SQLite quote store in market_snapshot_store.py;
- exact identity and verified-clock requirements for CLV in hybrid_engine/observed_markets.py::evaluate_clv_pair.

The important gap is orchestration, not the mathematical CLV formula: the current verified-analysis market collection does not append repeated per-fixture observations into a durable Open → Close time series. The legacy main.py path uses MarketSnapshotStore; the new verified-analysis collector uses bounded temporary evidence and frozen snapshot inputs. A single quote, a field named close, or a later current quote is not proof of the bookmaker's actual closing timestamp.

No automatic polling was added here. It would create additional provider requests and persistent writes. A future observer must reuse the existing shared provider access object, obey the same central quota/cache/cooldown, append only native receipt-pinned observations, and keep FULL / 1H / 1Q identities separate. CLV must remain unavailable until bookmaker, fixture, period, market, exact line, settlement scope, opening timestamp, closing timestamp, and both source pins match.

## 3. NBA injury PDF and player / rotation effects

The current live /analyze orchestration calls _collect_roster_evidence, which invokes CurrentRosterReview.review. That review attempts:
1. exact ESPN fixture summary or verified-context fallback;
2. the season-specific official NBA injury-report index;
3. latest report selection from that index;
4. PDF fetch, content-addressed archive and isolated PDF extraction;
5. exact fixture row matching and ESPN roster-directory player-ID resolution.

Thus the code path is present; Resmî PDF: None can arise because the official index is unavailable, no fresh report is listed, a PDF fetch/parser stage fails, or no fixture row is found. The Telegram line alone does not distinguish those stages. The live packet carries official_stage, official_code, HTTP status, extraction status, parsed row count, fixture row count, report timestamp and clock verification. The report must expose those fields rather than collapse them into a generic PDF None.

The player-impact gate remains deliberately strict: verified player identity, fixture/team identity, official report clock, corroborating source status, and the historical minute/rotation requirements must all pass. S1/S2/S0_CAL labels are candidate classes, not permission to apply an effect. No absent or unverified player can alter a score projection. The PDF parser is not a medical or eligibility authority.

## 4. Cross-source agreement and contextual features

The existing hybrid_engine/evidence_consensus.py has deterministic entity-level agreement:
- CONSENSUS only when at least two independent source identities agree;
- SINGLE_SOURCE_UNCONFIRMED for one independent source;
- CONFLICT when any independent values disagree; no majority-vote override.

The existing source inventory is capped at 16. The verified-analysis report keeps model_sources separate from post-forecast sources, so a later injury or market observation is not retroactively called a model input. Market coverage is provider coverage for an exact fixture/period/market/line; differing bookmaker prices are not treated as a probability consensus.

Rest features are computed in America/New_York calendar time by _rest_adjustment. They are shrunk historical associations, explicitly non-causal. The score/period projection applies the estimated rest delta, while the historical matchup quarter matrix is raw. This branch makes that distinction visible in the Telegram report and displays the rest estimate, B2B flag, score delta, status and timezone.

The period selector already ranks signal/noise at the same three-decimal precision displayed to the user; ties are broken by lower observed variance, then earlier period. The report now states this deterministic tie-break and lists tied candidates. This is a ranking diagnostic, not a calibrated probability or betting confidence.

## 5. Final-score reconciliation, calibration and CLV

The V1/V3 live ledger already has immutable forecast snapshots and commit receipts. LiveAnalysisLedger.reconcile accepts a trusted native completed-game catalog, verifies fixture/team/start identity and quarter scores, and appends immutable verified result rows. The NBA poller in hybrid_engine/production_results.py calls nba_ledger_settlement.settle; it is opt-in through ZEYNAL_VERIFIED_RESULT_POLL=1 and runs every 300 seconds when enabled. It does not rewrite a forecast. Reconciliation also occurs opportunistically when later history is fetched.

The current code therefore has a bounded result-reconciliation implementation, but this branch does not turn on the production poller or assert that the Fly environment has it enabled. That requires inspection of the live release configuration and logs; no such inspection or mutation is part of this isolated PR.

Calibration readiness remains cohort-specific and fail-closed. hybrid_engine/calibration_guard.py requires at least 100 past fit fixtures and 100 later disjoint out-of-sample audit fixtures, with its existing day-cluster and quality gates. MAE/RMSE and Brier/log-loss metrics can be computed only from verified result labels with the exact forecast cohort and scope. A settled final does not create a valid calibration row unless its original forecast SHA, model/version, prediction clock, fixture identity, market/period/line and settlement scope are all joined without conflict.

CLV remains a separate pool. Current ESPN observations explicitly have closing_time_verified=False and settlement_scope=UNKNOWN; they cannot enter verified CLV. A source field named close does not establish the actual closing time.

## 6. Verification claims and remaining external dependencies

CI tests use synthetic receipts, fixtures and isolated temporary SQLite files. They validate identity, timestamp, hash, immutability, conflict and fail-closed behaviour. They do not prove real provider availability, current official PDF publication, the user's live API entitlement, live Fly configuration, or actual Telegram delivery.

Before production activation of any new polling or persistent quote observer, require a separate change with:
- exact per-provider request budget and expected calls/day;
- verified live environment flag and shared-access reuse;
- dedicated append-only storage path and retention ceiling;
- source-clock and settlement-rule acceptance criteria;
- read-only dry-run on a copied database;
- explicit deployment approval and post-deploy machine/volume//ready verification;
- separate Telegram end-to-end delivery evidence.

Current branch scope remains V1/V3 only, 16 sources maximum, no provider budget changes, no production data writes, and no live deployment.
