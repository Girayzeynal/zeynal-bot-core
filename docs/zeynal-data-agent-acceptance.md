# ZEYNAL DATA AGENT — görev ve kabul sözleşmesi

Tek koordinatör, mevcut V5 ve immutable arşivler korunur. İlk aşama yalnız izole
arşiv taraması; herhangi bir canlı veri alımı veya üretim bağlantısı yoktur.

| Görev | Kabul |
|---|---|
| Fikstür/lig/sezon/TSİ | Native kimlik, tutarlı maç ID ve kaynak saati |
| Takım ve oyuncu verisi | Kaynak ve erişilebilirlik zamanı, ham kanıt |
| Sakatlık/kadro/dakika/rotasyon | Resmî kaynak, kimlik eşleştirme, belirsizlik korunur |
| Tempo/verimlilik | Geçerli box ve hesap tanımı |
| Piyasa | Barem/kontrat/ödeme kuralı, yayın saati, tüm eksikler açık |
| Sonuç/kalibrasyon | Immutable sonuç, geçmişe veri sızıntısı yok |
| Alternatif kaynak | Erişim koşulları, kota, kaynak önceliği; engel atlatılmaz |
| A/B | Aynı maç, aynı model, aynı kesim, eş kanıt |

Aşama 1: /agent, otomatik 8 kayıtlık tarama, 30 saniye aralık. Salt okunur,
sonuçlar RAM'de; yeniden başlatılırsa tarama yeniden başlar. NBA ham kaynak
referansları ve saatleri, arşiv kapsamı kontrol edilir. Avrupa ham veri okuyucu,
dış kaynak keşfi, canlı toplama/merkezi kota ve A/B model besleme sonraki
aşamalar; tamamlanmış sayılmaz. Veri doğrulaması doğruluk garantisi değildir.

Aşama 2 ancak arşiv kanıtından sonra: mevcut ControlledTransport ile kontrollü
canlı adaptörler, provider-specific bütçeler, bağımsız kaynak karşılaştırması.
Aşama 3: dondurulmuş veri paketiyle aynı maçlarda shadow A/B. Üretim değişikliği
ancak kanıtlı kabulden sonra. Herhangi bir ücretli kaynak otomatik satın alınmaz.

## Canlı shadow bağlantısı

İzole V5 çalışırken ayrı ajan, 5 dakika döngüsü, en fazla 16 native JSON isteği/döngü, bir NBA takım geçmişi/döngü, takım başına bir saat aralık. ESPN ve resmî EuroLeague/EuroCup fikstürleri; NBA geçmişi ve box doğrulaması. Kanıtlar agent-live/receipts içinde içerik adresli, 256 MiB/4096 dosya üst sınırı. Ücretli piyasa çağrısı yok, üretim veri hattı değişmez. Ajanın sakatlık/dakika ve Avrupa box/oyuncu adaptörleri bu sürümde bağlı değil. 429 ve erişim hataları veri eksikliği olarak kalır. /agent arşiv ve canlı durumu ayrı gösterir.

NBA sakatlık adaptörü: 15–90 dakika penceresinde bir maç/döngü; takım geçmişi görevinin yerine çalışır, aynı native istek bütçesine tabidir. Resmî PDF ve ESPN gözlemleri ayrıdır, kadro doğrulandı iddiası yoktur. Avrupa katalogları 30 dakikaya kadar yalnız açıkça eski gözlem olarak gösterilir. Büyük JSON gövdeleri içerik adresli ayrı saklanır; zarf orijinal saati ve hash'i korur. Üretime okuma bağlantısı henüz yoktur.

## Avrupa ve güvenli aktarım

