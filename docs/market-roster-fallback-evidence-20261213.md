# Market fallback and roster early-signal diagnostics — 2026-12-13

## Scope and safety

This PR is isolated on `fix/market-roster-fallback-evidence-20261213`, based on the live PR #200 merge SHA. It preserves V1/V3 and does not create V2. It does not access Fly.io, the production `/data` volume, production SQLite, V1/V3 archives, or any live machine. It does not expand the 16-source ceiling, add provider endpoints, poll, retry, change the shared quota/cache/cooldown budget, rewrite a forecast, or promote calibration.

## Market collection and fallback semantics

The verified-analysis collector already invokes the two existing quote paths independently: The Odds API and the IDDAA bulletin adapter. Their admitted quotes are combined as a deterministic union after exact fixture, source, price-side and timestamp checks. API-Basketball remains a fixture/statistics cross-check in this orchestration; it is not counted as a quote provider and is not represented as an odds fallback.

This change makes the result classification explicit:
- `DOĞRULANMIŞ TEKLİF`: exact admitted quotes from at least two independent quote-provider identities.
- `TEK KAYNAK`: exact admitted quotes, but only one independent quote provider (even if it contains multiple bookmakers or many price pairs).
- `ÇELİŞKİ`: fixture or market identity conflict.
- `VERİ YOK`: no identifiable admitted quote source.

The full-game total + home-handicap pair is separately classified. It requires the same provider identity to have both a `FULL/TOTAL` and a `FULL/HOME_HANDICAP` quote. It is never inferred by combining different providers' incomplete sides. The report includes provider counts and identities for each side and their intersection.

The canonical fixture identity remains UTC epoch / exact native fixture. Provider discovery-window timestamps are additionally rendered in UTC, Europe/Istanbul (TSİ), and America/New_York (ET). The extra time zones are presentation-only and never create alternative fixture matches or widen the request window.

No market line, bookmaker, price, no-vig probability, settlement scope, or calibration result is synthesized. If IDDAA is unavailable, the report remains `TEK KAYNAK` when The Odds API alone supplied admitted offers; this PR does not claim a second provider became available.

## NBA roster / injury early evidence

The existing NBA path still attempts the exact ESPN fixture summary, then the official NBA injury-report index and the already configured hash-pinned explicit-PDF fallback. An index HTTP 403 does not authorize crawling another site, guessing a PDF URL, or asserting that a manually supplied PDF is the latest report.

When the exact ESPN summary contains fixture/team-bound injury observations, the existing pre-signal path retains those observations with source, player identity (when present), publication/observation clocks, evidence maturity, and `delta_seconds`. The Telegram roster panel now displays this separate preliminary-signal queue even when the verified player-candidate count remains zero.

Preliminary observations are not promoted to S1 historical rotation, S2 official OUT, or S0_CAL calibration eligibility. The candidate/eligibility gate still requires the existing official clock, identity, corroboration, historical rotation/minute and calibration conditions. No preliminary signal changes the frozen score, player adjustment, or confidence index. A genuinely empty ESPN injury response remains `VERİ YOK`; the implementation does not manufacture an injury or starting five.

There is no connected, verified live starting-five feed in the approved current source set. Historical box-score starters are not relabelled as pregame lineup evidence. This PR therefore makes the limitation explicit rather than adding an unapproved feed.

## Tests

Added regression coverage for:
- one provider with many bookmaker quotes still being labelled `TEK KAYNAK`;
- two independent providers jointly covering full-game total and home handicap;
- no joint coverage when the two market sides come from different providers;
- fixture conflict and missing quote fail-closed behaviour;
- UTC / TSİ / ET provider window presentation;
- ESPN preliminary injury observations remaining visible when the official index returns HTTP 403, without player-candidate promotion or model effect.

GitHub Actions is the authoritative full-suite validation. Synthetic tests do not prove live provider availability, actual current injury coverage, Fly configuration, or Telegram delivery.
