# EuroLeague ve EuroCup güç modeli ölçümü (02.01.2027)

Soru: NBA'deki güç modeli Avrupa'da da şimdiki hesaptan iyi mi?
Mühürlü model, MODEL_DIGEST, kalibrasyon planı ve arşiv **değişmedi**.

## Yöntem

- Veri: resmî EuroLeague adresi, 2015/16 – 02.01.2027; EuroLeague 3.499, EuroCup 2.337 maç. Çeyrekler ve uzatmalar her maçta final skoruyla tutuyor.
- Ayarlar her lig için ayrı, 2016/17–2023/24 ile bulundu. Sınav sezonları önceden sabitlendi: 2024/25, 2025/26, 2026/27.
- Her tahmin yalnızca önceki günlerin maçlarını kullanır. Sınav, botun tahmin üretebildiği normal sezon maçlarıdır.
- Aralıklar gün kümeli %95 bootstrap. Betik: `scripts/run_europe_strength_research.py`; botta çalışan kodun kendisini ölçer.

## Sonuç (normal süre hatası, eksi = güç modeli daha iyi)

| | EuroLeague (712 maç) | EuroCup (335 maç) |
|---|---|---|
| Ev farkı, şimdiki → güç | 10,05 → **9,43**; −0,62 [−0,91, −0,32] | 11,25 → 10,86; −0,39 [−0,77, +0,01] |
| Toplam, şimdiki → güç | 13,43 → 13,31; −0,11 [−0,37, +0,14] | 12,87 → 13,21; +0,34 [−0,01, +0,68] |
| Kazanan doğru, şimdiki → güç | %60,1 → %63,5; +3,4 puan [−0,8, +7,6] | %66,3 → %67,2; +0,9 puan [−2,5, +4,2] |
| Hep ev sahibi deseydik | %61,1 | %60,3 |

- Şimdiki hesap ev sahibini EuroLeague'de ortalama 3,4, EuroCup'ta 3,1 sayı eksik gösteriyor: ev avantajı hesapta yok.
- Yalnızca sabit ev avantajı eklemek EuroLeague ev farkı hatasını 9,65'e, EuroCup'ınkini 10,92'ye indiriyor. Güç modeli bundan
  EuroLeague'de ayrıca iyi (−0,21 [−0,39, −0,03]), EuroCup'ta ayırt edilemiyor (−0,07 [−0,31, +0,19]).
- EuroLeague 2026/27 tek başına (140 maç): ev farkı −0,30 [−1,05, +0,42]; kazananda şimdiki hesap önde (%67,9'a %62,9). Kanıt değil.

## Karar

- EuroLeague: güç modeli gölge olarak eklendi (`hybrid_engine/europe_strength.py`), yalnızca ev farkı için. Toplamda kazanç kanıtlanmadı.
- EuroCup: `/analyze` cevabına eklenmedi; yalnızca karnelerde sınanıyor (`docs/europe-parity-20270102.md`). Ev farkındaki kazanç kanıtlanmadı, toplam kötüye gidiyor.
- Resmî modele ev avantajı eklemek MODEL_DIGEST'i değiştirir ve kalibrasyon planını geçersiz kılar; ayrı karar gerektirir.

## Botta çalışması

- `/analyze EUROLEAGUE …` cevabının sonunda ayrı bir bölüm. EuroCup'ta bölüm çıkmaz.
- Resmî sezon listesi tek ücretsiz istekle, yalnızca analiz istendiğinde okunur; 10 dakika bellekte kalır. Diske bir şey yazılmaz.
- Kaynak cevap vermezse bölüm bunu yazar, tahmin aynen gönderilir. Cevap en çok yaklaşık 15 saniye gecikebilir.
- `ZEYNAL_STRENGTH_SHADOW=0` NBA bölümüyle birlikte bunu da kapatır.
- `/guc_karnesi EUROLEAGUE` ve `/guc_karnesi EUROCUP` arşivdeki maçlarda karşılaştırır.

## Sınırlar

Piyasa çizgisiyle karşılaştırılmadı (geçmiş çizgi verisi yok). Sakatlıklar yok. İç saha yerine başka ülkede oynanan maçlar
kaynakta tarafsız saha olarak işaretlenmemiş; bu maçlara da ev avantajı uygulandı. Ulusal lig maçlarının yorgunluğu bilinmiyor.
