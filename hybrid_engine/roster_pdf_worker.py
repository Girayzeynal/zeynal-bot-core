"""Optional bounded PDF extraction subprocess; never a status verification claim."""
import hashlib
import json
from pathlib import Path
import resource
import re
import sys


def main():
    resource.setrlimit(resource.RLIMIT_AS, (128*1024*1024, 128*1024*1024))
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024*1024, 1024*1024))
    try:
        path = Path(sys.argv[1])
        if path.is_symlink() or not 8 <= path.stat().st_size <= 8*1024*1024:
            raise ValueError('PDF_PATH_OR_SIZE')
        body = path.read_bytes()
        from hybrid_engine.nba_injury_pdf_parser import extract_nba_injury_rows
        pin=hashlib.sha256(body).hexdigest()
        result = extract_nba_injury_rows(body, expected_sha256=pin)
        from core.team_identity import digest
        rows=result['rows']
        if (not isinstance(rows,list) or result.get('source_pdf_sha256')!=pin
                or result.get('rows_sha256')!=digest(rows)):
            raise ValueError('PDF_EXTRACTION_PIN')
        seen={};counts={}
        for row in rows:
            fields=('game_date','game_time','matchup','team','player_name','status','reason')
            if (not isinstance(row,dict) or any(not isinstance(row.get(k),str) for k in fields)
                    or not re.fullmatch(r'[A-Z]{2,4}@[A-Z]{2,4}',row['matchup'])
                    or row['status'] not in ('Out','Doubtful','Questionable','Probable','Available','Suspended')
                    or any(not row[k].strip() for k in fields[:-1])):
                raise ValueError('PDF_ROW_SCHEMA')
            key=tuple(''.join(row[k].split()).casefold() for k in fields[:5])
            if key in seen and seen[key]!=row['status']:
                raise ValueError('INJURY_EXTRACTION_STATUS_CONFLICT')
            seen[key]=row['status']
            counts[row['matchup']]=counts.get(row['matchup'],0)+1
        if rows and len(result.get('report_titles',[]))!=1:
            raise ValueError('EXPLICIT_REPORT_TITLE_NOT_VERIFIED')
        result['worker_row_schema_verified']=True
        result['worker_matchup_row_counts']=counts
        result['worker_unique_player_rows']=len(seen)
        result['worker_duplicate_rows']=len(rows)-len(seen)
        # Counts are not proof that every team submitted or all statuses parsed.
        result['worker_report_completeness_verified']=False
        if len(rows) > 500 or len(json.dumps(result)) > 512*1024:
            raise ValueError('PDF_ROW_BUDGET')
        result['worker_peak_rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    except Exception as exc:
        result = dict(status='PDF_EXTRACTION_UNAVAILABLE', error_type=type(exc).__name__, rows=[],
                      extraction_verified=False)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
