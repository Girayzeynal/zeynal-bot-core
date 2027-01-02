"""Özet kart (Mini App): signed access, read-only view, no line that the text cards do not say."""
import asyncio
import hashlib
import hmac
import html
import json
import re
import sys
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import patch
from urllib.parse import urlencode

from hybrid_engine import summary_card_app as sc
from hybrid_engine.universal_premium_ui import _five_card_blocks, present
from tests.card_fixture_pr3 import PRE_SIGNALS, TIMELINE, snapshot

BOT = '123456:TEST-TOKEN'
NOW = 1_800_000_000
USER = 4242


def init_data(user=USER, auth=NOW, bot=BOT, **extra):
    data = dict(auth_date=str(auth), query_id='AAA', user=json.dumps(dict(id=user, first_name='Z')), **extra)
    check = '\n'.join(f'{k}={data[k]}' for k in sorted(data))
    secret = hmac.new(b'WebAppData', bot.encode(), hashlib.sha256).digest()
    data['hash'] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def real(module):
    """False when the local test harness only has a stand-in module (CI has the real libraries)."""
    try:
        mod = __import__(module, fromlist=['x'])
    except ImportError:
        return False
    return type(mod).__name__ != '_Stub' and 'Mock' not in type(getattr(mod, 'TestClient', getattr(mod, 'InlineKeyboardButton', None))).__name__


def policy(users=(USER,), chats=(USER,)):
    return SimpleNamespace(users=frozenset(users) or None, chats=frozenset(chats) or None)


def plain(card):
    return [l.strip() for l in html.unescape(re.sub(r'<[^>]+>', '', re.sub(r'<pre>.*?</pre>', '', card, flags=re.S))).split('\n')
            if l.strip()]


class InitDataTests(TestCase):
    def test_genuine_and_fresh_init_data_gives_the_user(self):
        self.assertEqual(sc.verify_init_data(init_data(), BOT, NOW + 10), USER)

    def test_anything_else_is_refused(self):
        good = init_data()
        cases = {'other bot token': (good, '999:OTHER', NOW),
                 'tampered user': (good.replace('4242', '4243'), BOT, NOW),
                 'too old': (good, BOT, NOW + sc.INIT_DATA_MAX_AGE + 1),
                 'from the future': (init_data(auth=NOW + 120), BOT, NOW),
                 'no hash': ('auth_date=1&user=%7B%22id%22%3A1%7D', BOT, NOW),
                 'duplicate key': (good + '&auth_date=1', BOT, NOW),
                 'empty': ('', BOT, NOW), 'not a string': (None, BOT, NOW), 'no token': (good, '', NOW),
                 'user not an object': (init_data(user='x'), BOT, NOW)}
        for name, (data, token, now) in cases.items():
            with self.subTest(name):
                self.assertIsNone(sc.verify_init_data(data, token, now))


class LookupTests(TestCase):
    def setUp(self):
        self.cache = {'0123456789ab': dict(chat_id=USER, card_view=dict(league='NBA'))}

    def call(self, token='0123456789ab', data=None, pol=None, cache=None):
        with patch('time.time', return_value=NOW):
            return sc.lookup(self.cache if cache is None else cache, token, init_data() if data is None else data,
                             BOT, pol or policy())

    def test_the_owner_gets_the_card(self):
        self.assertEqual(self.call(), (200, dict(league='NBA')))

    def test_access_failures_are_403_and_unknown_reports_404(self):
        self.assertEqual(self.call(data='x'), (403, dict(error='ERISIM_REDDEDILDI')))
        self.assertEqual(self.call(pol=policy(users=(1,))), (403, dict(error='ERISIM_REDDEDILDI')))
        self.assertEqual(self.call(pol=policy(chats=(1,))), (403, dict(error='ERISIM_REDDEDILDI')))
        self.assertEqual(self.call(pol=SimpleNamespace(users=None, chats=None)), (403, dict(error='ERISIM_REDDEDILDI')))
        other = {'0123456789ab': dict(chat_id=1, card_view=dict(league='NBA'))}
        self.assertEqual(self.call(cache=other), (403, dict(error='ERISIM_REDDEDILDI')))   # another chat's report
        self.assertEqual(self.call(token='ffffffffffff'), (404, dict(error='OTURUM_YOK')))
        self.assertEqual(self.call(token='../etc'), (404, dict(error='OTURUM_YOK')))
        self.assertEqual(self.call(cache={'0123456789ab': dict(chat_id=USER)}), (404, dict(error='OTURUM_YOK')))

    def test_the_switch_closes_everything(self):
        with patch.object(sc, 'ENABLED', False):
            self.assertEqual(self.call(), (404, dict(error='KAPALI')))


