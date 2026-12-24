"""/arsiv_envanteri EUROLEAGUE|EUROCUP dogrula: read-only per-record check of pinned exclusions."""
import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

import hybrid_engine.archive_inventory as inv
from core.team_identity import digest
from hybrid_engine import report_exclusions as rx
from hybrid_engine.runtime_reports import RuntimeLedgerReports
from tests.test_europe_result_writer import commit_snapshot, completed, europe_bundle, europe_document
from tests.test_handoff_hardening import receipt
from tests.test_season_archive_audit import NOW


def empty_source_result(path, fixture, **override):
    """Store a result row with an empty native source, as the old writer did."""
    actual = [sum(fixture['periods'][s][:4]) for s in ('home', 'away')]
    r = dict(record_type='VERIFIED_FINAL_RESULT', league='EUROLEAGUE', fixture_id=fixture['canonical_id'],
             scope='REGULATION_ONLY', actual=actual, final_with_ot=fixture['final_scores'], periods=fixture['periods'],
             source_catalog_sha256='0' * 64, observed_at_utc=NOW - 2, ingested_at_utc=NOW - 1,
             source_fixture=[], source_fixture_sha256=digest([]))
    r.update(override)
    with sqlite3.connect(path) as db:
        db.execute('INSERT INTO verified_analysis_results VALUES(?,?,?,?,?)',
                   ('EUROLEAGUE', r['fixture_id'], 'REGULATION_ONLY', json.dumps(r, sort_keys=True), digest(r)))


def verify_listing(text):
    lines = text.splitlines()
    rows = [l for l in lines if l[:1].isdigit() and '/' in l.split(' ', 1)[0]]
    total_line = next(l for l in lines if l.startswith('TOPLAM: '))
    total, summary = int(total_line.split()[1]), total_line.rsplit(' ', 1)[1]
    width = max(2, len(str(total)))
    numbering = [l.split(' ', 1)[0] for l in rows] == [f"{i:0{width}d}/{total:0{width}d}" for i in range(1, total + 1)]
    return numbering and hashlib.sha256('\n'.join(rows).encode()).hexdigest() == summary


class Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'europe.sqlite'
        self.document = europe_document('unrelated-id', with_id=True)
        bundle = europe_bundle(self.document)
        self.ok, self.bad, self.wrong = (completed(bundle, i) for i in ('E2026_2', 'E2026_3', 'E2026_6'))
        for f in (self.ok, self.bad):
            commit_snapshot(self.path, f)
        commit_snapshot(self.path, self.wrong, home=dict(provider_id='WRONG_CLUB'))
        missing = dict(self.ok, canonical_id='f' * 64)                    # a match the official catalog does not have
        commit_snapshot(self.path, missing)
        empty_source_result(self.path, self.ok)
        empty_source_result(self.path, self.bad, actual=[1, 2])
        empty_source_result(self.path, self.wrong)
        empty_source_result(self.path, missing)
        self.reader = RuntimeLedgerReports(self.path)
        self.calls = []
        clock = patch('time.time', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)
        # Pin the four excluded records exactly as production does: from the /arsiv_envanteri ... tam listing.
        for name, value in (('_LISTS', ()), ('EXPECTED_COUNTS', {}), ('EXPECTED_TOTAL', 0)):
            p = patch.object(rx, name, value)
            p.start()
            self.addCleanup(p.stop)
        text = inv.render_full_ids(inv.inventory(self.reader, 'EUROLEAGUE', now=NOW))
        rows = tuple(l for l in text.splitlines() if l[:1].isdigit())
        self.assertEqual(len(rows), 4)
        lists = (('EUROLEAGUE', rows, hashlib.sha256('\n'.join(rows).encode()).hexdigest()),)
        for name, value in (('_LISTS', lists), ('EXPECTED_COUNTS', {'EUROLEAGUE': 4}), ('EXPECTED_TOTAL', 4)):
            p = patch.object(rx, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, provider, url):
        self.calls.append(url)
        return receipt(self.document, url, provider='EUROLEAGUE_LIVE')

    def classes(self, report):
        return {it['fixture']: (it['cls'], it['reason']) for it in report['items']}


