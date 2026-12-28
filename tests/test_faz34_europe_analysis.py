"""Faz 3.4: the digest-scoped Europe analysis path parses the season document with the regular-season filter."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import verified_analysis
from identity_guarded_ledger import IdentityGuardedLiveAnalysisLedger
from tests.test_season_archive_audit import NOW
from tests.test_universal_analysis import fetcher, response


def with_phase(row, phase, league='EUROLEAGUE'):
    base = fetcher(league)

    def fetch(provider, url):
        r = base(provider, url)
        if provider == 'EUROLEAGUE_LIVE' and '/games' in url:
            doc = deepcopy(r['document'])
            doc['data'][row]['phaseType'] = {'code': phase}
            return response(provider, url, doc)
        return r
    return fetch


class EuropeAnalysisTests(IsolatedAsyncioTestCase):
    def setUp(self):
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'live.sqlite'

    async def analyze(self, fetch, league='EUROLEAGUE'):
        service = verified_analysis.VerifiedAnalyzeService(IdentityGuardedLiveAnalysisLedger(self.path), fetch)
        service._iddaa_bulletin = None                                      # no network: market evidence stays empty
        histories = []
        real = verified_analysis.project_scores

        def spy(history, *args, **kwargs):
            histories.append([g['provider_fixture_ids'] for g in history])
            return real(history, *args, **kwargs)
        with patch.object(verified_analysis, 'project_scores', spy):
            out = await service.analyze(league, '2026-11-11', 'Paris Basketball', 'Fenerbahçe Beko')
        return out, histories

    async def test_completed_playoff_game_of_another_pair_is_set_aside_not_used_as_history(self):
        out, histories = await self.analyze(with_phase(9, 'PO'))              # E2026_10, a completed game of another pair
        self.assertEqual(out['status'], 'ANALYSIS_OK', out.get('html'))
        ids = [str(i) for h in histories for game in h for i in game]
        self.assertTrue(histories and ids)
        self.assertFalse([i for i in ids if 'E2026_10' in i])
        plain, plain_histories = await self.analyze_fresh(fetcher())
        self.assertEqual(plain['status'], 'ANALYSIS_OK', plain.get('html'))
        self.assertTrue([i for h in plain_histories for g in h for i in g if 'E2026_10' in str(i)])   # present when RS

    async def analyze_fresh(self, fetch):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'live.sqlite'
        return await self.analyze(fetch)

    async def test_playoff_target_is_a_coded_abstain_without_a_record(self):
        out, histories = await self.analyze(with_phase(0, 'PO'))
        self.assertEqual(out['status'], 'ABSTAIN')
        self.assertEqual((out['preflight']['stage'], out['preflight']['reason']), ('FIXTURE', 'NON_REGULAR_SEASON_FIXTURE'))
        self.assertEqual(histories, [])

    async def test_unknown_phase_still_stops(self):
        out, histories = await self.analyze(with_phase(9, 'XX'))
        self.assertEqual(out['status'], 'ABSTAIN')
        self.assertEqual(out['preflight']['reason'], 'unknown_euroleague_season_phase')
        self.assertEqual(histories, [])

