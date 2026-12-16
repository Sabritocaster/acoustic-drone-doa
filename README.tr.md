# Akustik Drone Yön Tespiti — ESP32 + 4×INMP441

[English README](README.md)

Drone'ların yönünü seslerinden bulan düşük maliyetli bir sistem. Dört mikrofonlu bir dizi sesi yakalar, ESP32 ham sesi USB kablosuyla (seri port) Mac'e gönderir, Mac yön açısını hesaplar, canlı gösterir ve ham sesi WAV olarak kaydeder.

- ESP32 yalnızca ses yakalar ve gönderir; yön hesabının tamamı Mac'te yapılır.
- Sistem **yön** (azimut) verir, **mesafe** vermez. Tek ve küçük bir diziyle mesafe ölçmek mümkün değil; bunun için ileride ikinci bir diziyle üçgenleme gerekir.
- Yükseklik açısı (elevation) henüz hesaplanmıyor.

```
4×INMP441 ──I2S──▶ ESP32 ──USB seri───▶ Mac
                   (yakala, gönder)      receiver.py → recorder.py (WAV + JSON)
                                                     → doa.py (GCC-PHAT, SRP-PHAT)
                                                     → viz.py (canlı görselleştirme)
```

## Durum

| Konu | Durum |
|---|---|
| 4 kanal yakalama ve USB seri akış (10 kHz) | Çalışıyor. 60 sn testte kayıp yok; 10 dakikalık test yapılmadı |
| WAV kayıt ve canlı görselleştirme | Çalışıyor |
| Açı doğruluğu | Kapalı ortamda, 40–50 cm'den beyaz gürültüyle 1–6° hata (13 Kasım kalibrasyonu, 16 kHz, eski Wi-Fi sürümü) |
| Daha geniş dizi | Yapılmadı |
| Gerçek drone testi | Yapılmadı |

