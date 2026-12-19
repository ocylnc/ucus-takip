# Uçak Bileti Fiyat Takip ve Kampanya İzleme Sistemi (`ucus-takip`)

Ücretsiz katmanda çalışan, SerpApi kotasını koruyan, görsel bir HTML paneli (`panel.html`) üzerinden kolayca yönetilebilen ve haftada 2 kez HTML e-posta raporu gönderen otomatik uçuş fiyatı + havayolu kampanya takip sistemi.

## Temel Özellikler

- **Dinamik 6 Aylık Takvim Taraması:** `google_flights_calendar` motoruyla her çalıştırmada o günden (+`min_lead_days`) itibaren önümüzdeki 6 ay taranır.
- **3 + 3 Aylık Dönemleme (0 Ek API Kredisi):** Her şehir için:
  - **1. Dönem (İlk 3 Ay):** En ucuz **5** tarih aralığı
  - **2. Dönem (Sonraki 3 Ay):** En ucuz **5** tarih aralığı
  *(Toplamda şehir başı 10 uçuş; tek 6 aylık API isteğiyle çekildiği için ekstra kota harcamaz.)*
- **Rota Bazlı Kurallar:**
  - **Yurt İçi (Pazartesi 08:30 TRT):** `COV`, `DIY`, `GZT` — **Cuma gidiş → Pazar dönüş** (`round_trip_days: 2`, `outbound_weekdays: ["friday"]`).
  - **Yurt Dışı (Perşembe 08:30 TRT):** `VIE`, `BER`, `PRG` — **1 haftalık gidiş-dönüş** (`round_trip_days: 7`).
- **Yolcu Profili ve Hedef Fiyat:** 2 yetişkin + 1 çocuk (11 yaş). `target_price_try` alanı **3 kişilik toplam gidiş-dönüş** tutarıdır.
- **Dayanıklı Kampanya Tarayıcı (`campaign_watcher.py`):** THY, Pegasus ve AJet resmi sayfalarını tarar; 403/timeout/Cloudflare engeline takılırsa çökmeden **Google News RSS** (son 7 gün filtresiyle) yedeğine geçer ve `history.json` üzerinden tekrar bildirimi engeller.
- **Sıfır Halüsinasyon:** API hatası, eksik anahtar veya kota dolmasında tahmini fiyat üretmez; raporda açıkça hata durumunu yazar.

---

## Klasör Yapısı

```text
ucus-takip/
├── config.yaml                  # Rotalar, 3+3 dönemleme, yolcu profili, kota ve bildirim ayarları
├── panel.html                   # Tek dosyalık görsel yönetim arayüzü (yerel + GitHub sync)
├── tracker.py                   # Ana fiyat takip, dönemleme ve kota kontrol betiği
├── campaign_watcher.py          # THY, Pegasus, AJet kampanya tarayıcı + Google News RSS yedeği
├── notifier.py                  # Mobil uyumlu HTML rapor ve Gmail SMTP gönderici
├── history.json                 # Fiyat geçmişi ve görülen kampanya bağlantıları
├── requirements.txt             # Python bağımlılıkları
├── .env.example                 # Yerel test için ortam değişkenleri şablonu
├── README.md                    # Kurulum ve kullanım rehberi
└── .github/workflows/
    └── scheduled_check.yml      # Haftada 2 kez çalışma + history.json commit iş akışı
```

---

## 1. GitHub Secrets Kurulumu

Repoyu GitHub'a yükledikten sonra **Settings → Secrets and variables → Actions → New repository secret** yolunu izleyerek şu 4 gizli değişkeni ekleyin:

