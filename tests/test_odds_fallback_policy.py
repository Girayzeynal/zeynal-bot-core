"""A fallback Odds API key may replace the primary only when the primary itself is unusable."""
from unittest import TestCase

from hybrid_engine.provider_access import FALLBACK_ALLOWED_CODES, ProviderAccess, digest

NOW = 1_800_000_000
PRIMARY, FALLBACK = 'primary-key-synthetic', 'fallback-key-synthetic'


def received(url, now):
    document = [{'key': 'basketball_nba'}]
    return dict(status='DOCUMENT_RECEIVED', http_status=200, source_url=url, provider='THE_ODDS_API',
                observed_at_utc=now, ingested_at_utc=now, document=document, document_sha256=digest(document),
                quota={'x-requests-remaining': 400})


class Getter:
    """Primary answers with a fixed 401 code; the fallback key would succeed."""
    def __init__(self, code, status='AUTHENTICATION_FAILED', http=401):
        self.code, self.status, self.http, self.keys = code, status, http, []

    def __call__(self, provider, url, key, *, timeout):
        self.keys.append(key)
        if key == FALLBACK:
            return received(url, NOW)
        result = dict(status=self.status, http_status=self.http, retry_after_seconds=300)
        if self.code:
            result['provider_error_code'] = self.code
        return result


def access(getter, fallback=FALLBACK):
    return ProviderAccess({'THE_ODDS_API': PRIMARY}, fallback_keys={'THE_ODDS_API': fallback} if fallback else {},
                          getter=getter, clock=lambda: NOW)


class FallbackPolicyTests(TestCase):
    def test_only_invalid_or_deactivated_keys_qualify(self):
        self.assertEqual(FALLBACK_ALLOWED_CODES, frozenset({'INVALID_KEY', 'DEACTIVATED_KEY'}))

    def test_spent_credits_never_move_to_the_fallback_key(self):
        getter = Getter('OUT_OF_USAGE_CREDITS')
        a = access(getter)
        result = a.get('THE_ODDS_API', '/v4/sports/')
        self.assertEqual(getter.keys, [PRIMARY])                                   # fallback never sent
        self.assertEqual(result['status'], 'AUTHENTICATION_FAILED')
        self.assertEqual(result['auth_fallback_status'], 'FALLBACK_NOT_ALLOWED_FOR_OUT_OF_USAGE_CREDITS')
        self.assertEqual(a._keys['THE_ODDS_API'], PRIMARY)                         # primary stays
        status = a.runtime_status()['THE_ODDS_API']
        self.assertEqual((status['provider_reported_remaining'], status['quota_reason']), (0, 'OUT_OF_USAGE_CREDITS'))
        self.assertEqual(status['quota_recheck_at_utc'], (NOW // 86400 + 1) * 86400)

    def test_other_401_codes_and_an_undocumented_401_do_not_qualify(self):
        for code, label in (('EXCEEDED_FREQ_LIMIT', 'EXCEEDED_FREQ_LIMIT'), ('MISSING_KEY', 'MISSING_KEY'),
                            (None, 'UNDOCUMENTED_401')):
            with self.subTest(code=code):
                getter = Getter(code)
                result = access(getter).get('THE_ODDS_API', '/v4/sports/')
                self.assertEqual(getter.keys, [PRIMARY])
                self.assertEqual(result['auth_fallback_status'], 'FALLBACK_NOT_ALLOWED_FOR_' + label)

    def test_an_unusable_primary_may_use_the_fallback(self):
        for code in sorted(FALLBACK_ALLOWED_CODES):
            with self.subTest(code=code):
                getter = Getter(code)
                a = access(getter)
                result = a.get('THE_ODDS_API', '/v4/sports/')
                self.assertEqual(getter.keys, [PRIMARY, FALLBACK])
                self.assertEqual((result['status'], result['auth_fallback_status']),
                                 ('DOCUMENT_RECEIVED', 'APPROVED_FALLBACK_ACCEPTED'))
                self.assertEqual(a._keys['THE_ODDS_API'], FALLBACK)

    def test_without_a_configured_fallback_the_message_is_unchanged(self):
        for code in ('OUT_OF_USAGE_CREDITS', 'INVALID_KEY', None):
            with self.subTest(code=code):
                getter = Getter(code)
                result = access(getter, fallback=None).get('THE_ODDS_API', '/v4/sports/')
                self.assertEqual(getter.keys, [PRIMARY])
                self.assertEqual(result['auth_fallback_status'], 'NO_APPROVED_FALLBACK_CONFIGURED')

    def test_a_rate_limit_is_not_an_authentication_failure_and_never_uses_the_fallback(self):
        getter = Getter('EXCEEDED_FREQ_LIMIT', status='RATE_LIMITED', http=429)
        result = access(getter).get('THE_ODDS_API', '/v4/sports/')
        self.assertEqual(getter.keys, [PRIMARY])
        self.assertNotIn('auth_fallback_status', result)

    def test_after_spent_credits_no_call_is_made_until_the_recheck(self):
        getter = Getter('OUT_OF_USAGE_CREDITS')
        a = access(getter)
        a.get('THE_ODDS_API', '/v4/sports/')
        a.cooldown.clear()                                         # isolate the quota block from the cooldown
        blocked = a.get('THE_ODDS_API', '/v4/sports/')
        self.assertEqual(blocked['status'], 'PROVIDER_QUOTA_EXHAUSTED')
        self.assertEqual(blocked['provider_error_code'], 'OUT_OF_USAGE_CREDITS')
        self.assertEqual(getter.keys, [PRIMARY])
