# ZEYNAL · Bütünleşik teslim ve kabul kaydı

Çalışma 28 Kasım 2026 tarihinde PR #165'in `5c8a1ea` başından
başladı. Hedef dal `fix/unified-market-runtime-20261129`. PR tabanı
`dev/player-input-official-source-parity-20261127`. Entegrasyon #162
başındaki `7424636` bu dalın atasıdır. #163'ün bağımsız üç araştırma
commit'i etkin model zinciri için önkoşul değildir. Önceki yerel
piyasa taslağındaki dosyalar yerinde tutuldu. Yeni dalın native-kanıtlı
piyasa okuyucusu tekrar kullanıldı. GitHub PR açık kalır.

## Gerçek erişim ve kaynak kullanım matrisi

| Kaynak | Etkin rol ve kanıt | Açık iş |
| --- | --- | --- |
| ESPN | NBA resmî olmayan operatif fikstür kimliği, box-score, sonuç ve kadro. Arşivlenmiş native belgeler testte yeniden doğrulanıyor | Bu teslimin yürütücüsünde cihaz arşivi yok |
| NBA resmî kaynakları | PDF sakatlık kaynağı ve zaman/kimlik kontrolleri. Mevcut kontrollü CDN geri dönüşü | Gerçek zamanlı kanıt ve tahmini dakikanın maç bazlı uygulanması koşullu |
| EuroLeague ve EuroCup resmî API | Fikstür, sonuç, takım/oyuncu kimliği; arşiv tekrar ve üç lig testlerinde bağlı | Bu teslimde genel canlı Avrupa taraması yapılmadı |
| The Odds API | Birincil kaynak, native zaman ve fiyat, model/kontrat uyumu varsa karar denetimi. Aynı ev/deplasman ve saat gerekli | Cihazdan daha önce fiyat alındı. Bu yürütücüde yetkili fiyat erişimi / ödeme makbuzu bulunmadı |
| API-Basketball | Bağlı ikincil fikstür, istatistik, oran teşhisi. Kota uygunsa bağımsız kontrol veya geri dönüş | Aktif fiyat ve sözleşme kanıtı şart. Eksik yayın zamanıyla güncel karar yapılmaz |
| İddaa | Bu teslimde anonim katalog ve bülten okuması doğrulandı. 5 gelecekteki NBA fikstürü, 13 yayınlanan şema; Avrupa'da o okumada aktif fikstür yok. 12 şema normalleştirildi | Yayın zamanı bültende yok. Çeyrek galibi ödeme kapsamı, handikap işareti ve uzatma yolları ayrıca doğrulanmalı |
| Eurohoops, Basketball Sphere, Basketlogy, 82 kulüp | Kadro/haber gözlemleri ve kaynak tanısı. Fiyat veya maç katılımı sağlayıcısı olarak kullanılmaz | Her kulübün aktif erişimi ve oyuncu kararına bağlanması ayrı ölçülür |
| SportsDataIO | Depoda eski adaptör var; birleşik hesap zincirine aktif bağlantı kanıtı yok | Yetkili erişim ve model sözleşmesi doğrulanmadı |
| MoviOdds, Oddspedia | Bu dalda etkin, izinli native entegrasyon doğrulanmadı | Aktif fiyat ve kullanım izni kanıtı gerekiyor |

