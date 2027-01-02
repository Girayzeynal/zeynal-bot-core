# NBA'de yapılanların EuroLeague ve EuroCup karşılığı (02.01.2027)

Resmî tahmin, mühür, arşiv, kalibrasyon planı ve MODEL_DIGEST değişmedi. Oran kotası harcanmaz.

| İş | NBA | EuroLeague | EuroCup |
|---|---|---|---|
| Otomatik analiz | var | eklendi | eklendi |
| Son çizgi | ESPN | İddaa bülteni | İddaa bülteni |
| Güç modeli, `/analyze` içinde | var | var (ev farkı) | yok: ölçümü geçemedi |
| Güç modeli, karnelerde sınama | var | eklendi | eklendi |
| Sakatlık etkisi | var | yok: doğrulanmış kaynak yok | yok: doğrulanmış kaynak yok |

## Otomatik analiz (`hybrid_engine/europe_auto.py`)

- NBA defterinin kuralları ve aynı dosya (`/data/auto_analysis.sqlite`); maç numarasının ilk harfi ligi gösterir (E, U).
- Yalnızca normal sezon; iki takımın da bitmiş en az 6 maçı olmalı (skor fonksiyonunun şartı).
- Resmî sezon listesi: lig başına yarım saatte bir ücretsiz istek; hata olursa 10 dakika sonra yeniden denenir.
- Çizgi: İddaa bülteni, `/analyze` ile aynı eşleştirme. Handikap yalnızca tarafı bültenden kanıtlanınca sayılır.
  Maça bir saat kalana kadar eksik çizgi beklenir; bülten okunamazsa tahmin yine kaydedilir, hata `/otomatik_karne`de yazar.
- `ZEYNAL_AUTO_ANALYSIS=0` ve `ZEYNAL_STRENGTH_SHADOW=0` bunları da kapatır.

## Karneler

- `/otomatik_karne`: üç lig alt alta.
- `/guc_karnesi EUROLEAGUE`, `/guc_karnesi EUROCUP`. Yalnız `/guc_karnesi` NBA'dir.

## Sınırlar

- Bülten yaklaşık iki gün ilerisini gösterir. 02.01.2027'de Avrupa maçları henüz listede değildi; çizgi okuma, bültendeki
  gerçek maçların fiyat yapısı Avrupa maçına taşınarak denendi. İlk canlı kanıt 5–6 Ocak maçları olacak.
- Son çizgi tek şirkettendir ve İddaa'nın payı yüksektir; çizginin kendisi ise orta noktadan okunur.

## Sonraki iş (bu değişiklikte yok)

Otomatik defter, sakatlık düzeltmeli ev farkını kaydetmiyor: 🏥 satırı yalnızca `/analyze` cevabında görünür. Kaydedilmeden
bu düzeltmenin canlı maçlarda işe yarayıp yaramadığı ölçülemez. Ayrı onay gerektirir.
