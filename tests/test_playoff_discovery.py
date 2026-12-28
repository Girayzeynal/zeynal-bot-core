"""Faz 2.7a: NBA fixture discovery with the regular-season filter; non-regular targets are a coded ABSTAIN."""
from copy import deepcopy
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from resilient_universal_analysis import ResilientUniversalAnalyzeService
from season_archive_inventory import archive_catalog
from tests.test_season_archive_audit import NOW, nba
from tests.test_universal_analysis import fetcher, response


def scheduled(event, date='2026-11-11T20:00:00Z'):
    event['date'] = date
    status = {'type': dict(state='pre', completed=False, name='STATUS_SCHEDULED')}
    event['status'] = deepcopy(status)
    event['competitions'][0]['status'] = status
    return event


def other_teams(event, pid):
    event['id'] = pid
    event['competitions'][0]['id'] = pid
    for i, t in enumerate(event['competitions'][0]['competitors']):
        t['team']['id'] = str(i + 3)
    return event


def with_scoreboard(rows_for_day):
    """The standard NBA fetcher, with the 2026-11-11 scoreboard replaced by ``rows_for_day``."""
    base = fetcher('NBA')

    def fetch(provider, url):
        if 'scoreboard?dates=20261111' in url:
            return response(provider, url, {'events': rows_for_day()})
        return base(provider, url)
    return fetch


