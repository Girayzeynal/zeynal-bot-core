"""Shadow schema contract: silent on what the parsers accept, names the field that breaks.

1. Real service chain (NBA, EuroLeague, EuroCup) on the synthetic native sources: the analysis
   succeeds, every contract is exercised and no SCHEMA_DRIFT row appears.
2. Every rule mirrors the parser: removing the field, or giving it the wrong type, makes the
   contract name exactly that field AND makes the real parser reject the document.
3. Shadow only: the receipt is returned unchanged, nothing is stopped, the line is shown only
   where an ESPN diagnostic line is already shown (an ABSTAIN or an error reply).
"""
import asyncio
from copy import deepcopy
import importlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import analysis_failure_diagnostics as diagnostics
from analysis_failure_diagnostics import (begin_analysis_diagnostics, diagnostic_label, finish_analysis_diagnostics,
                                          render_failure, wrap_transport)
from core.team_identity import digest
import source_schema_contract as contract
from source_schema_contract import CONTRACTS, check_document, contract_for, schema_drift
from tests.test_season_archive_audit import NOW, euro, nba
from tests.test_universal_analysis import fetcher, response
from tests.test_release_integration import nba_fetcher

ESPN = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'
SCOREBOARD = ESPN + 'scoreboard?dates=20261111&limit=1000'
EL = 'https://api-live.euroleague.net/v2/competitions/E/seasons/E2026'
ESPN_CONTRACTS = {'ESPN_SCOREBOARD', 'ESPN_TEAM_SCHEDULE', 'ESPN_GAME_SUMMARY', 'ESPN_TEAM_DIRECTORY',
                  'ESPN_SEASON_MEMBERSHIP'}
EURO_CONTRACTS = {'EUROLEAGUE_GAMES', 'EUROLEAGUE_CLUBS', 'EUROLEAGUE_SEASON'}
REJECTED = (ValueError, KeyError, TypeError, IndexError, AttributeError)


def received(document, url=SCOREBOARD, provider='ESPN'):
    return dict(provider=provider, source_url=url, status='DOCUMENT_RECEIVED', http_status=200,
                document=document, document_sha256=digest(document))


class Clocked(TestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)


# ---------------------------------------------------------------- 1. real chain
class RealChainTests(IsolatedAsyncioTestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW); clock.start(); self.addCleanup(clock.stop)
        pause = patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)); pause.start(); self.addCleanup(pause.stop)
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)

    async def analyze(self, source, league, home, away, db=None):
        from live_analysis_ledger import LiveAnalysisLedger
        from providers.season_participants import bind_uncached_participants
        from verified_analysis import VerifiedAnalyzeService
        seen, real = [], contract.check_document

        def spy(name, document):
            seen.append(name)
            return real(name, document)
        with patch.object(contract, 'check_document', side_effect=spy):
            service = VerifiedAnalyzeService(LiveAnalysisLedger(Path(self.tmp.name) / (db or f'{league}.sqlite')), source)
            service.transport = wrap_transport(service.transport)            # as build_app()
            bind_uncached_participants(service)                                # as build_app()
            token = begin_analysis_diagnostics()
            try:
                result = await service.analyze(league, '2026-11-11', home, away)
            finally:
                rows = finish_analysis_diagnostics(token)
        return result, rows, set(seen)

    async def test_nba_chain_exercises_every_espn_contract_without_drift(self):
        result, rows, seen = await self.analyze(nba_fetcher(), 'NBA', 'SH', 'Synthetic Bears')
        self.assertEqual(result['status'], 'ANALYSIS_OK', result.get('html'))
        self.assertEqual([r for r in rows if r['error_code'] == 'SCHEMA_DRIFT'], [])
        self.assertEqual(seen, ESPN_CONTRACTS)

    async def test_europe_chains_exercise_every_euroleague_contract_without_drift(self):
        for league, home, away in [('EUROLEAGUE', 'Paris Basketball', 'Fenerbahçe Beko'),
                                   ('EUROCUP', 'Partizan Belgrade', 'Baskonia')]:
            with self.subTest(league=league):
                result, rows, seen = await self.analyze(fetcher(league), league, home, away)
                self.assertEqual(result['status'], 'ANALYSIS_OK', result.get('html'))
                self.assertEqual([r for r in rows if r['error_code'] == 'SCHEMA_DRIFT'], [])
                self.assertEqual(seen, EURO_CONTRACTS)


