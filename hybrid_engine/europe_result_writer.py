"""Europe-only verified-result writer (unpinned, outside MODEL_DIGEST).

Counterpart of LiveAnalysisLedger.reconcile() for EUROLEAGUE_LIVE catalogs. It
keeps the same transaction, idempotency rule and persisted record shape, with
three deliberate differences:

1. The native source row is selected by ``identifier`` only. That is the field
   archive_catalog turns into provider_fixture_ids for Europe. The pinned
   reconcile uses ``v.get('id', v.get('identifier'))``, so any ``id`` key (even
   ``None``) shadows ``identifier`` and the stored source_fixture comes out empty.
2. An empty selection is refused for that fixture: RESULT_SOURCE_FIXTURE_MISSING.
3. Before writing, the selected rows are replayed exactly as
   LedgerReports._result() will replay them. If they do not reproduce this one
   completed fixture with the same teams, start, final and periods, the fixture
   is refused: RESULT_SOURCE_REPLAY_CONFLICT.

Refusal scope. The two source refusals above are new checks: the registered
reconcile never raised for them (it stored an empty source instead). They are
isolated per fixture, so one bad native row cannot block healthy fixtures in
the same catalog. A refused fixture is never written, and it is never silent:
each refusal is appended to ``refusals`` (fixture, league, reason) for the
caller to log. Every failure the registered reconcile already treats as fatal
(catalog pin, commit receipt, RESULT_FIXTURE_CONFLICT,
CONFLICTING_VERIFIED_FINAL_RESULT) stays fatal for the whole call, unchanged.

All inserts of one call happen in one BEGIN IMMEDIATE transaction; a fatal
error rolls back every insert of that call. Existing result rows are never
updated or repaired. ESPN catalogs are refused: NBA keeps using the registered
LiveAnalysisLedger.reconcile.
"""
import json

import live_analysis_ledger as lal
from core.league_identity import resolve_league
from season_archive_inventory import archive_catalog

PROVIDER = 'EUROLEAGUE_LIVE'


def _replay_matches(source_rows, snapshot, fixture, catalog):
    """Mirror of the native-final replay in LedgerReports._result()."""
    bundle = archive_catalog(
        {'total': len(source_rows), 'data': source_rows},
        provider=PROVIDER,
        season_start_year=int(snapshot['season'].split('/')[0]),
        observed_at_utc=catalog['observed_at_utc'],
        ingested_at_utc=catalog['ingested_at_utc'],
        competition_code=resolve_league(snapshot['league']).competition_code,
    )
    games = [v for v in bundle['payload']['fixtures']
             if v['canonical_id'] == snapshot['fixture_id'] and v['completed'] and v['periods']]
    if len(games) != 1:
        return False
    g = games[0]
    return (g['home_team_id'] == fixture['home_team_id'] and
            g['away_team_id'] == fixture['away_team_id'] and
            g['start_ts_utc'] == fixture['start_ts_utc'] and
            g['final_scores'] == fixture['final_scores'] and
            g['periods'] == fixture['periods'] and
            bool(set(g['provider_fixture_ids']) & set(snapshot['provider_fixture_ids'])))


SOURCE_REFUSALS = ('RESULT_SOURCE_FIXTURE_MISSING', 'RESULT_SOURCE_REPLAY_CONFLICT')


def reconcile_europe(ledger, catalog, *, trusted_sha256, refusals=None):
    c = lal.validate_catalog(catalog, trusted_sha256=trusted_sha256)
    return reconcile_validated(ledger, c, trusted_sha256=trusted_sha256, refusals=refusals)


def reconcile_validated(ledger, c, *, trusted_sha256, refusals=None):
    """Write results for an already validated catalog payload (validate_catalog output)."""
    refusals = [] if refusals is None else refusals
    if c['provider'] != PROVIDER:
        raise ValueError('EUROPE_WRITER_PROVIDER_REFUSED')
    games = {g['canonical_id']: g for g in c['fixtures'] if g['completed']}
    inserted = 0
    with ledger.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        snapshots = db.execute(
            'SELECT s.payload,s.sha256 FROM live_analysis_snapshots s '
            'JOIN live_analysis_commit_receipts r USING(league,fixture_id,model_digest)'
        ).fetchall()
        for raw, pin in snapshots:
            p = ledger._decode(raw, pin)
            ledger._confirm_existing_receipt(db, p)
            g = games.get(p['fixture_id'])
            if g is None or not set(g['provider_fixture_ids']) & set(p['provider_fixture_ids']):
                continue
            if (g['start_ts_utc'] != p['fixture_start_utc'] or
                    g['home_team_id'] != p['home']['provider_id'] or
                    g['away_team_id'] != p['away']['provider_id']):
                raise ValueError('RESULT_FIXTURE_CONFLICT')
            if g['periods'] is None:
                continue
            actual = [sum(g['periods'][s][:4]) for s in ('home', 'away')]
            r = dict(record_type='VERIFIED_FINAL_RESULT', league=p['league'], fixture_id=p['fixture_id'],
                     scope='REGULATION_ONLY', actual=actual, final_with_ot=g['final_scores'],
                     periods=g['periods'], source_catalog_sha256=trusted_sha256,
                     observed_at_utc=c['observed_at_utc'], ingested_at_utc=c['ingested_at_utc'])
            r['source_fixture'] = [v for v in c['raw']['data']
                                   if isinstance(v, dict) and v.get('identifier') in g['provider_fixture_ids']]
            if not r['source_fixture']:
                refusals.append(dict(league=p['league'], fixture_id=p['fixture_id'], reason=SOURCE_REFUSALS[0]))
                continue
            if not _replay_matches(r['source_fixture'], p, g, c):
                refusals.append(dict(league=p['league'], fixture_id=p['fixture_id'], reason=SOURCE_REFUSALS[1]))
                continue
            r['source_fixture_sha256'] = lal.digest(r['source_fixture'])
            old = db.execute(
                'SELECT payload,sha256 FROM verified_analysis_results WHERE league=? AND fixture_id=? AND scope=?',
                (p['league'], p['fixture_id'], r['scope'])).fetchone()
            if old:
                previous = json.loads(old[0])
                if lal.digest(previous) != old[1] or any(
                        previous[k] != r[k] for k in ('actual', 'final_with_ot', 'periods')):
                    raise ValueError('CONFLICTING_VERIFIED_FINAL_RESULT')
                continue
            db.execute('INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
                       (p['league'], p['fixture_id'], r['scope'], json.dumps(r, sort_keys=True), lal.digest(r)))
            inserted += 1
    return inserted
