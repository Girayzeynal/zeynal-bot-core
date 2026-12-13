# Market and roster evidence maturity extension — 2026-12-13

## Scope

This isolated PR preserves V1/V3. It adds a presentation/diagnostic layer only:
- `hybrid_engine/evidence_maturity.py` classifies current evidence as `TEYİTLİ KANIT`, `ÖN SİNYAL`, `VERİ YOK`, `ÇELİŞKİ`, or `DOĞRULANMIŞ TEKLİF`.
- `verified_analysis.py` retains ESPN-only player observations as `pre_signals` (including unresolved player IDs) when the official report is not yet available, and renders them separately from `player_candidates`.
- Starting-five status is explicitly `VERİ YOK`: the repository has no connected, verified live first-five feed. Historical box-score starters are not re-labelled as pregame lineup evidence.
- Market diagnostics distinguish an admitted exact quote from missing data and fixture/identity conflict.

## Important admission boundaries

- Preliminary roster signals are diagnostic only. They are not passed to `project_scores`, player input eligibility, the rotation adjustment, or the original forecast record.
- A confirmed tier requires an official report with a verified report clock, but this tier alone does not authorize a score effect. The existing player identity, corroboration, historical rotation and eligibility gates remain in force.
- Source disagreement remains `ÇELİŞKİ`; no majority vote or source preference resolves it.
- An empty roster observation is `VERİ YOK`, not proof that every player is available.
- A market is `DOĞRULANMIŞ TEKLİF` only when an exact quote has already passed the existing fixture, source, price-side and timestamp admission pipeline. No line, price, probability, no-vig or CLV is synthesized.
- The existing The Odds API and IDDAA collectors remain the only market quote sources in this orchestration. API-Basketball fixture coverage is not misrepresented as an odds quote source. Both existing quote paths remain under their current access/cache/cooldown policies; this PR adds no retry, polling, provider, endpoint or request.
- The Odds API fixture discovery remains target-centred UTC. UTC epoch timestamps are canonical; TSİ and ET are display zones, not alternative fixture identities. A unique reversed NBA home/away pair is normalized only when its start exactly equals the canonical fixture start and no competing candidate exists; quote sides are mapped by canonical team identity, never provider array position. EuroLeague/EuroCup reversed order remains an explicit identity conflict and is rejected. Reversed candidates with offset clocks, duplicates, ambiguity, stale receipts or clock conflicts remain rejected. No wider search window is added because that would increase event ambiguity and provider payload volume without evidence that it improves exact binding.

## Protected invariants

No V2, no deployment, no Fly machine/volume access, no `/data` writes, no V1/V3 archive or production SQLite mutation, no allowlist expansion beyond 16, no shared API quota/cache/cooldown changes, no calibration promotion, no confidence index, no PLAY promotion, no CLV or settlement inference. Frozen first-prediction SHA remains unchanged.

## Validation

New unit tests cover early and late preliminary signals, official-clock confirmation, conflicts, missing data and fail-closed market status. Full repository unit and Docker regression suites are delegated to GitHub Actions on the PR. Synthetic CI cannot prove live provider availability or actual Telegram delivery.