# ---------------------------------------------------------------- 2. rules mirror the parsers
WRONG = {'str': 12345, 'int': '12345', 'bool': 'true', 'list': {}, 'dict': [], 'present': None, 'linescore': 'x'}


def concrete(path):
    return tuple(0 if key == '[]' else key for key in path)


def label(path):
    text = ''
    for key in concrete(path):
        text = f'{text}[{key}]' if type(key) is int else (key if not text else f'{text}.{key}')
    return text


def mutate(document, element, path, kind, how):
    """A copy with the rule's field removed ('delete') or of the wrong type ('wrong')."""
    doc = deepcopy(document)
    full = concrete(element) + concrete(path)
    parent = doc
    for key in full[:-1]:
        parent = parent[key]
    last = full[-1]
    if how == 'wrong':
        parent[last] = WRONG[kind]
    elif type(last) is int:
        parent[last] = {}                   # an emptied list element stands in for a removed one
    else:
        del parent[last]
    return doc


def first_element(document, root):
    node = document
    for key in concrete(root):
        node = node[key]
    return node


class RuleMirrorTests(Clocked):
    """For each contract: a document the real parser accepts, and that parser."""

    def scoreboard_parser(self, document):
        from season_archive_inventory import archive_catalog
        archive_catalog(document, provider='ESPN', season_start_year=2026,
                        observed_at_utc=NOW - 5, ingested_at_utc=NOW - 5)

    @staticmethod
    def transformed(base, matches, transform):
        """The synthetic source with every matching document passed through transform."""
        def fetch(provider, url):
            r = base(provider, url)
            if matches(url):
                changed = transform(deepcopy(r['document']))
                r = dict(r, document=changed, document_sha256=digest(changed))
            return r
        return fetch

    def history_run(self, marker):
        """verified_history.nba_history, then the analysis' own minimum of 6 games (project_scores)."""
        from verified_history import nba_history

        def run(transform):
            rows, _ = nba_history(self.transformed(nba_fetcher(), lambda u: marker in u, transform), '1', 2026, NOW)
            if len(rows) < 6:
                raise ValueError('INSUFFICIENT_VERIFIED_HISTORY')
        return run

    def participants_run(self, league, matches):
        from providers.season_participants import SeasonParticipantProvider
        return lambda transform: SeasonParticipantProvider(
            self.transformed(fetcher(league), matches, transform)).load(league, 2026)

    def cases(self):
        """(contract, sample document, run(transform)): run parses the transformed sources the way /analyze does."""
        from season_archive_inventory import archive_catalog
        scheduled = fetcher('NBA')('ESPN', SCOREBOARD)['document']
        summary = nba_fetcher()('ESPN', ESPN + 'summary?event=401000001')['document']
        schedule = nba_fetcher()('ESPN', ESPN + 'teams/1/schedule?season=2027&seasontype=2')['document']
        nba_fetch = fetcher('NBA')
        directory = nba_fetch('ESPN', ESPN + 'teams?limit=100')['document']
        membership = nba_fetch('ESPN', 'https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/seasons/2027/teams?limit=100')['document']
        el_fetch = fetcher('EUROLEAGUE')
        season, clubs = el_fetch('EUROLEAGUE_LIVE', EL)['document'], el_fetch('EUROLEAGUE_LIVE', EL + '/clubs')['document']

        final, games = {'events': [nba('401000001')]}, {'total': 1, 'data': [euro()]}
        return [
            ('ESPN_SCOREBOARD', final, lambda tf: self.scoreboard_parser(tf(deepcopy(final)))),
            ('ESPN_SCOREBOARD', scheduled, lambda tf: self.scoreboard_parser(tf(deepcopy(scheduled)))),
            ('ESPN_GAME_SUMMARY', summary, self.history_run('/summary?')),
            ('ESPN_TEAM_SCHEDULE', schedule, self.history_run('/schedule?')),
            ('ESPN_TEAM_DIRECTORY', directory, self.participants_run('NBA', lambda u: '/nba/teams?' in u)),
            ('ESPN_SEASON_MEMBERSHIP', membership, self.participants_run('NBA', lambda u: 'sports.core.api.espn.com' in u)),
            ('EUROLEAGUE_GAMES', games,
             lambda tf: archive_catalog(tf(deepcopy(games)), provider='EUROLEAGUE_LIVE', competition_code='E',
                                        season_start_year=2026, observed_at_utc=NOW - 5, ingested_at_utc=NOW - 5)),
            ('EUROLEAGUE_SEASON', season, self.participants_run('EUROLEAGUE', lambda u: u == EL)),
            ('EUROLEAGUE_CLUBS', clubs, self.participants_run('EUROLEAGUE', lambda u: u == EL + '/clubs')),
        ]

    def test_valid_documents_pass_the_parser_and_the_contract(self):
        for name, document, parse in self.cases():
            with self.subTest(contract=name):
                parse(lambda doc: doc)                            # /analyze accepts the untouched sources
                self.assertIsNone(check_document(name, document))

    def test_every_rule_names_its_field_and_the_parser_rejects_the_same_document(self):
        exercised = set()
        for name, document, parse in self.cases():
            for root, rules in CONTRACTS[name]:
                element = first_element(document, root)
                for rule in rules:
                    path, kind = rule[0], rule[1]
                    if len(rule) > 2 and not rule[2](element, document):
                        continue                                  # condition not met by this document
                    exercised.add((name, root, path))
                    for how in ('delete', 'wrong'):
                        with self.subTest(contract=name, field=label(root + path), how=how):
                            change = lambda doc: mutate(doc, root, path, kind, how)
                            found = check_document(name, change(document))
                            self.assertIsNotNone(found)
                            self.assertEqual(found[0], label(root + path))
                            with self.assertRaises(REJECTED):
                                parse(change)
        every = {(name, root, rule[0]) for name in CONTRACTS for root, rules in CONTRACTS[name] for rule in rules}
        self.assertEqual(every - exercised, set())                # no rule left untested


