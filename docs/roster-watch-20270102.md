# Aşama 1: kadro kaydı (gölge, 02.01.2027)

Resmî tahmin, MODEL_DIGEST, kalibrasyon planı ve Faz 4 dosyaları değişmedi. Oyuncu verisinin modele girişi kodda kapalı
(`PLAYER_MODEL_INPUT_ENABLED = False`). Yapay zekâ yok, ücret yok, oran kotası harcanmaz.

## Resmî rapor: kapalı

Dosya sunucusu (`ak-static.cms.nba.com`) kimliğinde "bot" geçen isteğe hiç yanıt vermiyor; kütüphanenin genel adıyla dosya geliyor.
Sunucu botları bilerek eliyor olabilir. Bu yüzden bot oraya **başka bir adla gitmez** (karar, 02.01.2027: ana proje, 1. karar).
Kadro kaydı o sunucuya hiç istek göndermez (`OFFICIAL_REPORT = False`), ESPN listesini okur. `/analyze` önceki davranışındadır.

Okuma kodu testleriyle birlikte duruyor; NBA izin verirse açılabilir. O zaman `pdfplumber` canlı listeye eklenmelidir.
Geliştirme sırasında 5 gerçek rapor genel adla okundu; 412 satırın tamamı ikinci bir okuyucuyla aynıydı.

ESPN'in resmî rapora göre ne kadar eksik ya da geç kaldığı ölçülmedi. Kayıp sınırlıdır: eksik oyuncu değerinin %90'ı bilinirse
sınav maçlarında ev farkı hatası 11,07, %40'ı bilinirse 11,16, hiçbiri bilinmezse 11,23.

## Kadro kaydı (`hybrid_engine/roster_watch.py`)

- Otomatik deftere giren her NBA maçı için: tahmin anında, 60 ve 30 dakika kala. Aynı dosya (`/data/auto_analysis.sqlite`), yeni tablo `auto_rosters`.
- ESPN'in oynamayacak ve cezalı dediği oyuncular sayılır; liste okuma saatiyle saklanır.
- Eksiklerin ev farkına etkisi `absence_effect` ile hesaplanır. İstatistik eksikse sayı yazılmaz.
- Hesaplanamazsa iki dakika arayla en çok üç deneme yapılır.
- `/otomatik_karne`: son 7 maç gününde kaç maçın kaydedildiği ve eksiklerle güç modelinin hatası.
- `ZEYNAL_ROSTER_WATCH=0` yalnızca bunu kapatır.

## Geçme şartı

Art arda 7 maç gününde NBA maçlarının en az %90'ında 60 ve 30 dakika kayıtları tam olmalı.

## Sınırlar

- ESPN de botun kendi adını reddetmişti (403, 27.12.2026); bu yüzden ESPN istekleri kütüphanenin genel adıyla gider. Bütün NBA verisi
  bu yoldan geldiği için burada değiştirilmedi.
- Kazanç küçüktür (geçmiş maçlarda ev farkı hatasında en çok 0,16 sayı) ve yalnızca gölge güç modelindedir.
