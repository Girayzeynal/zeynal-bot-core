# İddaa fiyat karşılaştırması (02.01.2027)

`/analyze` cevabının sonuna "💰 İDDAA FİYAT KARŞILAŞTIRMASI" bölümü eklenir. Resmî tahmin, mühür ve model
değişmez; bölüm yalnızca tahminle birlikte kaydedilmiş teklifleri okur. Yeni istek ve kota harcaması yoktur.

## Neden "daha düşük" yetmez

02.01.2027 günü İddaa bülteninde NBA'in 10 maçı ölçüldü: şirket payı kazanan, handikap ve toplamda %22-23,
aynı maçlarda DraftKings'te yaklaşık %5. İddaa oranı bu yüzden neredeyse her zaman düşüktür. Bölüm bunun
yerine farkın parasal karşılığını yazar.

## Hesap

- Adil oran: diğer şirketlerin tam aynı çizgideki oranlarından payları çıkarılır, olasılıkların medyanı alınır.
- 100 TL'de sonuç: `100 x (olasılık x İddaa oranı - 1)`. Diğer şirketlerin olasılığı doğruysa geçerlidir.
- Başa baş için gereken isabet: `1 / oran`.
- Çizgi farklıysa oran dönüştürülmez; yalnızca farkın hangi tarafın lehine olduğu yazılır.
- Bir şirket iki kaynaktan gelirse bir kez sayılır.
- İddaa handikabın kime ait olduğunu yazmaz. Sayı, diğer şirketlerin ev çizgisiyle aynı işaretteyse ve en çok
  3 sayı uzaktaysa kullanılır; değilse handikap satırı gösterilmez.
- İddaa diğerlerinden iyi fiyat verirse ❗ çıkar. Geç güncellenmiş ya da hatalı oran olabilir.

## Sınırlar

Pay iki tarafa orantılı dağıtılır; büyük favorilerde bu yöntem yaklaşıktır. Bölüm bahis önerisi değildir.
Gösterilen oranlar mühür anına aittir. Arşivden açılan tahminlerde bölüm gösterilmez.
