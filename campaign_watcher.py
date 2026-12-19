"""THY, Pegasus ve AJet kampanyalarını son N gün filtresiyle tarayan modül.

Önce resmi kampanya sayfalarını dener; 403, timeout, Cloudflare engeli veya
boş sonuç durumunda çökmeden Google News RSS yedeğine geçer.
"""

from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup

AIRLINE_SOURCES: dict[str, dict[str, str]] = {
    "THY": {
        "official_url": "https://www.turkishairlines.com/tr-tr/ucak-bileti/kampanyalar/",
        "rss_query": '"Türk Hava Yolları" OR "THY" uçak bileti kampanya',
    },
    "Pegasus": {
        "official_url": "https://www.flypgs.com/kampanyalar",
        "rss_query": '"Pegasus" uçak bileti kampanya',
    },
    "AJet": {
        "official_url": "https://ajet.com/tr/kampanyalar",
        "rss_query": '"AJet" uçak bileti kampanya',
    },
}

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

CLOUDFLARE_MARKERS = (
    "cf-browser-verification",
    "attention required! | cloudflare",
    "just a moment...",
    "__cf_chl_opt",
    "access denied",
)

CAMPAIGN_KEYWORDS = (
    "kampanya",
    "indirim",
    "fırsat",
    "firsat",
    "ucuz",
    "yüzde",
    "%",
    "tl",
    "euro",
    "eur",
    "erken rezervasyon",
    "promosyon",
    "miles",
    "bolbol",
)


AIRLINE_TITLE_ALIASES: dict[str, tuple[str, ...]] = {
    "THY": ("thy", "türk hava yolları", "turk hava yollari", "turkish airlines"),
    "Pegasus": ("pegasus", "flypgs", "bolbol"),
    "AJet": ("ajet", "anadolujet"),
}

EXCLUDE_TITLE_KEYWORDS = (
    "maraton",
    "sponsor",
    "partner",
    "iş fırsatı",
    "is firsati",
    "yarı zamanlı",
    "yari zamanli",
    "kariyer",
    "personel",
    "staj",
    "grev",
    "kaza",
    "rötar",
    "rotar",
    "engelli uçak bileti nasıl",
    "biletlerini ucuzlatacak proje",
)

PROMO_TITLE_KEYWORDS = (
    "kampanya",
    "indirim",
    "ucuz",
    "fırsat",
    "firsat",
    "euro",
    "eur",
    "dolar",
    "usd",
    "tl",
    "lira",
    "koltuk",
    "promosyon",
    "bilet",
    "%",
    "yüzde",
)

DEDUP_STOPWORDS = {
    "ve", "ile", "için", "icin", "bir", "bu", "da", "de", "mi", "mu", "ne",
    "en", "çok", "cok", "yurt", "dışı", "disi", "içi", "ici", "uçuş", "ucus",
    "uçuşlar", "ucuslar", "uçuşlarda", "ucuslarda", "uçak", "ucak", "bileti",
    "bilet", "biletler", "biletleri", "kampanya", "kampanyası", "kampanyasi",
    "indirim", "indirimli", "fırsat", "firsat", "fırsatı", "firsati", "işte",
    "iste", "son", "gün", "gun", "başladı", "basladi", "nasıl", "nasil",
    "nereden", "alınır", "alinir", "hangi", "tarihleri", "şartları", "sartlari",
    "nedir", "neler", "thy", "pegasus", "ajet", "türk", "turk", "hava", "yolları",
    "yollari", "tan", "ten", "dan", "den",
}