# ---------------------------------------------------------------- 3. contract unit behaviour
class ContractTests(TestCase):
    def test_urls_map_to_their_own_provider_only(self):
        self.assertEqual(contract_for('ESPN', SCOREBOARD), 'ESPN_SCOREBOARD')
        self.assertEqual(contract_for('ESPN', ESPN + 'teams/13/schedule?season=2027&seasontype=2'), 'ESPN_TEAM_SCHEDULE')
        self.assertEqual(contract_for('ESPN', ESPN + 'summary?event=1'), 'ESPN_GAME_SUMMARY')
        self.assertEqual(contract_for('ESPN', ESPN + 'teams?limit=100'), 'ESPN_TEAM_DIRECTORY')
        self.assertEqual(contract_for('EUROLEAGUE_LIVE', EL + '/games'), 'EUROLEAGUE_GAMES')
        self.assertEqual(contract_for('EUROLEAGUE_LIVE', EL), 'EUROLEAGUE_SEASON')
        self.assertEqual(contract_for('EUROLEAGUE_LIVE', EL + '/clubs'), 'EUROLEAGUE_CLUBS')
        self.assertIsNone(contract_for('EUROLEAGUE_LIVE', SCOREBOARD))     # provider must match
        self.assertIsNone(contract_for('ESPN', ESPN + 'teams/13/roster?season=2027'))
        self.assertIsNone(contract_for('ESPN', None))

    def test_only_received_documents_with_a_contract_are_checked(self):
        self.assertIsNone(schema_drift('ESPN', SCOREBOARD, dict(status='SOURCE_ACCESS_DENIED')))
        self.assertIsNone(schema_drift('ESPN', ESPN + 'teams/1/roster', received({})))
        self.assertIsNone(schema_drift('ESPN', SCOREBOARD, received({'events': []})))

    def test_drift_names_the_first_field_and_counts_the_rest(self):
        event = nba('401000001')
        del event['id']
        event['season']['year'] = '2027'
        found = schema_drift('ESPN', SCOREBOARD, received({'events': [event]}))
        # The parser reads the season before the id, and so does the contract.
        self.assertEqual(found, dict(contract='ESPN_SCOREBOARD', path='events[0].season.year', count=2))
        self.assertEqual(schema_drift('ESPN', SCOREBOARD, received([1, 2]))['path'], 'events')
        self.assertEqual(check_document('EUROLEAGUE_SEASON', 'not a document'), ('code', 3))

    def test_a_scheduled_game_is_not_asked_for_a_final_score(self):
        scheduled = fetcher('NBA')('ESPN', SCOREBOARD)['document']
        self.assertIsNone(check_document('ESPN_SCOREBOARD', scheduled))
        final = {'events': [nba('401000001')]}
        del final['events'][0]['competitions'][0]['competitors'][1]['score']
        self.assertEqual(check_document('ESPN_SCOREBOARD', final)[0], 'events[0].competitions[0].competitors[1].score')

    def test_it_never_raises(self):
        for document in (None, 7, 'x', [], {'events': None}, {'events': [None, 3, 'x']}, object()):
            with self.subTest(document=repr(document)):
                schema_drift('ESPN', SCOREBOARD, dict(status='DOCUMENT_RECEIVED', document=document))
                schema_drift('EUROLEAGUE_LIVE', EL + '/games', dict(status='DOCUMENT_RECEIVED', document=document))
        with patch.object(contract, 'check_document', side_effect=RuntimeError('boom')):
            self.assertIsNone(schema_drift('ESPN', SCOREBOARD, received({'events': []})))

    def test_huge_documents_stop_counting(self):
        found = check_document('ESPN_SCOREBOARD', {'events': [{}] * 5000})
        self.assertEqual(found, ('events[0].season.year', contract._MAX_COUNT))


