"""Opt-in participant and source-code namespace coverage report for configured leagues."""
import argparse
import json
import time

from core.league_identity import league_catalog,normalize_name
from core.team_identity import TeamIdentityRegistry,IdentityRefusal,active_alias_names,nba_official_code
from providers.season_participants import SeasonParticipantProvider


def code_coverage(registry,teams,*,asof_utc):
    """Audit each admitted team and each source abbreviation, including collisions."""
    rows=[]
    for team in teams:
        provider,pid=team.provider_ids[0]
        source_codes=sorted({a for a,k,_,start,end in team.aliases
                             if k in ('SOURCE_abbreviation','SOURCE_tvCode')
                             and start<=asof_utc and (end is None or asof_utc<end)})
        if team.league_id=='NBA':
            official_codes=sorted({nba_official_code(team.official_name,a) for a in source_codes})
        else:
            official_codes=[pid]
        codes=sorted(set(source_codes+official_codes))
        checks={}
        for code in codes:
            try:
                resolved=registry.resolve(team.league_id,team.season_id,code,asof_utc=asof_utc)
                checks[code]='MATCHED' if resolved.internal_id==team.internal_id else 'WRONG_TEAM'
            except IdentityRefusal as exc:
                checks[code]=str(exc)
        status=('MATCHED' if codes and all(v=='MATCHED' for v in checks.values()) else
                'CODE_UNAVAILABLE' if not codes else 'CODE_CONFLICT_OR_UNRESOLVED')
        typed={}
        fields=[('provider_id',pid)]
        for a,k,_,start,end in team.aliases:
            if k in ('SOURCE_abbreviation','SOURCE_tvCode') and start<=asof_utc and (end is None or asof_utc<end):
                fields.append((k.removeprefix('SOURCE_'),a))
                if team.league_id=='NBA' and k=='SOURCE_abbreviation':
                    fields.append(('nba_pdf_code',nba_official_code(team.official_name,a)))
        for field,code in sorted(set(fields)):
            try:
                resolved=registry.resolve_source_code(team.league_id,team.season_id,code,
                    source_field=field,asof_utc=asof_utc)
                typed[field+':'+code]='MATCHED' if resolved.internal_id==team.internal_id else 'WRONG_TEAM'
            except IdentityRefusal as exc:
                typed[field+':'+code]=str(exc)
        typed_status=('MATCHED' if source_codes and typed and all(v=='MATCHED' for v in typed.values()) else
                      'CODE_UNAVAILABLE' if not source_codes else 'CODE_CONFLICT_OR_UNRESOLVED')
        rows.append(dict(name=team.official_name,provider=provider,provider_id=pid,
            espn_team_id=pid if provider=='ESPN' else None,
            espn_code=source_codes if provider=='ESPN' else None,
            official_codes=official_codes,source_codes=source_codes,code_checks=checks,status=status,
            source_field_checks=typed,source_field_status=typed_status))
    return dict(teams=sorted(rows,key=lambda r:r['name']),matched=sum(r['status']=='MATCHED' for r in rows),
                total=len(rows),all_matched=bool(rows) and all(r['status']=='MATCHED' for r in rows),
                source_field_matched=sum(r['source_field_status']=='MATCHED' for r in rows),
                all_source_fields_matched=bool(rows) and all(r['source_field_status']=='MATCHED' for r in rows))


def audit_teams(*,year=2026,live=False,provider=None,include_codes=False):
    if type(year) is not int or not 2000<=year<=2100 or type(live) is not bool:
        raise ValueError('INVALID_TEAM_AUDIT_CONFIGURATION')
    result={};loader=provider or SeasonParticipantProvider();registry=TeamIdentityRegistry()
    for code,spec in league_catalog().items():
        row=dict(provider=spec.provider,participants=None,official_names_matched=None,ambiguous_alias_keys=None)
        if not spec.provider: row.update(status='PARTICIPANT_ADAPTER_NOT_CONFIGURED')
        elif not live: row.update(status='DRY_RUN_NO_NETWORK')
        else:
            try:
                b=loader.load(code,year);count=registry.ingest(b,trusted_sha256=b['sha256']);at=int(time.time())
                teams=registry.participants(code,f'{year}/{year+1}',asof_utc=at);matched=0;keys={}
                for t in teams:
                    try: matched+=registry.resolve(code,t.season_id,t.official_name,asof_utc=at).internal_id==t.internal_id
                    except IdentityRefusal: pass
                    for name in active_alias_names(t,at):
                        keys.setdefault(normalize_name(name),set()).add(t.internal_id)
                row.update(status='SEASON_PARTICIPANTS_DISCOVERED',participants=count,official_names_matched=matched,
                    ambiguous_alias_keys=sum(len(ids)>1 for ids in keys.values()),snapshot_sha256=b['sha256'],source_pins=b['payload']['source_pins'])
                if include_codes:
                    row['ambiguous_alias_candidates']={key:sorted(t.official_name for t in teams if t.internal_id in ids)
                        for key,ids in sorted(keys.items()) if len(ids)>1}
                    row['code_coverage']=code_coverage(registry,teams,asof_utc=at)
                    expected={'NBA':30,'EUROLEAGUE':20,'EUROCUP':32}.get(code) if year==2026 else None
                    row['expected_season_members']=expected
                    row['season_count_matches_expected']=None if expected is None else count==expected
            except (ValueError,KeyError,TypeError,OSError) as exc:
                row.update(status=str(exc) if isinstance(exc,ValueError) else 'PARTICIPANT_SOURCE_UNAVAILABLE')
        result[code]=row
    return dict(year=year,leagues=result,match_coverage_is_not_prediction_accuracy=True,
        prospective_predictions_created=0,production_database_accessed=False,calibration_status='NOT_ESTABLISHED')


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--year',type=int,default=2026);p.add_argument('--live',action='store_true')
    p.add_argument('--codes',action='store_true',help='List source-bound IDs, abbreviations and per-team code checks')
    args=p.parse_args(argv)
    try: print(json.dumps(audit_teams(year=args.year,live=args.live,include_codes=args.codes),sort_keys=True,ensure_ascii=False));return 0
    except ValueError as exc: print(json.dumps(dict(status='TEAM_AUDIT_REFUSED',reason=str(exc))));return 2


if __name__=='__main__':raise SystemExit(main())
