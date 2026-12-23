"""Typed reasons for market 'VERİ YOK' outcomes; identity and quote rules unchanged."""
import io
import json
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from hybrid_engine import iddaa_bulletin as ib
from hybrid_engine import provider_access as pa
from hybrid_engine.evidence_maturity import market_evidence_state
from hybrid_engine.europe_data import _iddaa_review_status, render_iddaa_market_status
from hybrid_engine.market_turkish import message
from hybrid_engine.provider_access import ProviderAccess, get_document
from hybrid_engine.provider_bridge import _provider_access_failure

NOW = 1_798_000_000          # fixed synthetic clock, 2026-12-23
START = NOW + 3 * 3600
KEY = 'SYNTHETIC-TEST-KEY-0000'
CODE, TITLE = ib.LEAGUES['NBA']


def ctx():
    return dict(league='NBA', fixture_id='SYNTHETIC-1', fixture_start_utc=START,
                home=dict(official_name='Boston Celtics'), away=dict(official_name='Orlando Magic'))


def event(i, home='Boston', away='Orlando', d=START):
    return dict(i=i, ci=CODE, sid=2, s=0, d=d, hn=home, an=away, m=[])


class FakeBulletin(ib.Bulletin):
    def __init__(self, root, events=(), fail=None):
        super().__init__(root, clock=lambda: NOW)
        self.events = list(events)
        self.fail = fail
        self.lifetimes = {}

    def document(self, url, lifetime, deadline):
        if self.fail is not None:
            raise self.fail
        self.lifetimes[url] = lifetime
        if url == ib.COMPETITIONS:
            return NOW, [dict(i=CODE, si='2', n=TITLE)], 'c' * 64
        if url == ib.MARKETS:
            return NOW, dict(m={}), 'm' * 64
        return NOW, dict(isdiff=False, events=self.events), 'e' * 64


