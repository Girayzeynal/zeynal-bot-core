"""The Odds API free credits are spread over the days left in the UTC month."""
from datetime import datetime, timezone
from unittest import TestCase

from hybrid_engine.market_turkish import message
from hybrid_engine.provider_access import ProviderAccess, days_left_in_utc_month, digest, odds_credit_cost

JAN_1 = int(datetime(2027, 1, 1, 12, tzinfo=timezone.utc).timestamp())
DEC_26 = int(datetime(2026, 12, 26, 12, tzinfo=timezone.utc).timestamp())
DAY = 86400
ODDS = dict(regions='us', markets='h2h,spreads,totals', oddsFormat='decimal')


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Provider:
    """A synthetic Odds API: each odds call costs markets x regions; lists are free."""
    def __init__(self, clock, balance, last=None):
        self.clock, self.balance, self.last, self.urls = clock, balance, last, []

    def __call__(self, provider, url, key, *, timeout):
        self.urls.append(url)
        cost = 3 if '/odds' in url else 0
        self.balance -= cost if self.last is None else self.last
        document = {'url': url}
        quota = {'x-requests-remaining': self.balance, 'x-requests-last': cost if self.last is None else self.last}
        return dict(status='DOCUMENT_RECEIVED', http_status=200, source_url=url, provider=provider,
                    observed_at_utc=self.clock.now, ingested_at_utc=self.clock.now, document=document,
                    document_sha256=digest(document), quota=quota)


def odds(access, event):
    return access.get('THE_ODDS_API', f'/v4/sports/basketball_nba/events/e{event}/odds', ODDS)


class CostTests(TestCase):
    def test_only_odds_endpoints_cost_markets_times_regions(self):
        self.assertEqual(odds_credit_cost('THE_ODDS_API', '/v4/sports/basketball_nba/events/e1/odds', ODDS), 3)
        self.assertEqual(odds_credit_cost('THE_ODDS_API', '/v4/sports/basketball_nba/odds',
                                          dict(regions='us,eu', markets='h2h,totals')), 4)
        self.assertEqual(odds_credit_cost('THE_ODDS_API', '/v4/sports/basketball_nba/odds', dict(regions='us')), 1)
        for path in ('/v4/sports/', '/v4/sports/basketball_nba/events'):
            self.assertEqual(odds_credit_cost('THE_ODDS_API', path, ODDS), 0)
        self.assertEqual(odds_credit_cost('API_BASKETBALL', '/v4/sports/x/odds', ODDS), 0)

    def test_days_left_count_today(self):
        self.assertEqual(days_left_in_utc_month(DEC_26), 6)
        self.assertEqual(days_left_in_utc_month(JAN_1), 31)
        self.assertEqual(days_left_in_utc_month(int(datetime(2027, 2, 28, tzinfo=timezone.utc).timestamp())), 1)