| Secret Adı | Açıklama |
| --- | --- |
| `SERPAPI_KEY` | [SerpApi](https://serpapi.com/) hesabınızdaki API anahtarı |
| `SMTP_USER` | Gönderen Gmail adresiniz (ör. `ornek@gmail.com`) |
| `SMTP_APP_PASSWORD` | Gmail **Uygulama Şifresi** (normal şifreniz değil, 16 haneli kod) |
| `EMAIL_TO` | Raporun gideceği alıcı adresi (birden fazla için virgülle ayırın) |

> **Gmail Uygulama Şifresi Nasıl Alınır?**
> 1. Google Hesabınızda **2 Adımlı Doğrulama**yı açın.
> 2. **Güvenlik → Uygulama Şifreleri** bölümüne girin.
> 3. Bir uygulama adı verip (ör. `ucus-takip`) üretilen 16 karakterli şifreyi boşluksuz şekilde `SMTP_APP_PASSWORD` olarak ekleyin.

---

## 2. `panel.html` Kullanım Rehberi

`panel.html` sunucu veya kurulum gerektirmez; doğrudan tarayıcıda açabilirsiniz:

```bash
open /Users/omerceylan/.gemini/antigravity/scratch/ucus-takip/panel.html
```

Panel iki kaydetme modu sunar:

1. **Yerel Mod:**
   - **config.yaml İçe Aktar** ile mevcut dosyanızı açıp düzenleyebilirsiniz.
   - **config.yaml İndir** veya **Kopyala** ile yeni yapılandırmayı bilgisayarınıza kaydedebilirsiniz.
2. **Doğrudan GitHub Senkronizasyonu:**
   - Repo (`kullanici/repo`), Branch (`main`), Dosya Yolu (`config.yaml`) ve Fine-Grained **Personal Access Token (PAT)** bilgilerini girin.
   - Token **yalnızca kendi tarayıcınızın `localStorage` alanında** saklanır; istediğiniz an **Tarayıcıdan Temizle** butonuyla silebilirsiniz.
   - Fine-Grained PAT oluştururken ilgili repoya yalnızca **Contents: Read and write** izni vermeniz yeterlidir.
   - **GitHub'dan Çek** mevcut `config.yaml` dosyasını getirir, **GitHub'a Kaydet (Commit)** değişiklikleri tek tıkla repoya yazar.

---

## 3. Yerel Test Rehberi

Proje içinde `.venv` sanal ortamı kurulu ise doğrudan çalıştırabilirsiniz (yoksa önce `pip install -r requirements.txt`):

```bash
# Tüm rotalarla mock (dry-run) test — API kotası harcamaz, history.json değişmez
.venv/bin/python tracker.py --dry-run --mode all --output sample_report.html

# Sadece yurt içi (Cuma -> Pazar) mock test
.venv/bin/python tracker.py --dry-run --mode domestic --output /tmp/domestic_report.html

# Sadece yurt dışı (1 hafta) mock test
.venv/bin/python tracker.py --dry-run --mode international --output /tmp/intl_report.html
```

Canlı API testi (e-posta göndermeden):

```bash
cp .env.example .env
# .env içine SERPAPI_KEY değerini girin
.venv/bin/python tracker.py --mode domestic --no-email
```

---

## 4. Kota ve Takvim Ayarları

| Parametre | Varsayılan | Açıklama |
| --- | :---: | --- |
| `search.rolling_months` | `6` | Bugünden (+`min_lead_days`) itibaren ileriye doğru taranan toplam ay |
| `search.period_months` | `3` | Her şehir için rapor kırılım dönemi (`3` → İlk 3 Ay + Sonraki 3 Ay) |
| `search.calendar_chunk_months` | `6` | Tek SerpApi isteğinde istenen ay sayısı (`6` = rota başı 1 arama) |
| `search.top_n` | `5` | Her şehir ve her dönem için gösterilecek en ucuz tarih sayısı |
| `api.max_searches_per_run` | `10` | Güvenlik freni; aşılırsa kalan aramalar durdurulur |

- **Mevcut tüketim (`calendar_chunk_months: 6`):** Pazartesi **3/10**, Perşembe **3/10** → aylık toplam **~25 arama**.
- **Google takvimi 6 ayı kırparsa:** `config.yaml` (veya `panel.html`) üzerinden `calendar_chunk_months` değerini **`3`** yapın (Pazartesi **6/10**, Perşembe **6/10** → aylık **~50 arama**; hâlâ güvenlik limitinin altında).

---

## 5. GitHub Actions Otomasyonu

[scheduled_check.yml](.github/workflows/scheduled_check.yml) her hafta:
- **Pazartesi 08:30 TRT (`30 5 * * 1` UTC):** Yurt içi rotalar + son 7 gün kampanyalar
- **Perşembe 08:30 TRT (`30 5 * * 4` UTC):** Yurt dışı rotalar + son 7 gün kampanyalar

Ayrıca **Actions → Ucus Fiyat ve Kampanya Takibi → Run workflow** menüsünden `mode` ve `dry_run` seçerek manuel çalıştırabilirsiniz. İş akışı `permissions: contents: write` tanımına sahiptir ve `history.json` değişmediyse boş commit hatası vermez.
