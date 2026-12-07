"""Explicit startup admission for the accepted native storage path.

No provisioning or migration at bot startup. Default legacy behavior is
unchanged; operator must supply a separately prepared pinned workspace.
"""
import re
from pathlib import Path
from hybrid_engine.p0_segment_storage import NativeP0Archive, StorageRefused
from hybrid_engine.data import local_path


def open_startup_view(env, data_root, *, nba_enabled, replay_only):
    flag=env.get("ZEYNAL_NBA_P0_SEGMENT_ENABLED","0")
    workspace=env.get("ZEYNAL_NBA_P0_SEGMENT_WORKSPACE")
    pin=env.get("ZEYNAL_NBA_P0_SEGMENT_BASELINE_SHA256")
    if flag=="0" and not workspace and not pin:
        return None
    if flag!="1" or not workspace or not isinstance(pin,str) or not re.fullmatch("[0-9a-f]{64}",pin):
        raise StorageRefused("P0_SEGMENT_EXPLICIT_WORKSPACE_AND_PIN_REQUIRED")
    if replay_only or not nba_enabled:
        raise StorageRefused("P0_SEGMENT_NBA_RUNTIME_REQUIRED")
    if (env.get("ZEYNAL_STAGING_ACCEPTANCE_NO_ODDS")!="1" or
            env.get("ZEYNAL_TEST_PROVIDER_QUOTA_HOLD")!="1" or
            env.get("ZEYNAL_TEST_MARKET_AUTO_ENABLED")!="0"):
        raise StorageRefused("P0_SEGMENT_ACCEPTANCE_QUOTA_HOLD_REQUIRED")
    legacy=env.get("ZEYNAL_NBA_P0_ARCHIVE_ROOT")
    if not legacy or not all(Path(x).is_absolute() for x in (legacy,workspace)):
        raise StorageRefused("P0_SEGMENT_EXPLICIT_ABSOLUTE_ROOTS_REQUIRED")
    legacy=local_path(legacy);workspace=local_path(workspace);data_root=local_path(data_root)
    for a,b in ((legacy,workspace),(data_root,workspace)):
        if a==b or a in b.parents or b in a.parents:
            raise StorageRefused("P0_SEGMENT_ROOT_OVERLAP")
    if not legacy.is_dir():
        raise StorageRefused("P0_SEGMENT_LEGACY_ROOT_REQUIRED")
    view=NativeP0Archive(workspace,pin)
    view.verify_legacy(legacy)
    with view.cycle():
        pass
    return view


class BudgetedRosterOnly:
    """Prevent the legacy optional review from bypassing the P0 budget."""
    def review(self,context):
        raise StorageRefused("P0_SEGMENT_ROSTER_REQUIRES_BUDGETED_CYCLE")
