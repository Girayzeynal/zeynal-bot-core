"""Kadro uyarısı (30.12.2026): participation in the model's own games decides only whether a direction shows."""
import asyncio
import re
import time
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from core.team_identity import digest
from hybrid_engine import roster_participation as rp
from hybrid_engine import universal_premium_ui as ui
from hybrid_engine.universal_premium_ui import _five_card_blocks, _sections, present
from tests.card_fixture_pr3 import TIMELINE, snapshot

HOME, AWAY = '5', '27'
GAMES = {HOME: [f'4010000{i:02d}' for i in range(10)], AWAY: [f'4020000{i:02d}' for i in range(10)]}


def signal(pid, status, team=HOME, name=None):
    return dict(team_id=team, player_id=pid, player=name or 'Player ' + str(pid), status=status,
                source_status='SINGLE_SOURCE_UNCONFIRMED', sources=['ESPN'], model_effect_applied=False)


def snap(*signals):
    value = snapshot(league='NBA', pre_signals=list(signals))
    value['home'] = dict(value['home'], provider_id=HOME)
    value['away'] = dict(value['away'], provider_id=AWAY)
    value['history'] = {side: dict(n_games=10, game_ids=['c%d' % i for i in range(10)],
                                   provider_game_ids=[[g] for g in GAMES[team]])
                        for side, team in (('home', HOME), ('away', AWAY))}
    return value


def box(game, team, athletes):
    rows = [dict(athlete=dict(id=pid, displayName=name), didNotPlay=minutes is None,
                 stats=[] if minutes is None else [str(minutes), '0']) for pid, name, minutes in athletes]
    return dict(header=dict(id=game), boxscore=dict(players=[
        dict(team=dict(id=team), statistics=[dict(names=['MIN', 'PTS'], keys=['minutes', 'points'], athletes=rows)])]))


class Fetch:
    """ESPN summaries of the model's games; ``plays`` maps player id -> games (indexes) with minutes."""

    def __init__(self, plays=None, listed=(), missing=(), names=None):
        self.plays, self.listed, self.missing, self.names, self.calls = plays or {}, set(listed), set(missing), names or {}, []

    def __call__(self, provider, url):
        game = url.rsplit('=', 1)[1]
        self.calls.append(game)
        if game in self.missing:
            return dict(status='SOURCE_UNAVAILABLE')
        team = HOME if game in GAMES[HOME] else AWAY
        index = GAMES[team].index(game)
        athletes = [('900', 'Bench Guy', 20)]
        for pid, games in self.plays.items():
            athletes.append((pid, self.names.get(pid, 'Player ' + pid), 25 if index in games else None))
        athletes += [(pid, self.names.get(pid, 'Player ' + pid), None) for pid in self.listed]
        document = box(game, team, athletes)
        now = int(time.time())
        return dict(status='DOCUMENT_RECEIVED', provider=provider, source_url=url, http_status=200, document=document,
                    document_sha256=digest(document), observed_at_utc=now, ingested_at_utc=now)


def classes(value, fetch):
    part = rp.collect(value, fetch)
    return [rp.classify(e, part) for e in rp.entries(value)], part


class TableTests(TestCase):
    def test_the_decided_table(self):
        cases = [
            ('OUT', {'111': {3}}, (), 'NEW_ABSENCE'),                   # played 1 of the 10 games
            ('OUT', {}, (), 'ABSORBED_ABSENCE'),                        # by id, absent from every box score
            ('OUT', {}, ('111',), 'ABSORBED_ABSENCE'),                  # listed as did-not-play every game
            ('PROBABLE', {'111': {0, 9}}, (), 'PROBABLE_ACTIVE'),
            ('PROBABLE', {}, ('111',), 'PROBABLE_RETURN'),
        ]
        for status, plays, listed, expected in cases:
            with self.subTest(status=status, expected=expected):
                got, _ = classes(snap(signal('111', status)), Fetch(plays, listed))
                self.assertEqual(got, [expected])
        for status in ('QUESTIONABLE', 'DOUBTFUL', 'GTD', 'DAY-TO-DAY'):
            with self.subTest(status=status):
                self.assertEqual(rp.classify(dict(signal('111', status), name='x', confirmed=False), None), 'UNCERTAIN_STATUS')

    def test_blocking_set(self):
        self.assertEqual(rp.BLOCKING, {'NEW_ABSENCE', 'UNCERTAIN_STATUS', 'PROBABLE_RETURN', 'UNKNOWN'})


