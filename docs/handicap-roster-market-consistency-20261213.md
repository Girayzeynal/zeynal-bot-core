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
third-team players into this fixture's pre-signal display. It does not infer
team membership from player names and does not apply a name-based blacklist.
The official NBA 12/13/2026 10:00 ET report places Kawhi Leonard and Trayce
Jackson-Davis in the Toronto Raptors section for TOR@OKC; they must therefore
remain eligible as Toronto observations when their source team identity matches.
The filter rejects them only if a source incorrectly assigns either row to a
team outside the exact OKC/Toronto fixture pair.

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

## Official injury PDF discovery and API-Basketball boundary

When the season-specific `official.nba.com` index returns HTTP 403, the
collector now performs one bounded fallback to NBA.com's official
`/players/injury-report` page. This is the NBA's own injury-report page; it
publishes direct links to timestamped `ak-static.cms.nba.com` PDFs. The page
is accepted only at the exact HTTPS URL with no query or redirect. The parser
extracts only official CDN PDF links already accepted by the existing URL
validator, verifies the URL's Eastern publication timestamp, selects the
newest report for the fixture's ET calendar date within the existing six-hour
freshness bound, fetches the PDF, and verifies the PDF title clock against the
URL clock and the received body SHA. The discovery mode is exposed as
`NBA_COM_OFFICIAL_INDEX_FALLBACK`; the original season-index 403 remains
visible in diagnostics. If both official index surfaces return 403, the
pre-existing explicit-PDF archive fallback remains opt-in and unchanged.

This adds an official NBA page endpoint, not a new provider or new evidence
source identity. The 16-source cap is unchanged; no API-Basketball or Odds API
quota is consumed. It adds at most one bounded official-page request after the
season-index 403; there is no retry loop, guessed timestamp URL, proxy, or
denied-path retry. PDF records still require exact fixture/date, roster/player
identity and report-clock checks.

API-Basketball's currently implemented NBA role is exact fixture/season and
team-statistics cross-checking. Its own integration contract explicitly does
not claim injuries or lineups. It is not an injury-status source and cannot
corroborate an OUT/QUESTIONABLE status. Injury status remains grounded in the
official timestamped NBA PDF and exact ESPN fixture-bound player observations;
API-Basketball statistics are not promoted into medical/availability evidence.
S1/S2/S0_CAL and player-impact gates remain unchanged and fail closed when
their required evidence is absent.

## Non-mutation guarantees

No Fly.io deployment, production machine action, /data access, SQLite/archive
write, forecast rewrite, Odds API/API-Basketball request, provider quota/cache/
cooldown change, source allowlist expansion, model calibration change or V1/V3
archive mutation is performed by this branch. Runtime adds at most one bounded
public NBA.com HTML GET after the existing season-index HTTP 403. Tests use
synthetic fixtures and mocked providers.
