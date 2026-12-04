# ZEYNAL BOT CORE — Öncelik 1–10 hata ve kabul kaydı

Tarih: 04.12.2026 (TSİ). Bu kayıt gözlem, kod/test ve gerçek kabulü ayrı tutar.
Aday dal salt staging/araştırma kapsamındadır. Otomatik terfi veya üretim
dağıtımı yoktur. Eski ölçümler tekrar ölçülmüş sayılmaz.

## Değişmez sınırlar

- İlk V1 tahmin ve mevcut kayıtlar immutable; yeniden yazma, silme, geriye dönük terfi yok.
- Altı güvenlik kapısı, kaynak istekleri üst sınırı 16 ve EuroLeague 48/60/72 saat
  bakım döngüsü korunur. Üretim kabul edilmeden değişmez.
- Sentetik/birim regresyon ile cihaz, gerçek maç, sağlayıcı ve Telegram E2E
  birbirinden ayrılır. Değişen kapsam için tek regresyon çalıştırması; kanıtsız PASS yok.
- Yeni odds sağlayıcı isteği, kota tüketimi ve otomatik aday terfisi yok.
- Köprü yalnızca yerel allowlist'teki iki staging SHA'sını çalıştırabilir. Yeni
  SHA, köprüyü veya yetki sınırını atlayarak çalıştırılmaz.

## Sıralı kapsam (önceki mutabakat)

| Öncelik | Kapsam | Kabul sırası |
|---|---|---|
| 1 | Bütünleşik mimari, komut/ajan ayrışması, ortak kimlik/zaman/SHA, P0 ve güvenli fallback | AÇIK |
| 2 | Arşiv, SQLite, UserLAnd ve DNS | 1 sonrası |
| 3 | Dört ajan ve bağımsız işçiler | 2 sonrası |
| 4 | Oyuncu/sakatlık/katılım, dakika, rotasyon, dinlenme, uzatma | 3 sonrası |
| 5 | Motorlar, istatistiksel metrikler ve kalibrasyon | 4 sonrası |
| 6 | Gerçek ilk tahmin bazlı hata analizi | 5 sonrası |
| 7 | Piyasa entegrasyonu, baremler, kota | 6 sonrası |
| 8 | Telegram/UI, özet, periyot ve güven/risk | 7 sonrası |
| 9 | Regresyon ve gerçek kabul | 8 sonrası |
| 10 | Güvenli üretim geçişi | 9 sonrası; ayrı üretim kabulü |

## Öncelik 1 — son kanıtlar

- Önceki SHA d33c091271e690e926743f655e87b1ea2ed63cef; V2 iletişim kanıtı:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7397793786
- İlk kontrollü geçiş 04:28:07 TSİ STAGING_GRACEFUL_STOP_TIMEOUT:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7397864061
- Eski süreç sonradan kapandı, exit -2; 04:42:09:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7398129435
- Yeni SHA 5f4f01bcff78a7512525231e6b1252915c5e7db5 gerçek UserLAnd
  sürecinde 04:42:45 başlatıldı:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7398140916
- 04:45:29 gerçek status: HEAD ve yönetilen SHA eşit; running=true;
  application_started=true, polling_started=true; actual_telegram_delivery_verified=false:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7398193134
- 04:46:04 eski arşiv dosyası hâlâ lstat errno1 EPERM, no-follow open errno40
  ELOOP; klasörler sahibi eşleşiyor ve 0700. Eski dosya kurtarılmış değil.
  Symlink veya PRoot çevirisi kök neden olarak kesinleştirilmedi:
  https://github.com/Girayzeynal/zeynal-userland-control/issues/1#issuecomment-7398204237

## Kod/test ve kabul ayrı