class VerificationTests(Base):
    def test_each_record_is_classified_with_its_evidence(self):
        report = inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual(self.classes(report), {
            self.ok['canonical_id']: ('ONARIMA_UYGUN', 'ALL_MATCH'),
            self.bad['canonical_id']: ('ÇELİŞKİLİ', 'SCORE_DIFFERS:actual'),
            self.wrong['canonical_id']: ('ÇELİŞKİLİ', 'IDENTITY_DIFFERS:home_team_id'),
            'f' * 64: ('KANIT_YETERSİZ', 'FIXTURE_NOT_IN_OFFICIAL_CATALOG')})
        self.assertEqual(len(self.calls), 1)                               # one season catalog for all records
        text = inv.render_verification(report)
        self.assertIn('ONARIMA_UYGUN: 1 | ÇELİŞKİLİ: 2 | KANIT_YETERSİZ: 1', text)
        self.assertTrue(verify_listing(text))
        self.assertIn('hiçbir kayıt yazılmadı, onarılmadı veya silinmedi', text)

    def forge(self, key_line_fields):
        """Add one hand-made line to the pinned list (renumbered, fresh summary)."""
        rows = list(rx._LISTS[0][1]) + [' '.join(['00/00', *key_line_fields, rx.CODE])]
        n = len(rows)
        rows = tuple(f"{i:02d}/{n:02d} " + r.split(' ', 1)[1] for i, r in enumerate(rows, 1))
        return patch.multiple(rx, _LISTS=(('EUROLEAGUE', rows, hashlib.sha256('\n'.join(rows).encode()).hexdigest()),),
                              EXPECTED_COUNTS={'EUROLEAGUE': n}, EXPECTED_TOTAL=n)

    def insert_forecast(self, model, receipt_sha=None, with_receipt=True):
        """A valid forecast for the 'ok' match under another model; optional / mismatched receipt."""
        from tests.test_release_integration import live_payload
        start = self.ok['start_ts_utc']
        p = live_payload(start)
        p.update(league='EUROLEAGUE', season='2026/2027', fixture_id=self.ok['canonical_id'], scope='REGULATION_ONLY',
                 model_digest=model, model_version='SYNTHETIC_ONLY', provider_fixture_ids=list(self.ok['provider_fixture_ids']),
                 fixture_start_utc=start, created_at_utc=start - 100, cutoff_utc=start - 100,
                 input_clocks=[dict(observed_at_utc=start - 102, ingested_at_utc=start - 101)])
        p['home'], p['away'] = dict(provider_id=self.ok['home_team_id']), dict(provider_id=self.ok['away_team_id'])
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT INTO live_analysis_snapshots VALUES(?,?,?,?,?,?)',
                       ('EUROLEAGUE', p['fixture_id'], model, start - 100, json.dumps(p, sort_keys=True), digest(p)))
            if with_receipt:
                db.execute('INSERT INTO live_analysis_commit_receipts VALUES(?,?,?,?,?)',
                           ('EUROLEAGUE', p['fixture_id'], model, receipt_sha or digest(p), start - 99))
            result_sha = db.execute("SELECT sha256 FROM verified_analysis_results WHERE fixture_id=?",
                                    (p['fixture_id'],)).fetchone()[0]
        return ['EUROLEAGUE', p['fixture_id'], model, digest(p), result_sha]

    def test_forecast_must_pass_the_readers_acceptance_chain(self):
        cases = (('c' * 64, dict(receipt_sha='0' * 64), 'FORECAST_REJECTED:REPORT_COMMIT_PROOF_CONFLICT'),
                 ('d' * 64, dict(with_receipt=False), 'NO_COMMIT_RECEIPT'))
        for model, kwargs, reason in cases:
            with self.subTest(reason=reason):
                fields = self.insert_forecast(model, **kwargs)
                with self.forge(fields):
                    report = inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
                self.assertEqual([(it['cls'], it['reason']) for it in report['items'] if it['model'] == model],
                                 [('KANIT_YETERSİZ', reason)])

    def test_reader_must_reject_the_result_with_exactly_the_listed_code(self):
        fixture = completed(europe_bundle(self.document), 'E2026_10')
        commit_snapshot(self.path, fixture)
        empty_source_result(self.path, fixture)
        with sqlite3.connect(self.path) as db:                               # stored seal no longer matches the payload
            db.execute('DROP TRIGGER IF EXISTS analysis_result_no_update')
            db.execute("UPDATE verified_analysis_results SET sha256=? WHERE fixture_id=?", ('9' * 64, fixture['canonical_id']))
            forecast_sha = db.execute("SELECT sha256 FROM live_analysis_snapshots WHERE fixture_id=?",
                                      (fixture['canonical_id'],)).fetchone()[0]
        with self.forge(['EUROLEAGUE', fixture['canonical_id'], '0' * 64, forecast_sha, '9' * 64]):
            report = inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual(self.classes(report)[fixture['canonical_id']],
                         ('KANIT_YETERSİZ', 'RESULT_REJECTED:REPORT_RESULT_PIN_OR_SCOPE'))

    def test_official_replay_must_reproduce_the_match(self):
        with patch('hybrid_engine.europe_result_writer._replay_matches', return_value=False):
            report = inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual(self.classes(report)[self.ok['canonical_id']], ('ÇELİŞKİLİ', 'OFFICIAL_REPLAY_DIFFERS'))

    def test_nothing_is_written(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest(), self.path.stat().st_mtime_ns
        opened, real = [], sqlite3.connect
        with patch('sqlite3.connect', lambda target, *a, **k: opened.append(target) or real(target, *a, **k)):
            inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual((hashlib.sha256(self.path.read_bytes()).hexdigest(), self.path.stat().st_mtime_ns), before)
        self.assertTrue(opened and all(str(t).endswith('?mode=ro') for t in opened))

    def test_unavailable_source_proves_nothing(self):
        report = inv.verify_exclusions(self.reader, 'EUROLEAGUE',
                                       fetcher=lambda p, u: dict(status='HTTP_ERROR', provider=p, source_url=u))
        self.assertEqual({c for c, _ in self.classes(report).values()}, {'KANIT_YETERSİZ'})
        self.assertEqual({r for _, r in self.classes(report).values()}, {'SOURCE_HTTP_ERROR'})

    def test_listed_record_missing_from_archive(self):
        extra = rx._LISTS[0][1][0].replace(rx._LISTS[0][1][0].split()[3], 'e' * 64)
        rows = list(rx._LISTS[0][1]) + [extra]
        rows = tuple(f"{i:02d}/05 " + r.split(' ', 1)[1] for i, r in enumerate(rows, 1))
        with patch.object(rx, '_LISTS', (('EUROLEAGUE', rows, hashlib.sha256('\n'.join(rows).encode()).hexdigest()),)), \
                patch.object(rx, 'EXPECTED_COUNTS', {'EUROLEAGUE': 5}), patch.object(rx, 'EXPECTED_TOTAL', 5):
            report = inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertIn(('KANIT_YETERSİZ', 'LISTED_RECORD_NOT_IN_ARCHIVE'),
                      [(it['cls'], it['reason']) for it in report['items'] if it['model'] == 'e' * 64])

    def test_fail_closed(self):
        with self.assertRaisesRegex(ValueError, '^VERIFY_LEAGUE_UNSUPPORTED$'):
            inv.verify_exclusions(self.reader, 'NBA', fetcher=self.fetch)
        with self.assertRaisesRegex(ValueError, '^INVENTORY_READER_UNSUPPORTED$'):
            inv.verify_exclusions(object(), 'EUROLEAGUE', fetcher=self.fetch)
        missing = inv.verify_exclusions(RuntimeLedgerReports(self.path.parent / 'none.sqlite'), 'EUROLEAGUE')
        self.assertEqual(missing['status'], 'ARCHIVE_UNAVAILABLE')
        self.assertIn('karşılaştırma yapılmadı', inv.render_verification(missing))
        with patch.object(rx, '_LISTS', (('EUROLEAGUE', rx._LISTS[0][1], '0' * 64),)), \
                self.assertRaisesRegex(ValueError, '^REPORT_EXCLUSION_LIST_INVALID$'):
            inv.verify_exclusions(self.reader, 'EUROLEAGUE', fetcher=self.fetch)
        self.assertEqual(self.calls, [])


class CommandTests(Base):
    def run_command(self, args, user_id=42):
        reply = AsyncMock()
        update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply),
                                 effective_user=SimpleNamespace(id=user_id))
        context = SimpleNamespace(args=args, application=SimpleNamespace(bot_data=dict(accuracy_reports=self.reader)))
        real = inv.verify_exclusions
        with patch.dict('os.environ', {'ZEYNAL_RESULT_SETTLEMENT_USER_IDS': '42'}), \
                patch.object(inv, 'verify_exclusions', lambda r, lg: real(r, lg, fetcher=self.fetch)):
            asyncio.run(inv.telegram_command(update, context))
        return '\n'.join(c.args[0] for c in reply.await_args_list)

    def test_dogrula_option(self):
        for option in ('dogrula', 'doğrula'):
            with self.subTest(option=option):
                text = self.run_command(['EUROLEAGUE', option])
                self.assertIn('ZEYNAL | HARİÇ TUTULAN KAYIT DOĞRULAMASI | EUROLEAGUE | salt okunur', text)
                self.assertTrue(verify_listing(text))
        self.assertEqual(self.run_command(['EUROLEAGUE', 'dogrula'], user_id=7), '/arsiv_envanteri için yetkiniz yok.')
        self.assertFalse(inv._RUNNING.locked())