# ---------------------------------------------------------------- 4. shadow only
class ShadowTransportTests(TestCase):
    def setUp(self):
        pause = patch.object(diagnostics, 'RETRY_PAUSE_SECONDS', (0, 0)); pause.start(); self.addCleanup(pause.stop)

    def run_scoped(self, provider, url, receipt):
        token = begin_analysis_diagnostics()
        try:
            returned = wrap_transport(lambda p, u: receipt)(provider, url)
        finally:
            rows = finish_analysis_diagnostics(token)
        return returned, rows

    def test_drift_is_recorded_and_the_receipt_is_returned_untouched(self):
        event = nba('401000001'); del event['id']
        receipt = received({'events': [event]})
        before = deepcopy(receipt)
        returned, rows = self.run_scoped('ESPN', SCOREBOARD, receipt)
        self.assertIs(returned, receipt)
        self.assertEqual(returned, before)
        self.assertEqual(rows, [dict(provider='ESPN', stage='FIXTURE_LOOKUP', error_code='SCHEMA_DRIFT',
                                     schema_contract='ESPN_SCOREBOARD', schema_path='events[0].id', schema_failures=1)])
        self.assertEqual(render_failure(rows[0]),
                         'FIXTURE_LOOKUP | SCHEMA_DRIFT | sözleşme ESPN_SCOREBOARD | alan events[0].id')
        self.assertEqual(diagnostic_label(rows[0]), 'ESPN tanısı')

    def test_a_euroleague_drift_is_shown_with_its_own_source_name(self):
        game = euro(); game['local']['club']['isVirtual'] = 'no'; del game['utcDate']
        _, rows = self.run_scoped('EUROLEAGUE_LIVE', EL + '/games', received({'total': 1, 'data': [game]},
                                                                             EL + '/games', 'EUROLEAGUE_LIVE'))
        self.assertEqual(render_failure(rows[0]), 'EUROLEAGUE_LIVE | EUROLEAGUE_GAMES | SCHEMA_DRIFT | '
                                                  'sözleşme EUROLEAGUE_GAMES | alan data[0].utcDate | toplam 2 alan')
        self.assertEqual(diagnostic_label(rows[0]), 'Kaynak tanısı')

    def test_a_valid_document_and_a_request_outside_an_analysis_record_nothing(self):
        _, rows = self.run_scoped('ESPN', SCOREBOARD, received({'events': [nba('401000001')]}))
        self.assertEqual(rows, [])
        event = nba('401000001'); del event['id']
        wrap_transport(lambda p, u: received({'events': [event]}))('ESPN', SCOREBOARD)    # no scope: nothing to record
        self.assertIsNone(diagnostics._active_failures.get())

    def test_unsafe_contract_or_path_values_are_never_rendered(self):
        base = dict(provider='ESPN', stage='FIXTURE_LOOKUP', error_code='SCHEMA_DRIFT',
                    schema_contract='ESPN_SCOREBOARD', schema_path='events[0].id', schema_failures=1)
        self.assertIsNone(render_failure(dict(base, schema_path='<b>x</b>')))
        self.assertIsNone(render_failure(dict(base, schema_contract='espn scoreboard')))
        self.assertIsNone(render_failure(dict(base, provider='THE_ODDS_API')))


