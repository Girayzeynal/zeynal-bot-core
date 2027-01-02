# Güncel durum (02.01.2027)

**Sorun.** Bir maçın tahmini, piyasa açılmadan saatler önce mühürlenebiliyor. Aynı maç için sonradan `/analyze`
yazıldığında bot eski kaydı gösteriyor ve barem çoktan açılmış olsa da "VERİ YOK" diyordu.

**Çözüm.** Daha önce mühürlenmiş bir tahmin yeniden gösterilirken piyasa ve ESPN sakatlık listesi yeniden okunur
(`hybrid_engine/current_state.py`). Cevabın başına **GÜNCEL DURUM** bölümü gelir:

- toplam ve ev farkı: model, tahmin anındaki barem, şimdiki barem, modelin hangi tarafta kaldığı;
- şu anda oynamayanlar, tahminden sonra eklenenler ve artık "oynamıyor" denmeyenler.

Kartta aynı bilgi Özet sekmesindedir; Piyasa ve Kadro sekmeleri şimdiki veriyi gösterir. Güç modeli ve aday model
(ikisi de gölge) şimdiki barem ve kadroyla yeniden hesaplanır.

**Değişmeyenler.** Resmî skor tahmini, mühür, arşiv ve `MODEL_DIGEST`. Bu bölüm hiçbir şey kaydetmez ve oynama
önerisi değildir. Yazılı 5 bölüm tahmin anını göstermeye devam eder.

**Kaynaklar.** ESPN'in maç listesi (bu istekte zaten okunmuş), ESPN'in maç sayfası ve İddaa bülteni. The Odds API
sorulmaz, kotadan yemez. EuroLeague ve EuroCup'ta yalnızca İddaa baremi okunur; kadro kaynağı yoktur.

**Kaynak cevap vermezse** bölüm bunu yazar ve tahmin anındaki bilgi kalır. Maça 5 dakika kala ve sonrasında okuma
yapılmaz.

**Gerçek deneme** (02.01.2027 20:21 TSİ, Charlotte – Cleveland): 3,9 saniye; toplam 216,5, ev farkı −1,5; tahminden
sonra eksik listesine giren bir oyuncu bulundu. Deneme bu modülle yapıldı; `/analyze` komutunun tamamı canlıda
henüz çalıştırılmadı.
