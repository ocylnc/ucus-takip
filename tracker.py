"""Uçak bileti fiyat takip ana betiği (ucus-takip).

SerpApi google_flights_calendar motoruyla çalıştırma tarihinden itibaren
6 aylık dinamik dönemi tarar; yurt içinde Cuma gidiş -> Pazar dönüş,
yurt dışında 1 haftalık gidiş-dönüş için her şehrin en ucuz 5 tarih
aralığını çıkarır ve kampanya raporuyla birlikte e-posta gönderir.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

import requests
import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

from campaign_watcher import fetch_campaigns
from notifier import build_subject, render_html_report, send_email, should_send_email

SERPAPI_ENDPOINT = "https://serpapi.com/search.json"

TRAVEL_CLASS_MAP = {
    "economy": 1,
    "premium_economy": 2,
    "business": 3,
    "first": 4,
}

WEEKDAY_MAP = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

WEEKDAY_TR_MAP = {
    0: "Pazartesi",
    1: "Salı",
    2: "Çarşamba",
    3: "Perşembe",
    4: "Cuma",
    5: "Cumartesi",
    6: "Pazar",
}


def add_months(base_date: date, months: int) -> date:
    """Ay sonu taşmalarını koruyarak verilen tarihe ay ekler."""
    month_index = base_date.month - 1 + months
    year = base_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(base_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def build_date_chunks(
    range_start: date,
    range_end: date,
    chunk_months: int,
) -> list[tuple[date, date]]:
    """Tarih aralığını calendar_chunk_months boyutunda parçalara böler."""
    if chunk_months <= 0:
        return [(range_start, range_end)]
    chunks: list[tuple[date, date]] = []
    cursor = range_start
    while cursor <= range_end:
        chunk_end = add_months(cursor, chunk_months) - timedelta(days=1)
        if chunk_end > range_end:
            chunk_end = range_end
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def build_report_periods(
    range_start: date,
    range_end: date,
    rolling_months: int,
    period_months: int,
) -> list[dict[str, Any]]:
    """6 aylık aralığı raporlama dönemlerine (ör. İlk 3 Ay / Sonraki 3 Ay) böler."""
    if period_months <= 0 or period_months >= rolling_months:
        return [
            {
                "index": 1,
                "label": f"Tüm Dönem ({rolling_months} Ay)",
                "start": range_start,
                "end": range_end,
            }
        ]
    raw_chunks = build_date_chunks(range_start, range_end, period_months)
    periods: list[dict[str, Any]] = []
    for idx, (p_start, p_end) in enumerate(raw_chunks, start=1):
        if len(raw_chunks) == 2:
            if idx == 1:
                label = f"1. Dönem (İlk {period_months} Ay)"
            else:
                label = f"2. Dönem (Sonraki {period_months} Ay)"
        else:
            label = f"{idx}. Dönem ({period_months} Ay)"
        periods.append(
            {
                "index": idx,
                "label": label,
                "start": p_start,
                "end": p_end,
            }
        )
    return periods


def load_config(config_path: Path) -> dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Geçersiz YAML yapısı: {config_path}")
    return data


def load_history(history_path: Path) -> dict[str, Any]:
    if not history_path.exists():
        return {"last_updated": None, "prices": {}, "seen_campaigns": {}}
    with history_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("last_updated", None)
    data.setdefault("prices", {})
    data.setdefault("seen_campaigns", {})
    return data


def _now_tr() -> datetime:
    """Türkiye saatini (Europe/Istanbul, UTC+3) döndürür."""
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Europe/Istanbul"))
        except Exception:  # pragma: no cover
            pass
    return datetime.now(timezone(timedelta(hours=3)))


def save_history(history_path: Path, history: dict[str, Any]) -> None:
    history["last_updated"] = _now_tr().isoformat(timespec="seconds")
    with history_path.open("w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
        f.write("\n")


def resolve_groups(mode: str, run_weekday: int) -> tuple[list[str], str]:
    """Mod veya haftanın gününe göre taranacak rota gruplarını döndürür."""
    if mode == "auto":
        if run_weekday == 0:
            return ["domestic"], "Yurt İçi (Pazartesi)"
        if run_weekday == 3:
            return ["international"], "Yurt Dışı (Perşembe)"
        return ["domestic", "international"], "Tüm Rotalar"
    if mode == "domestic":
        return ["domestic"], "Yurt İçi"
    if mode == "international":
        return ["international"], "Yurt Dışı"
    return ["domestic", "international"], "Tüm Rotalar"


def format_rule_label(round_trip_days: int, outbound_weekdays: list[str]) -> str:
    if outbound_weekdays:
        day_names = [
            WEEKDAY_TR_MAP[WEEKDAY_MAP[d.lower()]]
            for d in outbound_weekdays
            if d.lower() in WEEKDAY_MAP
        ]
        if day_names:
            first_idx = WEEKDAY_MAP[outbound_weekdays[0].lower()]
            ret_name = WEEKDAY_TR_MAP[(first_idx + round_trip_days) % 7]
            if len(day_names) == 1:
                return f"{day_names[0]} → {ret_name} ({round_trip_days} gün)"
            return f"{'/'.join(day_names)} çıkış ({round_trip_days} gün)"
    if round_trip_days == 7:
        return "1 Hafta gidiş-dönüş (7 gün)"
    return f"{round_trip_days} gün gidiş-dönüş"


def build_google_flights_url(
    origin: str,
    dest: str,
    outbound_date: str,
    return_date: str,
    currency: str,
    hl: str,
) -> str:
    query = f"Flights to {dest} from {origin} on {outbound_date} through {return_date}"
    return (
        "https://www.google.com/travel/flights"
        f"?q={quote_plus(query)}&curr={quote_plus(currency)}&hl={quote_plus(hl)}"
    )


def _generate_mock_calendar(
    origin: str,
    route: dict[str, Any],
    range_start: date,
    range_end: date,
    round_trip_days: int,
    report_periods: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """--dry-run için deterministik 6 aylık takvim verisi ve örnek geçmiş fiyatları üretir."""
    code = route["code"]
    target = int(route.get("target_price_try", 15000))
    seed_int = int(hashlib.md5(f"{origin}-{code}".encode("utf-8")).hexdigest()[:8], 16)

    # En az 1 yurt içi (COV) ve 1 yurt dışı (VIE) rotada her dönemde hedef altı fırsat garantisi
    force_deal = code in {"COV", "VIE"}
    entries: list[dict[str, Any]] = []
    mock_history_prices: dict[str, int] = {}

    cursor = range_start
    day_idx = 0
    while cursor <= range_end:
        ret = cursor + timedelta(days=round_trip_days)
        wave = ((day_idx * 17 + seed_int) % 11) - 5  # -5 .. +5
        seasonal = 0
        if cursor.month in (6, 7, 8):
            seasonal = int(target * 0.14)
        elif cursor.month in (1, 2):
            seasonal = -int(target * 0.06)

        base_price = int(target * 1.24) + wave * int(target * 0.03) + seasonal
        price = max(int(target * 1.02), int(round(base_price / 50.0) * 50))

        entries.append(
            {
                "outbound_date": cursor.isoformat(),
                "return_date": ret.isoformat(),
                "price": price,
                "low_price": wave <= -4,
            }
        )
        cursor += timedelta(days=1)
        day_idx += 1

    outbound_weekdays = [
        WEEKDAY_MAP[d.lower()]
        for d in (route.get("outbound_weekdays") or [])
        if d.lower() in WEEKDAY_MAP
    ]

    periods_to_fill = report_periods or [
        {"index": 1, "label": "Tüm Dönem", "start": range_start, "end": range_end}
    ]
    for period in periods_to_fill:
        p_start = period["start"]
        p_end = period["end"]
        eligible = [
            e
            for e in entries
            if p_start <= date.fromisoformat(e["outbound_date"]) <= p_end
            and (
                not outbound_weekdays
                or date.fromisoformat(e["outbound_date"]).weekday() in outbound_weekdays
            )
        ]
        if force_deal and eligible:
            deal_idx = min(5, len(eligible) - 1)
            eligible[deal_idx]["price"] = int(round((target * 0.90) / 50.0) * 50)

        eligible_sorted = sorted(eligible, key=lambda x: x["price"])
        for idx, item in enumerate(eligible_sorted[:5]):
            key = f"{origin}-{code}_{item['outbound_date']}_{item['return_date']}"
            if idx == 0:
                mock_history_prices[key] = item["price"] + 850  # düştü
            elif idx == 1:
                mock_history_prices[key] = item["price"] - 450  # yükseldi
            elif idx == 2:
                mock_history_prices[key] = item["price"]  # değişmedi

    return entries, mock_history_prices


def _fetch_serpapi_calendar(
    origin: str,
    dest: str,
    chunk_start: date,
    chunk_end: date,
    round_trip_days: int,
    config: dict[str, Any],
    api_key: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """SerpApi google_flights_calendar üzerinden bir tarih parçası çeker."""
    pax = config.get("passengers") or {}
    api_cfg = config.get("api") or {}
    travel_class_str = str(pax.get("travel_class", "economy")).lower()

    params: dict[str, Any] = {
        "engine": "google_flights_calendar",
        "departure_id": origin,
        "arrival_id": dest,
        "type": 1,  # gidiş-dönüş
        "date_range_start": chunk_start.isoformat(),
        "date_range_end": chunk_end.isoformat(),
        "round_trip_days": round_trip_days,
        "adults": int(pax.get("adults", 2)),
        "children": int(pax.get("children", 1)),
        "travel_class": TRAVEL_CLASS_MAP.get(travel_class_str, 1),
        "currency": str(config.get("currency", "TRY")),
        "hl": str(config.get("hl", "tr")),
        "gl": str(config.get("gl", "tr")),
        "api_key": api_key,
    }
    if api_cfg.get("nonstop_only"):
        params["stops"] = 1

    timeout = int(api_cfg.get("request_timeout_seconds", 25))
    try:
        resp = requests.get(SERPAPI_ENDPOINT, params=params, timeout=timeout)
    except requests.RequestException as exc:
        return [], f"SerpApi bağlantı hatası: {type(exc).__name__}"

    if resp.status_code != 200:
        return [], f"SerpApi HTTP {resp.status_code} hatası"

    try:
        payload = resp.json()
    except ValueError:
        return [], "SerpApi geçersiz JSON döndürdü"

    if payload.get("error"):
        return [], f"SerpApi API hatası: {payload['error']}"

    prices = payload.get("prices")
    if not isinstance(prices, list):
        return [], "SerpApi yanıtında fiyat listesi ('prices') bulunamadı"

    return prices, None


def _filter_and_rank_options(
    origin: str,
    route: dict[str, Any],
    raw_entries: list[dict[str, Any]],
    round_trip_days: int,
    top_n: int,
    currency: str,
    hl: str,
    history_prices: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Takvim verisini gün kuralına göre filtreler, tekilleştirir ve en ucuz top_n kaydı seçer."""
    code = route["code"]
    target_price = int(route.get("target_price_try", 0))
    allowed_weekdays = {
        WEEKDAY_MAP[d.lower()]
        for d in (route.get("outbound_weekdays") or [])
        if isinstance(d, str) and d.lower() in WEEKDAY_MAP
    }

    best_by_pair: dict[tuple[str, str], dict[str, Any]] = {}

    for item in raw_entries:
        out_str = str(item.get("outbound_date", "")).strip()
        ret_str = str(item.get("return_date", "")).strip()
        raw_price = item.get("price")

        if not out_str or not ret_str or raw_price is None:
            continue

        try:
            out_dt = date.fromisoformat(out_str)
            ret_dt = date.fromisoformat(ret_str)
            price_val = int(round(float(raw_price)))
        except (ValueError, TypeError):
            continue

        if price_val <= 0:
            continue
        if (ret_dt - out_dt).days != round_trip_days:
            continue
        if allowed_weekdays and out_dt.weekday() not in allowed_weekdays:
            continue

        pair = (out_str, ret_str)
        existing = best_by_pair.get(pair)
        if existing is None or price_val < existing["price_try"]:
            best_by_pair[pair] = {
                "outbound_date": out_str,
                "return_date": ret_str,
                "price_try": price_val,
                "low_price_flag": bool(item.get("low_price")),
            }

    sorted_candidates = sorted(
        best_by_pair.values(),
        key=lambda x: (x["price_try"], x["outbound_date"]),
    )[:top_n]

    options: list[dict[str, Any]] = []
    updated_prices: dict[str, int] = {}

    for cand in sorted_candidates:
        out_str = cand["outbound_date"]
        ret_str = cand["return_date"]
        price_val = cand["price_try"]
        hist_key = f"{origin}-{code}_{out_str}_{ret_str}"
        prev_raw = history_prices.get(hist_key)
        prev_price = int(prev_raw) if isinstance(prev_raw, (int, float)) else None
        diff_try = (price_val - prev_price) if prev_price is not None else None
        updated_prices[hist_key] = price_val

        options.append(
            {
                "origin": origin,
                "code": code,
                "name": route.get("name", code),
                "outbound_date": out_str,
                "return_date": ret_str,
                "price_try": price_val,
                "target_price_try": target_price,
                "prev_price_try": prev_price,
                "diff_try": diff_try,
                "is_deal": target_price > 0 and price_val <= target_price,
                "low_price_flag": cand["low_price_flag"],
                "google_flights_url": build_google_flights_url(
                    origin=origin,
                    dest=code,
                    outbound_date=out_str,
                    return_date=ret_str,
                    currency=currency,
                    hl=hl,
                ),
            }
        )

    return options, updated_prices


