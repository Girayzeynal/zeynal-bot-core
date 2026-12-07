"""Exact compact V3 rendering regression; no forecast/transport invocation."""
from copy import deepcopy
import unittest

from hybrid_engine.production_mobile_ui import (
    _compact_quantile_display, decision_compact_v3_panels,
)


class CompactV3QuantilesTests(unittest.TestCase):
    def test_full_v3_card_without_archive_mutation(self):
        labels=("1. çeyrek","2. çeyrek","3. çeyrek","4. çeyrek","İlk yarı","İkinci yarı")
        clock="Kayıtlı V3 · 06.12.2026 22:03:52 TSİ"
        period="\n".join([f"{label} 28,7 – 26,6 · 55,4" for label in labels]+[clock])
        ranges="\n".join([
            f"{label} · Medyan 112\nOrta %50 104–120\n%80 97–127 · %90 93–{end}"
            for label,end in [(x,"131,05" if x=="İkinci yarı" else "131") for x in
                              ("Maç toplamı","Ev sahibi","Deplasman","Ev farkı",*labels)]
        ]+[clock])
        entry={"section_pages":{"period":[period],"ranges":[ranges]}}
        before=deepcopy(entry)
        view=decision_compact_v3_panels(entry,0)
        self.assertIn("İkinci yarı</b> 112 · 104–120 · 97–127 · 93–131",view["ranges"])
        self.assertNotIn("131,05",view["ranges"])
        self.assertIn("28,7 – 26,6",view["period"])
        self.assertEqual(entry,before)

    def test_signed_ranges_and_ties(self):
        self.assertEqual(_compact_quantile_display(("7,5","-4,5–18,49",
            "-13,05–28.5","-19.5–33")), "8 · -5–18 · -13–29 · -20–33")

    def test_invalid_range_is_not_invented(self):
        self.assertIsNone(_compact_quantile_display(("7","4–?","1–2","3–4")))
        self.assertIsNone(_compact_quantile_display(("NaN","1–2","1–2","1–2")))

if __name__ == "__main__":
    unittest.main()
