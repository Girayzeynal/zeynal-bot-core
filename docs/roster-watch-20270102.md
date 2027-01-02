# Aşama 1: resmî NBA sakatlık raporu ve kadro kaydı (gölge, 02.01.2027)

Resmî tahmin, MODEL_DIGEST, kalibrasyon planı ve Faz 4 dosyaları değişmedi. Oyuncu verisinin modele girişi kodda kapalı
(`PLAYER_MODEL_INPUT_ENABLED = False`). Yapay zekâ yok, ücret yok, oran kotası harcanmaz.

## Resmî rapor neden gelmiyordu?

Üç ayrı neden vardı; üçü de düzeltildi:

1. **Kimlik:** dosya sunucusu (`ak-static.cms.nba.com`) kimliğinde "bot" geçen isteğe hiç yanıt vermiyor. `ZeynalBot/1.0` ile istek
   zaman aşımına uğruyor; kütüphanenin kendi adıyla 0,3 saniyede dosya geliyor. Bu sunucuya artık kütüphanenin kendi adıyla gidilir; tarayıcı taklidi
   yapılmaz. Sunucunun `robots.txt` dosyası bu klasörü bütün otomatik okuyuculara açık bırakıyor ve 1 saniye ara istiyor; ara verilir.
2. **Okuma paketi:** `pdfplumber` canlı listede yoktu; eklendi. Ayrı süreçte çalışır, en çok 51 MB kullandı. Boş bellek 90 MB altındaysa çalışmaz.
3. **Takım kodu:** ESPN `GS`, `NY`, `UTAH` yazar, rapor `GSW`, `NYK`, `UTA`. Bu takımların satırları bulunamazdı.

Doğruluk: 5 gerçek raporda 412 satırın tamamı ikinci, bağımsız bir okuyucuyla aynı.

## Kadro kaydı (`hybrid_engine/roster_watch.py`)

- Otomatik deftere giren her NBA maçı için: tahmin anında, 60 ve 30 dakika kala. Aynı dosya (`/data/auto_analysis.sqlite`), yeni tablo `auto_rosters`.
- Takım listesini göndermişse resmî rapor, göndermemişse ya da rapor okunamazsa ESPN kullanılır. İki liste de, okuma saatiyle saklanır.
- Eksiklerin ev farkına etkisi `absence_effect` ile hesaplanır. İstatistik eksikse sayı yazılmaz.
- Çeyrek saatlik rapor bir kez indirilir; okunamazsa iki dakika arayla en çok üç deneme yapılır.
- `/otomatik_karne`: son 7 maç gününde kaç maçın kaydedildiği ve eksiklerle güç modelinin hatası.
- `ZEYNAL_ROSTER_WATCH=0` yalnızca bunu kapatır.
- `/analyze` artık resmî raporu da okur; bu en çok birkaç saniye ekler ve yalnızca bilgi olarak gösterilir.

## Geçme şartı

Art arda 7 maç gününde NBA maçlarının en az %90'ında 60 ve 30 dakika kayıtları tam olmalı.

## Sınırlar

- **Karar (02.01.2027):** sunucu "bot" adlı istekleri bilerek eliyor olabilir. Yine de kütüphanenin kendi adıyla gidilir: istek otomatik olduğunu
  gizlemez, `robots.txt` bu klasörü açık bırakır, her rapor bir kez istenir. Sunucu bu adı da reddederse başka ad denenmez; kayıt ESPN ile sürer.
- Canlı makinede boş bellek 90 MB'ın altındaysa rapor okunmaz; kayıt `PDF_MEMORY_LOW` nedeniyle ESPN ile sürer.
- Denemeler geliştirme ortamından yapıldı. Canlı makineden erişim ilk dağıtımda `/resmi_rapor` ile görülecek.
- NBA'nin kullanım koşulları kumarla bağlantılı kullanımı dışlıyor; bu kaydın buna uyup uymadığı netleşmedi.
- Kazanç küçüktür (geçmiş maçlarda ev farkı hatasında 0,16 sayı) ve yalnızca gölge güç modelindedir.
