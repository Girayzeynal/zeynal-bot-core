# P0 — Production-first NBA routing (2026-12-01)

Base: supplied ZIP `zeynal-bot-core-feat-tri-intelligence-20261201 (1).zip`. This is a local patch, not a Git commit or deployment.

## Changed behavior
- `main.py`: verified service and normal delivery always precede optional NBA research. A failed/invalid research configuration no longer aborts normal application construction. If production abstains, research does not substitute for it.
- `hybrid_engine/production_shadow_bridge.py`: checks production status, exact fixture ID, league, tipoff and regulation scope; research must explicitly be non-production. Reserve 90 seconds plus five minutes before tipoff; check cutoff again before rendering and sending. All research messages are prevalidated for Telegram UTF-16 size and explicitly labelled uncalibrated, separate-cut research. No new promotion, score mutation, or production ledger write in bridge.
- `hybrid_engine/runtime_identity.py`: primary and research observation are separated. Research cannot overwrite last production identity. Shadow status is exposed by runtime diagnostic.
- Old research-only routing tests intentionally replaced because their previous contract required production bypass. New async bridge tests and handler tests cover production first, abstention, failure isolation, identity, timing, message size. Existing research artifact code pins untouched.

## Evidence / limitations
- Local compile: successful. Focused bridge/runtime/static tests: 18 passed, 2 excluded (Telegram dependency). Additional integrated score/auto audit/rotation/player minutes tests: 47 passed, 29 subtests passed.
- Earlier unrestricted runtime test hit missing `telegram`; `test_elite_hybrid.py` likewise cannot collect. New handler tests are not proven until PTB is installed. No live Telegram or Fly execution, no provider calls. DNS lookups pypi.org, api.telegram.org, github.com returned EAI_AGAIN (-3) in this execution environment; no network changes made.
- Research is still opt-in, requires matching prepared SHA and isolated directory. It is not a paired accuracy comparison. Timing guard limits shadow publication, not all production publications or underlying research ledger commits. No new calibration, provider coverage, coach/player model changes. No automatic model promotion.

## Acceptance on staging
Install repository dependencies in a network-enabled environment; run `python -m pytest -q tests/test_production_shadow_bridge.py tests/test_hybrid_telegram_optin_contract.py tests/test_hybrid_telegram_runtime.py tests/test_runtime_identity.py tests/test_integrated_live_score.py tests/test_elite_hybrid.py` and verify real Telegram /analyze in isolated staging, production first, research separate, primary runtime identity preserved. Check Fly release SHA and mount independently before any deployment.
