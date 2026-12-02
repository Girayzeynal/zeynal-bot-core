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
