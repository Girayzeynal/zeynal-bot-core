# Aday NBA modeli ve canlı sınavı (gölge, 02.01.2027)

Ana proje, adım 2. Resmî tahmin, mühür, MODEL_DIGEST, kalibrasyon planı, arşiv ve Faz 4 dosyaları **değişmedi**.

## Aday nedir?

Güç modelinin ev farkı + eksik oyuncuların etkisi + sabit bir yayılım (`hybrid_engine/candidate.py`). Kazanma yüzdesi bu üçünden çıkar.
Yayılımlar 2020/21–2024/25 ile bulundu (5.605 maç) ve sabitlendi: eksikler biliniyorsa 13,05, bilinmiyorsa 13,45 sayı.

## Geçmiş sınav (2025/26 ve 2026/27, 1.546 maç)

| | Resmî | Aday | Piyasa |
|---|---|---|---|
| Ev farkı hatası | 11,72 | 11,08 | 10,83 |
| Kazananı bilme | %64,9 | %68,4 | %68,9 |

- Aday − resmî: −0,64 [−0,87, −0,41]. Yalnız 2026/27 (411 maç): −0,29 [−0,70, +0,10]; kanıt değil.
- Söylenen → gerçekleşen: %55 → %54 (484 maç), %65 → %69 (448), %75 → %75 (370), %86 → %85 (244).
- Ölçüm, eksik oyuncu değerinin %90'ını biliniyor sayar. Yalnızca %40'ı bilinirse hata 11,18, hiçbiri bilinmezse 11,24.
- Aynı sonuca iki ayrı oturumda, ayrı yazılmış hesaplarla varıldı. Betik: `scripts/run_candidate_research.py`.

## Güven etiketi

| Etiket | Şart | Geçmişte bildiği |
|---|---|---|
| YÜKSEK | %80 ve üstü, piyasa da aynı takımı önde görüyor | %85 (244 maç) |
| ORTA | %70–80 | %75 (369 maç) |
| DÜŞÜK | %70'in altı ya da piyasa diğer takımda | %61 (931 maç) |

Piyasa çizgisi yoksa en çok ORTA yazılır. Etiket kazanan içindir; handikap ve toplam için değildir. Yalnızca NBA.

## Canlı sınav (kurallar ilk maçtan önce sabitlendi)

`/otomatik_karne` içinde. Kadro kaydı başladıktan sonraki, son çizgisi ve finali olan her NBA maçı sayılır. Eksikler 60 dakika kala
alınan kayıttan gelir; kayıt yoksa maç yine sayılır. Uzatma dahil final kullanılır.

Sınav bir kez yapılır: en az **300 maç, 30 gün ve %70 üstü güven verilen 100 maç** tamamlandığı gün. Dört şart birlikte gerekir:

1. Aday, son çizgiye resmî modelden kanıtlı biçimde daha yakın (gün kümeli %95).
2. Ortalama ev farkı hatası resmîden büyük değil.
3. %70 üstü maçlarda söylenen ile gerçekleşen arasında en çok 8 puan fark.
4. Yüzde hatası (Brier) resmîden büyük değil.

Geçmiş maçlardan 1.500 deneme: aday %95 geçti; resmî modelin gürültü eklenmiş hali ve bozulmuş güç modeli hiç geçmedi.
Zayıf yanı: eksiklerin etkisi ters yazılmış bir aday da %53 geçti; sınav küçük hataları yakalamaz.

Geçmek tek başına hiçbir şeyi değiştirmez. Resmî modele geçiş ayrı onay ister.

## Sınırlar

- Sınav sezonları önceki denemelerde de kullanılmıştı; 2026/27 kazancı tek başına kanıtlı değil.
- Canlıda eksikler yalnızca ESPN'den gelir; geçmiş ölçüm o listeyle yapılmadı.
- Yarı ihtimal aralığı geçmişte %50 tuttu; daha geniş aralık yazılmaz, çünkü %80'lik aralık %77'de kaldı.