def load_main():
    with patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': '123456:SYNTHETIC_ONLY'}):
        return importlib.import_module('main')


class AnalyzeReplyTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.main = load_main()
        self.delivered = []
        delivery = patch.object(self.main, 'reply_analysis',
                                AsyncMock(side_effect=lambda u, c, report, s: self.delivered.append(report)))
        delivery.start()
        self.addCleanup(delivery.stop)

    def release(self, provider, url, receipt, result):
        transport = wrap_transport(lambda p, u: receipt)

        async def analyze(league, day, home, away):
            await asyncio.to_thread(transport, provider, url)
            return result
        return SimpleNamespace(analyze=analyze)

    def drifted_scoreboard(self):
        event = nba('401000001'); del event['competitions'][0]['status']['type']['completed']
        return received({'events': [event]})

    async def run_command(self, release, text='/analyze NBA 2026-11-11 SH vs Synthetic Bears'):
        message = SimpleNamespace(text=text, reply_text=AsyncMock())
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={'verified_analysis_service': release}))
        await self.main.analyze_command(SimpleNamespace(message=message), ctx)
        return ctx

    async def test_an_abstain_reply_names_the_source_contract_and_field(self):
        await self.run_command(self.release('ESPN', SCOREBOARD, self.drifted_scoreboard(),
                                            dict(status='ABSTAIN', html='Analiz kaydedilmedi: malformed_archive_source')))
        self.assertEqual(self.delivered[0]['html'],
                         'Analiz kaydedilmedi: malformed_archive_source\nESPN tanısı: FIXTURE_LOOKUP | SCHEMA_DRIFT | '
                         'sözleşme ESPN_SCOREBOARD | alan events[0].competitions[0].status.type.completed')

    async def test_a_successful_analysis_is_delivered_unchanged(self):
        result = dict(status='ANALYSIS_OK', html='<b>Skor</b>')
        ctx = await self.run_command(self.release('ESPN', SCOREBOARD, self.drifted_scoreboard(), dict(result)))
        self.assertEqual(self.delivered, [dict(result, requested_league='NBA')])
        # Kept only in the read-only runtime state, as transport failures are.
        self.assertEqual(ctx.application.bot_data['last_analysis_failure']['NBA']['error_code'], 'SCHEMA_DRIFT')

    async def test_a_europe_abstain_uses_the_source_label(self):
        game = euro(); del game['played']
        url = EL + '/games'
        await self.run_command(self.release('EUROLEAGUE_LIVE', url, received({'total': 1, 'data': [game]}, url,
                                                                              'EUROLEAGUE_LIVE'),
                                            dict(status='ABSTAIN', html='Analiz kaydedilmedi.')),
                               '/analyze EUROLEAGUE 2026-11-11 Paris Basketball vs Fenerbahce Beko')
        self.assertTrue(self.delivered[0]['html'].endswith(
            '\nKaynak tanısı: EUROLEAGUE_LIVE | EUROLEAGUE_GAMES | SCHEMA_DRIFT | sözleşme EUROLEAGUE_GAMES | '
            'alan data[0].played'), self.delivered[0]['html'])


