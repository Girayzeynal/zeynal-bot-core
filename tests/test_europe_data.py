"""Synthetic European provider/source integration; never external Telegram E2E."""
import asyncio
import gzip
import hashlib
import json
from copy import deepcopy
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit,parse_qs
from unittest import IsolatedAsyncioTestCase,TestCase
from unittest.mock import patch,Mock
from core.team_identity import digest
from hybrid_engine.europe_data import EuropeanDataReview,context,article_rows
from hybrid_engine.europe_models import prepare,season_url
from hybrid_engine.europe_live import EuropeanService
from hybrid_engine.europe_premium_ui import projection
from hybrid_engine.provider_access import ProviderAccess
from hybrid_engine.provider_bridge import ProviderBridge,SPORTS
from hybrid_engine.europe_source_probe import fetch,_COOLDOWN
from tests.test_europe_integration import Source
from tests.test_season_archive_audit import NOW


class EuropeanOfficialRotationEvidenceTests(TestCase):
    def test_native_cup_minutes_and_league_overtime_keep_distinct_denominators(self):
        from historical_research import historical_rows
        from hybrid_engine.europe_models import catalog
        from hybrid_engine.europe_rotation_history import rotation_history

        packet = Path(__file__).resolve().parents[1] / 'docs/evidence/europe-native-rotation-20261130.json.gz'
        with gzip.open(packet, 'rt', encoding='utf-8') as source:
            cases = json.load(source)
        for league, native_id, seconds, coach_ids in (
                ('EUROCUP', 'U2026_128', 2400, ('008866', 'AIP')),
                ('EUROLEAGUE', 'E2026_129', 2700, ('007973', '008017'))):
            with self.subTest(league=league):
                envelope = cases[league]
                self.assertEqual(digest(envelope['payload']), envelope['sha256'])
                native = envelope['payload']['catalog']
                box = envelope['payload']['box']
                bundle = catalog(native, league, 2026, max_age=None)
                row, = [versions[0] for versions in historical_rows([(bundle, bundle['sha256'])])
                        if versions and native_id in versions[0]['provider_fixture_ids']]
                at = max(native['ingested_at_utc'], box['ingested_at_utc'])
                context = dict(league=league, season=row['season'], fixture_id='archive-evidence-check',
                    original_forecast_sha256=None, fixture_start_utc=at+1,
                    **{side:dict(provider_id=row[side+'_team_id']) for side in ('home', 'away')})
                report = rotation_history(context, [row], asof_utc=at,
                    read_receipt=lambda url:box if url==box['source_url'] else None)
                for side, coach in zip(('home', 'away'), coach_ids):
                    team = report['teams'][side]
                    if seconds == 2400:
                        game, = team['verified_games']
                        self.assertFalse(team['verified_overtime_games'])
                        self.assertTrue(team['players'])
                    else:
                        game, = team['verified_overtime_games']
                        self.assertFalse(team['verified_games'])
                        self.assertFalse(team['players'])
                    self.assertEqual(game['game_seconds'], seconds)
                    self.assertEqual(game['coach_id'], coach)
                self.assertIsNone(report['coach_effect'])


class EuropeanSourceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.now=NOW;self.timer=patch('time.time',side_effect=lambda:self.now);self.timer.start();self.addCleanup(self.timer.stop)
        self.services={};self.contexts={};self.calls=[];self.available=True;self.offset=0;self.bad_team=False
        for code in ('EUROLEAGUE','EUROCUP'):
            source=Source(code,lambda:self.now);prepare(self.root/'models',code,2026,source('EUROLEAGUE_LIVE',season_url(code,2026)))
            service=EuropeanService(code,self.root/code,self.root/'models',source);self.services[code]=service
            report=await service.analyze(code,'2026-11-11','Paris Basketball','Fenerbahce Beko')
            self.contexts[code]=context(projection(report,code,service=service),code)
        self.now+=30;self.active='EUROLEAGUE'
        self.provider_home_alias=None;self.provider_away_alias=None
        self.access=ProviderAccess({'THE_ODDS_API':'SYNTHETIC_ODDS','API_BASKETBALL':'SYNTHETIC_STATS'},getter=self.getter,clock=lambda:self.now)
        bridge=ProviderBridge(self.access,self.root/'providers',clock=lambda:self.now)
        self.reviewer=EuropeanDataReview(self.services,bridge,self.root/'current',getter=self.news,clock=lambda:self.now)

    def getter(self,provider,url,key,timeout):
        self.calls.append((provider,url));u=urlsplit(url);qs=parse_qs(u.query);c=self.contexts[self.active]
        def iso(at):return datetime.fromtimestamp(at,timezone.utc).isoformat()
        event=dict(id='europe_native',sport_key=SPORTS[self.active],home_team=c['home']['official_name'],
                   away_team=c['away']['official_name'],commence_time=iso(c['fixture_start_utc']+self.offset))
        if self.provider_home_alias:event['home_team']=self.provider_home_alias
        if self.provider_away_alias:event['away_team']=self.provider_away_alias
        if self.bad_team:event['away_team']='Another Team'
        if provider=='THE_ODDS_API':
            if u.path=='/v4/sports/':document=[dict(key=k,active=True,title=k) for k in SPORTS.values()] if self.available else []
            elif u.path.endswith('/events'):document=[event]
            else:
                event['bookmakers']=[dict(key='native_book',title='Native Book',last_update=iso(self.now-1),
                    markets=[dict(key='totals',last_update=iso(self.now-1),outcomes=[
                        dict(name='Over',point=170.5,price=1.91),dict(name='Under',point=170.5,price=1.91)])])]
                document=event
        else:
            season=c['season'].replace('/','-')
            if u.path=='/leagues':data=[dict(id=42,name='Euroleague' if self.active=='EUROLEAGUE' else 'Eurocup',
                seasons=[dict(season=season,start='2026-09-01',end='2027-07-01')])]
            elif u.path=='/games':data=[dict(id=12,date=iso(c['fixture_start_utc']),league=dict(id=42,season=season),
                status=dict(short='NS'),teams={s:dict(id=101+i,name=c[s]['official_name']) for i,s in enumerate(('home','away'))})]
            else:data=dict(team=dict(id=int(qs['team'][0])),league=dict(id=42,season=season))
            document=dict(errors=[],response=data)
        self.assertNotIn(key,url)
        return dict(status='DOCUMENT_RECEIVED',provider=provider,source_url=url,http_status=200,
            observed_at_utc=self.now,ingested_at_utc=self.now,document=document,document_sha256=digest(document))

    def news(self,url,league,deadline):
        return dict(status='SOURCE_HTTP_ERROR',http_status=429,url=url,retry_after_seconds=300)

    def originals(self):
        return {str(p.relative_to(self.root)):p.read_bytes() for code in self.services for p in (self.root/code).rglob('*.json')}

    async def test_both_leagues_fetch_actual_native_shape_quotes_and_replay_original_sample_sha(self):
        for code in self.services:
            self.active=code;before=self.originals()
            r=self.reviewer.review(self.contexts[code],'market')
            self.assertEqual(r['details']['admitted_observations'],1,r['html'])
            self.assertIn('GÜNCEL PİYASA DEĞERLENDİRMESİ',r['html']);self.assertIn('Native Book',r['html'])
            self.assertIn('170.5',r['html']);self.assertIn('NOT_CALIBRATED',r['html'])
            self.assertEqual(r['html'].count('170.5'),1)
            self.assertFalse(r['forecast_changed']);self.assertFalse(r['eligible_for_original_forecast_metrics'])
            self.assertEqual(r['source_context']['current_team_identity']['status'],'OFFICIAL_CURRENT_TEAM_CATALOG_VERIFIED')
            self.assertEqual(before,self.originals())
            self.assertTrue(all('/injuries' not in u for _,u in self.calls))

    async def test_roster_reads_native_history_with_separate_source_clocks_for_both_leagues(self):
        from hybrid_engine.boxes import publish_json, url_for

        boxes = self.root / 'boxes'
        raw = boxes / 'box-receipts'
        raw.mkdir(parents=True)
        self.reviewer.rotation_box_directory = boxes
        self.reviewer.native_roster_getter = Mock(side_effect=TimeoutError)
        self.reviewer.getter = Mock(side_effect=TimeoutError)
        for code, ctx in self.contexts.items():
            owner, forecast = self.reviewer.resolve(ctx)
            cut = owner.registry.read_asset(next(r for r in forecast['assets'] if r['file'].startswith('cut-')))
            team = ctx['home']['provider_id']
            rows = [r for r in cut['history'] if team in (r['home_team_id'], r['away_team_id'])][-3:]
            self.assertEqual(len(rows), 3)
            for row, observed, seconds in zip(rows, (self.now-1, self.now-1, self.now+1),
                                                (1200, 1199, 1200)):
                game = next(g for g in owner.fetcher.raw['data'] if g['identifier'] in row['provider_fixture_ids'])
                document = {}
                for side in ('local', 'road'):
                    score = game[side]['score']; ft = 10 + score % 2; made = (score - 30 - ft) // 2
                    club = row['home_team_id' if side == 'local' else 'away_team_id']
                    document[side] = dict(total=dict(fieldGoalsMade2=made, fieldGoalsAttempted2=made+20,
                        fieldGoalsMade3=10, fieldGoalsAttempted3=25, freeThrowsMade=ft, freeThrowsAttempted=ft+4,
                        offensiveRebounds=10, defensiveRebounds=30, turnovers=12, foulsCommited=18, points=score),
                        coach=dict(code='C-'+club), players=[dict(
                            player=dict(club=dict(code=club), season=dict(code=game['identifier'].split('_')[0]),
                                        person=dict(code=f'{club}-{i}')),
                            stats=dict(timePlayed=seconds, points=0)) for i in range(10)])
                url = url_for(row)
                receipt = owner.fetcher.receipt(url, document)
                receipt.update(observed_at_utc=observed, ingested_at_utc=observed)
                publish_json(raw / (digest(dict(provider='EUROLEAGUE_LIVE', url=url)) + '.json'), receipt)
            before = self.originals()
            result = self.reviewer.review(ctx, 'roster')
            rotation = result['details']['official_rotation_history']
            self.assertEqual(rotation['original_forecast_sha256'],ctx['original_forecast_sha256'])
            self.assertFalse(rotation['forecast_input'])
            self.assertFalse(rotation['availability_verified'])
            self.assertIsNone(rotation['coach_effect'])
            home = rotation['teams']['home']
            self.assertEqual([game['fixture_id'] for game in home['verified_games']], [rows[0]['fixture_id']])
            self.assertEqual(home['players'][0]['mean_seconds_when_played'], 1200)
            self.assertIn('Geçmiş resmî koç kimliği', result['html'])
            self.assertEqual(before,self.originals())

    async def test_unavailable_eurocup_catalog_does_not_call_an_invented_event_endpoint(self):
        self.active='EUROCUP';self.available=False
        r=self.reviewer.review(self.contexts['EUROCUP'],'market')
        state=r['details']['provider_report']['providers']['THE_ODDS_API']['status']
        self.assertEqual(state,'LEAGUE_NOT_AVAILABLE_FROM_PROVIDER')
        self.assertFalse(any('/events' in url for p,url in self.calls if p=='THE_ODDS_API'))
        self.assertEqual(r['details']['admitted_observations'],0)

    async def test_current_price_clock_is_separate_and_repeat_is_cached(self):
        ctx=self.contexts['EUROLEAGUE'];r=self.reviewer.review(ctx,'market');n=len(self.calls)
        self.assertGreater(r['observed_at_utc'],ctx['prediction_generated_at_utc'])
        self.assertEqual(r['details']['quote_valid_until_utc'],min(self.now-1+300,ctx['fixture_start_utc']))
        self.assertGreater(r['details']['quote_valid_until_utc'],r['valid_until_utc'])
        self.assertIn('Temel sorgu: periyot',r['html'])
        self.assertIn('FULL/TOTAL',r['html'])
        self.assertEqual(self.reviewer.review(ctx,'market'),r);self.assertEqual(len(self.calls),n)

    async def test_last_five_minutes_do_not_start_a_manual_market_source_read(self):
        ctx=self.contexts['EUROLEAGUE']
        self.now=ctx['fixture_start_utc']-300
        with patch.object(self.reviewer,'current_identity_context') as identity:
            result=self.reviewer.review(ctx,'market')
        self.assertEqual(result['status'],'PREMATCH_MARKET_WINDOW_CLOSED')
        self.assertFalse(self.calls)
        identity.assert_not_called()

    async def test_scheduled_european_targets_use_first_archives_and_share_native_contract_writer(self):
        from threading import Event
        from types import SimpleNamespace
        from hybrid_engine.assessment_selection import AssessmentReference
        from hybrid_engine.decision_audit import trace_for
        from hybrid_engine.decision_layer import DecisionDistribution,RuleEvidence
        from hybrid_engine.prematch_market_capture import PrematchMarketCapture
        from hybrid_engine.market_direction_results import audit_batch,read_wrapper

        bridge=self.reviewer.bridge
        bridge.assessments=object()
        session=PrematchMarketCapture(self.root,None,bridge,rotation_enabled=False,europe_review=self.reviewer)
        before=self.originals()
        for code in self.services:
            self.active=code
            ctx=self.contexts[code]
            tip=ctx['fixture_start_utc'];self.now=tip-600
            team=next(iter(self.reviewer.pending_market_targets(code,tip-1,tip+1)))
            self.assertEqual(team['snapshot_sha256'],ctx['original_forecast_sha256'])
            self.assertEqual(self.reviewer.scheduled_market_context(team),ctx)
            owner,p=self.reviewer.resolve(ctx)
            replay=self.reviewer.distribution(owner,p,ctx)
            pin='a'*64 if code=='EUROLEAGUE' else 'b'*64
            evaluation=dict(ctx,record_type='CURRENT_RESEARCH_ASSESSMENT_V1',current_assessment_sha256=pin,
                linked_original_snapshot_sha256=ctx['original_forecast_sha256'],parameter_fit_cutoff_utc=self.now)
            distribution=DecisionDistribution(replay.forecast,trace_for(evaluation))
            rule=RuleEvidence(dict(format='EXPLICIT_BOOK_SETTLEMENT_V1',bookmaker_id='native_book',league=code,
                period='FULL',market='TOTAL',include_overtime=False,stake_rule='WHOLE_STAKE_WIN_LOSS_PUSH',
                tie_policy='PUSH',observed_at_utc=self.now-30,ingested_at_utc=self.now-30,
                effective_from_utc=self.now-30,effective_until_utc=None), 'shadow')
            rule=RuleEvidence(rule.payload,digest(rule.payload))
            bridge.rule_book=SimpleNamespace(rules=lambda _: {('native_book',code,'FULL','TOTAL'):rule})
            selection=(None,AssessmentReference('protocol:1',pin),(evaluation,distribution),tip-300)
            with patch.object(session,'_selection',return_value=selection):
                self.assertEqual(session.tick(Event()),'ARCHIVED_PREMATCH_CONTRACT')
            journal=self.root/'current'/'market'
            batches=[(path,read_wrapper(path)['payload']) for path in journal.rglob('review-*.json')]
            path,item=next((path,p) for path,p in batches if p['native_price_context']['league']==code)
            self.assertEqual(item['current_assessment_sha256'],pin)
            self.assertEqual(item['linked_original_snapshot_sha256'],ctx['original_forecast_sha256'])
            self.assertIn('contract_sample_evidence',item)
            self.assertEqual(session.league_status[code],'ARCHIVED_PREMATCH_CONTRACT')
            from hybrid_engine.europe_reports import EuropeanReports
            report=EuropeanReports(self.services[code]).read(code)
            rows,excluded=audit_batch(path,bridge,report['forecasts'],allow_pending=True,
                candidate_lookup=lambda p,e,c:self.assertEqual(p['current_assessment_sha256'],pin))
            self.assertFalse(excluded)
            self.assertEqual([r['outcome'] for r in rows],['PENDING_FINAL'])
        self.assertEqual(before,self.originals())
        self.assertFalse(any(provider=='API_BASKETBALL' for provider,_ in self.calls))

    async def test_market_cache_is_partitioned_by_open_assessment_and_expires_with_quote(self):
        from hybrid_engine.assessment_selection import AssessmentReference
        ctx=self.contexts['EUROLEAGUE']
        first=AssessmentReference('protocol:1','a'*64)
        second=AssessmentReference('protocol:2','b'*64)

        def calculate(_ctx,_owner,_record,*,assessment_reference):
            return assessment_reference.version,dict(
                current_assessment_sha256=assessment_reference.sha256,quote_valid_until_utc=self.now+5)

        with patch.object(self.reviewer,'market',side_effect=calculate) as market:
            a=self.reviewer.review(ctx,'market',assessment_reference=first)
            b=self.reviewer.review(ctx,'market',assessment_reference=second)
            self.assertEqual(self.reviewer.review(ctx,'market',assessment_reference=first),a)
            self.assertEqual(market.call_count,2)
            self.assertNotEqual(a['html'],b['html'])
            self.assertEqual(a['valid_until_utc'],self.now+5)
            self.now+=5
            self.reviewer.review(ctx,'market',assessment_reference=first)
            self.assertEqual(market.call_count,3)

    async def test_current_official_aliases_reach_native_quote_admission_without_forecast_changes(self):
        ctx=self.contexts['EUROLEAGUE'];before=deepcopy(ctx);originals=self.originals()
        self.provider_home_alias='Paris';self.provider_away_alias='Fenerbahce'
        r=self.reviewer.review(ctx,'market');current=r['source_context']
        self.assertEqual(r['details']['admitted_observations'],1,r['html'])
        self.assertEqual(ctx,before);self.assertEqual(originals,self.originals())
        self.assertEqual(current['input_clocks'],ctx['input_clocks'])
        self.assertEqual(current['prediction_generated_at_utc'],ctx['prediction_generated_at_utc'])
        self.assertGreater(current['european_team_catalog']['documents']['clubs']['ingested_at_utc'],ctx['prediction_generated_at_utc'])
        binding=r['details']['provider_report']['providers']['THE_ODDS_API']['event_clock_binding']['payload']
        self.assertEqual(binding['mode'],'OFFICIAL_TEAM_ALIASES_EXACT_START')
        self.assertIn('ilk tahmin girdisi değildir',r['html'])

    async def test_failed_current_catalog_never_guesses_provider_alias(self):
        ctx=self.contexts['EUROLEAGUE'];self.services['EUROLEAGUE'].fetcher.offline=True
        self.provider_home_alias='Paris';self.provider_away_alias='Fenerbahce'
        r=self.reviewer.review(ctx,'market')
        self.assertEqual(r['source_context']['current_team_identity']['status'],'CURRENT_TEAM_CATALOG_UNAVAILABLE_EXACT_NAMES_ONLY')
        self.assertEqual(r['details']['admitted_observations'],0)
        self.assertIn('yalnız aynı takım adları',r['html'])

    async def test_european_ten_minute_offset_is_refused_instead_of_using_nba_offset_rule(self):
        self.offset=600;r=self.reviewer.review(self.contexts['EUROLEAGUE'],'market')
        self.assertEqual(r['details']['provider_report']['providers']['THE_ODDS_API']['status'],'EXACT_FIXTURE_MATCH_REQUIRED')
        self.assertEqual(r['details']['admitted_observations'],0)

    async def test_wrong_team_is_refused_and_original_context_cannot_be_retimed(self):
        self.bad_team=True;r=self.reviewer.review(self.contexts['EUROLEAGUE'],'market')
        self.assertEqual(r['details']['admitted_observations'],0)
        forged=deepcopy(self.contexts['EUROLEAGUE']);forged['prediction_generated_at_utc']+=1
        with self.assertRaisesRegex(ValueError,'CONTEXT_CONFLICT'):self.reviewer.review(forged,'roster')

    async def test_post_tipoff_makes_no_provider_or_official_source_calls(self):
        ctx=self.contexts['EUROLEAGUE'];self.now=ctx['fixture_start_utc']
        official_calls={k:len(s.fetcher.calls) for k,s in self.services.items()}
        self.reviewer.getter=Mock(side_effect=AssertionError('NO AFTER START FETCH'))
        for section in ('market','roster'):
            r=self.reviewer.review(ctx,section);self.assertEqual(r['status'],'POST_TIPOFF_NO_CURRENT_BACKFILL')
        self.assertEqual(self.calls,[]);self.reviewer.getter.assert_not_called()
        self.assertEqual(official_calls,{k:len(s.fetcher.calls) for k,s in self.services.items()})

    async def test_429_is_explicit_and_never_means_healthy_roster(self):
        r=self.reviewer.review(self.contexts['EUROLEAGUE'],'roster')
        self.assertIn('HTTP 429',r['html']);self.assertEqual(r['details']['verified_player_records'],[])
        self.assertIn('eksik oyuncu yok demek değildir',r['html']);self.assertEqual(len(r['details']['sources']),1)

    async def test_news_text_is_not_promoted_to_verified_player_or_lineup_data(self):
        ctx=self.contexts['EUROLEAGUE'];url='https://www.euroleaguebasketball.net/en/euroleague/news/injury-report-round-12/'
        date=datetime.fromtimestamp(self.now-30,timezone.utc).isoformat()
        body='<script type="application/ld+json">'+json.dumps(dict(**{'@type':'NewsArticle'},
            headline='Injury Report Round 12',datePublished=date,articleBody='<p>Paris Basketball: Player A is out.</p>'))+'</script>'
        receipt=dict(status='RECEIVED',url=url,body=body,body_sha256=hashlib.sha256(body.encode()).hexdigest(),
                     observed_at_utc=self.now,ingested_at_utc=self.now)
        rows=article_rows(receipt,ctx,self.now)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['status'],'OFFICIAL_NEWS_TEXT_NOT_VERIFIED_MATCH_AVAILABILITY')
        self.assertNotIn('player_id',rows[0]);self.assertIn('Player A',rows[0]['note'])
        bad=dict(receipt,body_sha256='0'*64)
        with self.assertRaises(ValueError):article_rows(bad,ctx,self.now)
        self.assertEqual(article_rows(receipt,ctx,self.now+3*86400),[])

    async def test_missing_credentials_are_reported_without_network_or_fake_data(self):
        self.reviewer.bridge.access=ProviderAccess({},getter=Mock(side_effect=AssertionError('NO KEY NO REQUEST')))
        official_calls={k:len(s.fetcher.calls) for k,s in self.services.items()}
        r=self.reviewer.review(self.contexts['EUROLEAGUE'],'market')
        self.assertEqual(r['details']['admitted_observations'],0)
        self.assertEqual(set(v['status'] for v in r['details']['provider_report']['providers'].values()),{'KEY_NOT_AVAILABLE_IN_TEST_PROCESS'})
        self.assertEqual(official_calls,{k:len(s.fetcher.calls) for k,s in self.services.items()})


class EuropeanCooldownTests(TestCase):
    def test_official_429_cooldown_is_shared_between_competitions(self):
        _COOLDOWN.clear();self.addCleanup(_COOLDOWN.clear)
        response=Mock();response.status_code=429;response.headers={'Retry-After':'120'}
        manager=Mock();manager.__enter__=Mock(return_value=response);manager.__exit__=Mock(return_value=False)
        with patch('requests.get',return_value=manager) as getter:
            import time
            deadline=time.monotonic()+10
            first=fetch('https://www.euroleaguebasketball.net/en/euroleague/injury-report/','EUROLEAGUE',deadline=deadline)
            second=fetch('https://www.euroleaguebasketball.net/en/eurocup/news/','EUROCUP',deadline=deadline)
        self.assertEqual(first['http_status'],429);self.assertEqual(second['status'],'SOURCE_COOLDOWN')
        self.assertEqual(getter.call_count,1)