class IddaaReasonTests(TestCase):
    def review(self, events=(), fail=None, **kw):
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp), events, fail)
            out = bulletin.review('NBA', ctx(), **kw)
            return bulletin, out

    def test_empty_league_is_not_reported_as_a_name_problem(self):
        bulletin, out = self.review([])
        self.assertEqual(out, 'İddaa · Aynı lig, iki takım ve başlangıç saatiyle tekil maç eşleşmedi.')
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS')
        self.assertEqual(_iddaa_review_status(bulletin, out), 'IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS')

    def test_same_teams_at_another_start_are_reported_but_never_matched(self):
        bulletin, out = self.review([event(7, d=START + 900)])
        self.assertIsInstance(out, str)                      # exact-start rule unchanged
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_TEAMS_FOUND_START_DIFFERS')
        self.assertEqual(bulletin.last_failure['start_delta_seconds'], [900])
        self.assertEqual(bulletin.last_failure['league_event_count'], 1)

    def test_other_teams_only(self):
        bulletin, _ = self.review([event(7, 'Chicago', 'Miami')])
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_TEAMS_NOT_FOUND')

    def test_nearest_candidates_are_listed_for_a_human_and_never_matched(self):
        far = event(9, 'Denver', 'Utah', d=START + 7200)
        near = event(8, 'BC <Siauliai>', 'Türk Telekom', d=START)
        bulletin, out = self.review([far, near, event(7, 'Chicago', 'Miami', d=START - 600)])
        self.assertIsInstance(out, str)
        cands = bulletin.last_failure['candidates']
        self.assertEqual([c['home'] for c in cands], ['BC <Siauliai>', 'Chicago', 'Denver'])
        self.assertEqual(cands[1]['delta_seconds'], -600)

    def test_candidates_are_rendered_escaped_and_only_on_a_miss(self):
        from tests.test_premium_evidence_maturity import PremiumEvidenceMaturityPresentationTests
        from hybrid_engine.universal_premium_ui import _sections
        snapshot = PremiumEvidenceMaturityPresentationTests._snapshot(None)
        diag = snapshot['evidence_diagnostics']['market']
        diag.update(iddaa_status='IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED',
                    iddaa_failure=dict(code='IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED', league_event_count=5,
                                       candidates=[dict(home='BC <Siauliai>', away='Türk Telekom', delta_seconds=0)]))
        market = _sections(snapshot, 'test')['market']
        self.assertIn('İddaa bülteninde bu ligin başlamamış maçı: 5', market)
        self.assertIn('İddaa aday (eşleştirilmedi): BC &lt;Siauliai&gt; – Türk Telekom | Δ 0 sn', market)
        diag['iddaa_status'] = 'IDDAA_QUOTES_VERIFIED'
        self.assertNotIn('İddaa aday', _sections(snapshot, 'test')['market'])

    def test_two_matches_are_ambiguous(self):
        bulletin, _ = self.review([event(7), event(8)])
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_FIXTURE_MATCH_AMBIGUOUS')

    def test_matched_fixture_without_supported_market(self):
        bulletin, out = self.review([event(7)], return_observation=True)
        self.assertIn('toplam baremi bulunamadı', out)
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET')

    def test_unexpected_exception_keeps_its_class_and_releases_the_lock(self):
        bulletin, out = self.review(fail=RuntimeError('native text must not leak'))
        self.assertEqual(out, 'İddaa · Kaynak doğrulanamadı.')
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_UNEXPECTED_RUNTIMEERROR')
        self.assertNotIn('native', json.dumps(bulletin.last_failure))
        self.assertTrue(bulletin.lock.acquire(blocking=False))
        self.assertEqual(bulletin.retry_at, NOW + 60)

    def test_schema_or_transport_error_keeps_its_class(self):
        bulletin, _ = self.review(fail=KeyError('events'))
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_SCHEMA_OR_TRANSPORT_ERROR_KEYERROR')

    def test_cooldown_is_typed(self):
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp))
            bulletin.retry_at = NOW + 30
            out = bulletin.review('NBA', ctx())
        self.assertIn('Kaynak beklemede', out)
        self.assertEqual(bulletin.last_failure['code'], 'IDDAA_COOLDOWN_OR_BUSY')
        self.assertEqual(bulletin.last_failure['retry_after_seconds'], 30)

    def test_fixture_bound_observation_uses_a_fresher_cache_than_the_quote_check(self):
        bulletin, _ = self.review([], return_observation=True)
        self.assertEqual(bulletin.lifetimes[ib.EVENTS], 45)
        bulletin, _ = self.review([])
        self.assertEqual(bulletin.lifetimes[ib.EVENTS], 60)

    def quote_check(self, side_effect):
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp))
            record = dict(platform='İddaa', league='NBA', fixture_id='SYNTHETIC-1', observed_at_utc=NOW,
                          events=[dict(id=7, home='Boston', away='Orlando', start=START, quotes=[])])
            with patch('hybrid_engine.production_markets.iddaa_quotes', side_effect=side_effect) as parse:
                return bulletin._quote_check(record, dict(ctx(), european_team_catalog={'big': 1})), parse

    def test_quote_parse_failure_keeps_a_typed_reason(self):
        code, parse = self.quote_check(KeyError('prices'))
        self.assertEqual(code, 'IDDAA_QUOTE_CHECK_KEYERROR')
        self.assertNotIn('european_team_catalog', parse.call_args.args[2])   # slim target
        self.assertEqual(self.quote_check(ValueError('SOME_SCHEMA_RULE'))[0], 'IDDAA_QUOTE_CHECK_SOME_SCHEMA_RULE')
        self.assertEqual(self.quote_check(ValueError('free text, not a code'))[0], 'IDDAA_QUOTE_CHECK_VALUEERROR')

    def test_binding_errors_and_success_are_left_to_the_caller(self):
        for exc in (ValueError('IDDAA_FIXTURE_BINDING'), ValueError('IDDAA_FIXTURE_OR_CLOCK')):
            self.assertIsNone(self.quote_check(exc)[0])
        self.assertIsNone(self.quote_check(lambda *a: [])[0])

    def test_real_parser_accepts_a_matched_record(self):
        with TemporaryDirectory() as tmp:
            bulletin = FakeBulletin(Path(tmp))
            record = dict(platform='İddaa', league='NBA', fixture_id='SYNTHETIC-1', observed_at_utc=NOW,
                          events=[dict(id=7, home='Boston', away='Orlando', start=START, quotes=[],
                                       normalized_markets=[dict(native_market_id=1, period='FULL', market='WINNER',
                                           line=None, prices=dict(home=1.8, away=2.0), include_overtime=True)])])
            with patch('time.time', return_value=NOW):
                self.assertIsNone(bulletin._quote_check(record, ctx()))

    def test_new_codes_do_not_raise_a_market_conflict(self):
        for code in ('IDDAA_LEAGUE_HAS_NO_PREMATCH_EVENTS', 'IDDAA_TEAMS_FOUND_START_DIFFERS',
                     'IDDAA_TEAMS_NOT_FOUND_CATALOG_VERIFIED', 'IDDAA_TEAMS_NOT_FOUND_CATALOG_UNAVAILABLE',
                     'IDDAA_FIXTURE_MATCH_AMBIGUOUS', 'IDDAA_FIXTURE_HAS_NO_SUPPORTED_MARKET',
                     'IDDAA_UNEXPECTED_RUNTIMEERROR', 'IDDAA_REQUEST_CONTEXT_INVALID'):
            state = market_evidence_state(quotes=[], provider_statuses=[None, code], fixture_conflict=False)
            self.assertEqual(state['code'], 'NO_VERIFIED_EXACT_MARKET_QUOTE', code)
            self.assertIn(code, render_iddaa_market_status(code))


