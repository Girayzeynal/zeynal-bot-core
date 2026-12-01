"""Bounded staging capture of native full-game decision evidence for three leagues."""
import asyncio
from collections import defaultdict
from threading import Event
import time

from hybrid_engine.assessment_selection import AssessmentSelection
from hybrid_engine.decision_layer import RuleEvidence
from hybrid_engine.isolated_execution import optional_source_thread
from hybrid_engine.player_inputs import load_snapshot
from hybrid_engine.provider_bridge import native_market_panel
from hybrid_engine.rotation_cycle import eligible
from hybrid_engine.runtime_reports import RuntimeLedgerReports, REPORT_ERRORS
from hybrid_engine.time_policy import PREMATCH_MINIMUM_LEAD_SECONDS

INTERVAL = 300
MAX_LEAD = 1800
MAX_PREFLIGHT_ATTEMPTS = 8


def status_text(status):
    return {
        'WAITING':'İlk kontrol bekleniyor.',
        'NO_ODDS_KEY':'The Odds API anahtarı yüklü değil.',
        'INVALID_SETTLEMENT_RULES':'Ödeme kuralı arşivi doğrulanamadı.',
        'NO_FULL_GAME_SETTLEMENT_RULES':'ML veya tam maç Alt/Üst için geçerli ödeme kuralı yok.',
        'NBA_ARCHIVE_UNAVAILABLE':'NBA tahmin arşivi doğrulanamadı.',
        'EUROPE_ARCHIVE_UNAVAILABLE':'Avrupa ilk tahmin arşivi doğrulanamadı.',
        'NO_CURRENT_MARKET_MODEL':'Uygun güncel skor ve simülasyon kaydı bulunamadı.',
        'NO_VERIFIED_OVERTIME_PATHS':'Geçerli kurallar uzatma yolları gerektiriyor.',
        'WINDOW_CLOSED':'Model veya maç önü kayıt süresi doldu.',
        'NO_NATIVE_PRICES':'Geçerli kaynak fiyatı alınamadı.',
        'LEAGUE_NOT_AVAILABLE_FROM_PROVIDER':'Lig, sağlayıcının etkin kataloğunda bulunamadı.',
        'EXACT_FIXTURE_MATCH_REQUIRED':'Sağlayıcı maçı resmî fikstürle eşleştiremedi.',
        'ODDS_ESTIMATED_CREDIT_BUDGET':'Sorgu yerel kredi sınırına takıldı.',
        'PROVIDER_QUOTA_EXHAUSTED':'Sağlayıcı kotası doldu.',
        'LOCAL_EVIDENCE_STORAGE_FULL':'Yerel fiyat kanıtı deposu doldu.',
        'ARCHIVED_PREMATCH_CONTRACT':'Maç önü karar ve ödeme kanıtı arşivlendi.',
        'PARTIAL_PREMATCH_CONTRACT':'Bazı piyasa kararları arşivlendi. Kalan ML veya Alt/Üst kapsamı sırada.',
        'NO_VERIFIED_CONTRACT_ARCHIVED':'Fiyat, model ve ödeme kapsamı birlikte doğrulanamadı.',
        'NO_ELIGIBLE_PENDING_FIXTURE':'Sırada uygun maç yok.',
        'CAPTURE_READ_OR_VALIDATION_FAILED':'Maç önü kayıt denetimi tamamlanamadı.',
    }[status]


