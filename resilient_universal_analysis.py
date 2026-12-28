"""Fail-soft wrapper for independent NBA scoreboard date partitions.

The pinned universal_analysis.py remains byte-for-byte unchanged. Only an
actual network/timeout failure for one NBA partition is skipped; invalid,
stale, conflicting, or malformed receipts still fail closed.
"""
import asyncio
from datetime import datetime,timedelta,timezone
from statistics import mean
import time
from zoneinfo import ZoneInfo

from core.league_identity import resolve_league,league_catalog
from core.team_identity import TeamIdentityRegistry,IdentityRefusal,digest
from providers.season_participants import SeasonParticipantProvider,ParticipantSourceError
from season_archive_collect import fetch_document
from season_archive_inventory import archive_catalog
from universal_analysis import UniversalAnalyzeService,require_fresh_source,ISTANBUL


def _excluded_rows(catalog):
    """(home, away, ISO date) of every filtered-out non-regular-season row (ESPN or Europe)."""
    excluded = set(catalog['payload'].get('excluded_non_regular_ids') or ())
    raw = catalog['payload']['raw']
    for e in raw.get('events') or ():                                     # ESPN (Faz 2.7a)
        if e.get('id') in excluded:
            try:
                sides = {t['homeAway']: t['team']['id'] for t in e['competitions'][0]['competitors']}
                yield sides.get('home'), sides.get('away'), e['date']
            except (KeyError, IndexError, TypeError, AttributeError):
                continue
    for e in raw.get('data') or ():                                       # EuroLeague / EuroCup (Faz 3.4)
        if isinstance(e, dict) and e.get('identifier') in excluded:
            try:
                yield e['local']['club']['code'], e['road']['club']['code'], e['utcDate']
            except (KeyError, TypeError):
                continue


def _non_regular_target(catalogs, home_id, away_id, requested):
    """True when a filtered-out (non-regular-season) row is exactly the requested fixture."""
    for c in catalogs:
        for home, away, when in _excluded_rows(c):
            try:
                day = datetime.fromisoformat(when.replace('Z', '+00:00')).astimezone(ISTANBUL).date()
            except (TypeError, ValueError, AttributeError):
                continue
            if home == home_id and away == away_id and day == requested:
                return True
    return False

