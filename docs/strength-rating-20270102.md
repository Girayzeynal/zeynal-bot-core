# Güç modeli ve piyasa karşılaştırması (02.01.2027)

Soru: canlı (mühürlü) hesap ile profesyonel bir hesap arasındaki fark ne, hangisi düzeltilmeli?
Mühürlü model, MODEL_DIGEST, kalibrasyon planı ve arşiv **değişmedi**. Güç modeli yalnızca gölgedir.

## Yöntem

- Veri: NBA normal sezon 2019/20 – 31.12.2026, ESPN skorları ve ESPN'in kaydettiği handikap (sportsdataverse-data sürümleri).
- Ayarlar 2020/21–2024/25 ile bulundu ve donduruldu. Sınav: 2025/26 ve 2026/27, 1.546 maç, 208 gün.
- Her tahmin yalnızca önceki New York günlerinin maçlarını kullanır. Aralıklar gün kümeli %95 bootstrap.
- Ölçen kod botta çalışan kodun kendisidir: `scripts/run_strength_research.py`.

## Sonuç (sınav maçları)

| | Mühürlü | Güç modeli | Piyasa |
|---|---|---|---|
| Ev farkı hatası, final (1.545 maç) | 11,71 | 11,23 | **10,83** |
| Kazanan doğru | %65,0 | %67,5 | **%69,0** |
| Handikapın doğru tarafı | %50,5 | %50,0 | – |
| Toplam hatası, normal süre | 14,59 | **14,23** | ölçülemedi |

- Güç − mühürlü: ev farkı −0,45 [−0,65, −0,25]; toplam −0,36 [−0,55, −0,18].
- Yalnız 2026/27 (411 maç): yön aynı, ama aralıklar sıfırı içeriyor (ev farkı −0,21 [−0,58, +0,15]).
- Güç − piyasa: +0,39 [+0,23, +0,55]; mühürlü − piyasa: +0,87 [+0,60, +1,14].
- Piyasaya model eklemek geliştirme sezonlarında hiçbir şey katmadı (en iyi ağırlık mühürlü −0,02 ± 0,07; güç −0,02 ± 0,10).
- Orta nokta (yarı model, yarı piyasa) piyasadan kötü: mühürlü +0,19 [+0,06, +0,33], güç +0,10 [+0,02, +0,18] (ayrı bir hesapla, aynı 1.545 maç).
- Mühürlü model piyasadan 5+ sayı ayrıldığında doğru taraf 619 maçta %51,5: yazı turadan ayırt edilemiyor.

## Eksikler ve yapılanlar

| Eksik | Durum |
|---|---|
| Rakip gücü, ev avantajı, sezonun tamamı, küçük örneklem düzeltmesi | Güç modelinde var |
| Ortalama belirsizliğinin banda katılması | Güç modelinde var; toplam bandı %50/%90 için %49,2/%89,1 tuttu |
| Uzatmanın toplam çizgisine etkisi | Güç modelinin toplamına 1,27 sayı eklenerek gösterilir |
| Piyasaya bağlama | Ev farkında esas sayı piyasanınki olarak gösterilir |
| Sakatlık etkisi | Yok. Kimin oynadığı maçtan sonra bilinerek yapılan üst sınır denemesinde ev farkı hatası yaklaşık 0,2 düştü; piyasanın yine gerisindeydi |
| EuroLeague / EuroCup | Ayrı ölçüldü: `docs/europe-strength-20270102.md` |

## Sınırlar

- Handikapın hangi saatte kaydedildiği bilinmiyor; kapanışa yakınsa botun analiz anında gördüğü çizgiden daha isabetlidir.
- Geçmiş toplam çizgileri bu veride yok; toplamda piyasayla kıyas ancak `/guc_karnesi` ile ileriye dönük yapılabilir.
- Sonuçlar geriye dönüktür. Kurulduktan sonraki maçlar `/guc_karnesi` içinde ayrı gösterilir.
