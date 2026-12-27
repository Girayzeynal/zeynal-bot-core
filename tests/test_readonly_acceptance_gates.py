"""Independent read-only acceptance gates never collapse into one success flag."""
from unittest import TestCase

from hybrid_engine.device_verification import acceptance_gates


class IndependentAcceptanceGateTests(TestCase):
    def test_storage_pass_does_not_imply_native_evidence_or_runtime_acceptance(self):
        gates = acceptance_gates(
            dict(status='BLOCKED_INVALID_ARCHIVE_OR_NATIVE_RESULT',
                 sqlite_integrity='ok', database_bytes_unchanged=True,
                 all_original_input_sources_verified=False),
            dict(status='NOT_PRESENT', actual_telegram_delivery_verified=False,
                 complete_command_suite_verified=False))
        self.assertEqual(gates['storage_integrity']['status'], 'PASS')
        self.assertEqual(gates['native_evidence_integrity']['status'], 'BLOCKED')
        self.assertEqual(gates['telegram_api_acceptance']['status'], 'NOT_TESTED')
        self.assertEqual(gates['running_model_identity']['status'], 'NOT_VERIFIED')
        self.assertEqual(gates['overall'], 'NO_GO')

    def test_native_evidence_requires_every_original_input_source(self):
        base = dict(status='READ_ONLY_NATIVE_VERIFIED', sqlite_integrity='ok',
                    database_bytes_unchanged=True,
                    all_original_input_sources_verified=False)
        gates = acceptance_gates(base, dict(status='NOT_PRESENT'))
        self.assertEqual(gates['native_evidence_integrity']['status'], 'BLOCKED')
        base['all_original_input_sources_verified'] = True
        gates = acceptance_gates(base, dict(status='NOT_PRESENT'))
        self.assertEqual(gates['native_evidence_integrity']['status'], 'PASS')

    def test_telegram_api_acceptance_requires_both_api_acceptance_and_complete_suite(self):
        nba = dict(status='NOT_PRESENT')
        telegram = dict(status='LOCAL_JOURNAL_INSPECTED',
                         telegram_bot_api_accepted=True, actual_telegram_delivery_verified=False,
                         complete_command_suite_verified=False)
        gates = acceptance_gates(nba, telegram)
        self.assertEqual(gates['telegram_api_acceptance']['status'], 'BLOCKED')
        telegram['complete_command_suite_verified'] = True
        gates = acceptance_gates(nba, telegram)
        self.assertEqual(gates['telegram_api_acceptance']['status'], 'PASS')

    def test_overall_go_requires_every_independent_gate(self):
        nba = dict(status='READ_ONLY_NATIVE_VERIFIED', sqlite_integrity='ok',
                   database_bytes_unchanged=True,
                   all_original_input_sources_verified=True)
        telegram = dict(status='LOCAL_JOURNAL_INSPECTED',
                        telegram_bot_api_accepted=True, actual_telegram_delivery_verified=False,
                        complete_command_suite_verified=True)
        gates = acceptance_gates(nba, telegram,
            running_model_identity='VERIFIED',
            registered_future_model_comparison='VERIFIED')
        self.assertEqual(gates['overall'], 'GO')
        gates = acceptance_gates(nba, telegram,
            running_model_identity='NOT_VERIFIED',
            registered_future_model_comparison='VERIFIED')
        self.assertEqual(gates['overall'], 'NO_GO')

    def test_missing_storage_is_not_tested_not_passed(self):
        gates = acceptance_gates(dict(status='NOT_PRESENT'),
                                 dict(status='NOT_PRESENT'))
        self.assertEqual(gates['storage_integrity']['status'], 'NOT_TESTED')
        self.assertEqual(gates['native_evidence_integrity']['status'], 'NOT_TESTED')
        self.assertEqual(gates['overall'], 'NO_GO')
