"""Faz 4 step 3: the registered plan (KAYIT ONAY — Faz 4 planı, 30.12.2026).

The registration file must validate against the sealed implementation. Any change to
calibration_guard.py or faz4_reader.py fails this test: the plan is then void and needs a new registration.
"""
import json
from unittest import TestCase

from hybrid_engine import calibration_guard as cg
from hybrid_engine import faz4_reader as fr


class RegisteredPlanTests(TestCase):
    def test_the_registered_plan_validates_against_the_sealed_guard_and_reader(self):
        loaded = fr.load_plan()
        self.assertEqual(loaded['status'], 'REGISTERED', loaded.get('code'))
        payload = loaded['plan'].payload
        self.assertEqual(payload['model_digest'], cg.FAZ4_PLAN_DEFAULTS['model_digest'])
        self.assertEqual(set(payload['implementation_sha256']), set(cg.FAZ4_IMPLEMENTATION_FILES))
        self.assertEqual(payload['implementation_sha256'], cg.faz4_implementation_sha256())
        self.assertGreater(payload['registered_at_utc'], cg.FAZ4_PLAN_DEFAULTS['production_start_utc'])

    def test_the_file_is_exactly_what_the_plan_serialises_to(self):
        text = fr.REGISTRATION_FILE.read_text(encoding='utf-8')
        self.assertEqual(cg.Faz4Plan.from_json(text).to_json(), text)
        self.assertEqual(set(json.loads(text)), {'payload', 'sha256'})
