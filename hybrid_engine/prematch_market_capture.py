"""Bounded staging capture of native full-game NBA decision evidence."""
import asyncio
from threading import Event
import time

from hybrid_engine.assessment_selection import AssessmentSelection
from hybrid_engine.decision_layer import RuleEvidence
from hybrid_engine.isolated_execution import optional_source_thread
from hybrid_engine.player_inputs import load_snapshot
from hybrid_engine.provider_bridge import nba_provider_panel
from hybrid_engine.rotation_cycle import eligible
from hybrid_engine.runtime_reports import RuntimeLedgerReports, REPORT_ERRORS
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

INTERVAL = 300
MAX_LEAD = 1800


def status_text(status):
    return {
        'WAITING':'İlk kontrol bekleniyor.',
        'NO_ODDS_KEY':'The Odds API anahtarı yüklü değil.',
        'INVALID_SETTLEMENT_RULES':'Ödeme kuralı arşivi doğrulanamadı.',
        'NO_NBA_FULL_GAME_SETTLEMENT_RULES':'NBA ML veya tam maç Alt/Üst için geçerli ödeme kuralı yok.',
        'NBA_ARCHIVE_UNAVAILABLE':'NBA tahmin arşivi doğrulanamadı.',
        'NO_CURRENT_MARKET_MODEL':'Uygun güncel skor ve simülasyon kaydı bulunamadı.',
        'NO_VERIFIED_OVERTIME_PATHS':'Geçerli kurallar uzatma yolları gerektiriyor.',
        'WINDOW_CLOSED':'Model veya maç önü kayıt süresi doldu.',
        'NO_NATIVE_PRICES':'Geçerli kaynak fiyatı alınamadı.',
        'ARCHIVED_PREMATCH_CONTRACT':'Maç önü karar ve ödeme kanıtı arşivlendi.',
        'NO_VERIFIED_CONTRACT_ARCHIVED':'Fiyat, model ve ödeme kapsamı birlikte doğrulanamadı.',
        'NO_ELIGIBLE_PENDING_FIXTURE':'Sırada uygun maç yok.',
        'CAPTURE_READ_OR_VALIDATION_FAILED':'Maç önü kayıt denetimi tamamlanamadı.',
    }[status]