class ResilientUniversalAnalyzeService(UniversalAnalyzeService):
    async def preflight(self,league,day,home,away):
        stage='LEAGUE';spec=None
        report=dict(status='ABSTAIN',stage=stage,provider=None,prediction=None,prospective_records_created=0)
        try:
            spec=resolve_league(league);report.update(league=spec.code,provider=spec.provider)
            if not spec.provider: return dict(report,stage='PROVIDER',participant_count=None,reason='PARTICIPANT_ADAPTER_NOT_CONFIGURED')
            requested=datetime.strptime(day,'%Y-%m-%d').date()
            today=datetime.fromtimestamp(time.time(),ISTANBUL).date()
            # ESPN's NBA scoreboard date is a US basketball-day partition,
            # whereas the command date is Istanbul's calendar day. For yesterday
            # only, resolve the fixture before diagnosing this common mismatch.
            if requested<today and (spec.code!='NBA' or requested<today-timedelta(days=1)):
                return dict(report,stage='TIME',reason='HISTORICAL_PIT_SNAPSHOT_REQUIRED')
            year=requested.year if requested.month>=7 else requested.year-1
            stage='SEASON_PARTICIPANTS';report['season_id']=f'{year}/{year+1}'
            snapshot=await asyncio.to_thread(self.participants.load,spec.code,year)
            for pin in snapshot['payload']['source_pins'].values(): require_fresh_source(pin)
            self.registry.ingest(snapshot,trusted_sha256=snapshot['sha256'])
            report.update(participant_count=snapshot['payload']['participant_count'],participant_snapshot_sha256=snapshot['sha256'])
            stage='TEAM_IDENTITY';cutoff=int(time.time())
            h=self.registry.resolve(spec.code,report['season_id'],home,asof_utc=cutoff)
            a=self.registry.resolve(spec.code,report['season_id'],away,asof_utc=cutoff)
            if h.internal_id==a.internal_id: raise IdentityRefusal('SAME_TEAM_BOTH_SIDES')
            report.update(home=dict(internal_id=h.internal_id,official_name=h.official_name,provider_id=h.provider_ids[0][1]),
                          away=dict(internal_id=a.internal_id,official_name=a.official_name,provider_id=a.provider_ids[0][1]))
            stage='FIXTURE';catalogs=[]
            if spec.code=='NBA':
                dates=[requested-timedelta(days=1),requested]
                urls=['https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates='+d.strftime('%Y%m%d')+'&limit=1000' for d in dates]
            else:
                urls=[f'https://api-live.euroleague.net/v2/competitions/{spec.competition_code}/seasons/{spec.competition_code}{year}/games']
            source_failures=[]
            for url in urls:
                try:
                    r=await asyncio.to_thread(self.fetcher,spec.provider,url)
                except OSError:
                    if spec.code!='NBA': raise
                    source_failures.append(dict(provider=spec.provider,source_url=url,reason='SOURCE_NETWORK_ERROR'))
                    continue
                receipt_status=r.get('status')
                if receipt_status in ('SOURCE_NETWORK_ERROR','SOURCE_TOTAL_TIMEOUT'):
                    if spec.code!='NBA':
                        raise OSError(receipt_status)
                    source_failures.append(dict(provider=spec.provider,source_url=url,reason=receipt_status))
                    continue
                if receipt_status!='DOCUMENT_RECEIVED': raise ParticipantSourceError(receipt_status or 'SOURCE_RECEIPT_MISSING')
                if r.get('source_url')!=url or r.get('provider')!=spec.provider or r.get('http_status')!=200 or digest(r['document'])!=r['document_sha256']:
                    raise ParticipantSourceError('FIXTURE_SOURCE_BINDING_MISMATCH')
                require_fresh_source(r)
                # Regular-season filter (NBA Faz 2.7a, Europe Faz 3.4): a preseason, play-in or
                # playoff row no longer rejects the whole document; an unknown phase still fails
                # closed. The analysis path parses the Europe document with the same filter.
                catalogs.append(archive_catalog(r['document'],provider=spec.provider,season_start_year=year,
                    competition_code='U' if spec.code=='EUROCUP' else None,
                    observed_at_utc=r['observed_at_utc'],ingested_at_utc=r['ingested_at_utc'],
                    regular_season_filter=True))
            if not catalogs:
                raise OSError('ALL_OPTIONAL_FIXTURE_PARTITIONS_UNAVAILABLE')
            report['source_failures']=source_failures
            members={t.provider_ids[0][1] for t in self.registry.participants(spec.code,report['season_id'],asof_utc=int(time.time()))}
            games={}
            for catalog in catalogs:
                for g in catalog['payload']['fixtures']:
                    if not {g['home_team_id'],g['away_team_id']}<=members:
                        raise ParticipantSourceError('PARTICIPANT_FIXTURE_ID_CONFLICT')
                    cid=g['canonical_id']
                    if cid in games and games[cid]!=g: raise ParticipantSourceError('CONFLICTING_FIXTURE_SOURCES')
                    games[cid]=g
            targets=[g for g in games.values() if g['home_team_id']==h.provider_ids[0][1] and
                g['away_team_id']==a.provider_ids[0][1] and datetime.fromtimestamp(g['start_ts_utc'],ISTANBUL).date()==requested]
            if _non_regular_target(catalogs,h.provider_ids[0][1],a.provider_ids[0][1],requested):
                # The same pair on the same day as a filtered-out row: if a regular-season row
                # exists too, the source contradicts itself (fail closed); otherwise the fixture
                # is outside the regular-season model. Both are coded ABSTAINs without a seal.
                return dict(report,stage=stage,
                            reason='CONFLICTING_FIXTURE_PHASE' if targets else 'NON_REGULAR_SEASON_FIXTURE')
            if len(targets)!=1:
                adjacent=[g for g in games.values() if g['home_team_id']==h.provider_ids[0][1] and
                    g['away_team_id']==a.provider_ids[0][1] and
                    abs((datetime.fromtimestamp(g['start_ts_utc'],ISTANBUL).date()-requested).days)==1]
                if spec.code=='NBA' and not targets and len(adjacent)==1:
                    g=adjacent[0];start=datetime.fromtimestamp(g['start_ts_utc'],ISTANBUL)
                    scheduled=[e['competitions'][0]['status']['type'].get('name') for c in catalogs
                        for e in c['payload']['raw']['events'] if e['id'] in g['provider_fixture_ids']]
                    return dict(report,stage='TIME',reason='FIXTURE_LOCAL_DATE_MISMATCH',date_diagnostic=dict(
                        requested_day=day,command_timezone='Europe/Istanbul',expected_day=start.date().isoformat(),
                        tipoff_utc=g['start_ts_utc'],tipoff_tsi=start.isoformat(),provider_fixture_ids=g['provider_fixture_ids'],
                        suggested_command=(f'/analyze NBA {start.date().isoformat()} {h.official_name} vs {a.official_name}'
                            if not g['completed'] and g['start_ts_utc']>int(time.time()) and scheduled and
                            all(s=='STATUS_SCHEDULED' for s in scheduled) else None)))
                return dict(report,stage=stage,reason='FIXTURE_NOT_UNIQUELY_VERIFIED')
            fixture=targets[0];report.update(fixture=fixture,source_catalog_sha256=[c['sha256'] for c in catalogs])
            if fixture['completed'] or fixture['start_ts_utc']<=int(time.time()):
                return dict(report,stage='TIME',reason='FIXTURE_ALREADY_STARTED_OR_COMPLETED')
            # A scheduled status must be explicit; NBA postponed/delayed entries
            # cannot be promoted just because the start clock is in the future.
            if spec.code=='NBA':
                statuses=[e['competitions'][0]['status']['type']['name'] for c in catalogs for e in c['payload']['raw']['events']
                          if e['id'] in fixture['provider_fixture_ids']]
                if not statuses or any(s!='STATUS_SCHEDULED' for s in statuses):
                    return dict(report,stage='TIME',reason='FIXTURE_NOT_SCHEDULED')
                return dict(report,status='VERIFIED_NBA_FIXTURE',stage='FIXTURE',reason=None,source_failures=source_failures)
            stage='HISTORY';history={}
            for side,team in [('home',h),('away',a)]:
                pid=team.provider_ids[0][1]
                rows=[g for g in games.values() if g['completed'] and g['periods'] is not None and
                      g['start_ts_utc']<int(time.time()) and pid in (g['home_team_id'],g['away_team_id'])]
                rows=sorted(rows,key=lambda g:(g['start_ts_utc'],g['canonical_id']))[-10:]
                pts=[sum(g['periods']['home' if g['home_team_id']==pid else 'away'][:4]) for g in rows]
                against=[sum(g['periods']['away' if g['home_team_id']==pid else 'home'][:4]) for g in rows]
                history[side]=dict(n_games=len(rows),game_ids=[g['canonical_id'] for g in rows],scope='REGULATION_ONLY',
                    points_for=mean(pts) if pts else None,points_against=mean(against) if against else None,
                    pace=None,injuries=None,rotation=None,player_minutes=None)
            report['history']=history
            if fixture['start_ts_utc']<=int(time.time()): return dict(report,stage='TIME',reason='TIPOFF_DURING_PREFLIGHT')
            if min(r['n_games'] for r in history.values())<6:
                return dict(report,stage=stage,reason='INSUFFICIENT_VERIFIED_HISTORY')
            return dict(report,stage='MODEL_INPUTS',reason='VERIFIED_PACE_AND_PROSPECTIVE_MODEL_ARCHIVE_NOT_CONFIGURED')
        except (ValueError,KeyError,TypeError,AttributeError) as exc:
            reason=str(exc) if isinstance(exc,ValueError) else 'SOURCE_SCHEMA_INVALID'
            return dict(report,stage=stage,reason=reason)
        except OSError:
            return dict(report,stage=stage,reason='SOURCE_NETWORK_ERROR')