class ViewTests(TestCase):
    """Numbers from the recorded prediction; every statement word for word from the text cards."""

    def view(self, snap):
        cards = _five_card_blocks(snap, TIMELINE)
        return cards, sc.card_view(snap, cards, TIMELINE)

    def test_every_statement_is_a_line_of_the_text_cards(self):
        for snap in (snapshot(), snapshot(pre_signals=PRE_SIGNALS)):
            cards, view = self.view(snap)
            said = {line for card in cards for line in plain(card)}
            for key in ('summary', 'market', 'roster', 'labels'):
                for line in view[key]:
                    self.assertIn(line, said, f'{key}: {line}')
            self.assertEqual(view['market'], plain(cards[3])[1:])

    def test_the_numbers_are_the_recorded_prediction(self):
        snap = snapshot()
        _, view = self.view(snap)
        p = snap['prediction']
        self.assertEqual((view['score']['home'], view['score']['away'], view['score']['total']),
                         (p['home'], p['away'], p['total']))
        self.assertEqual([q['home'] for q in view['periods']], list(p['quarters']['home']))
        self.assertEqual(view['quantiles']['p50'], p['simulation']['total_quantiles']['p50'])

    def test_the_seal_and_the_warning_labels_are_kept(self):
        cards, view = self.view(snapshot(pre_signals=PRE_SIGNALS))
        self.assertTrue(any('KADRO UYARISI' in l for l in view['summary']))
        self.assertTrue(any('LEAN — PLAY DEĞİL · NOT_CALIBRATED · CLV_NOT_VERIFIED' in l for l in view['market']))
        self.assertTrue(any(l.startswith('Kalibrasyon: NOT_CALIBRATED') for l in view['roster']))
        self.assertFalse(any('Snapshot SHA-256' in l for l in view['roster']))
        self.assertRegex(view['seal'], r'^[0-9a-f]{64}$')

    def test_the_compared_market_numbers_are_the_ones_the_cards_state(self):
        cards, view = self.view(snapshot())
        said = '\n'.join(plain(cards[3]))
        self.assertIn(f"Piyasa {view['line']['total']:.2f}", said)
        self.assertEqual(view['line']['margin'], 11.5)                               # the cards: raw home line -11.50
        none = snapshot(quotes=[])
        self.assertEqual(self.view(none)[1]['line'], dict(total=None, margin=None))  # no quotes, no number

    def test_every_roster_signal_is_listed_once_and_the_absent_first(self):
        rows = list(reversed(PRE_SIGNALS)) + [PRE_SIGNALS[0], 'broken', dict(player='No Status')]
        _, view = self.view(snapshot(pre_signals=rows, records=[dict(player_name='Player One', status='Out', source='NBA')]))
        self.assertEqual([(p['name'], p['team'], p['status']) for p in view['players']],
                         [('Player One', 'CLE', 'OUT'), ('Player Two', 'WAS', 'DOUBTFUL'), ('Player Three', 'WAS', 'QUESTIONABLE')])
        self.assertTrue(view['roster_ignored'])
        self.assertEqual(self.view(snapshot())[1]['players'], [])

    def test_the_shadow_model_is_shown_only_with_its_block(self):
        report, cache = dict(status='ANALYSIS_OK', snapshot=snapshot(), html='x', strength_values=dict(margin=8.8, absence=-1.7)), {}
        present(report, cache, 7)
        present(dict(report, strength_block='⚖️ <b>GÜÇ MODELİ (GÖLGE)</b> · resmî tahmin değildir\nEv &amp; fark +8,8'), cache, 7)
        without, shown = [e['card_view'] for e in cache.values()]
        self.assertIsNone(without['strength'])
        self.assertEqual(shown['strength'], dict(margin=8.8, absence=-1.7, lines=['⚖️ GÜÇ MODELİ (GÖLGE) · resmî tahmin değildir', 'Ev & fark +8,8']))
        self.assertEqual(shown['score'], without['score'])                           # the official numbers do not move
        archived, cache = dict(report, status='ABSTAIN', archived_snapshot=True, strength_block='x'), {}
        present(archived, cache, 7)
        self.assertIsNone(next(iter(cache.values()))['card_view']['strength'])

    def test_every_field_of_the_view_is_used_by_the_page(self):
        for key in self.view(snapshot())[1]:
            self.assertRegex(sc.PAGE, rf'\bv\.{key}\b', key)

    def test_present_caches_the_view_with_the_report_and_writes_nothing_else(self):
        cache = {}
        result = present({'status': 'ANALYSIS_OK', 'snapshot': snapshot(), 'html': 'x'}, cache, 7, TIMELINE)
        (entry,) = cache.values()
        self.assertEqual(entry['card_view']['league'], snapshot()['league'])
        self.assertIn('html', result)

    def test_the_page_never_inserts_markup_from_data(self):
        self.assertNotIn('innerHTML', sc.PAGE)
        self.assertNotIn('insertAdjacentHTML', sc.PAGE)
        self.assertNotIn('document.write', sc.PAGE)