class PrematchMarketCapture:
    def __init__(self, root, service, bridge, *, rotation_enabled):
        self.root = root
        self.service = service
        self.bridge = bridge
        self.rotation_enabled = rotation_enabled
        self.attempts = {}
        self.completed = set()
        self.status = 'WAITING'

    def _selection(self, snapshot, rules, now):
        from hybrid_engine.fixture_rotation_input import SOURCE
        from hybrid_engine.rotation_joint import RotationMarketPaths
        from hybrid_engine.rotation_premium import lookup, replay_paths, replay_full_with_overtime

        needs_overtime = all(rule['include_overtime'] for rule in rules)
        rotation_selection = None
        if self.rotation_enabled:
            try:
                folder = self.root/'player-shadow'
                rotation = lookup(folder, self.service.ledger.path, snapshot, now)
                if rotation is not None and rotation[3].get('rotation_source') == SOURCE:
                    paths = replay_paths(folder, rotation)
                    scores = None
                    if any(rule['include_overtime'] for rule in rules):
                        try:
                            scores = replay_full_with_overtime(rotation, snapshot, paths)
                        except REPORT_ERRORS:
                            pass
                    rotation_selection = (rotation, None, RotationMarketPaths(paths, scores),
                                          rotation[3]['rotation_valid_until_utc'])
                    if scores is not None or not needs_overtime:
                        return rotation_selection
            except REPORT_ERRORS:
                pass  # A failed optional rotation read must not suppress the team model.

        reader = self.bridge.assessments
        if reader is None:
            return rotation_selection
        record = reader.latest(snapshot)
        reference = AssessmentSelection(record).reference
        if reference is None:
            return rotation_selection
        bound = reader.bound_market_context(snapshot, reference)
        if bound is None:
            return rotation_selection
        from hybrid_engine.current_assessment import POLICY
        expires = min(record['prediction_generated_at_utc'] + POLICY['candidate_freshness_seconds'],
                      record['parameter_fit_cutoff_utc'] + POLICY['maximum_model_age_seconds'])
        return None, reference, bound, expires

    def tick(self, cancel):
        now = int(time.time())
        if self.bridge.access.configuration()['THE_ODDS_API'] == 'KEY_NOT_AVAILABLE_IN_TEST_PROCESS':
            return 'NO_ODDS_KEY'
        try:
            rules = [r.payload for key,r in self.bridge.rule_book.rules(now).items()
                     if key[1:3] == ('NBA','FULL') and key[3] in ('WINNER','TOTAL') and isinstance(r,RuleEvidence)]
        except REPORT_ERRORS:
            return 'INVALID_SETTLEMENT_RULES'
        if not rules:
            return 'NO_NBA_FULL_GAME_SETTLEMENT_RULES'
        ledger = self.service.ledger.path
        report = RuntimeLedgerReports(ledger).read('NBA', summarize=False)
        if report['status'] != 'VERIFIED_LIVE_REPORT':
            return 'NBA_ARCHIVE_UNAVAILABLE'
        rows = [r for r in eligible(report['forecasts'],now,minimum_lead=PREMATCH_MINIMUM_LEAD_SECONDS+60)
                if r['fixture_start_utc'] <= now+MAX_LEAD]
        active = {r['fixture_id'] for r in rows}
        self.completed.intersection_update(active)
        self.attempts = {k:v for k,v in self.attempts.items() if k in active}
        for row in sorted(rows, key=lambda r:(self.attempts.get(r['fixture_id'],-1),r['fixture_start_utc'],r['fixture_id'])):
            fixture = row['fixture_id']
            if fixture in self.completed or now-self.attempts.get(fixture, -INTERVAL) < INTERVAL:
                continue
            self.attempts[fixture] = now
            snapshot = load_snapshot(ledger, fixture, verified_row=row)
            selected = self._selection(snapshot, rules, now)
            if selected is None:
                return 'NO_CURRENT_MARKET_MODEL'
            rotation, reference, model, expires = selected
            has_overtime = model.full_scores is not None if rotation else model[1].overtime is not None
            if not has_overtime and all(rule['include_overtime'] for rule in rules):
                return 'NO_VERIFIED_OVERTIME_PATHS'
            deadline = min(expires, snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS)
            if cancel.is_set() or time.time()>=deadline:
                return 'WINDOW_CLOSED'
            source = self.bridge.collect(snapshot, directions_only=True, prematch_deadline=deadline)
            if cancel.is_set() or time.time()>=deadline:
                return 'WINDOW_CLOSED'
            native = source.get('providers',{}).get('THE_ODDS_API',{})
            if not native.get('observations'):
                return 'NO_NATIVE_PRICES'
            if rotation:
                from hybrid_engine.rotation_direction_evidence import capture
                native_pins = (native['discovery_source_pin'], native['source_pin'])
                status = capture(self.root/'player-shadow', rotation, snapshot, self.bridge,
                                 native_pins=native_pins, require_verified=True, distribution=model)
                archived = status in ('CAPTURED_DIRECTION_OBSERVATION','ALREADY_RECORDED')
            else:
                review = nba_provider_panel(snapshot, self.service, self.bridge, structured=True, source_report=source,
                    cancel=cancel, assessment_reference=reference, require_contract=True, prepared_assessment=model,
                    prematch_deadline=deadline)
                archived = review['market_review_status']=='REVIEW_ARCHIVED'
            if archived and time.time()<deadline:
                self.completed.add(fixture)
                return 'ARCHIVED_PREMATCH_CONTRACT'
            return 'NO_VERIFIED_CONTRACT_ARCHIVED'
        return 'NO_ELIGIBLE_PENDING_FIXTURE'

    async def run(self):
        while True:
            cancel = Event()
            try:
                self.status = await optional_source_thread(self.tick, cancel)
            except REPORT_ERRORS:
                self.status = 'CAPTURE_READ_OR_VALIDATION_FAILED'
            finally:
                cancel.set()
            await asyncio.sleep(INTERVAL)
