# PR: handicap, roster isolation and market-label consistency

## Scope

This isolated V1/V3-only change corrects the signed spread interpretation, makes
the same-provider requirement authoritative in the calculation and every
Telegram panel, and adds a final fixture-team boundary before roster evidence is
assessed or displayed. No V2, new provider, new polling path, or production
deployment is part of this PR.

## Handicap convention — important arithmetic clarification

The canonical forecast margin is always:

`home_score - away_score`

A sportsbook home-handicap line of `-4.75` means the home team must win by
more than 4.75; its market-implied home margin is therefore `+4.75`.
The code now converts the signed home spread line to that canonical expected
margin first, then computes:

`model_home_margin - market_implied_home_margin`

For the reported example, model margin `-2.47`, home spread line `-4.75`:
market-implied home margin is `+4.75`; the comparable margin difference is
`-2.47 - (+4.75) = -7.22`.

The requested `-2.47 - (-4.75) = +2.28` is arithmetic over the raw handicap
line, not a comparison of two expected home margins. Publishing +2.28 as a
model-vs-market edge would mix a forecast margin with the bookmaker's signed
betting line and reverse the market meaning. The report now prints the raw
market line and its implied home margin separately, and labels the edge as a
difference between canonical home margins. This is intentionally not changed
to the dimensionally inconsistent +2.28.

## Roster isolation

Before roster evidence assessment, source consensus, player candidate creation,
or preliminary-signal construction, every record must carry one of the exact
home/away ESPN team IDs from the preflight-bound fixture. Third-team rows are
rejected and counted in diagnostics. The Telegram roster panel exposes that
rejection count. Existing player identity, report-clock, source consensus,
rotation, S1/S2/S0_CAL and fail-closed eligibility gates are unchanged.

This prevents a source packet containing rival-team records from leaking
players such as Kawhi Leonard or Trayce Jackson-Davis into this fixture's
pre-signal display. It does not infer team membership from player names.

## Market labels and joint provider coverage

A provider contributes to a verified full-game pair only if that same provider
has both a FULL/TOTAL quote and an orientation-verified FULL/HOME_HANDICAP quote.
The model decision now uses the intersection of those provider sets:
- zero joint providers: DOĞRULANMADI;
- one joint provider: TEK KAYNAK;
- two or more joint providers: ÇOKLU KAYNAK DOĞRULANDI.

The same canonical label is rendered in the multilayer period panel and the
market panel. A total from one provider and a handicap from another cannot be
combined into a synthetic verified pair.

## Official injury PDF / API-Basketball limitation

The existing official NBA season-index path can return HTTP 403. The repository
already has a narrowly scoped, opt-in explicit-PDF bridge that accepts only a
real timestamped official NBA CDN URL, verifies its URL publication clock,
retrieved body SHA and PDF title clock, and marks it as not proven globally
latest. It requires an explicit imported link in the isolated official-report
archive; it does not discover a new URL automatically after the index returns
403.

API-Basketball's currently implemented NBA role is exact fixture/season and
team-statistics cross-checking. Its own integration contract explicitly does
not claim injuries or lineups. It is not an injury-status source and cannot
corroborate an OUT/QUESTIONABLE status. Turning its statistics response into
injury evidence would be unsafe.

Therefore this PR does NOT claim to have solved automatic fresh official-PDF
URL discovery or API-Basketball injury corroboration. Achieving those would
require a verified, source-authorized discovery endpoint or injury feed and
explicitly budgeted retrieval. Under this task's zero mutation requirement for
provider quota/cache/cooldown and 16-source allowlist, no extra endpoint,
provider, query, retry, secret or source registration is introduced. The
existing 403 remains visible and player-input gates remain fail-closed. The
team leakage is fixed independently.

## Non-mutation guarantees

No Fly.io deployment, production machine action, /data access, SQLite/archive
write, forecast rewrite, API request, provider quota/cache/cooldown change,
source allowlist expansion, model calibration change or V1/V3 archive mutation
is performed by this branch. Tests use synthetic fixtures and mocked providers.
