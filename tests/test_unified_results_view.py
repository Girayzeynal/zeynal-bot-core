"""Synthetic-only regression tests for the read-only three-league Telegram view."""
import hashlib
from hybrid_engine.unified_results_view import (
    LEAGUES,normalized_rows,render_all,render_performance,summary,unwrap
)


def row(league, fixture, start, *, model="MODEL", actual=None, legacy=False):
    item = dict(league=league,season="2026/2027",fixture_id=fixture,
                fixture_start_utc=start,home="HOME",away="AWAY",
                model_version=model,model_digest=hashlib.sha256(model.encode()).hexdigest(),
                prediction=[80., 90.],actual=actual)
    if legacy:
        item["legacy_publication_clock_unrecorded"] = True
    return item


def test_unified_three_leagues_scope_and_dedup():
    now = 1000
    nba = dict(status="VERIFIED_LIVE_REPORT",
               forecasts=[row("NBA","n1",100,actual=[79,92]),
                          row("NBA","n2",1500)],
               groups=[dict(model_version="NBA_V1",n=1,team_mae=2.,
                            total_mae=1.)])
    euroleague = dict(status="VERIFIED_LIVE_REPORT",
                      forecasts=[row("EUROLEAGUE","e1",100,model="BAYES",actual=[83,79],legacy=True),
                                 row("EUROLEAGUE","e1",100,model="FAZ13",actual=[83,79],legacy=True)],
                      groups=[])
    eurocup = dict(status="VERIFIED_LIVE_REPORT",
                   forecasts=[row("EUROCUP","u1",900)],
                   groups=[])
    data = dict(NBA=nba,EUROLEAGUE=dict(report=euroleague),EUROCUP=eurocup)
    assert summary(nba,"NBA",now)==dict(league="NBA",archived=2,matched=1,
                                         started_unverified=0,not_started=1)
    assert len(normalized_rows(euroleague,"EUROLEAGUE"))==1
    text=render_all(data,now=now)
    assert "TOPLAM: 2 eşleşmiş FINAL" in text
    assert "eşleşmiş / 4 kayıt" not in text
    assert text.count("HOME – AWAY | FINAL")==2
    assert "1 başlamış, FINAL henüz doğrulanmamış" in text
    assert "BAŞLAMADI" not in text
    assert "HOME – AWAY | BAŞLADI" not in text
    assert "ilk yayın zamanı kanıtlanmadı" in text
    assert "→ 83–79" in text
    quality=render_performance(data)
    assert "NBA_V1" in quality
    assert "ESKİ" not in quality


def test_quarter_and_half_error_and_overtime_scope():
    periods=dict(home=[20,20,20,20,10],away=[20,20,20,20,10])
    q=[[21,21],[21,21],[21,21],[21,21]]
    case=row("NBA","n",100,actual=[80,80])
    case.update(predicted_quarters=q,actual_periods=periods,final_with_ot=[90,90],
                prediction=[84,84])
    data={code:dict(status="VERIFIED_LIVE_REPORT",
                    forecasts=[case] if code=="NBA" else [],groups=[]) for code in LEAGUES}
    text=render_all(data,now=1000)
    assert "1Q +2.0" in text and "2H +4.0" in text
    assert "Uzatma dahil: [90, 90]" in text
    assert "Toplam hata +8.00" in text


def test_wrong_league_never_counted():
    bad=dict(status="VERIFIED_LIVE_REPORT",forecasts=[row("EUROCUP","x",100)],groups=[])
    try:
        normalized_rows(bad,"NBA")
    except ValueError as exc:
        assert str(exc)=="UNIFIED_LEAGUE_IDENTITY_CONFLICT"
    else:
        raise AssertionError("wrong league was accepted")
    assert unwrap(dict(report=dict(report=bad)))==bad


def test_exclusions_are_named_in_the_results_list():
    empty=lambda **kw: dict(status='VERIFIED_LIVE_REPORT',forecasts=[],groups=[],**kw)
    data={'NBA':empty(),'EUROLEAGUE':empty(exclusions_present=True,excluded_count=27,report_completeness='PARTIAL_WITH_EXCLUSIONS'),
          'EUROCUP':empty(exclusions_present=True,excluded_count=10,report_completeness='PARTIAL_WITH_EXCLUSIONS')}
    lines=render_all(data,now=1000).splitlines()
    partial=[l for l in lines if l.startswith('KISMİ RAPOR')]
    assert partial==['KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS) · EUROLEAGUE: 27 kayıt açık hariç tutma listesiyle bu listeye alınmadı (sonuç satırında resmî maç verisi boş); kayıtlar değiştirilmedi.',
                     'KISMİ RAPOR (PARTIAL_WITH_EXCLUSIONS) · EUROCUP: 10 kayıt açık hariç tutma listesiyle bu listeye alınmadı (sonuç satırında resmî maç verisi boş); kayıtlar değiştirilmedi.']
    assert lines.index(partial[0])==lines.index('TOPLAM: 0 eşleşmiş FINAL')+1
    assert 'KISMİ' not in render_all({k:empty() for k in LEAGUES},now=1000)


def _one_fixture(digests):
    rows=[dict(row("NBA","n",100,actual=[79,92]),model_digest=d,model_version="SAME_NAME") for d in digests]
    data={code:dict(status="VERIFIED_LIVE_REPORT",forecasts=rows if code=="NBA" else [],groups=[]) for code in LEAGUES}
    return [l for l in render_all(data,now=1000).splitlines() if "SAME_NAME:" in l]


def test_each_line_names_its_short_model_digest():
    lines=_one_fixture(["98ac6a87"+"1"*56,"21fbff36"+"2"*56])
    assert lines==["  98ac6a87 · SAME_NAME: 80.0–90.0 → 79–92 | Toplam hata -1.00",
                   "  21fbff36 · SAME_NAME: 80.0–90.0 → 79–92 | Toplam hata -1.00"]


def test_shared_prefix_is_lengthened_until_unique():
    lines=_one_fixture(["abcdef12"+"0"*56,"abcdef12"+"0"*4+"9"*52])
    labels=[l.split(" · ")[0].strip() for l in lines]
    assert len(set(labels))==2 and all(len(x)==16 for x in labels)


def test_missing_or_malformed_digest_fails_closed():
    import pytest
    for bad in (None, "", "xyz", "98ac6a87", "98AC6A87"+"1"*56, "98ac6a87"+"1"*55, "98ac6a87"+"1"*57, "g"*64, 64):
        with pytest.raises(ValueError, match="UNIFIED_MODEL_DIGEST_REQUIRED"):
            _one_fixture([bad])
