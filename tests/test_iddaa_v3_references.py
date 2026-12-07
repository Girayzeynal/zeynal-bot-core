"""Houston-style Iddaa source references; no provider/forecast calls."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from core.team_identity import digest
from hybrid_engine.iddaa_bulletin import fixture_pages, MARKET_SCHEMAS, normalized_markets
from hybrid_engine.iddaa_v3_references import references, period_view, with_cached_pages
from hybrid_engine.production_mobile_ui import decision_three_market_pages


NOW=int(datetime(2026,12,6,22,15,45,tzinfo=ZoneInfo("Europe/Istanbul")).timestamp())
TIP=NOW+4455
STAMP=NOW-8


def observation():
    raw=[];config={}
    for id,key,line in [(91263617,(2,114),"221.5"),(91254509,(2,113),"-9.5"),
                        (91263592,(2,619),"115.5"),(91263611,(2,620),"105.5"),
                        (91421063,(2,116),"113.5"),(91421056,(2,746),"59.5"),
                        (91421062,(2,747),"53.5"),(91263594,(2,115),"-5.5")]:
        label,_,kind,_=MARKET_SCHEMAS[key]
        config[f"{key[0]}_{key[1]}"]=dict(st=2,mt=key[0],mst=key[1],n=label)
        sides=("1","2") if kind=="HANDICAP" else ("Alt","Üst")
        raw.append(dict(id=id,type=key[0],subtype=key[1],label=label,line=line,
            outcomes=[dict(label=sides[0],price=1.61),dict(label=sides[1],price=1.65)],native_outcome_count=2))
    return dict(platform="İddaa",league="NBA",fixture_id="fixture",
        price_published_at_utc=None,observed_at_utc=STAMP,
        source_sha256=dict(competitions="a"*64,market_definitions="b"*64,events="c"*64),
        events=[dict(home="Houston",away="Phoenix",start=TIP,id=123,
                     raw_markets=raw,normalized_markets=normalized_markets(raw,config))])


def entry(rec=None):
    return dict(decision_fixture=dict(league="NBA",fixture_id="fixture",home="Houston Rockets",away="Phoenix Suns"),
                tipoff_utc=TIP,iddaa_bulletin_expires_at_utc=STAMP+60,
                section_pages={"iddaa":fixture_pages(rec or observation()),"market":[]})


class IddaaV3ReferencesTests(unittest.TestCase):
    def test_houston_main_and_half_scope_visible(self):
        e=entry();before=deepcopy(e);rows=references(e,NOW)
        self.assertEqual(len(rows),8)
        self.assertEqual({r["line"] for r in rows if r["scope"]=="UZ"},{"221.5","-9.5","115.5","105.5"})
        self.assertEqual({r["line"] for r in rows if r["scope"]=="NS"},{"113.5","59.5","53.5","-5.5"})
        main,raw,period=decision_three_market_pages(e,NOW)
        for value in ("Toplam [UZ] 221,5","Ev TT [UZ] 115,5","Dep TT [UZ] 105,5","Handikap [UZ] -9,5"):
            self.assertIn(value,main)
        for value in ("Toplam [NS] 113,5","Ev TT [NS] 59,5","Dep TT [NS] 53,5","Handikap [NS] -5,5"):
            self.assertIn(value,period)
        self.assertNotIn("bağlı ana barem yok",main)
        self.assertNotIn("İlk yarı: bağlı barem yok",period)
        self.assertIn("H? yön teyitsiz",main)
        self.assertIn("CLV=None",main)
        self.assertEqual(e,before)

    def test_period_card_fills_only_matching_total(self):
        body="• <b>İlk yarı</b> 55,8 – 56,2 · 112,0 | geçerli bağlı barem yok\n• <b>2. çeyrek</b> 27,1 – 29,6 · 56,7 | geçerli bağlı barem yok"
        result=period_view(entry(),body,NOW)
        self.assertIn("112,0 | İddaa NS 113,5 · kaynak referansı",result)
        self.assertIn("56,7 | geçerli bağlı barem yok",result)
        self.assertIn("Ev TT [NS] 59,5",result)
        self.assertNotIn("221,5",result)
        self.assertNotIn("→",result)

    def test_archive_clock_and_wrong_scope(self):
        e=entry();self.assertTrue(all(r["fresh"] for r in references(e,NOW)))
        self.assertFalse(any(r["fresh"] for r in references(e,STAMP+60)))
        self.assertIn("Arşiv okuması",decision_three_market_pages(e,STAMP+60)[0])
        e["section_pages"]["iddaa"]=[p.replace("Normal süre bölümü","Uzatma dahil") for p in e["section_pages"]["iddaa"]]
        self.assertEqual(len(references(e,NOW)),4)
        self.assertEqual(references(entry(),STAMP-1),[])

    def test_fixture_identity_and_incomplete_market(self):
        e=entry();e["decision_fixture"]["away"]="Boston Celtics"
        self.assertEqual(references(e,NOW),[])
        e=entry();e["section_pages"]["iddaa"]=[p.replace("Alt 1.61 / Üst 1.65","Alt 1.61") for p in e["section_pages"]["iddaa"]]
        self.assertEqual({r["kind"] for r in references(e,NOW)},{"HANDICAP"})

    def test_existing_pinned_bulletin_only_and_no_mutation(self):
        rec=observation()
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            path=root/("bulletin-"+digest(rec)+".json");path.write_text(json.dumps(rec))
            e=entry();e["section_pages"]["iddaa"]=[]
            before=deepcopy(e);raw=path.read_bytes()
            result=with_cached_pages(e,root,NOW)
            self.assertEqual(len(references(result,NOW)),8)
            self.assertEqual(e,before);self.assertEqual(path.read_bytes(),raw)
            path.write_text(json.dumps(dict(rec,fixture_id="wrong")))
            self.assertIs(with_cached_pages(e,root,NOW),e)

    def test_p0_is_not_v3_reference(self):
        e=entry();e["p0_candidate_sha256"]="d"*64
        body="• <b>İlk yarı</b> 55,8 – 56,2 · 112,0 | geçerli bağlı barem yok"
        result=period_view(e,body,NOW)
        self.assertTrue(result.startswith(body))
        self.assertIn("P0 hesabına uygulanmadı",result)

if __name__=="__main__":unittest.main()