**Port hizalaması:** İki I2S portu her açılışta otomatik hizalanır (13 Kasım'da 10 açılışta doğrulandı). Her kaydın hizasını `tools/inspect_wav.py` ile kontrol edebilirsiniz ("I2S port alignment" satırı `OK` olmalı). Önemli bir ölçümden veya demodan önce [hızlı kontrolü](#hızlı-kontrol) de yapın.

## Donanım

- ESP32-WROOM-32 (orijinal ESP32, S3 değil)
- USB veri kablosu (bazı kablolar yalnızca şarj eder), en fazla yaklaşık 5 m
- 4 adet INMP441 I2S mikrofon
- 2 adet 100 kΩ direnç

### Bağlantılar

| Hat | M1 (Ön) | M2 (Sağ) | M3 (Arka) | M4 (Sol) |
|---|---|---|---|---|
| VDD | 3V3 | 3V3 | 3V3 | 3V3 |
| GND | GND | GND | GND | GND |
| SCK | GPIO26 | GPIO26 | GPIO26 | GPIO26 |
| WS | GPIO25 | GPIO25 | GPIO25 | GPIO25 |
| SD | GPIO33 | GPIO33 | GPIO32 | GPIO32 |
| L/R | GND | 3V3 | GND | 3V3 |

Ek bağlantılar:

- **Pull-down:** GPIO33 → 100 kΩ → GND ve GPIO32 → 100 kΩ → GND.
- **Saat jumper'ı gerekmez:** İkinci I2S portu saati GPIO26/GPIO25'ten çipin içinden alır (`I2S1_CLK_INTERNAL = 1`). Eski GPIO26 → GPIO27 ve GPIO25 → GPIO14 jumper'ları takılı kalsa da zararı yoktur.

Bir ESP32 I2S portunda tek veri girişi olduğu için iki port kullanılır. Her SD hattını iki mikrofon paylaşır; L/R pini hangi mikrofonun hangi yarı çerçevede konuşacağını belirler.

| Port | Görev | BCLK | WS | Veri | Mikrofonlar |
|---|---|---|---|---|---|
| I2S_NUM_0 | Master RX | GPIO26 (çıkış) | GPIO25 (çıkış) | GPIO33 | M1, M2 |
| I2S_NUM_1 | Slave RX | GPIO26 (çip içi) | GPIO25 (çip içi) | GPIO32 | M3, M4 |

### Yerleşim ve açı kuralı

Mikrofonlar kare düzende, ses delikleri açık ve dördü aynı yöne bakacak şekilde durur.

```
        Yukarıdan bakış

              0°
              M1 (ön)
               ●
   270° M4 ●   +   ● M2  90°
               ●
              M3 (arka)
             180°
```

- 0° = M1 yönü; açı yukarıdan bakınca saat yönünde artar.
- Eksenler: x sağa, y öne, z yukarı.
- Tüm verilerde kanal sırası `[M1, M2, M3, M4]`.
- Merkezden mikrofona uzaklık **yaklaşık 4 cm** (karşılıklı mikrofonlar arası 8 cm). Cetvelle ve 16 Aralık'taki akustik kalibrasyonla bulundu.
- `config.yaml`, kaydedilen her kanalın ölçülen konumunu tutar. 16 Aralık kalibrasyonunda kanallar yukarıdaki yerleşimle aynı çıktı. Açılar, kalibrasyonda 0° olarak kullanılan yöne göredir.

## Kurulum

Gerekenler: VS Code + PlatformIO, Python 3.11 veya üstü.

### 1. Firmware'i derleyip yükleme

Kartı USB ile bağlayın. Yüklemeden önce seri portu kullanan programları kapatın.

```bash
cd firmware
pio run -t upload
```

Proje Arduino-ESP32 **core 2.0.x** gerektirir; `platformio.ini` bunu `espressif32@6.9.0` ile sabitler. Platform sürümünü yükseltmeyin.

### 2. Python bağımlılıkları

```bash
cd host
python3 -m pip install -r requirements.txt
```

`pyroomacoustics` kodda henüz kullanılmıyor; kurulumu sorun çıkarırsa listeden çıkarabilirsiniz.

### 3. Akışı kontrol etme

```bash
python3 receiver.py --duration 20
```

Beklenen çıktı:

```
Stream: fs=10000 Hz, 160 frames x 4 ch
  [esp32] t=   6399 ms | pkts 170 sent 170 | poolDrop 0 | rdErr 0 0 | resync 0 | clip 0 | qMax 1 | HPF 1
[    2.0s]   62.5 pkt/s  lost    0 (total 0, 0.000%, max burst 0)  badCRC 0 restarts 0 | dBFS M1 ...
```

Port ikili ses verisi taşıdığı için PlatformIO seri monitörü anlamsız karakterler gösterir. Onun yerine `receiver.py` kullanın; ESP32'nin durum satırlarını da yazar.

## Çalıştırma

Aşağıdaki komutlar `host/` klasöründen çalıştırılır. Kart CP2102 çipinden otomatik bulunur; portu kendiniz seçmek için `--port` kullanın.

`viz.py`, `recorder.py` ve `receiver.py` aynı seri portu kullanır; **aynı anda yalnızca biri çalışabilir**.

### Canlı görselleştirme

```bash
python3 viz.py --hpf on --label demo
```

Pencere açıkken ham ses `recordings/` klasörüne kaydedilir; kayıt pencere kapanınca tamamlanır. Kayıt istemiyorsanız `--no-record` ekleyin.

| Panel | Anlamı |
|---|---|
| Polar grafik | Diziye yukarıdan bakış. Kırmızı ok tahmin edilen açıdır; ses çok kısıksa gri olur |
| Mavi eğri | Her yönün SRP-PHAT puanı. Merkezden uzak olan yön daha olasıdır. Sesin şiddetini göstermez |
| Azimut–zaman | Son 30 saniyedeki açılar |
| Spektrogram | Dört kanalın ortalaması; kesikli çizgiler kullanılan frekans bandını gösterir |
| Seviye ve durum | Kanal seviyeleri, paket kaybı, filtre durumu, kayıt dosyası |

Seçenekler: `--min-dbfs` (açının gri gösterileceği seviye, varsayılan -50), `--smooth` (açı yumuşatma, varsayılan 5), `--window` (pencere uzunluğu).

### Hızlı kontrol

Telefonda beyaz gürültü çalın ve `python3 viz.py --no-record` açıkken telefonu M1'in önüne, ardından M2'nin yanına koyun.

| Telefon | Beklenen ok | Yaklaşık 90° fark varsa |
|---|---|---|
| M1 önünde | Yaklaşık 0° | Kanal sırası ters; `I2S0_SWAP_LR` ve `I2S1_SWAP_LR` değerlerini değiştirip tekrar kalibre edin |
| M2 yanında | Yaklaşık 90° | Aynı |

### Kayıt

```bash
python3 recorder.py --duration 60 --label deneme --hpf on
```

`recordings/` klasörüne iki dosya yazılır:

- `<zaman>_<etiket>.wav`: 4 kanal, 16-bit, kanal sırası `[M1, M2, M3, M4]`
- `<zaman>_<etiket>.json`: örnekleme hızı, geometri, kayıp oranı, kayıp aralıkları, filtre durumu

Kayıp paketler sıfırla doldurulur, böylece zaman ekseni bozulmaz. Bu aralıklar yön hesabında atlanır.

### Araçlar

| Komut | Ne yapar |
|---|---|
| `python3 receiver.py --duration 600` | Paket kaybı testi; sonda özet verir |
| `python3 tools/inspect_wav.py <wav>` | Kanal başına seviye, kırpılma, düşük frekans içeriği ve kanallar arası korelasyon |
| `python3 tools/offline_doa.py <wav> --plot` | Kayıt üzerinde saniye saniye açı; `--plot` ile PNG üretir |
| `python3 tools/calibrate.py <wav...>` | Kanal sırası, kanal gecikmesi ve mikrofon konumlarını ölçümden bulur |
| `python3 tools/fake_sender.py --rotate 30 --seconds 60` | Donanım olmadan sanal, dönen bir ses kaynağı gönderir |

Donanımsız demo için önce `fake_sender.py` çalıştırın, sonra ikinci bir terminalde: `python3 viz.py --port socket://localhost:5015 --no-record`

## Yapılandırma

### Firmware: `firmware/include/config.h`

Değişiklikten sonra firmware yeniden yüklenmelidir.

| Ayar | Değer | Açıklama |
|---|---|---|
| `SAMPLE_RATE_HZ` | 10000 | Örnekleme hızı. Seri hattın %88'ini kullanır; hatta sığmayan bir hızda derleme hata verir |
| `SERIAL_BAUD` | 921600 | Seri port hızı. CP2102 en fazla yaklaşık 1 Mbaud destekler |
| `SAMPLE_SHIFT` | 14 | 32-bit veriden int16'ya kaydırma. Sık kırpılma varsa artırın |
| `I2S0_SWAP_LR`, `I2S1_SWAP_LR` | 1 | Portlardaki sol/sağ kanal eşlemesi |
| `I2S_ODD_SLOT_DELAY` | 1 | Tek indisli slotu 1 örnek geciktirir, kanalları hizalar |
| `HPF_DEFAULT_ON` | 1 | Açılışta 20 Hz yüksek geçiren filtrenin durumu |
| `HPF_CUTOFF_HZ` | 20 | Filtre kesim frekansı |
| `DMA_BUF_LEN` | 160 | Paket başına örnek sayısı |

**20 Hz filtre:** Çok düşük frekanslı dalgalanmaların int16'yı kırpmasını önler. Dört kanala aynı uygulandığı için yön hesabını bozmaz. Açmak veya kapatmak için `recorder.py` ve `viz.py` ile `--hpf on|off` kullanılır ya da `python3 receiver.py --cmd "HPF 1"` ile komut gönderilir (`HPF 0`, `HPF?` ve `SYNC` de geçerli). Filtre durumu yeniden başlatınca `HPF_DEFAULT_ON` değerine döner.

### Mac: `host/config.yaml`

| Ayar | Açıklama |
|---|---|
| `serial.port` | `auto` ya da `/dev/cu.usbserial-0001` gibi bir aygıt |
| `serial.baudrate` | Firmware'deki `SERIAL_BAUD` ile aynı olmalı |
| `array.mics` | Mikrofon konumları (metre). Dizi değişirse burası güncellenir |
| `array.speed_of_sound` | Ses hızı (m/s), varsayılan 343 |
| `processing.bandpass_hz` | Yön hesabında kullanılan frekans bandı, varsayılan 200–4000 Hz |
| `processing.window`, `hop` | Pencere ve kaydırma, varsayılan 4096 ve 2048 örnek |
| `processing.azimuth_step_deg` | Açı tarama adımı, varsayılan 1° |
| `calibration.channel_delay_samples` | Kalan kanal gecikmeleri (örnek); normalde sıfıra yakın |
| `calibration.sample_rate` | O kalibrasyonda kullanılan kayıtların örnekleme hızı |
| `recording.dir` | Kayıt klasörü |

## Kalibrasyon

Mikrofon dizisi değiştiğinde veya açılar yanlış çıktığında yapılır.

1. Diziyi masaya yatay koyun; kayıt sırasında dokunmayın.
2. Telefonu dizinin merkezinden 40–50 cm uzağa, dizi ile aynı yüksekliğe koyun; hoparlörü diziye baksın. Duvarlardan ve büyük eşyalardan uzak durun. 1 m'de yankı baskın çıkıyor.
3. Beyaz gürültü çalıp her açıdan 15 saniye kaydedin. Dosya adındaki `azNNN` gerçek açı olarak okunur:

   ```bash
   python3 recorder.py --duration 15 --label az000 --hpf on
   python3 recorder.py --duration 15 --label az090 --hpf on
   python3 recorder.py --duration 15 --label az180 --hpf on
   python3 recorder.py --duration 15 --label az270 --hpf on
   ```

4. Eski `az` kayıtları karışmasın diye `recordings/` klasöründe yalnızca bu dört kayıt kalsın, sonra çalıştırın:

   ```bash
   python3 tools/calibrate.py ../recordings/*_az000.wav ../recordings/*_az090.wav ../recordings/*_az180.wav ../recordings/*_az270.wav
   ```

5. Çıktıdaki **Free geometry fit** tablosunu okuyun:

   | Sütun | Beklenen | Değilse |
   |---|---|---|
   | Kalan hata (`residual`) | 0,5 örneğin altında | Ortam yankılı veya kaynak kaymış olabilir; kayıtları tekrarlayın |
   | `radius cm` | `config.yaml` ile uyumlu | `array.mics` değerlerini güncelleyin |
   | Son sütun | ch1→M1, ch2→M2, ch3→M3, ch4→M4 | `I2S*_SWAP_LR` ayarlarını kontrol edin |
   | `delay d` | Sıfıra yakın | Tam sayıya yakınsa firmware'de düzeltin, küçükse `channel_delay_samples` değerine yazın ve `calibration.sample_rate` değerini güncelleyin |

## Paket formatı

Little-endian, 921600 baud, 8N1. Her paket 160 çerçevelik 4 kanalı birlikte taşır, böylece paket kaybı kanalları kaydırmaz.

| Ofset | Boyut | Alan |
|---|---|---|
| 0 | 4 | `magic` = `0xD0A0A001` |
| 4 | 4 | `seq`, paket sıra numarası |
| 8 | 4 | `t_us`, ilk çerçevenin zamanı (µs) |
| 12 | 2 | `sample_rate` (Hz) |
| 14 | 2 | `frames` (varsayılan 160) |
| 16 | 1 | `channels` (4) |
| 17 | 1 | `bits` (16) |
| 18 | 2 | `crc`, 0–17. baytlar ve sesin CRC-16 değeri |
| 20 | … | int16, sıra `[M1, M2, M3, M4]` |

Durum satırları ve komut yanıtları ayrı bir metin paketiyle gelir: `magic` = `0xD0A0A002` (4 bayt), `len` (2), `crc` (2), ardından `R:` (yanıt) veya `L:` (durum) ile başlayan metin. CRC türü CRC-16/CCITT-FALSE.

## Sorun giderme

| Belirti | Olası sebep ve çözüm |
|---|---|
| `No CP2102 serial port found` | Yalnızca şarj eden kablo olabilir; veri kablosu kullanın, başka USB portu deneyin |
| `Cannot open ...` | Portu başka bir program kullanıyor; `viz.py`, `recorder.py`, `receiver.py` veya seri monitörü kapatın |
| Port açılıyor ama veri gelmiyor | Güncel firmware'i yükleyin; `serial.baudrate` ile `SERIAL_BAUD` aynı olmalı |
| `badCRC` veya kayıp artıyor | USB tarafında bayt kaybı; kısa kablo kullanın, USB çoklayıcıdan kaçının |
| `poolDrop` artıyor | Seri hat örnekleme hızına yetmiyor; `SAMPLE_RATE_HZ` ve `SERIAL_BAUD` değerlerini kontrol edin |
| `rdErr` ikinci sayısı artıyor | I2S1 veri alamıyor; GPIO32 ve M3/M4 bağlantılarını kontrol edin |
| Kayıtta "OUT OF SYNC" | Portlar kopmuş; ESP32'yi yeniden başlatın (EN). Açılışta otomatik hizalanır |
| Bir kanalın seviyesi anormal yüksek | Mikrofona temas veya titreşim olabilir; `--hpf on` kullanın, `inspect_wav.py` ile bakın |
| Açılar ayna gibi ters | [Hızlı kontrol](#hızlı-kontrol) ve [kalibrasyon](#kalibrasyon) adımlarını yapın |
| Açılar kararsız | Ortam yankılı veya ses kısık; kaynağı yaklaştırın, seviyeyi artırın |
| `Obsolete PIO Core` uyarısı | Sistemde iki PlatformIO var; zararsız. `~/.platformio/penv/bin/pio` kullanabilirsiniz |

## Klasör yapısı

```
firmware/
  platformio.ini
  include/config.h            derleme zamanı ayarları
  include/crc16.h             paket CRC hesabı
  src/main.cpp                I2S okuma, seri gönderme, filtre, komutlar
host/
  config.yaml                 geometri, seri port, işleme ayarları
  receiver.py                 seri porttan alma, CRC, kayıp takibi
  recorder.py                 WAV + JSON kayıt
  doa.py                      GCC-PHAT, SRP-PHAT
  viz.py                      canlı görselleştirme
  tools/                      analiz, kalibrasyon, sahte gönderici
recordings/                   kayıtlar (git'e girmez)
```