# ---------------------------------------------------------------- 5. A: a successful analysis keeps its drift in /test runtime
class SuccessfulAnalysisRuntimeTests(AnalyzeReplyTests):
    async def test_test_runtime_shows_the_drift_and_the_delivered_report_is_unchanged(self):
        from hybrid_engine.production_parity import runtime_command
        result = dict(status='ANALYSIS_OK', html='<b>Skor</b>', snapshot=dict(prediction=dict(home=110, away=101)))
        ctx = await self.run_command(self.release('ESPN', SCOREBOARD, self.drifted_scoreboard(), deepcopy(result)))
        self.assertEqual(self.delivered, [dict(result, requested_league='NBA')])
        message = SimpleNamespace(reply_text=AsyncMock())
        await runtime_command(SimpleNamespace(message=message, effective_message=message),
                              SimpleNamespace(application=ctx.application, args=['runtime']))
        text = ' '.join(str(a) for call in message.reply_text.await_args_list for a in call.args)
        for expected in ('"last_analysis_failure"', '"NBA"', '"SCHEMA_DRIFT"', '"ESPN_SCOREBOARD"',
                         '"events[0].competitions[0].status.type.completed"'):
            self.assertIn(expected, text)


class SealedRecordTests(RealChainTests):
    async def test_the_sealed_snapshot_carries_no_schema_diagnostics(self):
        from live_analysis_ledger import LiveAnalysisLedger
        from verified_analysis import VerifiedAnalyzeService
        import json
        # The same service, transport and participants as build_app(); only the contract is switched off.
        with patch.object(diagnostics, 'capture_schema_drift', lambda *args: None):
            plain, _, _ = await self.analyze(nba_fetcher(), 'NBA', 'SH', 'Synthetic Bears', db='plain.sqlite')
        watched, rows, _ = await self.analyze(nba_fetcher(), 'NBA', 'SH', 'Synthetic Bears', db='watched.sqlite')
        self.assertEqual(plain['status'], 'ANALYSIS_OK'); self.assertEqual(watched['status'], 'ANALYSIS_OK')
        for key in ('prediction', 'history', 'input_clocks', 'source_digest', 'market_snapshot'):
            self.assertEqual(watched['snapshot'][key], plain['snapshot'][key], key)
        self.assertEqual(sorted(watched['snapshot']), sorted(plain['snapshot']))
        self.assertNotIn('SCHEMA_DRIFT', json.dumps(watched['snapshot'], ensure_ascii=False, default=str))
        self.assertNotIn('schema_', json.dumps(watched['snapshot'], ensure_ascii=False, default=str))


