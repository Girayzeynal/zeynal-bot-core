# Otomatik maç analizi ve son çizgi kaydı (gölge)

Onay: 02.01.2027. Resmî tahmin, mühür, arşiv ve MODEL_DIGEST değişmedi.

## Kota kontrolü (önce yapıldı)

* The Odds API: bir analiz = 3 piyasa × 1 bölge = 3 kredi. Süreç günde en çok 24 istek gönderir; analiz başına
  olay listesi + oran = 2 istek (ayrıca saatte en çok bir kez spor listesi), yani günde en çok yaklaşık 11 analiz.
  Ücretsiz planın günlük kredi payı bundan da azdır (500 kredilik planda 31 günlük ayda 17 kredi ≈ 5 analiz).
  NBA gecesi 15 maça kadar çıkar: **yetmez**.
* Resmî arşiv: raporlar arşivi bütün okur ve 1.000 kayıt / 48 MB sınırında durur. Her NBA maçını oraya yazmak
  sezon içinde bu sınırı doldurur ve kayıtlı kalibrasyon planına giren maçları değiştirir.

Sonuç: yalnızca anahtarsız ESPN sayfaları okunur (ücretli istek: 0) ve kayıt ayrı bir küçük dosyaya yazılır:
`/data/auto_analysis.sqlite`.

## Ne yapar

* `hybrid_engine/auto_analysis.py`: her normal sezon NBA maçı için, başlamasına en çok 10 saat kala, bir kez:
  `/analyze` ile aynı skor fonksiyonu (`project_scores`, aynı geçmiş), güç modeli ve o anki ESPN çizgisi.
  Çizgi yoksa son bir saate kadar beklenir; son 10 dakikada yeni tahmin yazılmaz.
* Son 15 dakikada iki dakikada bir aynı şirketin çizgisi okunur; planlanan başlangıçtan önceki sonuncusu kalır.
  Dosya, başlangıçtan sonraki bir saati kabul etmez (CHECK).
* ESPN hatası: her hatadan sonra tahminler 10 dakika, hata veren maç 30 dakika bekler. ESPN reddederse (403/429)
  son çizgi dahil bütün otomatik istekler 30 dakika, `Retry-After` daha uzunsa o kadar durur.
* Siz `/analyze` çalıştırırken otomatik kısım yeni istek göndermez (istek başına en çok 60 saniye bekler).
* Hata bir sonraki denemeye kalır, botun geri kalanına ulaşmaz. `ZEYNAL_AUTO_ANALYSIS=0` kapatır.

## `/otomatik_karne`

Sıradaki maçlar; aynı maçlarda ortalama hata (resmî hesap, güç modeli, ilk çizgi, son çizgi); çizgi hareketi:
çizgi tahminden sonra modelin tarafına mı kaydı. Kurallar ilk kayıttan önce sabitlendi: her maç sayılır, normal
sürede biten maçlarda hata, gün bazlı %95 aralık, en az 30 maç ve 10 gün. Toplamda modellere ortalama uzatma payı
(1,27 sayı) eklenerek taraf belirlenir.

## EuroLeague ve EuroCup

Aynı defter, aynı kurallar; ayrıntı ve farklar `docs/europe-parity-20270102.md` içinde.

## Ölçümler (gerçek ESPN, 02.01.2027, bot sunucusundan değil geliştirme ortamından)

* Utah–Boston: 110,85 – 121,35, canlı botun mühürlediği tahminle aynı. Son çizgi kaydı başlangıçtan 18 saniye önce
  224,5 / −8,5 yazdı; başlangıçtan sonra değişmedi.
* Yoğun gece denemesi: 200 saniyede 319 istek, ret yok. Üretimde aynı sayı saatlere yayılır.
* Bir maçın geçmişini okuma (`/analyze`ın en uzun adımı): tek başına 7,3–7,4 sn; otomatik kısım çalışırken 6,8–7,2 sn.

## Sınırlar

* Çizgi tek kaynaktandır (ESPN'in gösterdiği şirket). "Son çizgi" planlanan saatten önce görülen sonuncudur;
  şirketin kapanış anı ayrıca doğrulanmaz.
* Sakatlıklar hesapta yoktur. Bot kapalıyken geçen maçlar kaydedilmez.
* Maç başına yaklaşık 22 ESPN isteği; yoğun gecede 300 dolayında, aralıklı.
