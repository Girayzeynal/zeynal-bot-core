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

## 29 Kasım · Avrupa takım hesabı ve ortak periyot dağılımı

Önceki akış, ligde 30 geçerli box-score bulunamadığında veya rakiplerden
biri için yeterli yakın tarihli box-score olmadığında tüm Avrupa adayını
durduruyordu. Güncel değerlendirme bu koşullarda lig ve sezona ait resmî
normal süre sonuçlarıyla mevcut Bayes takım hücumu ve savunma hesabı
üzerinden yayınlanabilir. NBA katsayısı kullanılmaz. Lig sonuçları veya
maç kimliği yetersizse yayın engeli geçerlidir.

Eski takım hesabı her simülasyonda maç skorunu sabit oranlarla çeyreklere
bölüyordu. Yeni hesap, yalnız eğitim kesitinde mevcut olan maçların ev ve
deplasman çeyrek payı sapmalarını birlikte örnekler. Her örnekte iki
takımın maç skoru, farkı ve galibi birebir korunur. Çeyrekler ve yarılar
aynı tamsayı yollarından hesaplanır. Box-score verisi uygun olduğunda
mevcut tempo hesabı kullanılır. Bu yolun galip olasılıkları, skor ve
piyasa kartları da aynı saklanan simülasyon örneklerine dayanır.

17 Kasım 16.11 UTC'de arşivlenen resmî lig belgeleri, EuroLeague için 110
ve EuroCup için 112 eğitim sonucu sağladı. Sonraki resmî FINAL kayıtları
yalnız ölçümde kullanıldı. Maçlar eğitim belgesindeki başlangıç, takım ve
lig kimlikleriyle eşleşti. EuroLeague'de bu eşleşmeyi sağlamayan bir maç
dışlandı. Sonuçlar sabit eğitim kesitli geriye dönük tekrar ölçümüdür.

| Ölçüm | EuroLeague · 29 maç / 6 TSİ günü | EuroCup · 16 maç / 2 TSİ günü |
| --- | ---: | ---: |
| %90 çeyrek aralığı kapsaması | 76/116 → 106/116 | 46/64 → 55/64 |
| Ortalama %90 çeyrek aralık skoru (düşük daha iyi) | 41,13 → 29,88 | 44,38 → 33,81 |
| %90 ilk yarı aralık skoru | 33,00 → 38,52 | 36,69 → 38,75 |
| %90 ikinci yarı aralık skoru | 47,72 → 43,48 | 69,38 → 59,25 |
| Maç toplamı MAE | 12,02 → 12,02 | 13,53 → 13,53 |

Aralık skoru hem aralık genişliğini hem de aralık dışında kalan sonucu
cezalandırır. Aynı maçın dört çeyreği bağımsız örnek kabul edilmedi.
Kapsama sonuçları güven endeksine dönüştürülmedi.

NBA'deki lig medyanı düzeltmesi ayrıca Avrupa takım skorlarında sınandı.
EuroLeague toplam MAE'si 12,02'den 12,22'ye çıktı. EuroCup'ta toplam
MAE 13,53'ten 13,35'e indi, toplam RMSE 16,78'den 17,50'ye,
25 ve üzeri hatalı maç sayısı ikiden üçe çıktı. Bu nedenle Avrupa
maç toplamlarına NBA düzeltmesi uygulanmadı. NBA ağırlığı için daha önce
aynı maçlarda doğrulanmış iyileşme, 63 maçta 16,45 → 15,91 toplam MAE'dir.
Daha karmaşık skor katsayıları veya kısa vadeli tek yönlü sapma düzeltmesi
bağımsız dönemde yeterli iyileşme göstermedi.

Tekrarlama için `python -m hybrid_engine.paired_dynamic_replay --year 2026
--europe-league LIG --europe-training-receipt ILK_JSON
--europe-final-receipt SON_JSON` kullanılır. İlk belgeler
`europe-phase95-native-20261117.tar.gz` içindeki `models/training-*`
kayıtlarıdır. Son belgeler resmî liglerin sezon fikstürü yanıtlarıdır.
Makbuz SHA-256 özetleri:

- EuroLeague eğitim `a8ce846768f2218cbb500d555fac9de791b80d909c75cc27641fae5fad152d2d`,
  sonuç `721d3049c3d00124d7d4cbd517d0ba1f48ff969b3440729f7926ba88f1523997`.
- EuroCup eğitim `828ea07187c361af9f8db0126b3ba2ad2660c19a4914833acb7ee91a7c79473e`,
  sonuç `c3ee5674953a4ca892c218b1412fbc69eeabe3eaa1d94cd07aadc5951711cc0f`.

Kod kimliği değiştiği için yeni adaylar yeni değerlendirme kapsamına
yazılır. İlk tahminler ve önceki aday dosyaları saklanır. Önceki
protokoller `/test modelaudit` ile okunabilir. Oyuncu dakikası, koç,
kalibre edilmiş güven, ödeme kapsamı ve gerçek Telegram kabulü ayrı
doğrulama gerektirir. Üretim yayını yapılmadı.

