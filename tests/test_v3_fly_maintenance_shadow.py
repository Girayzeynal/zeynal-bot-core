"""Maintenance-window runner safety tests (synthetic; not Fly acceptance)."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import v3_fly_maintenance_shadow as runner
from hybrid_engine import sequential_runtime

class MaintenanceShadowTests(TestCase):
    def test_legacy_process_argv_uses_nul_delimiters(self):
        self.assertTrue(runner._is_legacy_main_process(
            b"/usr/local/bin/python\\0-u\\0main.py\\0",
            "/usr/local/bin/python"))
        self.assertTrue(runner._is_legacy_main_process(
            b"python\\0/app/main.py\\0",
            "/usr/bin/python3"))
        self.assertFalse(runner._is_legacy_main_process(
            b"python\\0--staging\\0main.py\\0",
            "/usr/bin/python3"))
        self.assertFalse(runner._is_legacy_main_process(
            b"python\\0worker.py\\0",
            "/usr/bin/python3"))

    def test_legacy_process_absence_gate(self):
        # The test process is not main.py; maintenance mode accepts no legacy bot.
        self.assertEqual(runner.assert_legacy_absent(), (0, "maintenance-window"))

    def test_deferred_shadow_rolls_back_candidate_pointer(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            argv=["runner","--incoming",str(root/"incoming"),
                  "--expected-model","a"*64,"--expected-size","211200",
                  "--expected-manifest","b"*64]
            admission={"status":"C4_SHADOW_PACKAGE_ADMITTED"}
            shadow={"status":"C5_C6_SHADOW_DEFERRED_MEMORY","gates":{}}
            rollback={"status":"C4_SHADOW_POINTER_ROLLED_BACK"}
            with patch.object(sys,"argv",argv), \
                 patch.object(runner.core,"ROOT",root), \
                 patch.object(runner.core,"fly_identity"), \
                 patch.object(runner,"meminfo",return_value={"MemAvailable":140*sequential_runtime.MIB}), \
                 patch.object(runner.core,"admit",return_value=admission), \
                 patch.object(runner.core,"shadow",return_value=shadow), \
                 patch.object(runner.core,"rollback",return_value=rollback) as undo:
                rc=runner.main()
            self.assertEqual(rc,75)
            undo.assert_called_once_with(root,"b"*64)

    def test_low_memory_does_not_admit_or_start_worker(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            argv=["runner","--incoming",str(root/"incoming"),
                  "--expected-model","a"*64,"--expected-size","211200",
                  "--expected-manifest","b"*64]
            with patch.object(sys,"argv",argv), \
                 patch.object(runner.core,"ROOT",root), \
                 patch.object(runner.core,"fly_identity"), \
                 patch.object(runner,"meminfo",return_value={"MemAvailable":15*sequential_runtime.MIB}), \
                 patch.object(runner.core,"admit") as admit, \
                 patch.object(runner.core,"shadow") as shadow:
                rc=runner.main()
            self.assertEqual(rc,75)
            admit.assert_not_called()
            shadow.assert_not_called()