class MissingDataNeverUnblocksTests(TestCase):
    def test_an_unread_game_keeps_a_zero_unknown_but_a_seen_appearance_still_counts(self):
        missing = {GAMES[HOME][5]}
        got, part = classes(snap(signal('111', 'OUT')), Fetch({}, missing=missing))
        self.assertEqual(got, ['UNKNOWN'])
        self.assertEqual((part['teams'][HOME]['read'], part['teams'][HOME]['games']), (9, 10))
        got, _ = classes(snap(signal('111', 'OUT')), Fetch({'111': {2}}, missing=missing))
        self.assertEqual(got, ['NEW_ABSENCE'])

    def test_an_unusable_game_id_or_a_spent_budget_leaves_the_window_incomplete(self):
        value = snap(signal('111', 'OUT'))
        value['history']['home']['provider_game_ids'][0] = ['401', '402']          # not one ESPN id
        got, part = classes(value, Fetch())
        self.assertEqual((got, part['teams'][HOME]['read']), (['UNKNOWN'], 9))
        spent = rp.collect(snap(signal('111', 'OUT')), Fetch(), budget=-1)
        self.assertEqual(spent['teams'][HOME]['read'], 0)
        self.assertEqual(rp.classify(rp.entries(snap(signal('111', 'OUT')))[0], spent), 'UNKNOWN')

    def test_a_box_score_of_another_game_or_without_the_team_is_not_read(self):
        def wrong(provider, url):
            r = Fetch()(provider, url)
            r['document']['header']['id'] = '999'
            r['document_sha256'] = digest(r['document'])
            return r
        got, part = classes(snap(signal('111', 'OUT')), wrong)
        self.assertEqual((got, part['teams'][HOME]['read']), (['UNKNOWN'], 0))

    def test_no_source_or_no_window_is_unknown(self):
        self.assertEqual(rp.collect(snap(signal('111', 'OUT')), None)['status'], 'UNAVAILABLE')
        europe = snap(signal('111', 'OUT')); europe['league'] = 'EUROLEAGUE'
        self.assertEqual(rp.collect(europe, Fetch())['status'], 'UNAVAILABLE')
        self.assertEqual(rp.classify(rp.entries(europe)[0], rp.collect(europe, Fetch())), 'UNKNOWN')

    def test_only_uncertain_players_need_no_box_scores(self):
        fetch = Fetch()
        self.assertEqual(rp.collect(snap(signal('111', 'QUESTIONABLE')), fetch), dict(status='NOT_APPLICABLE'))
        self.assertEqual(fetch.calls, [])

    def test_a_slow_source_times_out_to_unavailable(self):
        def slow(*a, **k):
            time.sleep(0.5)
        with patch.object(rp, 'collect', slow):
            self.assertEqual(asyncio.run(rp.collect_async(snap(), None, budget=-1.9)),   # waits 0.1 s
                             dict(status='UNAVAILABLE', reason='TIMEOUT'))


class IdentityTests(TestCase):
    def test_a_name_counts_only_as_one_exact_listed_match(self):
        named = dict(signal(None, 'OUT', name='Exact Name'), player_id=None)
        got, _ = classes(snap(named), Fetch({}, listed=('333',), names={'333': 'Exact Name'}))
        self.assertEqual(got, ['ABSORBED_ABSENCE'])
        got, _ = classes(snap(named), Fetch({}, listed=('333',), names={'333': 'Other Name'}))
        self.assertEqual(got, ['UNKNOWN'])                                  # never "not played" by absence of a name

    def test_two_players_with_the_same_name_are_unknown(self):
        named = dict(signal(None, 'OUT', name='Same Name'), player_id=None)
        got, _ = classes(snap(named), Fetch({}, listed=('333', '334'), names={'333': 'Same Name', '334': 'Same Name'}))
        self.assertEqual(got, ['UNKNOWN'])

    def test_the_other_team_window_is_used_for_an_away_player(self):
        got, part = classes(snap(signal('222', 'OUT', team=AWAY)), Fetch({'222': {1}}))
        self.assertEqual(got, ['NEW_ABSENCE'])
        self.assertEqual(set(part['teams']), {AWAY})