def run_tracker(
    config: dict[str, Any],
    history: dict[str, Any],
    mode: str,
    dry_run: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Tüm rota ve kampanya taramasını yürütür ve rapor verisiyle yeni history'yi döndürür."""
    now_tr = _now_tr()
    today = now_tr.date()
    run_timestamp = now_tr.strftime("%d.%m.%Y %H:%M") + " TRT"
    run_date_display = today.strftime("%d.%m.%Y")

    origin = str(config.get("origin", "SAW")).upper()
    currency = str(config.get("currency", "TRY"))
    hl = str(config.get("hl", "tr"))

    search_cfg = config.get("search") or {}
    engine = str(search_cfg.get("engine", "google_flights_calendar"))
    rolling_months = int(search_cfg.get("rolling_months", 6))
    period_months = int(search_cfg.get("period_months", 3))
    min_lead_days = int(search_cfg.get("min_lead_days", 3))
    chunk_months = int(search_cfg.get("calendar_chunk_months", 6))
    top_n = int(search_cfg.get("top_n", 5))

    api_cfg = config.get("api") or {}
    max_searches = int(api_cfg.get("max_searches_per_run", 10))
    api_key = os.getenv("SERPAPI_KEY", "").strip()

    groups, scope_label = resolve_groups(mode, today.weekday())
    range_start = today + timedelta(days=min_lead_days)
    range_end = add_months(range_start, rolling_months) - timedelta(days=1)
    chunks = build_date_chunks(range_start, range_end, chunk_months)
    report_periods = build_report_periods(
        range_start=range_start,
        range_end=range_end,
        rolling_months=rolling_months,
        period_months=period_months,
    )

    routes_cfg = config.get("routes") or {}
    route_results: list[dict[str, Any]] = []
    deals: list[dict[str, Any]] = []
    errors: list[str] = []
    new_prices_map: dict[str, int] = {}

    searches_used = 0
    quota_limit_hit = False

    if not dry_run and not api_key:
        errors.append("SERPAPI_KEY ortam değişkeni tanımlı değil; canlı uçuş araması yapılamadı.")

    for group in groups:
        group_routes = routes_cfg.get(group) or []
        for route in group_routes:
            if not route.get("enabled", True):
                continue

            code = str(route.get("code", "")).upper()
            name = str(route.get("name", code))
            target_price = int(route.get("target_price_try", 0))
            default_days = 2 if group == "domestic" else 7
            round_trip_days = int(route.get("round_trip_days", default_days))
            outbound_weekdays = list(route.get("outbound_weekdays") or [])
            rule_label = format_rule_label(round_trip_days, outbound_weekdays)

            raw_entries: list[dict[str, Any]] = []
            route_error: str | None = None
            route_status = "ok"
            history_prices_for_compare = history.get("prices") or {}

            if dry_run:
                if searches_used >= max_searches:
                    route_status = "quota_exceeded"
                    route_error = (
                        f"Tek çalıştırma kota limiti ({max_searches}) dolduğu için arama atlandı."
                    )
                    quota_limit_hit = True
                else:
                    for _chunk_start, _chunk_end in chunks:
                        if searches_used >= max_searches:
                            quota_limit_hit = True
                            break
                        searches_used += 1
                    mock_entries, mock_hist = _generate_mock_calendar(
                        origin=origin,
                        route=route,
                        range_start=range_start,
                        range_end=range_end,
                        round_trip_days=round_trip_days,
                        report_periods=report_periods,
                    )
                    raw_entries.extend(mock_entries)
                    history_prices_for_compare = {**history_prices_for_compare, **mock_hist}
            else:
                if not api_key:
                    route_status = "error"
                    route_error = "SERPAPI_KEY eksik; veri alınamadı."
                else:
                    for chunk_start, chunk_end in chunks:
                        if searches_used >= max_searches:
                            quota_limit_hit = True
                            if not raw_entries:
                                route_status = "quota_exceeded"
                                route_error = (
                                    f"Tek çalıştırma kota limiti ({max_searches}) dolduğu için arama atlandı."
                                )
                            else:
                                errors.append(
                                    f"{code}: Kota limiti ({max_searches}) nedeniyle {chunk_start} → {chunk_end} parçası atlandı."
                                )
                            break

                        searches_used += 1
                        chunk_prices, err = _fetch_serpapi_calendar(
                            origin=origin,
                            dest=code,
                            chunk_start=chunk_start,
                            chunk_end=chunk_end,
                            round_trip_days=round_trip_days,
                            config=config,
                            api_key=api_key,
                        )
                        if err:
                            errors.append(f"{code} ({chunk_start}→{chunk_end}): {err}")
                            if not raw_entries:
                                route_status = "error"
                                route_error = err
                        else:
                            raw_entries.extend(chunk_prices)

                    # 6 aylık tek sorgu boş dönerse kota elverdikçe otomatik 3'er aylık 2 parça dene
                    is_empty_calendar_err = bool(route_error) and (
                        "hasn't returned any results" in route_error.lower()
                        or "bulunamadı" in route_error.lower()
                    )
                    if (
                        not raw_entries
                        and len(chunks) == 1
                        and chunk_months > 3
                        and route_status == "error"
                        and is_empty_calendar_err
                        and searches_used < max_searches
                    ):
                        initial_err_msg = f"{code} ({chunks[0][0]}→{chunks[0][1]}): {route_error}"
                        fallback_chunks = build_date_chunks(range_start, range_end, 3)
                        fb_errors: list[str] = []
                        for fb_start, fb_end in fallback_chunks:
                            if searches_used >= max_searches:
                                quota_limit_hit = True
                                fb_errors.append(
                                    f"{code}: Kota limiti ({max_searches}) nedeniyle 3 aylık yedek parça ({fb_start}→{fb_end}) atlandı."
                                )
                                break
                            searches_used += 1
                            fb_prices, fb_err = _fetch_serpapi_calendar(
                                origin=origin,
                                dest=code,
                                chunk_start=fb_start,
                                chunk_end=fb_end,
                                round_trip_days=round_trip_days,
                                config=config,
                                api_key=api_key,
                            )
                            if fb_err:
                                fb_errors.append(f"{code} ({fb_start}→{fb_end}): {fb_err}")
                            else:
                                raw_entries.extend(fb_prices)

                        if raw_entries:
                            route_status = "ok"
                            route_error = None
                            if initial_err_msg in errors:
                                errors.remove(initial_err_msg)
                            errors.extend(fb_errors)
                        elif fb_errors:
                            errors.extend(fb_errors)
                            route_error = fb_errors[-1]

            options: list[dict[str, Any]] = []
            period_results: list[dict[str, Any]] = []
            if route_status == "ok" and raw_entries:
                for period in report_periods:
                    p_start: date = period["start"]
                    p_end: date = period["end"]
                    p_label: str = period["label"]
                    period_entries: list[dict[str, Any]] = []
                    for item in raw_entries:
                        out_str = str(item.get("outbound_date", "")).strip()
                        try:
                            out_dt = date.fromisoformat(out_str)
                        except ValueError:
                            continue
                        if p_start <= out_dt <= p_end:
                            period_entries.append(item)

                    p_options, updated_prices = _filter_and_rank_options(
                        origin=origin,
                        route=route,
                        raw_entries=period_entries,
                        round_trip_days=round_trip_days,
                        top_n=top_n,
                        currency=currency,
                        hl=hl,
                        history_prices=history_prices_for_compare,
                    )
                    for opt in p_options:
                        opt["period_label"] = p_label
                    new_prices_map.update(updated_prices)
                    options.extend(p_options)
                    for opt in p_options:
                        if opt["is_deal"]:
                            deals.append(opt)
                    period_results.append(
                        {
                            "index": period["index"],
                            "label": p_label,
                            "start": p_start.isoformat(),
                            "end": p_end.isoformat(),
                            "options": p_options,
                        }
                    )
            elif route_status == "ok" and not raw_entries:
                route_status = "error"
                route_error = "Veri alınamadı / kota veya bağlantı hatası"

            route_results.append(
                {
                    "group": group,
                    "origin": origin,
                    "code": code,
                    "name": name,
                    "target_price_try": target_price,
                    "round_trip_days": round_trip_days,
                    "outbound_weekdays": outbound_weekdays,
                    "rule_label": rule_label,
                    "status": route_status,
                    "error": route_error,
                    "periods": period_results,
                    "options": options,
                }
            )

    # Fırsatları en ucuzdan pahalıya sırala
    deals.sort(key=lambda d: d["price_try"])

    # Kampanya taraması
    camp_result = fetch_campaigns(config=config, history=history, dry_run=dry_run)
    errors.extend(camp_result.get("errors") or [])

    report_data: dict[str, Any] = {
        "dry_run": dry_run,
        "run_timestamp": run_timestamp,
        "run_date_display": run_date_display,
        "scope_label": scope_label,
        "range_start": range_start.isoformat(),
        "range_end": range_end.isoformat(),
        "engine": engine,
        "rolling_months": rolling_months,
        "period_months": period_months,
        "top_n": top_n,
        "searches_used": searches_used,
        "max_searches_per_run": max_searches,
        "quota_limit_hit": quota_limit_hit,
        "route_results": route_results,
        "deals": deals,
        "campaigns": camp_result.get("campaigns") or [],
        "new_campaign_count": camp_result.get("new_count", 0),
        "campaign_status_notes": camp_result.get("status_notes") or [],
        "errors": errors,
    }

    updated_history = {
        "last_updated": history.get("last_updated"),
        "prices": {**(history.get("prices") or {}), **new_prices_map},
        "seen_campaigns": {
            **(history.get("seen_campaigns") or {}),
            **(camp_result.get("new_seen_map") or {}),
        },
    }

    return report_data, updated_history


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Uçak bileti fiyat takip ve kampanya izleme sistemi (ucus-takip)"
    )
    parser.add_argument("--config", default="config.yaml", help="YAML yapılandırma dosyası")
    parser.add_argument("--history", default="history.json", help="Geçmiş veri JSON dosyası")
    parser.add_argument(
        "--mode",
        choices=("auto", "domestic", "international", "all"),
        default="auto",
        help="Tarama kapsamı (auto: Pzt yurt içi, Per yurt dışı, diğer günler tümü)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Mock veriyle test raporu üret (ağ/SMTP çağrısı yapmaz, history.json yazmaz)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="HTML raporu kaydetme yolu (--dry-run modunda varsayılan: sample_report.html)",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Canlı modda SMTP e-posta gönderimini atla",
    )
    return parser.parse_args()


