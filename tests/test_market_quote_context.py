"""Quote payloads carry fixture identity only (explicit allowlist), not the analysis context.

Production 24 Dec 2026: NBA records reached 534-578 KB because wrap() copied the
model's input receipts (input_clocks, ~11 KB) and both team dicts into every quote,
and the quote list is stored twice (market_snapshot and v341_evidence.market).
"""
import copy
import json
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import hybrid_engine.production_markets as pm
from hybrid_engine.period_decision_layer import market_consensus
from tests.test_iddaa_full_review_path import NOW, START, bulletin, ctx

IDENTITY = ('league', 'season', 'fixture_id', 'provider_fixture_ids', 'home_team_id', 'away_team_id',
            'fixture_start_utc', 'model_version', 'model_digest')
CONTEXT_ONLY = ('input_clocks', 'home', 'away')


def production_like_target():
    """Same keys as verified_analysis.market_target, with a realistic receipt list."""
    receipts = [dict(provider='ESPN', source_url=f'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
                                                 f'summary?event=4019{i:05d}', observed_at_utc=NOW - 60,
                     ingested_at_utc=NOW - 59, status='DOCUMENT_RECEIVED', sha256=f'{i:064d}',
                     http_status=200, bytes=123456) for i in range(45)]
    return dict(league='NBA', season='2026/2027', fixture_id='SYNTHETIC-FULL-PATH', provider_fixture_ids=['401900001'],
                home_team_id='2', away_team_id='19', fixture_start_utc=START,
                home=dict(official_name='Boston Celtics', provider_id='2', abbreviation='BOS', aliases=['Celtics'] * 20),
                away=dict(official_name='Orlando Magic', provider_id='19', abbreviation='ORL', aliases=['Magic'] * 20),
                model_version='FAZ13_SCORE_MATCHUP_PERIODS_V1_MULTILAYER', model_digest='9' * 64, input_clocks=receipts)


def quotes(target):
    with TemporaryDirectory() as tmp, patch('time.time', return_value=NOW):
        record = bulletin(tmp).review('NBA', ctx(), return_observation=True)
        return pm.iddaa_quotes(record, ctx(), target, NOW)


def old_quotes(target):
    with patch.object(pm, 'QUOTE_IDENTITY_FIELDS', tuple(target)):   # the previous wrap(): whole target copied
        return quotes(target)


def size(rows):
    return len(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode())


class QuoteContextTests(TestCase):
    def test_excluded_context_is_absent_and_identity_is_kept(self):
        target = production_like_target()
        for row in quotes(target):
            p = row['payload']
            for key in CONTEXT_ONLY:
                self.assertNotIn(key, p)
            for key in IDENTITY:
                self.assertEqual(p[key], target[key], key)

    def test_every_other_field_equals_the_previous_payload(self):
        target = production_like_target()
        new, old = quotes(target), old_quotes(target)
        self.assertEqual(len(new), len(old))
        for a, b in zip(new, old):
            expected = {k: v for k, v in b['payload'].items() if k not in target or k in pm.QUOTE_IDENTITY_FIELDS}
            self.assertEqual(a['payload'], expected)
            for key in ('market', 'period', 'line', 'prices', 'source_provider', 'bookmaker', 'observed_at_utc',
                        'ingested_at_utc', 'handicap_orientation_verified', 'source_evidence_sha256', 'native_market_id'):
                self.assertEqual(a['payload'][key], b['payload'][key], key)

    def test_quotes_shrink_by_the_copied_context(self):
        target = production_like_target()
        new, old = quotes(target), old_quotes(target)
        per_new, per_old = size(new) / len(new), size(old) / len(old)
        context = size([target['input_clocks'], target['home'], target['away']])
        self.assertGreater(per_old, 10_000)                       # production-like: ~11 KB receipts per quote
        self.assertLess(per_new, 1_500)
        self.assertGreater(per_old - per_new, context * 0.9)

    def test_market_consensus_is_unchanged(self):
        target = production_like_target()
        kwargs = dict(model_total=225.0, model_margin=3.0)
        self.assertEqual(market_consensus(quotes(target), **kwargs), market_consensus(old_quotes(target), **kwargs))

    def test_target_and_record_context_are_not_mutated(self):
        target = production_like_target()
        before = copy.deepcopy(target)
        quotes(target)
        self.assertEqual(target, before)                           # the record keeps its own input_clocks/home/away

    def test_shared_wrapper_used_by_odds_and_api_paths(self):
        target = dict(production_like_target(), provider_fixture_id='401900001', tipoff_utc=START)
        row = pm.wrap(target, 'THE_ODDS_API', 'Book', 'TOTAL', 'FULL', 221.5, dict(over=1.9, under=1.9),
                      NOW - 5, NOW - 4, 'e' * 64, handicap_orientation_verified=False, published_at_utc=NOW - 6)
        p = row['payload']
        self.assertEqual({k for k in CONTEXT_ONLY + ('tipoff_utc',) if k in p}, set())
        self.assertEqual(p['provider_fixture_id'], '401900001')                      # identity kept
        self.assertEqual((p['published_at_utc'], p['handicap_orientation_verified']), (NOW - 6, False))  # provider extras kept
        self.assertEqual(row['sha256'], pm.digest(p))

    def test_new_context_fields_never_leak_into_quotes(self):
        # European context path: forecast bands and archive metadata are context, not quote identity.
        target = dict(production_like_target(), intervals=dict(markets=dict(TOTAL=dict(p05=1, p95=2))),
                      format='EUROPE_ARCHIVED_FORECAST_VIEW_CONTEXT_V1', prediction_generated_at_utc=NOW,
                      first_archived_at_utc=NOW, original_forecast_sha256='f' * 64, some_future_blob='x' * 50_000)
        for row in quotes(target):
            self.assertEqual(set(row['payload']) & set(target), {k for k in pm.QUOTE_IDENTITY_FIELDS if k in target})