def http_error(status, body, headers=()):
    hdrs = Message()
    for k, v in headers:
        hdrs[k] = v
    return HTTPError('https://api.the-odds-api.com/v4/sports', status, 'x', hdrs, io.BytesIO(body))


class Opener:
    def __init__(self, exc):
        self.exc = exc

    def open(self, request, timeout):
        raise self.exc


class OddsErrorBodyTests(TestCase):
    def fetch(self, exc):
        with patch.object(pa, 'build_opener', return_value=Opener(exc)):
            return get_document('THE_ODDS_API', 'https://api.the-odds-api.com/v4/sports', KEY, timeout=1)

    def test_out_of_credits_code_and_zero_quota_are_kept_without_native_text(self):
        body = json.dumps(dict(message='Usage quota has been reached SECRETTEXT',
                               error_code='OUT_OF_USAGE_CREDITS')).encode()
        result = self.fetch(http_error(401, body, [('x-requests-remaining', '0'), ('x-requests-used', '500')]))
        self.assertEqual(result['status'], 'AUTHENTICATION_FAILED')
        self.assertEqual(result['provider_error_code'], 'OUT_OF_USAGE_CREDITS')
        self.assertEqual(result['quota'], {'x-requests-remaining': 0, 'x-requests-used': 500})
        self.assertNotIn('SECRETTEXT', json.dumps(result))

    def test_unknown_code_echoed_key_and_non_json_are_dropped(self):
        for body in (json.dumps(dict(error_code='SOMETHING_NEW')).encode(),
                     json.dumps(dict(error_code='OUT_OF_USAGE_CREDITS', echo=KEY)).encode(),
                     b'<html>not json</html>', b''):
            result = self.fetch(http_error(401, body))
            self.assertEqual(result['status'], 'AUTHENTICATION_FAILED')
            self.assertNotIn('provider_error_code', result)
            self.assertNotIn(KEY, json.dumps(result))