class ButtonTests(TestCase):
    def test_no_button_off_in_groups_or_without_an_address(self):
        markup = object()
        env = dict(FLY_APP_NAME='zeynal-bot-core')
        self.assertIs(sc.with_button(markup, '0123456789ab', -100123, env), markup)           # group chat
        self.assertIs(sc.with_button(markup, '0123456789ab', USER, {}), markup)                # no address
        self.assertIs(sc.with_button(markup, 'bad', USER, env), markup)
        with patch.object(sc, 'ENABLED', False):
            self.assertIs(sc.with_button(markup, '0123456789ab', USER, env), markup)
        self.assertIsNone(sc.base_url(dict(FLY_APP_NAME='bad name/../')))

    @skipIf(not real('telegram'), 'needs python-telegram-bot')
    def test_a_private_chat_gets_one_web_app_row_last(self):
        from hybrid_engine.telegram_premium_ui import keyboard
        base = keyboard('0123456789ab')
        markup = sc.with_button(base, '0123456789ab', USER, dict(FLY_APP_NAME='zeynal-bot-core'))
        self.assertEqual(len(markup.inline_keyboard), len(base.inline_keyboard) + 1)
        (button,) = markup.inline_keyboard[-1]
        self.assertEqual(button.web_app.url, 'https://zeynal-bot-core.fly.dev/kart?t=0123456789ab')


class HttpTests(TestCase):
    @skipIf(not real('aiohttp.test_utils'), 'needs aiohttp')
    def test_page_has_no_data_and_the_data_route_needs_signed_access(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        async def run():
            app = web.Application()
            application = SimpleNamespace(bot_data=dict(premium_reports={
                '0123456789ab': dict(chat_id=USER, card_view=dict(league='NBA', home='Ev'))}))
            sc.register(app, application, BOT, policy_factory=policy)
            async with TestClient(TestServer(app)) as client:
                page = await client.get('/kart?t=0123456789ab')
                text = await page.text()
                denied = await client.get('/kart/veri?t=0123456789ab')
                with patch('time.time', return_value=NOW):
                    ok = await client.get('/kart/veri?t=0123456789ab', headers={sc.INIT_DATA_HEADER: init_data()})
                    body = await ok.json()
                return page, text, denied.status, ok.status, body, ok.headers

        page, text, denied, ok, body, headers = asyncio.run(run())
        self.assertEqual(page.status, 200)
        self.assertIn("script-src 'nonce-", page.headers['Content-Security-Policy'])
        self.assertNotIn('__NONCE__', text)
        self.assertNotIn('NBA', text)                                    # the page holds no report data
        self.assertEqual((denied, ok), (403, 200))
        self.assertEqual(body, dict(league='NBA', home='Ev'))
        self.assertEqual(headers['Cache-Control'], 'no-store')