# ---------------------------------------------------------------- 6. B: never stricter than the parser
class NeverStricterThanTheParserTests(RuleMirrorTests):
    def test_older_completed_games_beyond_the_ten_read_need_no_id_or_score(self):
        from verified_history import nba_history
        def add_old(document):
            template = deepcopy(document['events'][-1])
            for i in range(3):              # three completed games older than the ten nba_history reads
                old = deepcopy(template)
                old['date'] = f'2026-09-0{i + 1}T18:00:00Z'
                del old['id']
                for team in old['competitions'][0]['competitors']:
                    del team['score']
                document['events'].append(old)
            for i in range(3):              # and enough recent ones to fill the ten
                new = deepcopy(document['events'][0])
                new['id'] = str(401000100 + i); new['date'] = f'2026-10-2{i}T18:00:00Z'
                new['competitions'][0]['id'] = new['id']
                document['events'].append(new)
            return document
        schedule = add_old(nba_fetcher()('ESPN', ESPN + 'teams/1/schedule?season=2027&seasontype=2')['document'])
        self.assertEqual(len([e for e in schedule['events'] if e['competitions'][0]['status']['type']['completed']]), 14)
        summaries = nba_fetcher()

        def fetch(provider, url):
            if '/schedule?' in url:
                return response(provider, url, deepcopy(schedule))
            pid = url.split('event=')[1] if 'event=' in url else None
            if pid and int(pid) >= 401000100:   # the three added recent games get their own summaries
                doc = summaries(provider, ESPN + 'summary?event=401000000')['document']
                doc['header']['id'] = pid; doc['header']['competitions'][0]['id'] = pid
                day = 20 + int(pid) - 401000100
                doc['header']['competitions'][0]['date'] = doc['header']['date'] = f'2026-10-{day}T18:00:00Z'
                return response(provider, url, doc)
            return summaries(provider, url)
        try:
            rows, _ = nba_history(fetch, '1', 2026, NOW)
            accepted = True
        except REJECTED:
            accepted = False
        self.assertTrue(accepted)                                   # the parser accepts this schedule
        self.assertEqual(len(rows), 10)
        self.assertIsNone(check_document('ESPN_TEAM_SCHEDULE', schedule))

    def test_a_playoff_row_is_held_only_to_what_the_parser_reads_before_refusing_it(self):
        from season_archive_inventory import archive_catalog
        playoff = euro(); playoff['phaseType'] = {'code': 'PO'}
        for key in ('gameCode', 'identifier', 'utcDate', 'played'):
            del playoff[key]
        doc = {'total': 2, 'data': [euro(), playoff]}
        with self.assertRaisesRegex(ValueError, 'regular_season_required'):
            archive_catalog(doc, provider='EUROLEAGUE_LIVE', competition_code='E', season_start_year=2026,
                            observed_at_utc=NOW - 5, ingested_at_utc=NOW - 5)
        self.assertIsNone(check_document('EUROLEAGUE_GAMES', doc))     # the refusal is the parser's, not drift
        preseason = nba('401000002'); preseason['season']['type'] = 1; del preseason['id']
        del preseason['competitions'][0]['competitors']
        self.assertIsNone(check_document('ESPN_SCOREBOARD', {'events': [nba('401000001'), preseason]}))

    def test_a_directory_team_outside_the_season_needs_no_display_name(self):
        nba_fetch = fetcher('NBA')
        directory = nba_fetch('ESPN', ESPN + 'teams?limit=100')['document']
        teams = directory['sports'][0]['leagues'][0]['teams']
        teams.append({'team': {'id': '999999'}})                    # not a season member, no displayName
        run = self.participants_run('NBA', lambda u: '/nba/teams?' in u)
        run(lambda doc: deepcopy(directory))                       # the parser accepts it
        self.assertIsNone(check_document('ESPN_TEAM_DIRECTORY', directory))

    def test_random_damage_the_parser_accepts_never_raises_a_false_alarm(self):
        """Seeded fuzzing over every node of every sample: delete, retype, empty, drop a list item."""
        import random
        rng = random.Random(20261227)

        def nodes(node, path=()):
            yield path
            if type(node) is dict:
                for key, value in node.items():
                    yield from nodes(value, path + (key,))
            elif type(node) is list:
                for index, value in enumerate(node):
                    yield from nodes(value, path + (index,))

        def damage(path, how):
            def apply(document):
                if not path:
                    return document
                parent = document
                for key in path[:-1]:
                    try:
                        parent = parent[key]
                    except (KeyError, IndexError, TypeError):
                        return document
                last = path[-1]
                try:
                    if how == 'delete':
                        if type(parent) is list:
                            parent.pop(last)
                        else:
                            del parent[last]
                    else:
                        parent[last] = {'retype': 'x', 'none': None, 'empty': [], 'number': 7}[how]
                except (KeyError, IndexError, TypeError):
                    pass
                return document
            return apply

        totals = {}
        for name, document, run in self.cases():
            paths = [p for p in nodes(document) if p]
            accepted = flagged_on_accepted = 0
            for _ in range(250):
                change = damage(rng.choice(paths), rng.choice(('delete', 'retype', 'none', 'empty', 'number')))
                try:
                    run(change)
                except REJECTED:
                    continue
                accepted += 1
                found = check_document(name, change(deepcopy(document)))
                if found is not None:
                    flagged_on_accepted += 1
                    self.fail(f'{name}: the parser accepts a document the contract flags at {found}')
            totals[name] = totals.get(name, 0) + accepted
        # Where the parser rejects every damage the property holds trivially; enough accepted
        # damage elsewhere shows the check above was exercised.
        self.assertGreater(sum(totals.values()), 300, totals)