class QuotaRecheckTests(TestCase):
    def access(self, responses, clock):
        calls = []

        def getter(provider, url, key, *, timeout):
            calls.append(url)
            return dict(responses.pop(0))
        return ProviderAccess({'THE_ODDS_API': KEY}, getter=getter, clock=lambda: clock[0]), calls

    def test_out_of_credits_stops_calls_until_the_next_utc_day_then_rechecks_once(self):
        clock = [NOW]
        denied = dict(status='AUTHENTICATION_FAILED', http_status=401, retry_after_seconds=300,
                      provider_error_code='OUT_OF_USAGE_CREDITS')
        access, calls = self.access([denied, denied], clock)
        self.assertEqual(access.get('THE_ODDS_API', '/v4/sports')['status'], 'AUTHENTICATION_FAILED')
        clock[0] = NOW + 3600                                   # past the 300 s cooldown, same day
        blocked = access.get('THE_ODDS_API', '/v4/sports')
        self.assertEqual(blocked['status'], 'PROVIDER_QUOTA_EXHAUSTED')
        self.assertEqual(blocked['provider_error_code'], 'OUT_OF_USAGE_CREDITS')
        self.assertEqual(len(calls), 1)
        clock[0] = (NOW // 86400 + 1) * 86400                  # next UTC day: one re-check call
        self.assertEqual(access.get('THE_ODDS_API', '/v4/sports')['status'], 'AUTHENTICATION_FAILED')
        self.assertEqual(len(calls), 2)

    def test_zero_remaining_on_success_no_longer_blocks_forever(self):
        clock = [NOW]

        def ok(path):
            url = pa.ORIGINS['THE_ODDS_API'] + path
            doc = []
            return dict(status='DOCUMENT_RECEIVED', http_status=200, source_url=url, provider='THE_ODDS_API',
                        observed_at_utc=clock[0], ingested_at_utc=clock[0], document=doc,
                        document_sha256=pa.digest(doc), quota={'x-requests-remaining': 0})
        access, calls = self.access([], clock)
        access.getter = lambda provider, url, key, *, timeout: (calls.append(url), ok(url[len(pa.ORIGINS[provider]):]))[1]
        self.assertEqual(access.get('THE_ODDS_API', '/v4/a')['status'], 'DOCUMENT_RECEIVED')
        self.assertEqual(access.get('THE_ODDS_API', '/v4/b')['status'], 'PROVIDER_QUOTA_EXHAUSTED')
        clock[0] = (NOW // 86400 + 1) * 86400
        self.assertEqual(access.get('THE_ODDS_API', '/v4/b')['status'], 'DOCUMENT_RECEIVED')
        self.assertEqual(len(calls), 2)

    def test_runtime_status_shows_the_recheck_time(self):
        clock = [NOW]
        access, _ = self.access([dict(status='AUTHENTICATION_FAILED', http_status=401,
                                      provider_error_code='OUT_OF_USAGE_CREDITS')], clock)
        access.get('THE_ODDS_API', '/v4/sports')
        row = access.runtime_status()['THE_ODDS_API']
        self.assertEqual(row['quota_reason'], 'OUT_OF_USAGE_CREDITS')
        self.assertEqual(row['quota_recheck_at_utc'], (NOW // 86400 + 1) * 86400)
        self.assertNotIn(KEY, json.dumps(access.runtime_status()))


class BridgeAndTextTests(TestCase):
    def test_bridge_lists_the_provider_code_first(self):
        row = _provider_access_failure(dict(status='AUTHENTICATION_FAILED', http_status=401,
                                            provider_error_code='OUT_OF_USAGE_CREDITS'), 'SPORTS_CATALOG')
        self.assertEqual(row['error_codes'], ['OUT_OF_USAGE_CREDITS', 'AUTHENTICATION_FAILED'])
        self.assertEqual(row['status'], 'AUTHENTICATION_FAILED')

    def test_bridge_ignores_unlisted_codes(self):
        row = _provider_access_failure(dict(status='AUTHENTICATION_FAILED', provider_error_code='<b>x</b>'), 'X')
        self.assertEqual(row['error_codes'], ['AUTHENTICATION_FAILED'])

    def test_turkish_text(self):
        self.assertEqual(message('OUT_OF_USAGE_CREDITS'), 'Sağlayıcı hesabının kullanım kredisi bitmiş')