class CardTests(TestCase):
    READ = dict(status='READ', rows=1, rejected=0, not_sealed=0)

    def render(self, value, part, listing=READ):
        part = dict(part or {}, listing=listing)
        return _five_card_blocks(value, TIMELINE, roster_participation=part), _sections(value, TIMELINE, roster_participation=part)

    def test_only_absorbed_absences_show_the_direction_with_the_note(self):
        value = snap(signal('111', 'OUT'))
        cards, sections = self.render(value, rp.collect(value, Fetch()))
        self.assertIn('<b>KADRO UYARISI:</b> son 10 maçta oynamamış OUT: 1', cards[0])
        self.assertIn('Kadro: katılım 10/10 maç okundu · INJURY_DATA_UNVERIFIED · geri dönüşler kontrol edilmez'
                      ' · eksikler son 10 maçta oynamamış', cards[4])
        self.assertIn('Kadro: katılım 10/10 maç okundu · INJURY_DATA_UNVERIFIED (ESPN tek kaynak)', sections['market'])
        for text in (cards[0], cards[3], sections['market']):
            self.assertIn(ui.DIRECTION_BELOW, text)
            self.assertNotIn(ui.ROSTER_RISK, text); self.assertNotIn(ui.ROSTER_UNKNOWN, text)

    def test_a_new_absence_is_counted_next_to_every_position(self):
        value = snap(signal('111', 'OUT'), signal('112', 'OUT'))
        cards, sections = self.render(value, rp.collect(value, Fetch({'112': {4}})))
        self.assertIn('son 10 maçta oynayıp bu akşam OUT: 1 · son 10 maçta oynamamış OUT: 1', cards[0])
        for text in (cards[0], cards[3], sections['market']):
            self.assertIn(ui.DIRECTION_BELOW + ' · KADRO RİSKİ: 1 oyuncu modele yansımadı', text)   # not the absorbed one
        self.assertIn('Kadro: katılım 10/10 maç okundu · INJURY_DATA_UNVERIFIED · geri dönüşler kontrol edilmez', cards[4])
        self.assertNotIn('eksikler son 10 maçta oynamamış', cards[4])

    def test_probable_players_already_playing_add_no_warning(self):
        value = snap(signal('111', 'PROBABLE'))
        cards, _ = self.render(value, rp.collect(value, Fetch({'111': {7}})))
        self.assertNotIn('KADRO UYARISI', cards[0])
        self.assertIn(ui.DIRECTION_BELOW, cards[0])

    def test_numbers_and_the_seal_never_change(self):
        value = snap(signal('111', 'OUT'), signal('113', 'QUESTIONABLE'))
        before = deepcopy(value); sha = digest(value)
        part = rp.collect(value, Fetch({'111': {1}}))
        plain, _ = self.render(value, None)
        annotated, _ = self.render(value, part)
        self.assertEqual((value, digest(value)), (before, sha))
        strip = lambda cards: [l for c in cards for l in c.splitlines() if not any(
            k in l for k in ('KADRO UYARISI', 'Kadro: katılım'))]
        plain_lines = [re.sub(' · KADRO (RİSKİ|BİLİNMİYOR|KAYNAĞI YOK).*', '', l) for l in strip(plain)]
        self.assertEqual(plain_lines, [re.sub(' · KADRO (RİSKİ|BİLİNMİYOR|KAYNAĞI YOK).*', '', l) for l in strip(annotated)])
        self.assertIn('model_input=False', annotated[4])

    def test_present_passes_the_annotation_through(self):
        value = snap(signal('111', 'OUT'))
        result = present({'status': 'ANALYSIS_OK', 'snapshot': value, 'html': 'x'}, {}, 7, TIMELINE,
                         roster_participation=dict(rp.collect(value, Fetch()), listing=self.READ))
        self.assertIn('eksikler son 10 maçta oynamamış', ''.join(result['html_parts']))


