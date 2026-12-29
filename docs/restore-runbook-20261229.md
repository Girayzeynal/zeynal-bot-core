# Geri yükleme planı (Faz 2.5)

Durum: **plan**. Gerçek bir geri yükleme denenmedi. Bu belgedeki her adım sahibin ayrı onayını ister. Yeni birim oluşturmak yeni kaynak ve maliyet demektir; bu yüzden ayrıca onaylanır.

## Bugün doğrulanmış olanlar

- Tek makine (AMS) ve `/data` üzerinde tek birim var; tahmin arşivi (SQLite) bu birimde.
- Deploy ön kontrolü (`scripts/check_volume_snapshots.py`) en az bir `vs_` snapshot ister. En yeni snapshot en fazla 48 saatlik olmalı. Kontrol CHECK_ONLY'de de çalışır.
- 28.12.2026 CHECK_ONLY: 5 snapshot vardı, en yenisi 19 saatlikti.
- Fly'ın ürün sayfasına göre birim snapshot'ları varsayılan olarak günlük alınır, 5 gün saklanır (1–60 gün ayarlanabilir) ve bir snapshot yalnızca aynı ya da daha büyük boyutta **yeni bir birime** geri yüklenebilir ([Fly Volumes](https://fly.io/volumes.md), [Volume Expansion and Snapshot Restores](https://fly.io/blog/volumes-expand-restore/)). Bu zamanlama bizim tarafımızda sürekli izlenmiyor.

## Veri kaybı hedefi

**Hedef: en fazla 48 saatlik veri kaybı. Bu bir garanti değildir.** Garanti yazılmamasının nedenleri:

- Snapshot sıklığı ve başarısı yalnızca deploy anında kontrol ediliyor; arada alınamayan bir snapshot için uyarı yok.
- Hiçbir snapshot'tan geri yükleme denenmedi.
- Snapshot blok düzeyinde alınıyor. Alındığı anda SQLite'ın tutarlı durumda olduğu doğrulanmadı.

## Ne zaman uygulanır

- `/data` bozulması, arşiv bütünlük hatası ya da birimin kaybı.

## Adımlar

1. **Mühürlemeyi durdur.** Yeni kayıt yazılmasın diye makine durdurulur. Onay gerekir.
2. **Snapshot seç.** Olaydan önceki en yeni snapshot seçilir:
   `flyctl volumes snapshots list <birim> --app zeynal-bot-core --json`
3. **Yeni birim oluştur.** Fly'da geri yükleme yeni bir birim yaratır:
   `flyctl volumes create <ad> --snapshot-id <vs_...> --region ams --app zeynal-bot-core`
   Bu yeni kaynak ve maliyettir; ayrı onay gerekir.
4. **Makineyi yeni birime bağla.** Mevcut deploy workflow'u sabit makine ve birim kimliklerini doğruladığı için yeni birimle çalışmaz. Önce workflow'daki birim kimliği ayrı bir PR ile güncellenir. Makineye birim bağlama komutu bu planda doğrulanmadı; uygulamadan önce Fly belgesinden teyit edilir.
5. **Bütünlüğü doğrula.**
   - `LiveAnalysisLedger.integrity()` ve `commit_proofs()` hatasız dönmeli.
   - `/accuracy` sayım tablosu olaydan önceki son bilinen sayımla karşılaştırılır.
   - Arşivdeki en son mühürün zamanı snapshot zamanından sonra olmamalı.
6. **Kaybı raporla.** Snapshot ile olay arasında yazılan mühürler geri getirilemez. O maçlar listelenir. Yeniden analiz edilirlerse yeni kayıt kendi zamanıyla yazılır; kaybolan ilk mühür yerine konmaz.
7. **Eski birim silinmez.** İnceleme için tutulur. Silmek ayrı onay ister.

## Açık noktalar

- Gerçek geri yükleme denemesi yapılmadı. Ayrı onay ve maliyet değerlendirmesi gerektirir.
- Arşiv hash'leri için dış bir çapa yok.
- Alınamayan bir snapshot için deploy dışında uyarı yok.
