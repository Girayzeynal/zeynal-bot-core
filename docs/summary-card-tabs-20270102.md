# Özet kart: sekmeli yeni düzen (02.01.2027)

"Kartı aç" düğmesinin sayfası yenilendi. Yalnızca görünüm: tahmin, mühür, MODEL_DIGEST, arşiv ve erişim kuralları aynı.

- **Düzeltilen kusurlar:** skor iki satıra bölünüyordu, 4. periyot kutusu karttan taşıyordu, önemli bilgi kod satırlarının arasındaydı.
- **Beş sekme:** Özet, Periyot, Piyasa, Kadro, Kayıt. Maç, skor ve kalan süre hep üstte.
- **Özet:** kadro uyarısı; resmî tahmin, güç modeli (gölge), eksiklerle güç ve piyasanın ev farkı tek çizgide; toplam sayının simülasyon aralığı.
- **Kadro:** oyuncular Türkçe durumlarıyla, oynamayanlar önce.
- Metin kartlarının bütün satırları duruyor; teknik olanlar "+" ile açılır.
- Piyasa sayısı yalnızca metin kartları bir karşılaştırma yazıyorsa gösterilir. Güç modeli yalnızca sohbetteki bloğu varsa gösterilir ve hep "gölge" diye adlandırılır.
- Kapatma: `hybrid_engine/summary_card_app.py` içinde `ENABLED = False`.