| Kayıt | Kod/test kanıtı | Gerçek kabul/engel |
|---|---|---|
| Önceki ortak paket | CI 47190262817: 112 PASS, 1 FAIL; düzeltilen test 47191717093: 1 PASS. Ayrı çalıştırmalar. | Tek ortak gerçek kabul yok. |
| Maccabi native kayıt | CI 47193591113: 23 PASS; resmi TEL people 73 toplam kişi, J=17 oyuncu; gerçek HTTP200, 17 mapped. | Sezon kaydı, maç katılımı değil. 429/403/timeout hâlâ ayrı. |
| SQLite/owner/dirfd ve yeni araştırma protokolü | CI 47195050604: 104 PASS, 1 PTB lifecycle uyarısı. | Eski erişilemeyen kayıt EPERM/ELOOP sürüyor; NBA pinned reader ve yeni dört aşamalı seal zinciri gerçek kanıt bekliyor. |
| Uzatma geçmişi devamı | CI 47237559742: 6 PASS; 5f4f01bc. | Tam geçmiş fit READY kanıtı yok. Score path cold scan ve audit yolu ayrı izlenecek. |
| Paired audit | Eski durumda en az 33 protokol/32 bütçe; tüm paired audit preflight'ta reddediliyordu. Yeni adayda ilk preflight aynı; sonraki çevrimlerde en fazla 4 protokol işlenir, 32 cap sabit. | Aday yeni SHA; mevcut bridge allowlist dışında. Tek yeni offline CI ve gerçek çalışma kanıtı ayrı. |
| Ajan performansı | Tarihsel A1 18.753s, A2 .309s, A3 54.369s (fixed experiments 52.129s), A4 .055s. Önceki A2 34.739s, A3 51.966s. | Yeni SHA'da ölçüm yok; A3 hız ve gerçek zincir kabulü açık. |
| Telegram | Polling başlangıcı gözlendi. | Gerçek komut/yanıt, Yenile, dört ajan kartı, S0→S1→S2 ve barem kartları E2E doğrulanmadı. |
| P0 | Merkezî PDF SHA/cutoff, ortak cache/box, oyuncu dakika paketleri, komut ve Yenile, immutable V1 ayrımı. | Kaynak/oyuncu aktif paketleri ve tüm gerçek zincir kabulü ayrı. |
| V2 kontrollü geçiş | İlk geçiş timeout, sonra exit ve yeni süreç başarı. | Durdurmanın gecikme nedeni kesin değil; kontrollü yeniden başlatma süresi ve geri dönüş henüz tam kabul değil. |

CI kanıtları:
- https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47190262817
- https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47191717093
- https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47193591113
- https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47195050604
- https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47237559742
- V2 offline dispatch çıktısı PASS, genel CI cancelled:
  https://github.com/Girayzeynal/zeynal-bot-core/actions/runs/47242142380

## Yeni paired continuation — kabul ve risk

Kök neden: 32-protokol ön kontrolü bütün eşleştirme işini engelliyor.
Çözüm: tek seferde değil, 900s merkezî döngü içinde in-memory sayfalar.
İlk tahminlere dokunulmaz. İlk label kesiti ve üye/plan metadata kontrolü korunur;
partial aşamada ortak karşılaştırma yok, etiket/protokol hatalarında genel
karşılaştırma yok. Aynı fixture, snapshot, model, saat, admission ve scope
kontrolleri mevcut report_protocol üzerinden geçer. 32 protokol değerlendirme
sınırı değiştirilmez; yeni 128 üye metadata üst sınırı, 8192 retained pairs,
32768 label/16MiB, 12MiB report, 12 saat betimsel kesit, 32768 group-product
emniyet bütçesi uygulanır. Bu süre üretim/piyasa/EuroLeague tazelik kuralı değildir.
Metadata descriptor sınırı, alttaki mevcut protocols glob'unun dosya
sistemi dolaşım süresine hard deadline vermez. Her protokolün mevcut
MAX_SLOTS/asset cap'i korunur; bir protokol okumasının wall-clock süresi
cihazda ölçülmeden performans kabulü verilmez. Süreç yeniden başlarsa
in-memory cursor kaybolur; arşive checkpoint yazılmaz.
Kabul: gerçek 33+ protokol sayısı, her çevrimde <=4 değerlendirme, PENDING
asla PASS değil; bütün üyelik ve sabit kesitte tam rapor; başarısız kayıtlar
ayrı; gerçek cihaz/TG ölçümü. Regresyon riski: metadata değişimi ve yavaş
native reads nedeniyle yeniden başlama; A3 90s deadline değişmez.

