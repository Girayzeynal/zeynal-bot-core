import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from hybrid_engine.public_nba_settlement import (BASKETBALL, HOST, TERMS, VALID_SECONDS,
    PublicNbaSettlement)
from hybrid_engine.settlement_rules import RuleBook


class PublicNbaSettlementTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1796000000
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.pages = {
            HOST+'/robots.txt': b'User-agent: *\nDisallow: /blocked\n',
            BASKETBALL: b'<main><p>Documented NBA game rule.</p></main>',
            TERMS: b'<main><p>Documented total tie rule.</p></main>',
        }
        self.getter = Mock(side_effect=lambda url, *a, **kw: self.pages[url])
        self.public = PublicNbaSettlement(self.root, getter=self.getter, clock=lambda: self.now)
        self.book = RuleBook(public=self.public)
        expected = {hashlib.sha256(b'documented nba game rule.').hexdigest()}
        push = hashlib.sha256(b'documented total tie rule.').hexdigest()
        for name, value in [('GAME_CLAUSES',expected),('PUSH_CLAUSE',push)]:
            witness = patch('hybrid_engine.public_nba_settlement.'+name,value)
            witness.start()
            self.addCleanup(witness.stop)

    def test_clock_scope_and_read_only_replay_after_expiry(self):
        captured = self.now
        self.assertEqual(self.book.rules(),{})
        self.book.refresh()
        self.assertEqual(self.book.rules(),{})
        self.now += 1
        actual = self.book.rules()
        self.assertEqual(set(actual),{('betonlineag','NBA','FULL','WINNER'),('betonlineag','NBA','FULL','TOTAL')})
        for rule in actual.values():
            self.assertTrue(rule.payload['include_overtime'])
            self.assertEqual(rule.payload['tie_policy'],'PUSH')
            self.assertEqual(rule.payload['effective_from_utc'],captured+1)
        self.now = captured+VALID_SECONDS
        self.assertEqual(self.book.rules(),{})
        self.assertEqual(self.book.rules(captured+1),actual)
        self.assertEqual(self.getter.call_count,3)

    def test_verified_bundle_uses_local_adoption_clock_and_original_expiry(self):
        observed=1796037391
        self.now=observed+100
        directory=Path(__file__).resolve().parents[1]/'docs/evidence'
        self.public.adopt_bundled(directory)
        self.assertEqual(self.book.rules(),{})
        self.now+=1
        rules=self.book.rules()
        self.assertEqual(len(rules),2)
        for rule in rules.values():
            self.assertEqual(rule.payload['observed_at_utc'],observed)
            self.assertEqual(rule.payload['ingested_at_utc'],self.now-1)
            self.assertEqual(rule.payload['effective_until_utc'],observed+VALID_SECONDS)
        self.public.adopt_bundled(directory)
        self.assertEqual(len(list(self.root.glob('proof-*.json'))),1)
        self.now=observed+VALID_SECONDS
        self.assertEqual(self.book.rules(),{})
        self.assertEqual(self.book.rules(observed+101),rules)
        self.getter.assert_not_called()

    def test_changed_rule_closes_new_decisions_and_keeps_earlier_replay(self):
        captured = self.now
        self.book.refresh()
        self.now += 86400
        original = self.book.rules(captured+1)
        self.pages[BASKETBALL] = b'<main><p>A changed NBA game rule.</p></main>'
        self.book.refresh()
        self.now += 1
        self.assertEqual(self.book.rules(),{})
        self.assertEqual(self.book.rules(captured+1),original)

    def test_disallowed_rule_page_never_fetched(self):
        self.pages[HOST+'/robots.txt'] = b'User-agent: *\nDisallow: /en/\n'
        self.book.refresh()
        self.getter.assert_called_once()
        self.assertEqual(self.book.rules(),{})
