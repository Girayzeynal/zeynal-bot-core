# Sakatlık etkisi ölçümü (02.01.2027)

Soru: oynamayacağı bilinen oyuncular güç modelinin NBA tahminini düzeltir mi?
Mühürlü model, MODEL_DIGEST, kalibrasyon planı ve arşiv **değişmedi**. Etki yalnızca güç modeli bölümünde ayrı bir satırdır.

## Hesap

- Her OUT oyuncu için: takımının son 10 maçındaki maç başına süre × (dakika başına oyun puanı − yedek oyuncu düzeyi 0,26; küçük örnekte küçültülür).
- Ev farkı değişimi: −0,43 × (ev sahibinin eksik değeri − deplasmanın eksik değeri). Katsayı 2020/21–2024/25 ile bulundu (5.605 maç).
- Oyuncunun son 10 maçta kaçırdıkları sıfır süre sayılır: ortalamalara zaten yansımış eksik daha az etkiler.

## Sonuç (sınav: 2025/26 ve 2026/27, 1.546 maç; eksi = daha iyi)

| | Ev farkı hatası | Değişim, gün kümeli %95 |
|---|---|---|
| Bütün sınav maçları | 11,22 → 11,06 | −0,16 [−0,27, −0,05] |
| Etkinin 2 sayıyı geçtiği 447 maç | 11,81 → 11,40 | −0,41 [−0,77, −0,04] |
| Yalnız 2026/27 (411 maç) | 11,07 → 11,02 | −0,05 [−0,27, +0,16] |
| Eksiklerin yalnızca %70'i biliniyorsa | 11,22 → 11,09 | −0,13 [−0,23, −0,03] |
| Eksiklerin yalnızca %50'si biliniyorsa | 11,22 → 11,13 | −0,10 [−0,18, −0,02] |

- Toplam: +0,01 [−0,06, +0,07]. Kazanç yok, bu yüzden toplam değiştirilmez.
- Piyasa hâlâ daha iyi: düzeltilmiş güç − piyasa +0,24 [+0,11, +0,36].

Betik: `scripts/run_absence_research.py`; botta çalışan hesabın kendisini ölçer.

## Sınırlar

- Geçmiş OUT listeleri saklanmamış. Onların yerine, o maçta süre almayan ve nedeni "teknik karar" olmayan düzenli oyuncular kullanıldı.
- Sınav sezonları daha önce güç modelinin ölçümünde ve kaba bir üst sınır denemesinde de kullanılmıştı; tam el değmemiş bir sınav değildir.
- Oynaması şüpheli, Day-To-Day ve geri dönen oyuncular hesapta yok. Maça yakın açıklanan eksikler, tahmin daha önce mühürlendiyse görünmez.
- Yalnızca NBA. EuroLeague ve EuroCup için doğrulanmış sakatlık kaynağı yok.