class PlayoffDiscoveryTests(IsolatedAsyncioTestCase):
    def setUp(self):
        timer = patch('time.time', return_value=NOW)
        timer.start()
        self.addCleanup(timer.stop)

    async def preflight(self, rows):
        return await ResilientUniversalAnalyzeService(fetcher=with_scoreboard(rows)).preflight(
            'NBA', '2026-11-11', 'SH', 'Synthetic Bears')

    async def test_one_non_regular_row_no_longer_blocks_a_regular_season_fixture(self):
        def rows():
            stray = other_teams(scheduled(nba()), '401000900')
            stray['season']['type'] = 1                                   # e.g. a preseason row
            return [scheduled(nba()), stray]
        raw = {'events': rows()}
        with self.assertRaisesRegex(ValueError, 'malformed_archive_source|nba_regular_season_identity_required'):
            archive_catalog(raw, provider='ESPN', observed_at_utc=NOW - 2, ingested_at_utc=NOW - 1)   # before
        out = await self.preflight(rows)
        self.assertEqual(out['status'], 'VERIFIED_NBA_FIXTURE')
        self.assertEqual(out['fixture']['provider_fixture_ids'], ['401000123'])

    async def test_a_postseason_target_is_a_coded_abstain(self):
        def rows():
            event = scheduled(nba())
            event['season']['type'] = 3                                   # postseason
            return [event]
        out = await self.preflight(rows)
        self.assertEqual(out['status'], 'ABSTAIN')
        self.assertEqual((out['stage'], out['reason']), ('FIXTURE', 'NON_REGULAR_SEASON_FIXTURE'))
        self.assertEqual(out['prospective_records_created'], 0)

    async def test_the_same_pair_listed_twice_on_the_day_with_two_phases_is_a_conflict(self):
        def rows():
            copy = scheduled(nba())
            copy['id'] = copy['competitions'][0]['id'] = '401000903'
            copy['season']['type'] = 3
            return [scheduled(nba()), copy]
        out = await self.preflight(rows)
        self.assertEqual((out['status'], out['stage'], out['reason']), ('ABSTAIN', 'FIXTURE', 'CONFLICTING_FIXTURE_PHASE'))
        self.assertEqual(out['prospective_records_created'], 0)

    def test_new_codes_are_counted_in_their_own_categories(self):
        from hybrid_engine.runtime_counters import abstain_category
        for reason, category in (('NON_REGULAR_SEASON_FIXTURE', 'MODEL_KAPISI'), ('CONFLICTING_FIXTURE_PHASE', 'KAYNAK')):
            with self.subTest(reason=reason):
                self.assertEqual(abstain_category(dict(preflight=dict(stage='FIXTURE', reason=reason))), category)

    async def test_a_postseason_game_of_other_teams_is_not_this_fixture(self):
        def rows():
            event = other_teams(scheduled(nba()), '401000901')
            event['season']['type'] = 3
            return [event]
        out = await self.preflight(rows)
        self.assertEqual((out['status'], out['reason']), ('ABSTAIN', 'FIXTURE_NOT_UNIQUELY_VERIFIED'))

    async def test_a_postseason_game_of_the_same_teams_on_another_day_is_not_this_fixture(self):
        def rows():
            event = scheduled(nba(), date='2026-11-13T20:00:00Z')
            event['season']['type'] = 3
            return [event]
        out = await self.preflight(rows)
        self.assertNotEqual(out.get('reason'), 'NON_REGULAR_SEASON_FIXTURE')
        self.assertEqual(out['status'], 'ABSTAIN')

    async def test_an_unknown_season_type_still_fails_closed(self):
        def rows():
            stray = other_teams(scheduled(nba()), '401000902')
            stray['season']['type'] = 5                                   # not 1/2/3 (e.g. a new phase code)
            return [scheduled(nba()), stray]
        out = await self.preflight(rows)
        self.assertEqual(out['status'], 'ABSTAIN')
        self.assertNotEqual(out.get('reason'), 'NON_REGULAR_SEASON_FIXTURE')

    async def europe(self, mutate, league='EUROLEAGUE'):
        base = fetcher(league)

        def fetch(provider, url):
            r = base(provider, url)
            if provider == 'EUROLEAGUE_LIVE' and '/games' in url:
                doc = deepcopy(r['document'])
                mutate(doc['data'])
                return response(provider, url, doc)
            return r
        out = await ResilientUniversalAnalyzeService(fetcher=fetch).preflight(league, '2026-11-11', 'PRS', 'ULK')
        return out['status'], out.get('stage'), out.get('reason')

    # Faz 3.4: Europe discovery uses the same regular-season filter (rows 0 = target, 9 = another pair).
    READY = ('ABSTAIN', 'MODEL_INPUTS', 'VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED')

    async def test_europe_playoff_row_of_another_game_no_longer_blocks_discovery(self):
        for phase in ('PI', 'PO', 'FF'):
            with self.subTest(phase=phase):
                self.assertEqual(await self.europe(lambda rows: rows[9].update(phaseType={'code': phase})), self.READY)

    async def test_europe_playoff_target_is_a_coded_abstain(self):
        self.assertEqual(await self.europe(lambda rows: rows[0].update(phaseType={'code': 'PO'})),
                         ('ABSTAIN', 'FIXTURE', 'NON_REGULAR_SEASON_FIXTURE'))

    async def test_eurocup_elimination_target_is_a_coded_abstain(self):
        for phase in ('8F', '4F', '2F', 'Final'):
            with self.subTest(phase=phase):
                self.assertEqual(await self.europe(lambda rows: rows[0].update(phaseType={'code': phase}), 'EUROCUP'),
                                 ('ABSTAIN', 'FIXTURE', 'NON_REGULAR_SEASON_FIXTURE'))

    async def test_europe_same_pair_same_day_in_two_phases_is_a_conflict(self):
        def mutate(rows):
            copy = deepcopy(rows[0])                                      # replaces another pair's row; total unchanged
            copy.update(identifier=rows[9]['identifier'], gameCode=rows[9]['gameCode'], phaseType={'code': 'PO'})
            rows[9] = copy
        self.assertEqual(await self.europe(mutate), ('ABSTAIN', 'FIXTURE', 'CONFLICTING_FIXTURE_PHASE'))

    async def test_europe_playoff_of_the_same_pair_on_another_day_is_not_this_fixture(self):
        def mutate(rows):
            copy = deepcopy(rows[0])
            copy.update(identifier=rows[9]['identifier'], gameCode=rows[9]['gameCode'], phaseType={'code': 'PO'},
                        utcDate='2026-11-13T20:00:00Z')
            rows[9] = copy
        self.assertEqual(await self.europe(mutate), self.READY)

    async def test_europe_unknown_or_wrong_competition_phase_still_fails_closed(self):
        self.assertEqual(await self.europe(lambda rows: rows[9].update(phaseType={'code': 'XX'})),
                         ('ABSTAIN', 'FIXTURE', 'unknown_euroleague_season_phase'))
        self.assertEqual(await self.europe(lambda rows: rows[9].update(phaseType={'code': '8F'})),      # EuroCup code in EuroLeague
                         ('ABSTAIN', 'FIXTURE', 'unknown_euroleague_season_phase'))