def _tr_lower(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def _strip_rss_source_suffix(title: str) -> str:
    return re.sub(r"\s+[-–|]\s+[^-–|]{2,45}$", "", title).strip()


def _is_relevant_campaign_title(airline: str, title: str) -> bool:
    """Başlığın ilgili havayoluna ait gerçek bir bilet kampanyası olup olmadığını kontrol eder."""
    clean = _tr_lower(_strip_rss_source_suffix(title))
    if not clean:
        return False

    aliases = AIRLINE_TITLE_ALIASES.get(airline, (_tr_lower(airline),))
    if not any(alias in clean for alias in aliases):
        return False

    if any(bad in clean for bad in EXCLUDE_TITLE_KEYWORDS):
        return False

    if not any(kw in clean for kw in PROMO_TITLE_KEYWORDS):
        return False

    return True


def _extract_story_tokens(title: str) -> tuple[set[str], set[str]]:
    clean = _tr_lower(_strip_rss_source_suffix(title))
    # Para birimi ve ek normalizasyonu (ör. "11 euroluk" == "11 euro", "600 liraya" == "600 tl")
    clean = re.sub(r"\beuro\w*\b|\beur\b|€", " eur ", clean)
    clean = re.sub(r"\blira\w*\b|\btl\b|₺", " try ", clean)
    clean = re.sub(r"\bdolar\w*\b|\busd\b|\$", " usd ", clean)
    num_tokens = set(re.findall(r"\b\d{1,5}\b", clean))
    word_tokens = {
        tok
        for tok in re.findall(r"[a-zçğıöşü]{3,}", clean)
        if tok not in DEDUP_STOPWORDS
    }
    return word_tokens | num_tokens, num_tokens


def _is_duplicate_story(existing_titles: list[str], candidate_title: str) -> bool:
    """Farklı gazetelerin aynı kampanyayı tekrar haberleştirmesini yakalar."""
    cand_tokens, cand_nums = _extract_story_tokens(candidate_title)
    if not cand_tokens:
        return False

    for prev_title in existing_titles:
        prev_tokens, prev_nums = _extract_story_tokens(prev_title)
        if not prev_tokens:
            continue
        inter = cand_tokens & prev_tokens
        union = cand_tokens | prev_tokens
        jaccard = (len(inter) / len(union)) if union else 0.0
        if jaccard >= 0.40:
            return True
        shared_nums = cand_nums & prev_nums
        if shared_nums and len(inter) >= 2:
            return True
    return False


def _normalize_url(url: str) -> str:
    """Tekrar kontrolü için URL'deki gereksiz izleme parametrelerini temizler."""
    if not url:
        return ""
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "https").lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def _parse_entry_datetime(entry: dict) -> datetime | None:
    """Feedparser entry tarih alanını UTC datetime nesnesine çevirir."""
    for key in ("published_parsed", "updated_parsed"):
        ts = entry.get(key)
        if ts:
            try:
                return datetime.fromtimestamp(calendar.timegm(ts), tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _is_cloudflare_or_blocked(html_text: str) -> bool:
    lower = html_text.lower()
    return any(marker in lower for marker in CLOUDFLARE_MARKERS)


def _scrape_official_page(
    airline: str,
    official_url: str,
    timeout_seconds: int,
    max_items: int = 8,
) -> tuple[list[dict], str | None]:
    """Resmi kampanya sayfasından başlık ve bağlantı çıkarmaya çalışır."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        resp = requests.get(official_url, headers=headers, timeout=timeout_seconds)
    except requests.RequestException as exc:
        return [], f"{airline} resmi sayfa bağlantı hatası: {type(exc).__name__}"

    if resp.status_code != 200:
        return [], f"{airline} resmi sayfa HTTP {resp.status_code} döndürdü"

    html_text = resp.text or ""
    if _is_cloudflare_or_blocked(html_text):
        return [], f"{airline} resmi sayfa bot/Cloudflare engeline takıldı"

    soup = BeautifulSoup(html_text, "html.parser")
    items: list[dict] = []
    seen_local: set[str] = set()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue

        title = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True))
        if len(title) < 18 or len(title) > 180:
            continue

        combined = f"{title} {href}".lower()
        if not any(kw in combined for kw in CAMPAIGN_KEYWORDS):
            continue

        full_url = urljoin(official_url, href)
        norm_url = _normalize_url(full_url)
        if not norm_url or norm_url == _normalize_url(official_url):
            continue
        if norm_url in seen_local:
            continue

        seen_local.add(norm_url)
        items.append(
            {
                "airline": airline,
                "title": title,
                "url": full_url,
                "normalized_url": norm_url,
                "published_date": now_iso,
                "source": f"{airline} Resmi Sayfa",
            }
        )
        if len(items) >= max_items:
            break

    if not items:
        return [], f"{airline} resmi sayfasından kampanya bağlantısı çıkarılamadı"

    return items, None


def _fetch_google_news_rss(
    airline: str,
    query: str,
    lookback_days: int,
    timeout_seconds: int,
    max_items: int = 4,
) -> tuple[list[dict], str | None]:
    """Google News RSS üzerinden son N gün içindeki kampanya haberlerini çeker."""
    encoded_query = quote_plus(f"{query} when:{lookback_days}d")
    rss_url = (
        f"https://news.google.com/rss/search?q={encoded_query}"
        "&hl=tr&gl=TR&ceid=TR:tr"
    )
    headers = {"User-Agent": USER_AGENT}
    try:
        resp = requests.get(rss_url, headers=headers, timeout=timeout_seconds)
    except requests.RequestException as exc:
        return [], f"{airline} Google News RSS bağlantı hatası: {type(exc).__name__}"

    if resp.status_code != 200:
        return [], f"{airline} Google News RSS HTTP {resp.status_code} döndürdü"

    feed = feedparser.parse(resp.content)
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    items: list[dict] = []
    seen_local: set[str] = set()
    kept_titles: list[str] = []

    for entry in getattr(feed, "entries", []):
        pub_dt = _parse_entry_datetime(entry)
        if pub_dt is None or pub_dt < cutoff:
            continue

        raw_title = re.sub(r"\s+", " ", str(entry.get("title", "")).strip())
        link = str(entry.get("link", "")).strip()
        if not raw_title or not link:
            continue

        if not _is_relevant_campaign_title(airline, raw_title):
            continue

        if _is_duplicate_story(kept_titles, raw_title):
            continue

        source_name = "Google News"
        source_obj = entry.get("source")
        if isinstance(source_obj, dict) and source_obj.get("title"):
            source_name = f"Google News ({source_obj['title']})"

        norm_url = _normalize_url(link)
        if norm_url in seen_local:
            continue
        seen_local.add(norm_url)
        kept_titles.append(raw_title)

        items.append(
            {
                "airline": airline,
                "title": raw_title,
                "url": link,
                "normalized_url": norm_url,
                "published_date": pub_dt.strftime("%Y-%m-%d"),
                "source": source_name,
            }
        )
        if len(items) >= max_items:
            break

    return items, None


def _build_mock_campaigns(seen_campaigns: dict, lookback_days: int) -> dict:
    """--dry-run modu için gerçekçi örnek kampanya verisi üretir."""
    today = datetime.now(timezone.utc).date()
    d1 = (today - timedelta(days=1)).isoformat()
    d2 = (today - timedelta(days=2)).isoformat()
    d4 = (today - timedelta(days=4)).isoformat()

    raw_items = [
        {
            "airline": "Pegasus",
            "title": "Pegasus yurt içi seçili hatlarda hafta sonu uçuşlarına %30 indirim kampanyası (Örnek)",
            "url": "https://www.flypgs.com/kampanyalar/ornek-hafta-sonu-30",
            "published_date": d1,
            "source": "Google News RSS (Yedek)",
        },
        {
            "airline": "THY",
            "title": "THY ile Orta Avrupa şehirlerine erken rezervasyon avantajı (Viyana, Prag, Berlin) (Örnek)",
            "url": "https://www.turkishairlines.com/tr-tr/ucak-bileti/kampanyalar/ornek-avrupa",
            "published_date": d2,
            "source": "THY Resmi Sayfa",
        },
        {
            "airline": "AJet",
            "title": "AJet Anadolu uçuşlarında sınırlı koltuk kampanyası (Örnek)",
            "url": "https://ajet.com/tr/kampanyalar/ornek-anadolu",
            "published_date": d4,
            "source": "Google News RSS (Yedek)",
        },
    ]

    campaigns: list[dict] = []
    new_seen_map: dict[str, dict] = {}
    new_count = 0

    for idx, item in enumerate(raw_items):
        norm_url = _normalize_url(item["url"])
        # Örnekte ilk 2 kampanyayı YENİ, 3. kampanyayı daha önce görülmüş göster
        is_new = (norm_url not in seen_campaigns) and (idx < 2)
        if is_new:
            new_count += 1
            new_seen_map[norm_url] = {
                "airline": item["airline"],
                "title": item["title"],
                "first_seen": today.isoformat(),
            }
        campaigns.append(
            {
                **item,
                "normalized_url": norm_url,
                "is_new": is_new,
            }
        )

    return {
        "campaigns": campaigns,
        "new_count": new_count,
        "new_seen_map": new_seen_map,
        "status_notes": [
            f"THY: Resmi sayfa tarandı (son {lookback_days} gün örnek veri).",
            "Pegasus: Resmi sayfa simüle 403 engeli -> Google News RSS yedeğine geçildi.",
            "AJet: Resmi sayfa simüle Cloudflare -> Google News RSS yedeğine geçildi.",
        ],
        "errors": [],
    }


def fetch_campaigns(
    config: dict,
    history: dict,
    dry_run: bool = False,
) -> dict:
    """Yapılandırmadaki havayollarının kampanyalarını tarar ve geçmişle kıyaslar."""
    camp_cfg = config.get("campaigns", {}) or {}
    if not camp_cfg.get("enabled", True):
        return {
            "campaigns": [],
            "new_count": 0,
            "new_seen_map": {},
            "status_notes": ["Kampanya taraması config.yaml içinde devre dışı bırakılmış."],
            "errors": [],
        }

    lookback_days = int(camp_cfg.get("lookback_days", 7))
    airlines = list(camp_cfg.get("airlines", ["THY", "Pegasus", "AJet"]))
    timeout_seconds = int((config.get("api") or {}).get("request_timeout_seconds", 25))
    seen_campaigns = history.get("seen_campaigns") or {}

    if dry_run:
        return _build_mock_campaigns(seen_campaigns, lookback_days)

    all_items: list[dict] = []
    status_notes: list[str] = []
    errors: list[str] = []

    for airline in airlines:
        source_meta = AIRLINE_SOURCES.get(airline)
        official_url = source_meta["official_url"] if source_meta else ""
        rss_query = (
            source_meta["rss_query"]
            if source_meta
            else f'"{airline}" uçak bileti kampanya'
        )

        items: list[dict] = []
        official_err: str | None = None

        if official_url:
            items, official_err = _scrape_official_page(
                airline=airline,
                official_url=official_url,
                timeout_seconds=timeout_seconds,
            )

        if items:
            status_notes.append(f"{airline}: Resmi sayfadan {len(items)} kampanya bağlantısı bulundu.")
        else:
            fallback_reason = official_err or f"{airline} resmi sayfa tanımlı değil"
            rss_items, rss_err = _fetch_google_news_rss(
                airline=airline,
                query=rss_query,
                lookback_days=lookback_days,
                timeout_seconds=timeout_seconds,
            )
            if rss_err:
                errors.append(f"{fallback_reason} | RSS yedeği başarısız: {rss_err}")
                status_notes.append(
                    f"{airline}: Resmi sayfa ve Google News RSS üzerinden veri alınamadı."
                )
            else:
                status_notes.append(
                    f"{airline}: {fallback_reason} -> Google News RSS yedeğinden {len(rss_items)} kayıt alındı."
                )
                items = rss_items

        all_items.extend(items)

    # history.json ile tekrar kontrolü
    today_iso = datetime.now(timezone.utc).date().isoformat()
    campaigns: list[dict] = []
    new_seen_map: dict[str, dict] = {}
    new_count = 0
    seen_in_run: set[str] = set()

    for item in all_items:
        norm_url = item.get("normalized_url") or _normalize_url(item.get("url", ""))
        if not norm_url or norm_url in seen_in_run:
            continue
        seen_in_run.add(norm_url)

        is_new = norm_url not in seen_campaigns
        if is_new:
            new_count += 1
            new_seen_map[norm_url] = {
                "airline": item["airline"],
                "title": item["title"],
                "first_seen": today_iso,
            }

        campaigns.append({**item, "normalized_url": norm_url, "is_new": is_new})

    # Önce YENİ olanlar, sonra en güncel tarihli olanlar
    campaigns.sort(
        key=lambda c: (not c["is_new"], c.get("published_date", "")),
        reverse=False,
    )
    # Yeni/eski gruplarını kendi içinde yeniden eskiye sırala
    new_items = sorted(
        [c for c in campaigns if c["is_new"]],
        key=lambda c: c.get("published_date", ""),
        reverse=True,
    )
    old_items = sorted(
        [c for c in campaigns if not c["is_new"]],
        key=lambda c: c.get("published_date", ""),
        reverse=True,
    )

    return {
        "campaigns": new_items + old_items,
        "new_count": new_count,
        "new_seen_map": new_seen_map,
        "status_notes": status_notes,
        "errors": errors,
    }