Resmî EL/EC sezon kaydı + son tamamlanan maç stats/box, robots-gated tek haber indeksi gözlemi, aynı döngü bütçesi. Haber adayları ve sezon kaydı maç katılımı değildir. ESPN gözlenen baremler mevcut belgeden, ek ücretli sorgu yok. İzole V5 yalnız hash/saat kontrollü, en çok 90 saniyelik NBA geçmiş kaynak zarfını yeniden kullanabilir; aksi halde mevcut native fetch. Fikstür son kontrolü her zaman mevcut yol, ajan önbelleğinden gelmez. Avrupa model girdisi, gerçek piyasa kapsamı ve kaynak erişimi ayrıca doğrulanmalıdır.

## Avrupa tempo/model aktarımı

İzole V5, ajanın kaydettiği tamamlanmış EL/EC maçlarına ait JSON box belgelerini ağ sorgusu olmadan yeniden doğrular. Aynı lig/sezon, son 10 maç/takım, normal süre, yerel hash, kaynak saati, maç ve skor eşleşmesi. 7 günlük alım yaşı sınırı, en çok 20 eşleşen geçmiş maç. Eski kaynak saati korunur; güncel fikstür/oyuncu durumu olarak sunulmaz. Mevcut hierarchical_pace_scores yeterli box verisi varsa devreye girer, yoksa mevcut skor modeli devam eder. Güncel oyuncu dakikası tahmini ve bağımsız piyasa kapsamı henüz tamamlanmamıştır. Model kaynak özeti değiştiğinden MODEL_DIGEST değişir; eski kayıtlar silinmez.

## Avrupa oyuncu dakika/etki adayı

40 dakika / takım başına 200 dakika, en az 6 son geçerli normal süre box her takım için, 1 saatlik resmî sezon dizini, %85 korunmuş tarihsel dakika kapsamı (mühendislik başlangıç eşiği). Kalan oyuncuların güncel dakikası bilinmiyor; aday tarihsel koşullu dağılımdır, kesin kadro/sağlık değildir. Aynı eğitim maçlarında takım kontrolü ve oyunculu ridge pace/rating karşılaştırılır; fark ilk tahminin ayrı shadow skoruna bir kez yansır. Asıl skor, olasılık ve piyasa karşılaştırması değişmez. Gerçek ileriye dönük performans ve maç katılımı teyidi olmadan otomatik ana modele terfi yoktur.

## Mevcut işçilerin tamamlanması

Sonuç işçisi NBA yanında EL/EC için bekleyen maçların sezon kataloğunu işler. Bir lig/sezon için bir sorgu; ajanın geçerli önbelleği varsa tekrar sorgu yok. Mevcut kalibrasyon işçisi dondurulmuş Avrupa oyuncu adayını gerçek normal süre sonuçlarıyla takım/toplam/çeyrek MAE ve RMSE üzerinden karşılaştırır. Otomatik terfi veya olasılık kalibrasyonu iddiası yok. Arşiv denetiminde üç lig için aynı salt okunur yükleyici ve DB/WAL değişiklik kontrolü; eski kayıtlar korunur. Geçerli Avrupa box tekrar istenmez; CI aynı benchmark'ı ikinci kez çalıştırmaz. Canlı işletim ve piyasa/katılım kapsamı ayrı kabul gerektirir.

## Depolama sınırı ve tahmin kanıtı

Mevcut 256 MiB/4096 dosya sınırı korunur. Canlı gözlem alanı dolarsa ağ ve kaynak denetimi sürer; yeni kalıcı kanıt yazımı reddedilir, kaydedilmeyen zarf NBA önbellek aktarımına/Avrupa indeksine kabul edilmez. Bu durum ayrı gösterilir; eski kanıtlar otomatik silinmez. ESPN piyasa gözlemleri kaynak başına bir dosyada gruplanır; var olan aynı dosyayı yeniden yazma kaldırıldı. Kalıcı uzun dönem saklama alanının büyütülmesi ayrı işletim kararıdır. İzole V5 yeni tahminlerin ham JSON kaynak referanslarını kendi assets dizininde saklar; model girdi ve yayın kontrol saatleri ayrı kayıtlanır. Bu dizin ajan shadow deposundan bağımsızdır; eski tahminler değiştirilmez.