İddaa belge özetleri `9460c4bb937e` (katalog),
`32b398c0d659` (maç bülteni), `7685b27bc095` (ligler).
Gözlenen kodlar `1_2`, `2_111`, `2_113–116`,
`2_619–622`, `2_746–747`, `2_776`. `2_111` (yarı/maç
sonucu) ham gözlem olarak duruyor. İlk ve maç toplamı, maç galibi,
handikap, ilk yarı galibi, çeyrek galibi, ev/deplasman toplamı,
ilk yarı takım toplamları ve ML+toplam kodlarının fiyatları ayrıştırılır.
Çeyrek toplamı, ikinci yarı, alternatif fiyatlar ve oyuncu istatistikleri
için o maç bülteninde uygun aktif örnek yoktu. Böyle satırların bilinmeyen
piyasa/ödeme bağları ham gözlem olarak saklanır.
[Resmî İddaa bülteni](https://www.iddaa.com/program/basketbol)

## Çalışan zincir ve model girdileri

| Girdi / bileşen | Durum | Gerçek kullanım |
| --- | --- | --- |
| İlk NBA ve Avrupa takım gücü | Mevcut üretim ve arşiv referansı | İlk tahmin saklanır. Aynı native maç ve resmî sonuçla ölçülür |
| NBA güncel rakip, tempo ve verimlilik | Aday arşivi ve izole çağrı zincirine bağlı | Sonuç skoruna ve ortak periyot simülasyonuna girer. Box-score tempo tahmini kullanılır |
| Avrupa tempo/verimlilik | Liglere özgü aday ve ilk Bayes referansı | 40 dk normal süre. NBA oyuncu katsayıları aktarılmaz |
| NBA rotasyon ve geçmiş oyuncu dakikası | Koşullu, izole aday | Doğrulanmış dakika/oyuncu geçmişi uygunsa aynı maçın arşivlenmiş rotasyon senaryosu ve 8.192 yolları açılır |
| Resmî kadro, sakatlık, haber | Kaynak gözlemi ve yeri geldiğinde doğrulanmış oyuncu girdisi | İlk beş, süre ve oynama olasılığı ancak uygun kanıtla uygulanır |
| Şut profili ve box-score | Box tempo/verimlilik hesaplarıyla kısmi | Gerçek şut kalitesi, maç bazlı On/Off ve oyuncu uyumu tam kanıtlanmadı |
| Koç, PBP, seyahat ve dinlenme | Sayısal ana skora tam bağlanmadı | Ayrı koşullu araştırma ve kaynak hizası. Doğrulanmış veri gerektiriyor |
| Uzatma ve oyuncu özel piyasaları | Kısıtlı gözlem ve ayrı değerlendirme | Doğrulanabilir ortak OT/oyuncu dağılımı ve piyasa sözleşmesi olmadan eşleşmiş ödeme olasılığı yok |

Piyasa modeli değişmeden aynı arşivden periyot, yarı, takım toplamı ve
maç toplamı okunur. İddaa 1H takım ve kazanan referansları aynı NBA
rotasyon kaydını kullanabilir. Bülten yayın zamanı ve ödeme kuralı
eksikse bu karşılaştırma kaynak gözlemidir ve sözleşmeye bağlı yön
isabetine yazılmaz.

## Uygulama ve sürüm kabulü

- Yayın sırası, model okuma, Piyasa ve İddaa menüsü aynı maç kimliğine
  bağlıdır. İddaa sayfalıdır. Aynı gözlem özeti altındaki farklı periyot
  ve baremler tutulur. Süresi geçen fiyat arşiv olarak etiketlenir.
- Bekleyen fixtür isteği boşta çalışan araştırma turunu uyandırır.
  Son denemede o maça özgü bir engel kaydedildiyse özet onu gösterir.
  Arşiv kanıtı ekleme ve kaynak okumaları izole kapsamda çalışır.
- `/accuracy market [NBA | EUROLEAGUE | EUROCUP]` mevcut native
  karar denetimini yeniden kullanır. Örneklem maç başına ilk tekil baremle
  belirlenir. Eşzamanlı ayırt edilemeyen alternatifler dışlanır. ML ve
  Alt/Üst, platform ve ödeme kurallarına göre ayrı hesaplanır. Model ve
  marjsız fiyat referansı aynı sonuçlarda puanlanır. İlk tahmin değişmez.
- Son doğrulanmış cihaz skor ölçümü NBA 83 maçta toplam MAE 15,90.
  EuroLeague Bayes QMC ölçümleri ayrı 14 ve 10 maçta 12,58 ve 11,31.
  EuroCup 13 maçta 12,57. Bu teslim gösterim ve kimlik doğrulamasını
  geliştirir. Yeni cihaz skor iyileşmesi veya kalibre edilmiş güven endeksi
  için ölçüm henüz yok.
- Temsili Telegram komutu `/accuracy market NBA` → «Maç sonucu (ML) /
  Alt-Üst · Bağımsız doğrulanmış maç 0» (native kural yoksa).
  Pozitif sonuç, yalnız yerel native karar ve resmî sonuç eşleşirse döner.

UserLAnd'de PR dalına bağlı çalışma kopyasında tek komut
`bash scripts/run_isolated_test_bot.sh --staging`. Başlatıcı kendi
klasöründen çalışır, aynı kurulumda ikinci poller açılmasını önler
ve güncellemeyi yalnız fast-forward ile alır. Arşiv ayrı izole
veri dizinindedir. Kurulumda mevcut Python ortamı veya belgelenmiş
önceki izole venv geçerlidir. Telefon ARM64 çalışması ve gerçek
Telegram teslimi bu yürütücüde doğrulanamadı.

Eski dalda kalmış veya depo dışında açılmış terminalde
[`start_unified_staging.sh`](../scripts/start_unified_staging.sh)
çalıştırılabilir. Ayrı bir `$HOME/zeynal-unified-staging` kopyası açar ve
PR #165 dalını kullanır. Var olan izole arşiv, sabitlenmiş NBA modeli ve
test kimliği kendi dizinlerinden okunur. Eski çalışma kopyası yerinde
kalır. Var olan test botu aynı cihazda açıksa ikinci poller başlatılmaz.
Yerel sürüm değişiklikleri bulunduğunda başlatma durur ve dosyalar korunur.

Fly.io yapılandırması 8080 `/health` ve `zeynal_data` → `/data`
kullanır. Yetkili dağıtımda mevcut görüntü ve release SHA'sı, volume
kimliği ve son snapshot önce kaydedilir. Doğrulama başarısızsa aynı
makinede önceki görüntü ve release SHA'yla geri dönüş mevcut iş akışında
tanımlı. Bu teslim Fly.io'ya gönderilmez. Canlı üretim ve gerçek bot
kimlik bilgileri burada yok.

[Mevcut Fly.io geri dönüş iş akışı](../.github/workflows/fly-existing-machine-deploy.yml)
· [Tek teslimat PR'ı](https://github.com/Girayzeynal/zeynal-bot-core/pull/165)

## 28 Kasım · Canlı anonim kaynak okuması ve arşiv denetimi

ESPN NBA gün bülteni ve resmî EuroLeague ve EuroCup 2026 sezon API'leri
HTTP 200 döndürdü. Mevcut parser NBA'de 5 fikstür, EuroLeague'de 380
fikstür ve 140 periyotlu final, EuroCup'ta 224 fikstür ve 128
periyotlu final doğruladı. Belge özetleri sırasıyla
`af9d3b343bd4`, `6bfdd05f32c4`, `30db071cd245`.
Kaynak okumasıyla telefonun kalıcı kayıtlarına sonuç yazılmadı.
Yeni model/piyasa arşiv denetimi yalnız fiyat kararının bağlandığı
aday SHA'sını ve kalıcı yayın kanıtını açar. Aynı lig adının
`EuroCup` ve `EUROCUP` biçimleri eşlenir. Eski kayıtlı aday
politikalarının kimliği kendi arşiv kanıtlarından okunur.

## 29 Kasım · Yetkili, salt okunur sürüm ön kontrolü

- Fly.io [CHECK_ONLY #24](https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/46225986033)
  mevcut `main` SHA'sını, yetkili bağlantıyı, beklenen makineyi, bağlı
  `/data` volume'unu ve geri dönüş için mevcut görüntü ile release
  kimliğini doğruladı. Snapshot, görüntü yayını ve makine güncellemesi
  adımları atlandı. Üretim değişmedi.
- Üretim raporları SQLite satırlarını doğrulama başlamadan önce okuyup
  işlemi kapatan ortak runtime okuyucusuna geçirildi. Bir ligin kilit,
  sorgu kesintisi veya kanıt hatası diğer iki ligin doğrulanmış
  raporlarını düşürmez. Kısmi sonuç toplamı yalnız okunabilen ligleri
  kapsar. Tarihsel model denetimi için SHA'sı sabitlenmiş eski okuyucu
  aynen korunur.
- İddaa ilk yarı raporu, ilk tahmin ile ilk yerel maç öncesi baremin
  yönünü doğrulanmış ilk yarı sonucuna karşı ölçüyor. Doğru, yanlış,
  bareme eşit ve yönsüz karşılaştırmalar ayrı sayılır. İsabet oranının
  paydası doğru ve yanlış yönlerin toplamıdır. Önceden verilmiş bir
  bahis kararını veya ödeme doğrulamasını temsil etmez.
- Son kullanıcı cihaz raporunda NBA toplam MAE 99 maçta 15,92. İlk
  tahmin ve V3 aynı 16 maçta 16,01 ve 13,46. İddaa ilk yarıda aynı 15
  maçta model 8,87 ve barem 10,10. Bu teslim skoru yeniden eğitmedi.
  Yürütücüde cihazın doğrulanmış yerel arşivi bulunmadığından 15 maçın
  yeni yön sayaçları hesaplanamadı.
- Aynı raporda 0 doğrulanmış ML veya tam maç Alt/Üst yönü, 56 ödeme
  kuralı doğrulanmamış satır, 77 eski bağlamsız kayıt ve 2 yayın kanıtı
  doğrulanmamış aday kaydı görülüyor. Kaynak ve zaman bağları eksik
  kayıtlar başarı yüzdesine eklenmez. Kullanılacak platform ve piyasa
  için geçerlilik tarihli kural kanıtı, eşlenmiş native fiyat ve
  gerekiyorsa doğrulanmış uzatma yolları gerekir.
- İddaa Yardım Merkezi basketbol [Maç Sonucu](https://www.iddaa.com/yardim/basketbol/detay/mac-sonucu-283?category=sporlar)
  ve [Toplam Sayı Alt/Üst](https://www.iddaa.com/yardim/basketbol/detay/toplam-sayi-a-u-284)
  için uzatmaları dahil eder. [İlk Yarı Toplamı](https://www.iddaa.com/yardim/basketbol/detay/ilk-yari-toplam-sayi-a-u-290)
  ilk iki çeyreği kapsar. [Handikap](https://www.iddaa.com/yardim/basketbol/detay/handikapli-mac-sonucu-291?category=sporlar)
  sayısı aksi belirtilmedikçe ev sahibine aittir. Bu belgeler, başka
  bir platform veya geçmiş bir fiyat için geriye dönük karar kanıtı
  olarak kullanılmaz.
- Avrupa resmî haber sayfası denemesinde HTTP 403 alındı. Aynı alan
  adı için bekleme kuralı diğer çağrıları durdurdu. Önceden doğrulanmış
  fikstür ve FINAL API okumaları farklı kaynaktır.
- Gerçek kabul için PR başı SHA'sı izolasyonda Telegram üzerinden
  gözlenmeli. Bu ortamda özel test botu kimlik bilgileri ve telefon
  arşivi bulunmuyor. PR #165'in tabanındaki #164 ve #162 zinciri
  açık, üretim dalı `main` ve dağıtım bu kabulün dışındadır.

## 29 Kasım · NBA maç toplamı ve box-score kapsamı

19 Kasım 00.00 UTC eğitim kesitinde, depodaki ESPN arşivinden doğrulanmış
210 normal süre sonucu kullanılabiliyordu. Bu maçların 70'inde uygun,
kesitten önce kaydedilmiş box-score vardı. İncelenen sonraki 64 maçın
63'ünde V3, iki takım için yeterli box-score geçmişi bulamadı.

Güncel NBA değerlendirmesi, bu durumda ilk doğrulanmış tahminin beklenen
ev–deplasman farkını kullanır. Maç toplamını ilk projeksiyon ile
doğrulanmış normal süre lig toplamlarının medyanının ortasına taşır.
Kesitte lig medyanı 225 sayıydı. Çeyrek oranları ve ortak simülasyon
varyansı aynı geçmişteki gerçek normal süre periyotlarından hesaplanır.
Önceden alınmış veriler, sağlam ilk kayıt, maç kimliği ve beş dakikalık
yayın sınırı gerekli. Bot kayıtlı skoru «toplam dengeleme adayı» olarak
gösterir. Bu aday skor karşılaştırmasına katılır. Piyasa yönü
yayınlamaz ve kalibre edilmiş kazanma olasılığı taşımaz.

| Geriye dönük karşılaştırma | Eşleşme | Toplam MAE ilk → aday | Toplam sapma ilk → aday |
| --- | ---: | ---: | ---: |
| ESPN 19–23 Kasım maç günleri | 35 | 17,92 → 17,65 | +3,10 → +2,73 |
| ESPN 24–28 Kasım maç günleri | 28 | 14,62 → 13,73 | +9,24 → +9,24 |
| İki dönem birlikte | 63 | 16,45 → 15,91 | +5,83 → +5,63 |

Toplam RMSE 20,42'den 20,02'ye düştü. Beklenen skor farkı iki tarafta
aynı kaldı, fark MAE'si 8,90. Sonraki dönemdeki yüksek tahmin eğilimi
sürdü. Karşılaştırma sabit NBA V1 artefaktının
`cd1a7e83d87f68036b8a009d8f2984fd70b0d4cebdcdc0691a223f478fcf7982`
puan hesaplamasını yeniden çalıştırır. Test skorları model girdisi
olmadı. Sabit eğitim kesiti ve daha sonra alınmış ESPN FINAL sonuçları
kullanıldı. Telefonda yayımlanan 99 ilk tahminin canlı performansı
ayrı bir kayıttır. NBA dışında model değişikliği yok.

Tekrarlama için `hybrid_engine.paired_dynamic_replay` aracına
`--receipts-directory` ile
`docs/evidence/issue90-chronological-native-20261118.tar.gz` arşivinin
açıldığı klasör, `--score-fallback-holdout-directory` ile ESPN'in
19–28 Kasım günlük NBA scoreboard makbuzları verilir.
`--training-cutoff-utc 1795046400 --year 2026` ve düzenli
`--frozen-model` dosyası ile
`--frozen-model-sha256 ae4e578f441770883247e648314c1a7a29c86caa76ab4aa6af006fda4b10254e`
kullanılır. Dondurulmuş model `nba-phase843-resource-inputs-20261113.tar.gz`
arşivindedir. Araç kaynak makbuzlarının SHA'larını ve skor bileşenlerini
yazar.

## 29 Kasım · Aynı maç raporunda tek değerlendirme

NBA `/analyze` seçili aday kaydını fiyat işlemi başlamadan sabitler.
Özet, periyot, aralık ve piyasa hesabı aynı kayıt kimliğini kullanır.
EuroLeague ve EuroCup Piyasa düğmesi açıldığında, açık rapordaki kayıt
kimliğine bağlı değerlendirme okunur. Arka planda yeni aday yayımlansa
bile eski raporda başka bir modelin fiyat yönü görünmez. Seçili
dağılım doğrulanamaz veya eskirse kaynak gözlemi ve neden gösterilir.
İlk model ayrı arşivden okunabilir. Avrupa fiyat incelemesi, aynı
oranı özet ve ayrıntı olarak iki kez çoğaltmadan ödeme hesabıyla
birlikte tek kez listeler.

NBA piyasa sayfası hem kendi fiyatının hem de seçili skorun süresine
bağlıdır. Süresi dolan bir yarı fiyatı başka bir platformun geçerli maç
toplamı fiyatını arşivlemez. Önceki modelin fiyat kartları Arşiv
bölümünde, kaynak durumu Model / Kaynak bölümünde görülebilir. Yeniden
başlatmadan sonra geri yüklenen kartlar arşiv olarak gözükür. Rotasyon
seçilirse kendi doğrulanmış makbuzu ve fiyat süreleri kullanılır.

Model / Kaynak, kayıtta yer alan hesap girdilerini ve uygulama
durumlarını gösterir. `/test runtime`, ilk kayıt kimliğinin yanında
gönderim için hazırlanmış güncel aday veya rotasyon kimliğini belirtir.
Bu kimlik gerçek Telegram teslimi yerine geçmez. Bilimsel model ve
kalibrasyon dosyaları, ilk tahminler, mevcut aday protokolü ve fiyat
makbuzları bu değişiklikte korunur.

## 29 Kasım · NBA Piyasa düğmesinden fiyat yenileme

Standart NBA kartında Piyasa düğmesi, ekrandaki V3 kaydı geçerliyse
ve en az bir fiyat eskimişse ya da fiyat yoksa güncel kaynak kontrolü
yapar. Sayfalar arasında ilerlemek yeni sorgu başlatmaz. Kontrol, ilk
tahmini SQLite'tan maç ve model kimliğiyle salt okunur açar. Başka bir
aday yayımlanmış olsa da fiyatı açık kartın model ve kayıt SHA'sı ile
eşleştirir. Başarılı kontrolde yalnız Piyasa bölümünün sayfaları yenilenir.

Yenileme mevcut sağlayıcı kotasını ve önbelleğini kullanır. Aynı kart
için art arda denemeler en az 60 saniye arayla yapılır. Modelin süresi
veya maçtan beş dakika önceki sınır dolduğunda yeni kontrol yapılmaz.
Sınırda gelen sonuç ekrana alınmaz. Kaynak boşsa, doğrulama başarısızsa
veya süre aşılırsa ekranda kısa neden ve varsa arşiv fiyatı görünür.
İlk tahmin, aday skor, kalıcı fiyat kanıtı ve rotasyonun ayrı fiyat
işleyişi korunur.

Otomatik kabul testi kayıtlı Telegram düğme işleyicisi ve gerçek SQLite
ilk tahmin kaydıyla çalışır. Fiyat yanıtı temsilidir. Test, aynı aday
kimliğinin iletildiğini, farklı aday fiyatının reddedildiğini, sayfalama
ve tekrar tıklamanın isteği çoğaltmadığını ve süre sınırını denetler.
Canlı kabul için test botunun arşivi ve yetkili sağlayıcı erişimi gerekir.