def main() -> int:
    if load_dotenv is not None:
        load_dotenv()

    args = parse_args()
    config_path = Path(args.config)
    history_path = Path(args.history)

    config = load_config(config_path)
    history = load_history(history_path)

    report_data, updated_history = run_tracker(
        config=config,
        history=history,
        mode=args.mode,
        dry_run=args.dry_run,
    )

    subject = build_subject(config, report_data)
    html_body = render_html_report(config, report_data)

    output_path_str = args.output
    if args.dry_run and not output_path_str:
        output_path_str = "sample_report.html"

    if output_path_str:
        out_path = Path(output_path_str)
        out_path.write_text(html_body, encoding="utf-8")
        print(f"HTML rapor kaydedildi: {out_path}")

    print(f"Konu: {subject}")
    print(
        f"Kapsam: {report_data['scope_label']} | "
        f"Dönem: {report_data['range_start']} -> {report_data['range_end']} | "
        f"Kota: {report_data['searches_used']}/{report_data['max_searches_per_run']}"
    )
    for route in report_data["route_results"]:
        if route["status"] == "ok":
            p_summary = ", ".join(
                f"{p['label']}: {len(p['options'])}" for p in (route.get("periods") or [])
            )
            print(
                f"  - {route['code']} ({route['name']}): "
                f"toplam {len(route['options'])} uçuş [{p_summary}] ({route['rule_label']})"
            )
        else:
            print(f"  - {route['code']} ({route['name']}): HATA -> {route['error']}")
    print(
        f"Fırsatlar: {len(report_data['deals'])} | "
        f"Kampanyalar: {len(report_data['campaigns'])} "
        f"(YENİ: {report_data['new_campaign_count']})"
    )

    if args.dry_run:
        print("DRY-RUN modu: E-posta gönderilmedi ve history.json değiştirilmedi.")
        return 0

    save_history(history_path, updated_history)
    print(f"Geçmiş güncellendi: {history_path}")

    if args.no_email:
        print("--no-email verildi; e-posta gönderimi atlandı.")
        return 0

    should_send, reason = should_send_email(
        config=config,
        run_weekday=_now_tr().weekday(),
        has_deals=bool(report_data["deals"]),
        has_new_campaigns=report_data["new_campaign_count"] > 0,
    )
    if not should_send:
        print(f"E-posta atlandı: {reason}")
        return 0

    ok, msg = send_email(subject, html_body)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