## Sonraki önceliklere taşınan tarihsel envanter (yeniden ölçüm değil)

- 27.11 NBA N=83, takım MAE 9.67, toplam MAE 15.90; EuroLeague 29 FINAL,
  EuroCup 13 FINAL; toplam 125 FINAL. EuroLeague kohort N=10/14,
  takım MAE ~7.58–7.92, toplam ~11.31–12.58; EuroCup N=13 takım 7.68,
  toplam ~12.41–12.57. NOT_CALIBRATED.
- Büyük NBA toplam hataları Wizards–Rockets -45.07, 76ers–Pacers -33.21,
  Nets–76ers -35.51. Maç öncesi yön bağımsız doğrulanmış kayıt 0;
  LEGACY_PRICE_CONTEXT_MISSING=77; settlement rules unverified.
- Sabit geliştirme kohortu N=11: V1 toplam MAE 13.74 bias +1.77;
  V3 15.29 bias -1.50; SHRINK-2H 14.76 bias 0; RATE-CAP-V2 14.73 bias +.65.
  Prospective validation değil, üretim üstünlüğü iddiası yok.
- Eski EuroLeague player raporu: 11 aday, 0 paired, 24 settled original,
  10 pending; takım MAE 7.7076, toplam 12.0518; güncel örneklem değil.
- Sakatlık/katılım: UNKNOWN/CONFLICT, 403/429, timeout, yerel roster ve
  gerçek dakika/rotasyon paketleri. Sezon registration maç katılımı değildir.
  NBA official PDF+ESPN eşleşmesi tıbbi doğrulama veya dakika kanıtı değildir.
  Maccabi E2026_148, injury 429, club timeout, Sphere 51 eşleşme yok.
- NBA ilk skor girdilerinde injury/lineup/rotation/pace boşlukları; gerçek
  dakika bağlılığı, 1H/2H/çeyrek, uzatma ve normal süre ayrımı; piyasa ve
  model yönünün doğru eşleşmesi (Sacramento–Minnesota dahil), alt/üst,
  handikap, TT, props, farklı modeller, güven/risk.
- Piyasa: The Odds API katalog HTTP200, tarihsel kalan 110/used390/last45;
  API-Basketball plan/sezon engeli; Oddspedia engeli, Hoops 10/gün;
  MoviOdds snapshot; ödeme kuralları ve maç/periyot eşleşmesi açık.
  Yeni quota sorgusu bu çalışmada yapılmadı.
- PR #156/#162, Python 3.10 timeout izolasyonu ve 300s retry, no-new-forecast,
  UserLAnd native audit, Telegram delivery, Fly SHA/mount/restart ve
  DNS gerçek kabul kayıtları yeniden kontrol edilene kadar açık/kanıt bekliyor.
- UI: özet model-piyasa yönü ve güven endeksi, periyot/handikap, tüm baremler,
  model/features görünümü, aynı mesajda güvenli Yenile, duplicate delivery.
- Eski U+00A0, baseline_store ve ESPNAdapter keyword TypeError düzeltme
  geçmişi korunur; güncel tekrar olduğuna dair kanıt yok.
- Güncel operasyonel hatalar: SQLITE_INTERRUPT / pinned reader interrupted,
  OVERTIME_ARCHIVE_READ_DEADLINE, ARCHIVE_ACCESS_PARTIAL, 32 cap,
  STAGING_GRACEFUL_STOP_TIMEOUT ve bir lifecycle warning.

Bu kayıt mevcut erişilebilir geçmiş ve kanıtların aktarımıdır; geçmişin tamamına
ilişkin eksiksizlik veya geçmiş başarı doğrulaması iddiası değildir. Yeni
kanıtlar tarih, tam SHA, kapsam, PASS/FAIL/PENDING ayrımıyla eklenir.
Öncelik 1'in bütün kabulü tamamlanmadan Öncelik 2 başlatılmaz.
