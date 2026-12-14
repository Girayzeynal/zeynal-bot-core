# API-Basketball evidence boundary — 2026-12-14

## Verified implementation on the V1/V3 mainline

The existing `ProviderBridge._basketball` path currently requests only:

- `/leagues` to resolve the exact competition identifier;
- `/games` to cross-check one exact fixture, teams and tipoff;
- `/statistics` for season-scoped team aggregates.

The returned API-Basketball packet explicitly sets `injuries_verified=False`,
`lineups_verified=False`, and `pace_verified=False`. It does not emit player
availability rows, player identities, injury statuses, bookmaker quotes, or
market-line observations. The current `main` adapter therefore has no
API-Basketball injury or market evidence to join to ESPN.

A separate, still-open legacy branch in PR #165 (`fix/unified-market-runtime-20261129`)
contains `hybrid_engine/api_basketball_odds.py` and an optional `backup_prices`
path in its version of `ProviderBridge._basketball`. That path requests
`/odds?game=...` when the primary Odds API has no observations (or when
secondary comparison is explicitly enabled). It is not present in the current
`main` provider bridge, is not a cached observation already available to the
live `/analyze` path, and spends an additional API-Basketball request. PR #165
is a broad, stale integration branch (128 commits / 97 files), not a safe
single-file dependency to merge under a zero-request-budget constraint.

Even on that branch, `inspect_receipt` explicitly sets
`publisher_price_time_verified=False`, `current_prices_verified=False`,
`settlement_verified=False`, and `model_input=False`; it extracts documented
native labels as reference offers, not timestamp-verified current prices. It
contains no injury/availability endpoint. It cannot corroborate a player OUT
status, and its unverified-time reference prices must not be promoted to
verified current market consensus.

The roster join in `verified_analysis._collect_roster_evidence` consumes the
existing ESPN receipt and NBA official injury-report receipt. Its consensus
function is a pure in-memory classifier: it can classify supplied observations,
but it does not fetch or manufacture a missing provider observation.
Likewise, the API-Basketball hostname mapping in market-coverage diagnostics is
only source classification; it is not a quote producer.

## Zero-budget decision

A real ESPN + API-BASKETBALL player OUT consensus cannot be created from the
currently emitted API-Basketball packet. Enabling an injury or odds endpoint
would add provider requests and require a verified response schema, identity
binding, cache/cooldown accounting and quota approval. That is outside the
zero-mutation budget required for this PR.

Accordingly, this PR does not add `/injuries`, `/odds`, or any other
API-Basketball request, does not relabel team statistics as player availability,
and does not count provider inventory as consensus. Existing
`SINGLE_SOURCE_UNCONFIRMED`, `CONFLICT`, `model_input=False`,
`UNVERIFIED_NO_PLAYER_INPUTS`, `NOT_CALIBRATED`, and
`LEAN — PLAY DEĞİL` behavior remains fail-closed.

The API-Basketball bridge item is therefore documented as **blocked by absent
source observations**, not reported as implemented. It requires a separately
approved source-contract and provider-budget change before it can be enabled.