class PrematchMarketCapture:
    def __init__(self, root, service, bridge, *, rotation_enabled, europe_review=None):
        self.root = root
        self.service = service
        self.bridge = bridge
        self.rotation_enabled = rotation_enabled
        self.europe_review = europe_review
        self.leagues = ('NBA',*europe_review.services) if europe_review else ('NBA',)
        self.attempts = {}
        self.coverage = defaultdict(set)
        self.status = 'WAITING'
        self.league_status = dict.fromkeys(self.leagues,'WAITING')

    def _selection(self, snapshot, rules, now):
        from hybrid_engine.fixture_rotation_input import SOURCE
        from hybrid_engine.rotation_joint import RotationMarketPaths
        from hybrid_engine.rotation_premium import lookup, replay_paths, replay_full_with_overtime

        needs_overtime = all(rule['include_overtime'] for rule in rules)
        rotation_selection = None
        if snapshot['league']=='NBA' and self.rotation_enabled:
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

    def _targets(self, now, rules):
        """A League archive failure cannot block either of the other two leagues."""
        earliest=now+PREMATCH_MINIMUM_LEAD_SECONDS+60
        latest=now+MAX_LEAD
        targets=[]
        for league in self.leagues:
            if league not in rules:
                self.league_status[league]='NO_FULL_GAME_SETTLEMENT_RULES'
                continue
            try:
                if league=='NBA':
                    report=RuntimeLedgerReports(self.service.ledger.path).read('NBA',summarize=False)
                    if report['status']!='VERIFIED_LIVE_REPORT':raise ValueError('NBA_ARCHIVE_UNAVAILABLE')
                    rows=[r for r in eligible(report['forecasts'],now,minimum_lead=earliest-now)
                          if r['fixture_start_utc']<=latest]
                else:
                    rows=self.europe_review.pending_market_targets(league,earliest,latest)
                if not rows:self.league_status[league]='NO_ELIGIBLE_PENDING_FIXTURE'
                targets.extend(rows)
            except REPORT_ERRORS:
                self.league_status[league]='NBA_ARCHIVE_UNAVAILABLE' if league=='NBA' else 'EUROPE_ARCHIVE_UNAVAILABLE'
        return targets

    def _capture(self, row, rules, now, cancel):
        league=row['league'];europe=league!='NBA'
        if europe:
            snapshot=self.europe_review.scheduled_market_context(row)
        else:
            snapshot=load_snapshot(self.service.ledger.path,row['fixture_id'],verified_row=row)
        selected=self._selection(snapshot,rules,now)
        if selected is None:return 'NO_CURRENT_MARKET_MODEL'
        rotation,reference,model,expires=selected
        has_overtime=model.full_scores is not None if rotation else model[1].overtime is not None
        if not has_overtime and all(rule['include_overtime'] for rule in rules):
            return 'NO_VERIFIED_OVERTIME_PATHS'
        deadline=min(expires,snapshot['fixture_start_utc']-PREMATCH_MINIMUM_LEAD_SECONDS)
        if cancel.is_set() or time.time()>=deadline:return 'WINDOW_CLOSED'
        if europe:
            snapshot=self.europe_review.scheduled_market_identity(snapshot)
            if cancel.is_set() or time.time()>=deadline:return 'WINDOW_CLOSED'
        source=self.bridge.collect(snapshot,directions_only=True,prematch_deadline=deadline)
        if cancel.is_set() or time.time()>=deadline:return 'WINDOW_CLOSED'
        native=source.get('providers',{}).get('THE_ODDS_API',{})
        if not native.get('observations'):
            blocker=native.get('status') or source.get('status')
            return blocker if blocker in ('LEAGUE_NOT_AVAILABLE_FROM_PROVIDER','EXACT_FIXTURE_MATCH_REQUIRED',
                'ODDS_ESTIMATED_CREDIT_BUDGET','PROVIDER_QUOTA_EXHAUSTED','LOCAL_EVIDENCE_STORAGE_FULL') else 'NO_NATIVE_PRICES'
        scopes=set()
        if rotation:
            from hybrid_engine.rotation_direction_evidence import capture
            native_pins=(native['discovery_source_pin'],native['source_pin'])
            status=capture(self.root/'player-shadow',rotation,snapshot,self.bridge,
                           native_pins=native_pins,require_verified=True,distribution=model,
                           accepted_scopes=scopes)
            archived=status in ('CAPTURED_DIRECTION_OBSERVATION','ALREADY_RECORDED')
        else:
            review=native_market_panel(snapshot,self.service,self.bridge,structured=True,source_report=source,
                cancel=cancel,assessment_reference=reference,require_contract=True,prepared_assessment=model,
                prematch_deadline=deadline,archive_directory=self.europe_review.root/'market' if europe else None)
            archived=review['market_review_status']=='REVIEW_ARCHIVED'
            scopes.update(review.get('market_contract_scopes',()))
        if archived and scopes and time.time()<deadline:
            self.coverage[(league,row['fixture_id'])].update(scopes)
            return 'ARCHIVED_PREMATCH_CONTRACT'
        return 'NO_VERIFIED_CONTRACT_ARCHIVED'

    def tick(self, cancel):
        now = int(time.time())
        if self.bridge.access.configuration()['THE_ODDS_API'] == 'KEY_NOT_AVAILABLE_IN_TEST_PROCESS':
            self.league_status=dict.fromkeys(self.leagues,'NO_ODDS_KEY')
            return 'NO_ODDS_KEY'
        rules=defaultdict(list)
        expected=defaultdict(set)
        try:
            refresh=getattr(self.bridge.rule_book,'refresh',None)
            if callable(refresh):refresh()
            now=int(time.time())
            for (book,league,period,market),rule in self.bridge.rule_book.rules(now).items():
                if league in self.leagues and period=='FULL' and market in ('WINNER','TOTAL') and isinstance(rule,RuleEvidence):
                    rules[league].append(rule.payload)
                    expected[league].add((book,market))
        except REPORT_ERRORS:
            self.league_status=dict.fromkeys(self.leagues,'INVALID_SETTLEMENT_RULES')
            return 'INVALID_SETTLEMENT_RULES'
        if not rules:
            self.league_status=dict.fromkeys(self.leagues,'NO_FULL_GAME_SETTLEMENT_RULES')
            return 'NO_FULL_GAME_SETTLEMENT_RULES'
        rows=self._targets(now,rules)
        def key(row):return row['league'],row['fixture_id']
        active={key(r) for r in rows}
        self.attempts = {k:v for k,v in self.attempts.items() if k in active}
        self.coverage = defaultdict(set,{k:v for k,v in self.coverage.items() if k in active})
        preflight_attempts = 0
        status = 'NO_ELIGIBLE_PENDING_FIXTURE'
        for row in sorted(rows, key=lambda r:(self.attempts.get(key(r),-1),r['fixture_start_utc'],key(r))):
            if cancel.is_set():return 'WINDOW_CLOSED'
            fixture=key(row);league=fixture[0]
            if expected[league] <= self.coverage.get(fixture,set()) or now-self.attempts.get(fixture,-INTERVAL)<INTERVAL:
                continue
            self.attempts[fixture]=now
            try:status=self._capture(row,rules[league],now,cancel)
            except REPORT_ERRORS:status='CAPTURE_READ_OR_VALIDATION_FAILED'
            if status=='ARCHIVED_PREMATCH_CONTRACT' and not expected[league] <= self.coverage[fixture]:
                status='PARTIAL_PREMATCH_CONTRACT'
            self.league_status[league]=status
            if status in ('NO_CURRENT_MARKET_MODEL','NO_VERIFIED_OVERTIME_PATHS'):
                # These statuses are returned before any provider request.
                # Skip blocked matches within a bounded local scan and retain
                # the one price request budget for an actionable match.
                preflight_attempts += 1
                if preflight_attempts < MAX_PREFLIGHT_ATTEMPTS:
                    continue
            return status
        return status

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