Avrupa ilk tahmin arşivinde birden fazla model bileşeni aynı snapshot
SHA'sını paylaşır. Güncel adayın eşleştirilmiş performansında ilk
Telegram skorunun bileşeni olan Bayes QMC seçilir. Sonuç ancak maçtan
sonra ve raporlama anına kadar doğrulanmışsa ölçüme katılır.

## 29 Kasım · Oyuncu girdisi, uzatma sözleşmesi ve Telegram kabulü

- NBA rotasyon hesabı, ilk maç önü değerlendirmesi sırasında geçerli
  bir dakika projeksiyonu varsa onu kullanır. İlk tahmin SHA'sı, lig,
  sezon, maç, iki takım, ilk kalıcı kayıt ve kadro gözleminin geçerliliği
  tekrar denetlenir. Kaynak tanıklarıyla doğrulanmış bir OUT kaydının
  dakikası sıfırlanır ve 240 takım dakikası mevcut projeksiyon kuralıyla
  paylaştırılır. Aynı dakika paketi tempo, verimlilik ve periyot hesabına
  girer. Kayıtlı rotasyonun yeniden denetimi aynı paketi karar saatiyle
  açar. Süresi dolan model kartı güncel teklif olarak kullanılmaz.
- Önceden tamamlanan tarihsel rotasyon kayıtları arşivde kalır. Yeni
  maç önü dakika kullanan kayıtlar performans ve sapma düzeltmesinde
  tarihsel rotasyonla aynı gruba alınmaz. Doğrulanmış paket bulunamazsa
  tarihsel rotasyon değerlendirilebilir. İlk kayıt oluştuktan sonra
  gelen bir dakika paketi için otomatik yeni rotasyon yayını bu
  adımda açılmadı. Dakikalar projeksiyondur, gerçekleşen süre veya
  doğrulanmış ilk beş değildir. Karşılaştırma modelin çağrı zincirini
  kanıtlar. Oyuncu katsayısının canlı isabet katkısı henüz ölçülmedi.
- İzole süreçte `ZEYNAL_TEST_OVERTIME_MARKET_RESEARCH=1` ile güncel
  NBA dinamik, EuroLeague ve EuroCup adayları kendi lig ve sezonlarının
  kaynakla doğrulanmış uzatma bloklarını normal süre beraberliği olan
  simülasyonlara ekleyebilir. Normal süre yolları korunur. Maç öncesi
  model ve uzatma örneği SHA'ları karara bağlanır. Sonuç denetimi,
  sözleşme kapsamını ve uzatma örneği özetini yeniden doğrular.
  Varsayılan kapalıdır. Uygun geçmiş bulunamazsa normal süre tahmini
  çalışır. Bu yöntem kalibrasyon, bahis önerisi veya canlı başarı
  garantisi vermez. Daha eski uzatma denetiminde NBA ve EuroLeague
  bağımsız örneklemleri ikişer maçtı. Takım veya koç bazlı uzatma
  katsayısı uygulanmaz.
