"""Changed-scope tests; synthetic fixtures, no real source or market calls."""
import errno
import time
from pathlib import Path
from unittest.mock import patch
from hybrid_engine.pipeline_orchestrator import PipelineOrchestrator,FILES,archive_inventory
from hybrid_engine.challenger_protocol_transition import resolve_protocol
from hybrid_engine.challenger_forward import load_plan,admission
from tests.test_challenger_protocol_transition import legacy_plan,NOW


def test_complete_generation_relative_recovery_retains_every_byte(tmp_path):
    o=PipelineOrchestrator(tmp_path,{})
    assert o.tick()=='COMPLETE'
    folder=next(o.root.glob('generation-*'));child=folder/FILES[0]
    before={p:p.read_bytes() for p in folder.iterdir()}
    original=Path.lstat
    def denied(path,*args,**kwargs):
        if path==child:raise PermissionError(errno.EPERM,'Operation not permitted',str(path))
        return original(path,*args,**kwargs)
    with patch.object(Path,'lstat',denied):
        blocked=[];recovered=[]
        _,used,ready,_=archive_inventory(o.root,blocked=blocked,recovered=recovered)
        assert ready==recovered==[folder] and not blocked
        assert used==sum(map(len,before.values()))
        assert 'DIRFD_RECOVERED_VERIFIED_GENERATION' in o.render_safe()
        assert 'AGENT_ARCHIVE_ACCESS_PARTIAL' not in o.render_safe()
    assert before=={p:p.read_bytes() for p in folder.iterdir()}


def test_ledger_reader_validates_outside_sql_budget_and_preserves_native_final(tmp_path):
    from tests.test_phase91 import ten_game_ledger
    from ledger_reports import LedgerReports
    from hybrid_engine.runtime_reports import RuntimeLedgerReports
    ledger,_=ten_game_ledger(tmp_path/'nba.sqlite',2)
    before=ledger.path.read_bytes()
    expected=RuntimeLedgerReports(ledger.path).read('NBA')
    original=LedgerReports._result
    def delayed(self,*args):
        time.sleep(.25)
        return original(self,*args)
    with patch('ledger_reports.SQL_EXECUTION_SECONDS',.2),patch.object(LedgerReports,'_result',delayed):
        actual=LedgerReports(ledger.path).read('NBA')
    assert actual['forecasts']==expected['forecasts']
    assert actual['unique_fixtures']==2
    assert ledger.path.read_bytes()==before


def test_reader_only_successor_cannot_reclassify_old_capture(tmp_path):
    legacy,path,old=legacy_plan(tmp_path,changed=('../ledger_reports.py','forward_nba_results.py'))
    before=path.read_bytes()
    with patch('time.time',return_value=NOW):
        target,meta=resolve_protocol(legacy,tmp_path)
        plan=load_plan(target)
        assert plan['sha256']!=old['sha256']
        assert meta['changed_sources']==['../ledger_reports.py','forward_nba_results.py']
        assert meta['legacy_records_reclassified'] is False
        assert admission(dict(fixture_start_utc=NOW+3600,feature_cutoff_utc=NOW-1,
            prediction_generated_at_utc=NOW-1),plan,NOW)=='ORIGINAL_CAPTURE_PRECEDES_PROTOCOL'
    assert path.read_bytes()==before
    assert (legacy/'forecasts'/'old-sentinel').read_bytes()==b'OLD_RESEARCH_NOT_RECLASSIFIED'