class RosterListUnknownTests(TestCase):
    """01.01.2027: an unread or empty list was treated as "nobody is out"; 02.01.2027: it stands next to the direction."""
    READ = CardTests.READ

    def cards(self, value, listing, **part):
        part = dict(part or dict(status='NOT_APPLICABLE'), listing=listing)
        return (_five_card_blocks(value, TIMELINE, roster_participation=part),
                _sections(value, TIMELINE, roster_participation=part))

    def assert_tagged(self, cards, sections, phrase, tag):
        self.assertIn('KADRO UYARISI', cards[0]); self.assertIn(phrase, cards[0] + cards[4] + sections['market'])
        for text in (cards[0], cards[3], sections['market']):
            self.assertIn(ui.DIRECTION_BELOW + ' · ' + tag, text)
        self.assertIn(ui.MARGIN_LOWER + ' · ' + tag.split(':')[0], cards[0])

    def test_an_unknown_list_is_named_next_to_the_direction_with_the_reason(self):
        for listing, phrase in (
                (dict(status='UNAVAILABLE', http_status=403, error=None), 'ESPN sakatlık listesi alınamadı · HTTP 403'),
                (dict(status='UNAVAILABLE', http_status=None, error='ReadTimeout'), 'alınamadı · ReadTimeout'),
                (dict(status='INVALID'), 'ESPN yanıtı bu maça bağlanamadı'),
                (dict(self.READ, rows=0), 'ESPN sakatlık listesi okundu · 0 kayıt'),
                (None, 'ESPN sakatlık listesi bu oturumda okunmadı')):
            with self.subTest(phrase=phrase):
                cards, sections = self.cards(snap(), listing)
                self.assert_tagged(cards, sections, phrase, ui.ROSTER_UNKNOWN)
                self.assertIn('ESPN kadro isteği (canlı tanı, mühürde değil): ', sections['roster'])
                self.assertIn(phrase, sections['roster'])

    def test_a_league_without_a_roster_source_says_so(self):
        for league in ('EUROLEAGUE', 'EUROCUP'):
            cards, sections = self.cards(snapshot(league=league), None)
            self.assert_tagged(cards, sections, 'bu lig için kadro/sakatlık kaynağı bağlı değil', ui.ROSTER_NO_SOURCE)
            self.assertNotIn('ESPN kadro isteği', sections['roster'])

    def test_day_to_day_rows_the_seal_cannot_hold_are_counted(self):
        value = snap(signal('111', 'OUT')); part = rp.collect(value, Fetch())
        cards, sections = self.cards(value, dict(self.READ, rows=3, not_sealed=2), **part)
        self.assert_tagged(cards, sections, "ESPN'de Day-To-Day/Suspended: 2", 'KADRO RİSKİ: 2 oyuncu modele yansımadı')
        cards, sections = self.cards(value, dict(self.READ, rejected=1), **part)
        self.assert_tagged(cards, sections, 'okunamayan satır 1', ui.ROSTER_UNKNOWN)
        cards, _ = self.cards(value, self.READ, **part)
        self.assertIn(ui.DIRECTION_BELOW, cards[0]); self.assertNotIn(ui.ROSTER_UNKNOWN, cards[0])

    def test_day_to_day_rows_alone_are_a_risk_not_an_unknown_list(self):
        cards, sections = self.cards(snap(), dict(self.READ, rows=3, not_sealed=3))
        self.assert_tagged(cards, sections, "ESPN'de Day-To-Day/Suspended: 3", 'KADRO RİSKİ: 3 oyuncu modele yansımadı')
        self.assertNotIn('bilinmiyor', cards[0])

    def test_a_known_list_with_only_available_players_shows_the_direction_without_a_warning(self):
        cards, _ = self.cards(snap(signal('111', 'AVAILABLE')), self.READ)
        self.assertNotIn('KADRO UYARISI', cards[0]); self.assertIn(ui.DIRECTION_BELOW, cards[0])

    def test_numbers_and_the_seal_do_not_change(self):
        value = snap(); sha = digest(value)
        tagged, _ = self.cards(value, None)
        from tests.card_fixture_pr3 import known_roster
        with known_roster():
            shown, _ = self.cards(value, None)
        clean = lambda cards: [l.replace(' · ' + ui.ROSTER_UNKNOWN, '')
                               for c in cards for l in c.splitlines() if not l.startswith(('<b>KADRO UYARISI', 'Kadro: '))]
        self.assertEqual(clean(tagged), clean(shown)); self.assertEqual(digest(value), sha)

    def test_the_reviewer_of_this_process_supplies_the_listing(self):
        from types import SimpleNamespace as NS
        value = dict(snap(), provider_fixture_ids=['401'])
        service = NS(_nba_roster_reviewer=NS(espn_listing=lambda event: dict(status='READ', event=event)))
        self.assertEqual(rp.read_listing(service, value), dict(status='READ', event='401'))
        self.assertIsNone(rp.read_listing(NS(), value))
        self.assertIsNone(rp.read_listing(NS(_nba_roster_reviewer=None), value))
        self.assertIsNone(rp.read_listing(service, dict(value, league='EUROLEAGUE')))

    def test_delivery_hands_the_espn_result_of_its_own_service_to_the_card(self):
        import telegram_delivery as td
        from types import SimpleNamespace as NS
        value = dict(snap(signal('111', 'OUT')), provider_fixture_ids=['401'])
        proof = dict(snapshot_sha256=digest(value), commit_receipt_verified=True, snapshot_integrity_verified=True,
                     response_prepared_at_utc=1800000000, prediction_generated_at_utc=1800000000, first_archived_at_utc=1800000000)
        seen = []

        class Stop(BaseException):                    # not Exception: delivery falls back to plain text on those
            pass

        def present(report, cache, chat, info, roster_participation=None):
            seen.append(roster_participation)
            raise Stop
        service = NS(fetch=Fetch(), _nba_roster_reviewer=NS(espn_listing=lambda event: dict(self.READ, event=event)))
        update = NS(effective_chat=NS(id=7))
        context = NS(application=NS(bot_data={}))
        with patch.object(td, 'timeline', lambda *a: proof), patch('hybrid_engine.universal_premium_ui.present', present), \
                patch.object(td, 'assert_projection', lambda p: None), self.assertRaises(Stop):
            asyncio.run(td.reply_analysis(update, context, dict(status='ANALYSIS_OK', snapshot=value, html='x'), service))
        self.assertEqual(seen[0]['listing'], dict(self.READ, event='401'))
        self.assertEqual((seen[0]['status'], seen[0]['teams'][HOME]['read']), ('OK', 10))
