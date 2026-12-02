"""External empirical NBA status prior (2024-25), not live calibration.

Derived from public historical 13:00 ET injury designations joined to
actual player game logs. All dates with any listed tip before 14:00 ET
are omitted; only Injury/Illness or Rest reason prefixes are retained.
The March/April holdout is not used for fitting. Source schedule times
are Eastern wall-clock fields, not UTC despite the serialized suffix.
Third-party historical matches are not independently audited NBA labels.
"""
import re
from datetime import datetime, timezone

SOURCE = {
    'injury_repository': 'Professor-Pete/2024-2025-injury_analysis',
    'injury_commit': '6fcf87e34c6c0bd791a1f4c0f100c0a6500ac949',
    'injury_blob': '858d29d942ea26d377229f3d946a2826d9ba3297',
    'injury_path': 'data/crossref.csv',
    'schedule_repository': 'Br04490/NBA-DATASET',
    'schedule_commit': '03061fc71e6c6ebf36f785d5aad6cbea92e59d30',
    'schedule_blob': '8e7a45a9d3b384472c51b6390a8bda2c34b6fa2c',
    'schedule_path': 'LeagueSchedule24_25.csv',
    'fit_end_exclusive': '2025-03-01',
    'evaluation_end': '2025-04-13',
    'source_kind': 'THIRD_PARTY_HISTORICAL_STATUS_ACTUAL_PARTICIPATION',
    'fit_rows': 1700,
    'holdout_rows': 716,
}
# (fit n, fit played, holdout n, holdout played)
COUNTS = {'Doubtful': (143,8,59,0), 'Questionable': (1103,564,478,238),
          'Probable': (454,417,179,171)}

def status_prior(review, rows, now):
    """Only exact, current official designations in the external fit's domain.

    Different report lead times, teams and seasons can change actual rates.
    Do not assign these probabilities to ESPN-only or conflicting rows.
    """
    from hybrid_engine.nba_injury_source import official_nba_injury_report_reference
    if now <= int(datetime(2025,4,14,tzinfo=timezone.utc).timestamp()):
        return None
    if not (review.get('official_pdf_clock_verified') is True
            and review.get('official_stage')=='FIXTURE_ROWS'
            and review.get('official_code')=='SOURCE_ROWS_MATCHED_NOT_MEDICALLY_VERIFIED'):
        return None
    official=[r for r in rows if r.get('source')=='NBA_OFFICIAL_PDF']
    if len(official)!=1:return None
    r=official[0];state=r.get('status');report=review.get('official_report') or {}
    stamp=report.get('report_timestamp_utc');url=report.get('source_url')
    if (state not in COUNTS or r.get('identity_status')!='EXACT_ESPN_ROSTER_MATCH'
            or type(stamp) is not int or not 0<=now-stamp<=1800
            or r.get('status_updated_at_utc')!=stamp
            or not re.match(r'^(Injury/Illness|Rest)',str(r.get('note','')),re.I)
            or any(x.get('source')!='ESPN' or x.get('status') not in (state,'Day-To-Day')
                   for x in rows if x is not r)):
        return None
    try:
        parsed=official_nba_injury_report_reference(url,retrieved_at_utc=now,prediction_utc=now)
    except (ValueError,TypeError):return None
    if parsed['report_timestamp_utc']!=stamp:return None
    if not any(x.get('url')==url and isinstance(x.get('body_sha256'),str)
               and re.fullmatch('[0-9a-f]{64}',x['body_sha256'])
               and type(x.get('observed_at_utc')) is int
               and stamp<=x['observed_at_utc']<=now for x in review.get('sources',[])):
        return None
    n,k,nt,kt=COUNTS[state]
    p=(k+.5)/(n+1)
    return dict(status=state,probability=p,fit_n=n,fit_played=k,holdout_n=nt,
                holdout_played=kt,source_kind=SOURCE['source_kind'],
                fit_end_exclusive=SOURCE['fit_end_exclusive'],
                calibrated_for_target=False)