- İddaa'nın basketbol Maç Sonucu ve tam maç Alt/Üst kuralları uzatmayı
  içeriyor. İlgili İddaa bülteni satırı kendi resmî kuralına bağlanır.
  Canlı anonim bülten bu kontrolde 10 NBA maçı döndürdü. Yayın saati ve
  açılış kanıtı sağlanmadı. EuroLeague ve EuroCup için uygun toplam
  bulunmadı. Bu okuma geçmiş veya güncel doğrulanmış bahis kararına
  çevrilmedi. BetOnline kendi sitesinde otomatik bahis önerisini
  kısıtlıyor. Bu platform için otomatik kural bağlantısı açılmadı.
  [İddaa Maç Sonucu](https://www.iddaa.com/yardim/basketbol/detay/mac-sonucu-283)
  · [İddaa Alt/Üst](https://www.iddaa.com/yardim/basketbol/detay/toplam-sayi-a-u-284)
  · [BetOnline kullanım kuralları](https://help.betonline.ag/en/articles/185155-betonline-rules)
- `/test acceptance`, üç lig için son `/analyze` yanıtlarını
  ve `/accuracy all` raporunu aynı sürüm kimliğiyle denetler.
  Yetkili sohbetin komutu, bütün parçaların içerik özetleri ve resmî
  Bot API makbuzu eşleşirse teslim doğrulanır. Loopback yanıtı, eski
  SHA, eksik parça veya yanlış lig canlı kabul sayılmaz. Düğmenin
  yanıtta bulunması, düğmeye gerçek cihazdan basıldığının kanıtı
  değildir. Bu ortamda test botunun özel kimliği, cihaz arşivi ve
  yetkili fiyat anahtarları yok. GitHub entegrasyonu gizli ayarların
  listesini okumaya da izin vermedi.
- Koç verisi için Washington'ın resmî takım dizini ve aynı günkü
  resmî duyuru HTTP 200 döndürdü. Dizin Brian Keefe'yi başantrenör
  olarak göstermeye devam ediyordu. Duyuru görev değişikliğini ve
  Adam Caporn'un geçici başantrenörlüğünü bildiriyordu. Bir takım
  dizini maç bazlı görev kaydı yerine kullanılmadı. Eski maçların
  geçerli koç atamalarını ve bağımsız sonuçları bağlayan eğitim
  geçmişi doğrulanmadığından sayısal koç katsayısı uygulanmadı.
  [NBA takım dizini](https://www.nba.com/team/1610612764/wizards)
  · [Resmî görev değişikliği](https://www.nba.com/news/wizards-relieve-brian-keefe-of-coaching-duties)

Tam sürüm kabulü açık. Bu commit için gerçek Telegram komut/düğme
teslimi ve üretim dağıtımı yapılmadı. Ödeme kapsamı doğrulanmış,
yayımlanmış ve sonuca bağlanmış yeni ML veya Alt/Üst gözlemi elde
edilmedi. Piyasa isabeti ancak yayımlanmış kararlar doğrulanmış
sonuçlarla eşleştirildiğinde ölçülebilir.

Yerel Python regresyonu 2.467 testin tamamını geçti. Yerel Docker
soketine erişim yok. Docker işinin durumu PR #165'in commit
kontrollerinden izlenir.

## 29 Kasım · Geç gelen kadro verisi ve aynı modelle piyasa hesabı

| Madde | Bu sürümün durumu |
| --- | --- |
| İlk rotasyondan sonra gelen doğrulanmış dakika paketi | İzole NBA işçisi geçmiş dakikayla yayımlanmış ilk kaydı saklar ve ilk doğrulanmış maç önü paketinden tek ayrı güncelleme oluşturur. Kaynak, önceki kayıt ve maç SHA'ları ile her iki yayın saati yeniden denetlenir. Güncelleme T−300'e kadar yapılabilir. |
| Telegram ve arşivde güncel rotasyon | Geçerli kadro paketiyle hesaplanan güncel rotasyon önceliklidir. Süresi dolduğunda güncel seçimden çıkar. Açık Piyasa düğmesi, bağlı olduğu model ve kayıt kimliğiyle yenilenir. Sonuçlar geçmiş rotasyon ve maç önü dakika gruplarında ayrı ölçülür. |
| NBA rotasyonu ve uzatma | İzole UserLAnd başlatıcısında ortak uzatma yolu etkin. Aynı 8.192 örnek kullanılır. Yeterli, zamanında edinilmiş kaynak geçmişi ve geçerli ödeme kuralı varsa tam maç karşılaştırması uzatma yollarıyla hesaplanır. Normal süre skorları ve depodaki ilk tahminler korunur. |
| ML ve Alt/Üst isabet raporu | `/accuracy market NBA` rotasyonun kendi karar kayıtlarını da denetler. Sağlayıcı, kural, normal süre/uzatma ve dakika kaynağı ayrı gösterilir. Aynı maçın ilk tekil baremi ağırlık alır. Belirsiz eşzamanlı ilk çizgiler, iadeler ve eksik sonuçlar başarı oranının dışında kalır. |
| İddaa çeyrek piyasası | Mevcut canlı katalog, sabit çeyrek galibi ve toplamı kodlarını tanımladı. Ayrıştırıcı yalnız aktif, tam alan ve fiyat şemasıyla gelen satırı eşler. Çeyrek ve yarı tekliflerine kendi resmî kural bağlantısı eklendi. Bu okumada yeni sabit çeyrek teklifleri yayımlanmamıştı. |
| Piyasa kaynağı ve ödeme kabulü | İddaa bülteninde NBA 10, EuroLeague ve EuroCup 0 maça ait aktif teklif görüldü. Aynı katalog `9460c4bb937e`, son bülten `cc74c62ff662`. İddaa yayın saati ve açılış bilgisi bu belgelerde yok. Ayrı Nesine fiyat erişimi, yetkili The Odds API/API-Basketball fiyatları ve gerçek ML/Alt/Üst başarı yüzdesi doğrulanmadı. |
| Oyuncu, koç, tempo ve dinlenme | İlk doğrulanmış NBA dakika paketinin sonradan işlenmesi tamamlandı. Sonraki sakatlık paketlerinin sürekli yenilenmesi, Avrupa oyuncu katsayıları, maç bazlı koç atamaları ve bağımsız sayısal koç etkisi açık. Seyahat mesafesi ve dinlenme aralığı göstergeleri için mevcut araştırma bağımsız iyileşme göstermeden ana skora bağlanmadı. |
| Canlı kabul ve kalibrasyon | Test botunun kimliği, sohbet erişimi ve cihaz arşivi bu ortamda yok. Gerçek Telegram düğme teslimi, Android ARM64 cihaz çalışması, piyasa isabeti ve canlı kalibrasyon kabulü açık. |

Rotasyonun ham uzatma olasılığı kalibre güven endeksi değildir. Testte
aynı model yollarından alınan Alt/Üst kararı uzatma dahil sentetik FINAL
ile sonuçlandırıldı. Dört çeyrek ve uzatma skorları FINAL toplamıyla
çeliştiğinde ölçüm reddedildi.

Depodaki ESPN kaynak paketinde 29 belge ve 210 doğrulanmış NBA sonucu
yeniden okundu. Uzatmalı 12 maç eğitim girişini sağladı. Kaynakların
mevcut gözlem saatleriyle bu pakette bağımsız uzatma testi 0 maçtır.
Bu nedenle eğitim ve hesap akışı çalışıyor, kalibrasyon hâlâ açık.

Tek komutlu izole başlatıcı `pdfplumber` kurulumunu kontrol eder.
Eksikse mevcut izole Python ortamına resmî sakatlık PDF ayrıştırıcısını
hazırlar. Kurulum süre sınırı veya ağ hatasıyla biterse bot diğer
kaynaklarla çalışmaya devam eder ve eksik bileşeni bildirir. Hazır
ayrıştırıcı için yeniden kurulum ve ikinci Telegram işlemi açılmaz.

Canlı anonim Nesine bülten sayfası normal bir HTTP 200 yanıtı verdi.
Doğrudan belge maç fiyatı veya yayın saati sağlamadı. İzinli ESPN
takvim kaynaklarından sekiz belgeyle bir sonraki NBA maçının iki takım
için başlangıç aralığı ve arka arkaya gün durumu üretildi. Kaynak
salon koordinatı, gerçek seyahat veya ölçülmüş dinlenme sağlamadı.

Son izole kaynak denemelerinde ilk skor ve arşiv sırasıyla Cleveland–Miami
`401910054`, Anadolu Efes–Valencia `E2026_142` ve Bahçeşehir–Balkan
`U2026_142` için üretildi. NBA güncel değerlendirmesi de kaydedildi;
yerel box-score kapsamı yetersiz olduğu için takım skoruna dayanan
yedeği seçti. NBA'nin 24 Kasım resmî PDF'si 103 satır verdi. Canlı
kadro kontrolü üç eksik yokluk doğrulaması gördü ve belirsiz katılım
nedeniyle dakika paketi yayımlamadı. Bu denemelerin arşivleri geçiciydi.

CI #2245'in 256 MiB Docker kontrolünde yeni başlatıcı testinin Bash
taklidi `noexec` bağlı `/tmp` altında çalışmadı. Test, gerçek Python
çalıştırıcısını ve yalnız paket kurulum çağrısını taklit eden giriş
modülünü kullanacak şekilde düzeltildi. Hafıza sınırı ve kabul denetimi
korundu.

## 29 Kasım · Güncel PR başı, Telegram ve seçili model girdileri

- `9acabc6` için #2246 Python, Python 3.10 ve 256 MiB Docker
  kontrolleri geçti. Daha sonra PR #165'in `73f5932` başı; birden çok
  maç önü dakika güncellemesini, isteğin rotasyon işçisini uyandırmasını,
  aynı dağılımdan İddaa ve API-Basketball referanslarını ve seçilen
  rotasyonun oyuncu katsayısı dökümünü ekledi. #2294 aynı otomatik
  kontrolleri geçti.
- #2294'ün tek seferlik Telegram arşiv adımı başarılı. İş akışındaki
  adım, özel test botu ve sohbet kimliğini, içerik eşleşmesini ve Bot API
  teslim makbuzunu gerektirir. Arşiv gönderimi yapıldı. Gelen kullanıcı
  komutu, düğme callback'i ve canlı maç skoru bu adımın kapsamı dışında.
  SSH işi mevcut Fly makinesinde salt okunur kontrolü tamamladı.
  Üretim terfisi ve dağıtım yapılmadı.
- `/test runtime` ve `/test engines` artık son hazırlanan seçili skorun
  kayıt kimliğini, geçerlilik süresini, dakika temelini ve model girdilerini
  gösterir. İlk arşiv veya cevap yoksa durum ayrı görünür. Süresi dolan
  kayıt son hazırlanan skor olarak okunabilir ve güncelliği kapalı gösterilir.
  Üretim ana modeli için mevcut durum ayrı kapsamda durur. Bu rapor
  veri kaynağına istek atmaz ve yeni skor hesaplamaz.

[CI #2246](https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/46284245545)
· [CI #2294](https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/46300439722)
· [Telegram arşiv işi](https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/46300439722/job/141463859265)

[İddaa çeyrek galibi kuralı](https://www.iddaa.com/yardim/basketbol/detay/-0-ceyrek-sonucu-24602)
· [İddaa çeyrek toplamı kuralı](https://www.iddaa.com/yardim/basketbol/detay/-0-ceyrek-toplam-sayi-alti-ustu-1-24603)

## 29 Kasım · Seçili modelden piyasa ve sonuç raporuna

- `/analyze` fiyatı okumadan önce skor kaydını seçer. Seçili NBA rotasyon
  kaydının süresi bu sırada dolarsa veya kayıt gösterilemezse önceden
  hazırlanmış yanıt üzerinden güncel takım modeli okunur. Aynı maça ve
  ilk tahmin saatine bağlı fiyat kaydı varsa takım modeliyle yeniden
  değerlendirilir. Bu geçiş ilk tahmini korur ve ikinci sağlayıcı
  sorgusu veya yeni skor hesabı başlatmaz.
- İddaa, API-Basketball ve native piyasa yönü denetimi rotasyon kaydının
  aynı 8.192 simülasyon örneğini kullanır. Periyot, yarı, takım toplamı,
  handikap ve birleşik sonuçlar bu örneklerden okunur. Uzatma kapsamı
  yalnız doğrulanmış ayrı uzatma örnekleri bulunan uygun dönemlerde
  kullanılır. Ödeme kanıtı ayrıca doğrulanır.
- Piyasa yenilemesi seçili skor kaydının süresini, sağlayıcı fiyatının
  geçerliliğini ve maçtan önceki 300 saniyelik sınırı birlikte uygular.
  `/accuracy all` ve `/accuracy market` takım ve rotasyon kararlarını
  bağımsız okuyup aynı rapora ekler. Her grubun doğrulanmış maç sayısı
  ve veri okuma hatası ayrı görünür. `/test acceptance` teslim kaydında
  bu iki bölümün durumunu ayrı gösterir. İsteğe bağlı fiyat
  okuması Telegram komut işçisinden ayrı yürür.
- Canlı kabulde yetkili sohbetten gelen komut ve düğme akışı, doğrulanmış
  ödeme kapsamında ileri tarihli ML ve Alt/Üst sonuçları, maç bazında
  koç etkisi ve Avrupa oyuncu dakikalarının ileriye dönük doğrulaması
  açık kalır. Bu değişiklik kalibrasyon terfisi yapmaz.

## 29 Kasım · Model seçimi, maç eşleştirmesi ve piyasa denetimi

`/analyze` yalnız geçerli maç önü dakika kanıtına bağlı NBA rotasyonunu
güncel takım adayının önüne alır. Geçmiş dakika rotasyonu `/rotation`
arşivinde kalır. Seçili kaydın 8.192 tamsayı skoru bir kez yeniden
doğrulanır. İddaa, API-Basketball ve The Odds API karşılaştırmaları
bu skor dizisini paylaşır. Ortak yol doğrulanamazsa aynı maçın takım
adayına geçilir. Bu geçiş ilk tahmini ve mevcut fiyat makbuzunu korur.
Uzatma örneklerinin okunamaması normal süre satırlarını engellemez.
Uzatmalı baremin yanında normal süre farkı gösterilmez. API-Basketball
kaynak makbuzu aynı ilk tahmin saatine bağlanır. Yayın saati bilinmeyen
fiyat araştırma referansı olarak kalır.

`/rotation results` aynı maçlarda ilk tahmin ile rotasyonun ev,
deplasman, toplam ve fark MAE değerlerini ve değişimini gösterir.
`/accuracy market NBA` yürürlükteki kuralı doğrulanmış ML ve Alt/Üst
yönlerinde ilk tekil baremi kullanır. İadeler ve eşzamanlı belirsiz
baremler ayrı sayılır. Rotasyonun ve piyasa favorisindeki kısa oranın
isabeti, aynı maç ve baremler üzerinde karşılaştırılır. Bu raporun
uygun canlı maçları, kullanıcının cihazındaki fiyat ve tahmin arşivine
bağlıdır. Son paylaşılan cihaz raporunda iki piyasa için de doğrulanmış
ML/Alt/Üst yönü sıfırdı. Bir başarı yüzdesi hesaplanamadı.

Arşiv makbuzlarıyla `hybrid_engine.paired_dynamic_replay` üç lig için
yeniden çalıştırıldı. Bunlar normal süre ve eşleştirilmiş geriye dönük
ölçümlerdir. Bu PR'daki Telegram seçiminin canlı hata değişimini
ölçmek için o seçimle yayımlanmış yeni kayıtlar gerekir.

| Lig | Eşleşmiş maç | İlk → aday maç toplamı MAE | Değişim |
| --- | ---: | ---: | ---: |
| NBA, takım toplamı dengeleme adayı | 63 | 16,45 → 15,91 | −0,54 |
| EuroLeague, ortak çeyrek yolları | 29 | 12,02 → 12,02 | 0,00 |
| EuroCup, ortak çeyrek yolları | 16 | 13,53 → 13,53 | 0,00 |

NBA toplam RMSE 20,42 → 20,02, toplam sapma +5,83 → +5,63 ve skor
farkı MAE 8,90 → 8,90. EuroLeague ve EuroCup maç toplamı korunarak
çeyrek dağılımı değiştirildi. Hesaplar test sonuçlarını eğitim girdisi
olarak kullanmadı.

Avrupa dakika ve koç denetiminde `E2026_129` ve `U2026_128` için
resmî `/stats` ve resmî alternatif `Boxscore` istekleri HTTP 403 verdi.
Erişilebilen arşivdeki 380 EuroLeague ve 224 EuroCup fikstür kaydı
oyuncu dakikası veya maça atanmış koç alanı içermiyor. NBA ESPN
`401909317` özetinde de maç koçu alanı bulunmadı.

Depodaki dondurulmuş EuroLeague box-score arşivinden 102 benzersiz maç
ve 2.440 oyuncu satırı yeniden denetlendi. 2.304 satırda oynama süresi
pozitifti. 204 takım-maç toplamı, normal süre ve varsa uzatma için
beklenen saniye bütçesiyle birebir uyuştu. Ayrı resmî ham makbuzlarda
`E2026_103` ve `E2026_106` için dört maç sonrası koç ataması doğrulandı.
EuroLeague maç sonrası hata denetimi artık dakika kapsamını ve koç
kimliğini doğrudan bu makbuzdan gösterir. EuroCup maç önü dakika kanıtı,
EuroLeague maç önü dakika isabeti ve maç bazında sayısal koç etkisi
henüz ölçülemedi. [Resmî arşiv](evidence/phase845-euroleague-native-20261113.json.gz)

## 30 Kasım · Telegram komutundan bağımsız maç önü piyasa kaydı

İzole staging, beş dakikada bir maç başlangıcına 6–30 dakika kalan NBA
maçlarına bakar. Tur başına en fazla bir maçı işler. Yazılmış güncel
rotasyon veya takım skoru kullanılır. Maç ve model süresi geçerliyse
yalnız The Odds API `h2h` ve `totals` sorgulanır. Mevcut istek bütçesi,
önbellek ve geri çekilme kuralları geçerlidir. Aynı süreçte doğrulanmış
kararı kaydedilen maç otomatik olarak tekrar sorgulanmaz.

The Odds API anahtarı, yürürlükteki ilgili platform kuralı ve bu kurala
uygun simülasyon yolları olmadan fiyat isteği yapılmaz. Uzatma gereken
kural normal süre yollarıyla değerlendirilmez. Sonuç kaydından önce maç
ve model saatleri tekrar denetlenir. Kullanıcı mesajı/polling güncellemesi
gerekmez. İsteğe bağlı kapatma `ZEYNAL_TEST_MARKET_AUTO_ENABLED=0`.
Son durum `/test research`, sonuçlar `/accuracy market NBA` üzerinden
okunur. Nesine ve İddaa sözleşmeleri The Odds API platformlarına
aktarılmaz. Gerçek cihazda canlı fiyat ve FINAL eşleşmesi bekleniyor.

### Üç ligde ortak kayıt akışı

Otomatik işçiye EuroLeague ve EuroCup eklendi. NBA, EuroLeague ve EuroCup
aynı beş dakikalık turda toplam bir maçlık bütçeyi paylaşır. Sıra daha
önce denenmemiş maçı ve başlangıç saatini önceler. Bir ligin ilk tahmin
arşivi okunamazsa diğer iki lig taranır. `/test research` her ligin son
durumunu ayrı gösterir.

Avrupa'da önce ilk tahminin yayın kaydı, maç ve takım kimlikleri ve güncel
modelin simülasyonu doğrulanır. Piyasa sorgusu için aynı lig ve platformun
ödeme kuralı gerekir. Yerel takım kataloğu, sağlayıcı eşleşmesine yardımcı
olan ayrı kaynak kanıtıdır. Güncel model seçildikten sonra skor yeniden
hesaplanmaz. Avrupa otomatik kararları mevcut Avrupa piyasa arşivine
yazılır ve `/accuracy market EUROLEAGUE` ile `/accuracy market EUROCUP`
aynı doğrulanmış sonuç zincirinden okunur. Manuel Piyasa düğmesi de
başlangıçtan beş dakika önce yeni fiyat arşivlemeyi durdurur.

### Avrupa kadro ekranına resmî geçmiş dakika ve koç kanıtı

EuroLeague ve EuroCup Kadro/Sakatlık düğmesi, açık maçın ilk tahminine
bağlı geçmişi mevcut adaptif işçinin resmî kutu skor önbelleğiyle
eşleştirir. Lig, sezon, kaynak maç kimliği, ev/deplasman kimliği ve
kesinleşmiş skor yeniden denetlenir. Takım başına en fazla sekiz maç
incelenir. Normal sürede beş oyuncunun toplam 12.000 saniyelik bütçesini
doğrulayan ve kontrol saatine kadar alınmış kayıtlar kullanılır. Ek
sağlayıcı isteği yapılmaz. Güncel kadro kaynağı zaman aşımına uğrasa da
mevcut geçmiş dakika kanıtı gösterilir. Avrupa rotasyon ekranı oyuncunun
süre aldığı maç sayısını ve o maçlardaki dakika ortalamasını gösterir.

Arşivdeki gerçek `E2026_103` ve `E2026_106` kaynaklarıyla yürütülen
yerel kontrolde dört takım-maç bütçesi, 46 pozitif süre gözlemi ve dört
resmî koç kimliği doğrulandı. EuroCup gerçek önbellek ve Telegram cihaz
kabulü için kanıt bulunmadı. Her iki ligde doğrulanmış maç önü dakika
projeksiyonu ve maç bazlı koç etkisi açık. Gözlemler skorlara veya ilk
tahmin arşivine yazılmaz. [Resmî kaynak kayıtları](evidence/phase845-euroleague-native-20261113.json.gz)

### Üç lig Telegram teslim denetimi ve maç önü piyasa sırası

- Özel test botunun tek seferlik kabul işi NBA, EuroLeague ve EuroCup
  için içerik özeti ve resmî Telegram Bot API teslim makbuzu denetler.
  İki Avrupa özeti pinlenmiş resmî arşivden `/analyze` hizmetiyle okunur.
  Arşiv paketleri geçici dizinde açılır. Gelen kullanıcı mesajı, düğme
  callback'i, güncel fiyat ve telefonda çalışan süreç ayrı kabul konularıdır.
- Güncel modeli veya gerekli uzatma yolları olmayan maç fiyat sorgusu
  yapmadan geçilir. Beş dakikalık turda en fazla sekiz yerel aday
  kontrol edilir ve bir maç için sağlayıcıya gidilir. Maçtan önceki
  son 300 saniye sınırı geçerlidir.
- Üretim terfisi için hâlâ doğrulanmış maç önü Avrupa oyuncu dakikası,
  koç etkisi, ödeme kapsamına bağlı gerçekleşmiş piyasa kayıtları ve
  bu sürümün telefonda komut ve düğme kabulü gerekir. Arşiv teslimi
  piyasa isabeti veya skor kalibrasyonu kanıtı sayılamaz.

### Resmî Avrupa istatistikleri ve uzatmalı rotasyon

30 Kasım'daki yeni okumada iki ligin resmî fikstür ve `/stats` yanıtları
HTTP 200 döndü. Belgelerde `U2026_128` EuroCup maçı 70–92 ve takım
başına 12.000 saniye, `E2026_129` EuroLeague maçı 91–87 ve uzatma
dahil takım başına 13.500 saniye olarak doğrulandı. Dört maç sonrası
koç kimliği doğrulandı. Kadro ekranı uzatmalı maçları ayrı sayar ve
koç kimliğini gösterir. Normal süre dakika ortalaması yalnız normal
sürede biten maçlardan hesaplanır. Belgeler gerçek sonuçlardan sonra
edinildi. Bu nedenle ilk tahminin girdisi veya ileriye dönük dakika
isabeti olarak kullanılmaz. [Resmî kaynak makbuzları](evidence/europe-native-rotation-20261130.json.gz)

### NBA tam maç ML ve Alt/Üst için BetOnline ödeme kanıtı

The Odds API'nin `betonlineag` kaydı BetOnline.ag'ye ait. Platformun
resmî basketbol kuralları NBA tam maç galibi ve tam maç toplamında
uzatmayı kapsıyor. Tam maç toplamı bareme eşitse iade kuralı geçerli.
Bu kanıt yalnız bu platformun normal tam maç NBA `h2h` ve `totals`
satırlarına uygulanır. Sonuç denetimi resmî tamamlanmış maçı ve
arşivlenmiş uzatma yollarını ayrıca gerektirir.

İzole staging işçisi, The Odds API anahtarı mevcutsa ve açık bir yerel
kural manifesti yapılandırılmadıysa resmî kural sayfalarını düzenli
denetler. Kaynak paragrafları, gövde özetleri ve gözlem saati
doğrulanır. Güncel kural makbuzu iki gün içinde yeniden doğrulanır.
Değişen tanınmış paragraf yeni kararları durdurur. Karar saatinden
sonra alınmış bir kural eski kaydı kabul etmez. Geçmişte kabul edilmiş
karar, o tarihte geçerli makbuzla denetlenebilir. Nesine ve İddaa kendi
kaynak ve ödeme koşullarına tabidir.

Maç önü kayıt işi ML ve Alt/Üst kapsamını platform bazında ayrı
tamamlar. Yalnız Alt/Üst kaydedildiyse aynı maçın ML kaydı sırada kalır.
Yeni istek mevcut ortak kota ve beş dakika kuralına tabidir. Kapsamın
tamamlanması kalıcı maç önü kayıt makbuzunu gerektirir.

30 Kasım 2026 11:16:31 UTC okumasında iki kapsamın makbuzu üretildi.
Test ortamında yetkili fiyat anahtarı olmadığı için yeni bir fiyat,
maç önü karar veya isabet oranı doğrulanmadı. `/accuracy market NBA`
ilk doğrulanmış kararlar resmî sonuçla eşleşince sonuç sayısı, doğru,
yanlış, iade ve aynı maçta piyasa karşılaştırmasını gösterir.
[Kural makbuzu](evidence/betonline-nba-public-settlement-20261130.json)
· [Sağlayıcı kimliği](https://the-odds-api.com/sports-odds-data/bookmaker-apis.html)
· [Basketbol kuralları](https://help.betonline.ag/en/articles/185180-basketball-rules)
· [İade tanımı](https://help.betonline.ag/en/articles/185205-wager-terms)

### Gerçek Telegram teslimi ve geçmiş örnek denetimi

Bu kabul için yetkili, tek seferlik Telegram arşiv teslimi üç ligde
yeniden çalıştırılır. Gönderim makbuzu, yetkili kullanıcıdan gelen
komut, düğme ve telefon üzerinde çalışan staging kabulünden ayrıdır.

Önceki Telegram paylaşımındaki Philadelphia 76ers – Miami Heat maçının
ESPN `401909317` sonucu yeniden doğrulandı. Normal süre 111–104,
toplam 215 ve uzatma yok. Paylaşılan 238,5 bareminde gerçekleşen yön
ALT. O ekrandaki V3 ÜST yönü tutmadı. Bu tek örnekte tam fiyat, ödeme
kapsamı ve maç önü karar makbuzları çalışma ortamında bulunmadığından
resmî isabet tablosuna eklenmez.
[ESPN maç sonucu](https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401909317)

### Telefonda 293a42b NBA kabulü ve piyasa düzeltmeleri

Kullanıcının UserLAnd günlüğü `MAIN_STAGING` üzerinde `293a42b` ile
polling, gerçek `/analyze`, Periyotlar ve `/accuracy market NBA`
yanıtlarını doğruladı. Charlotte–Washington için V3 toplamı 218,2
görüntülendi. Brooklyn–Oklahoma City için yanıt, güncel skor hazır
olmadığında ilk V1'i arşiv olarak ayrı gösterdi. Bir cihaz kabulüyle
üç ligin tüm telefon akışları doğrulanmış sayılmaz.

Telefondaki piyasa raporu 14 kaynak bağlamlı kayıt ve 77 eski bağlamsız
kayıt okudu. Sıfır doğrulanmış veya FINAL bekleyen karar ve sıfır aktif
BetOnline makbuzu gösterdi. Makbuzun ilk edinilmesini fiyat sorgusu
döngüsüne bırakmak yerine staging, doğrulanmış paket makbuzunu ilk
yerel kurulum saatiyle ve asıl belgenin geçerlilik süresi içinde kabul
edebilir. Geriye dönük isabet üretmez. Erişim ve uzatma simülasyonu
ayrıca geçerli olmalıdır.

Birden fazla barem varsa Telegram periyot özeti bunların sayısını
verir. Tekil piyasa satırları ayrıntıda kalır. Disk arşivinde aşırı
uzun bir bölüm, açık kısaltma notuyla önizleme olarak saklanır ve
diğer düğmeler kaybedilmez. SQLite günlükleri kesin tanınabilen şema,
kesinti ve SQL hata sınıflarını ayrı gösterir. Telefonda görülen
`SQLITE_OTHER` kodundan önceki hatanın kesin nedeni çıkarılamadı.

### NBA uzatma arşivinin skor öncesi hazırlanması

Telefondaki `OVERTIME_ARCHIVE_READ_DEADLINE`, güncel skor işinin
yerel uzatma geçmişini iki saniyede okuyamadığını gösterdi. Staging
artık ayrı bir arka plan işinde aynı resmî geçmişi okuyup mevcut NBA
uzatma modelini hazırlar. Okuma ve eğitim için 25 saniyelik bütçe var.
Hazırlanan model, mevcut altı saatlik önbellek döneminde skor işçisine
hazır halde gelir. Eldeki skorlar ve geçmiş kararlar yeniden yazılmaz.
Maç önü zaman kuralı, veri kimliği, model yaşı ve uzatma örneklerinin
doğrulaması geçerlidir. `/test research` hazırlık durumunu, `/accuracy
market NBA` raporu da çalışan commit'i gösterir. Başarı hesabı için
fiyat, maç önü karar makbuzu ve resmî FINAL eşleşmesi gereklidir.

Yerel gerçek kaynak denetiminde 29 ESPN maç günü makbuzuyla NBA
hazırlığı `READY` döndü. Model 210 doğrulanmış geçmiş maçtan 12 uzatma
sonucunu kullandı. Skor işçisinin hazır modeli yeniden arşiv okumadan
kullandığı ve zaman aşımında önceki önbelleği koruduğu test edildi.
Telefon kabulü ve ödeme kapsamındaki yeni piyasa isabeti açık.