class ShareTests(TestCase):
    def setUp(self):
        self.clock = Clock(JAN_1)
        self.provider = Provider(self.clock, 500)
        self.access = ProviderAccess({'THE_ODDS_API': 'k'}, getter=self.provider, clock=self.clock)

    def test_first_call_learns_the_balance_then_the_share_holds(self):
        self.assertEqual(odds(self.access, 0)['status'], 'DOCUMENT_RECEIVED')      # balance unknown: allowed
        status = self.access.runtime_status()['THE_ODDS_API']
        self.assertEqual((status['daily_credit_share'], status['credits_spent_today']), (17, 3))   # ceil(500/31)
        for event in range(1, 5):
            self.assertEqual(odds(self.access, event)['status'], 'DOCUMENT_RECEIVED')
        blocked = odds(self.access, 5)                                              # 15 + 3 > 17
        self.assertEqual(blocked, dict(status='LOCAL_DAILY_REQUEST_BUDGET', provider_error_code='LOCAL_DAILY_CREDIT_SHARE',
                                       daily_credit_share=17, credits_spent_today=15, credit_cost=3,
                                       resets_at_utc=(JAN_1 // DAY + 1) * DAY))
        self.assertEqual(len(self.provider.urls), 5)                                # nothing sent for the 6th
        self.assertNotIn('THE_ODDS_API', self.access.cooldown)                      # a local refusal, no cooldown

    def test_free_endpoints_are_never_held_back_by_the_share(self):
        for event in range(6):
            odds(self.access, event)
        self.assertEqual(self.access.get('THE_ODDS_API', '/v4/sports/')['status'], 'DOCUMENT_RECEIVED')
        self.assertEqual(self.access.get('THE_ODDS_API', '/v4/sports/basketball_nba/events')['status'],
                         'DOCUMENT_RECEIVED')

    def test_a_new_day_gets_a_new_share_from_the_remaining_balance(self):
        for event in range(6):
            odds(self.access, event)
        self.clock.now += DAY                                                        # 485 left, 30 days left
        self.assertEqual(odds(self.access, 10)['status'], 'DOCUMENT_RECEIVED')
        status = self.access.runtime_status()['THE_ODDS_API']
        self.assertEqual((status['daily_credit_share'], status['credits_spent_today']), (17, 3))   # ceil(485/30)

    def test_the_providers_reported_cost_is_used(self):
        provider = Provider(self.clock, 500, last=0)                                # e.g. an empty response
        access = ProviderAccess({'THE_ODDS_API': 'k'}, getter=provider, clock=self.clock)
        for event in range(8):
            self.assertEqual(odds(access, event)['status'], 'DOCUMENT_RECEIVED')
        self.assertEqual(access.runtime_status()['THE_ODDS_API']['credits_spent_today'], 0)

    def test_a_small_balance_at_month_end_is_not_overspent(self):
        clock = Clock(int(datetime(2026, 12, 31, 12, tzinfo=timezone.utc).timestamp()))
        access = ProviderAccess({'THE_ODDS_API': 'k'}, getter=Provider(clock, 2), clock=clock)
        access.remaining['THE_ODDS_API'] = 2                                         # balance already known
        result = odds(access, 0)
        self.assertEqual((result['status'], result['daily_credit_share'], result['credit_cost']),
                         ('LOCAL_DAILY_REQUEST_BUDGET', 2, 3))

    def test_without_a_reported_balance_no_share_is_invented(self):
        class Silent(Provider):
            def __call__(self, provider, url, key, *, timeout):
                result = super().__call__(provider, url, key, timeout=timeout)
                result.pop('quota')
                return result
        access = ProviderAccess({'THE_ODDS_API': 'k'}, getter=Silent(self.clock, 500), clock=self.clock)
        for event in range(10):
            self.assertEqual(odds(access, event)['status'], 'DOCUMENT_RECEIVED')
        self.assertNotIn('daily_credit_share', access.runtime_status()['THE_ODDS_API'])
        self.assertEqual(access.credit_day, {})

    def test_status_is_absent_until_the_balance_is_known(self):
        self.assertNotIn('daily_credit_share', self.access.runtime_status()['THE_ODDS_API'])

    def test_the_credit_share_has_its_own_reason_apart_from_the_request_cap(self):
        self.assertEqual(message('LOCAL_DAILY_REQUEST_BUDGET'), 'Yerel günlük istek sınırına ulaşıldı')
        self.assertEqual(message('LOCAL_DAILY_CREDIT_SHARE'),
                         'Yerel günlük kredi payı doldu (aylık ücretsiz kredi günlere bölünür)')

    def test_the_share_code_reaches_the_report_and_the_reply(self):
        from hybrid_engine.provider_bridge import _provider_access_failure
        from hybrid_engine.universal_premium_ui import _provider_label
        for event in range(5):
            odds(self.access, event)
        failure = _provider_access_failure(odds(self.access, 5), 'ODDS_DETAIL')
        self.assertEqual(failure['error_codes'], ['LOCAL_DAILY_CREDIT_SHARE', 'LOCAL_DAILY_REQUEST_BUDGET'])
        self.assertEqual(_provider_label('LOCAL_DAILY_REQUEST_BUDGET', 'LOCAL_DAILY_CREDIT_SHARE'),
                         'LOCAL_DAILY_CREDIT_SHARE · Yerel günlük kredi payı doldu (aylık ücretsiz kredi günlere bölünür)')
        # The request cap stays its own state, without the share code.
        cap = _provider_access_failure(dict(status='LOCAL_DAILY_REQUEST_BUDGET'), 'ODDS_DETAIL')
        self.assertEqual(cap['error_codes'], ['LOCAL_DAILY_REQUEST_BUDGET'])
