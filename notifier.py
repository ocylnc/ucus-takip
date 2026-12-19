"""HTML e-posta raporu oluşturan ve Gmail SMTP ile gönderen modül."""

from __future__ import annotations

import html
import os
import smtplib
import ssl
import time
from datetime import date, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

TR_WEEKDAYS = ("Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz")
TR_MONTHS = (
    "",
    "Oca",
    "Şub",
    "Mar",
    "Nis",
    "May",
    "Haz",
    "Tem",
    "Ağu",
    "Eyl",
    "Eki",
    "Kas",
    "Ara",
)


def _format_currency(value: int | float | None, currency: str = "TRY") -> str:
    if value is None:
        return "—"
    rounded = int(round(value))
    formatted = f"{rounded:,}".replace(",", ".")
    symbol = "₺" if currency.upper() == "TRY" else currency.upper()
    return f"{formatted} {symbol}"


def _format_tr_date(iso_date: str) -> str:
    """'2027-01-22' -> '22 Oca 2027 Cum' formatına çevirir."""
    try:
        dt = date.fromisoformat(iso_date)
    except ValueError:
        return iso_date
    return f"{dt.day:02d} {TR_MONTHS[dt.month]} {dt.year} {TR_WEEKDAYS[dt.weekday()]}"


def _format_diff_badge(diff_try: int | None, currency: str = "TRY") -> str:
    if diff_try is None:
        return (
            '<span style="display:inline-block;padding:2px 6px;border-radius:4px;'
            'background:#eef2ff;color:#3730a3;font-size:11px;font-weight:600;">İlk kayıt</span>'
        )
    if diff_try < 0:
        return (
            '<span style="display:inline-block;padding:2px 6px;border-radius:4px;'
            'background:#dcfce7;color:#166534;font-size:11px;font-weight:600;">'
            f"↓ {_format_currency(abs(diff_try), currency)}</span>"
        )
    if diff_try > 0:
        return (
            '<span style="display:inline-block;padding:2px 6px;border-radius:4px;'
            'background:#fee2e2;color:#991b1b;font-size:11px;font-weight:600;">'
            f"↑ {_format_currency(diff_try, currency)}</span>"
        )
    return (
        '<span style="display:inline-block;padding:2px 6px;border-radius:4px;'
        'background:#f1f5f9;color:#475569;font-size:11px;font-weight:600;">Değişmedi</span>'
    )


def _airline_badge_style(airline: str) -> tuple[str, str]:
    key = airline.lower()
    if "thy" in key or "turkish" in key:
        return "#fee2e2", "#991b1b"
    if "pegasus" in key:
        return "#fef3c7", "#92400e"
    if "ajet" in key:
        return "#dbeafe", "#1e40af"
    return "#f1f5f9", "#334155"


def should_send_email(
    config: dict,
    run_weekday: int,
    has_deals: bool,
    has_new_campaigns: bool,
) -> tuple[bool, str]:
    """Bildirim kurallarına göre e-posta gönderilip gönderilmeyeceğini belirler."""
    notif = config.get("notifications") or {}
    always_monday = bool(notif.get("always_send_on_monday", True))
    only_on_alert = bool(notif.get("send_email_only_on_alert", False))

    if run_weekday == 0 and always_monday:
        return True, "Pazartesi haftalık özet kuralı gereği gönderilecek."
    if only_on_alert and not (has_deals or has_new_campaigns):
        return (
            False,
            "send_email_only_on_alert=true ve fırsat/yeni kampanya bulunmadı; gönderim atlandı.",
        )
    return True, "Standart rapor gönderim kuralı gereği gönderilecek."


def build_subject(config: dict, report_data: dict) -> str:
    """Konu satırını [FIRSAT] / [YENİ KAMPANYA] etiketleriyle oluşturur."""
    notif = config.get("notifications") or {}
    prefix = str(notif.get("subject_prefix", "Uçuş Takip Raporu")).strip()

    tags: list[str] = []
    if report_data.get("deals"):
        tags.append("[FIRSAT]")
    if report_data.get("new_campaign_count", 0) > 0:
        tags.append("[YENİ KAMPANYA]")

    run_dt = report_data.get("run_date_display") or datetime.now().strftime("%d.%m.%Y")
    scope_label = report_data.get("scope_label", "Tüm Rotalar")

    tag_str = (" ".join(tags) + " ") if tags else ""
    return f"{tag_str}{prefix} | {scope_label} ({run_dt})"


def _render_deals_section(deals: list[dict], currency: str) -> str:
    if not deals:
        return (
            '<div style="padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;'
            'border-radius:10px;color:#475569;font-size:14px;">'
            "Bu taramada hedef fiyatın altında kalan bir uçuş bulunamadı."
            "</div>"
        )

    cards: list[str] = []
    for deal in deals:
        saving = deal["target_price_try"] - deal["price_try"]
        saving_text = (
            f"Hedefin {_format_currency(saving, currency)} altında"
            if saving > 0
            else "Tam hedef fiyatta"
        )
        period_badge = (
            '<span style="display:inline-block;margin-left:6px;padding:1px 6px;'
            'border-radius:4px;background:#bbf7d0;color:#14532d;font-size:10px;font-weight:700;">'
            f"{html.escape(deal['period_label'])}</span>"
            if deal.get("period_label")
            else ""
        )
        cards.append(
            f"""
            <div style="margin-bottom:10px;padding:14px 16px;background:#ecfdf5;border:1px solid #86efac;border-left:4px solid #16a34a;border-radius:10px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
                <tr>
                  <td style="vertical-align:top;">
                    <div style="font-size:15px;font-weight:700;color:#14532d;">
                      {html.escape(deal['origin'])} → {html.escape(deal['code'])} ({html.escape(deal['name'])}){period_badge}
                    </div>
                    <div style="margin-top:4px;font-size:13px;color:#166534;">
                      {_format_tr_date(deal['outbound_date'])} &nbsp;→&nbsp; {_format_tr_date(deal['return_date'])}
                    </div>
                    <div style="margin-top:6px;font-size:12px;color:#15803d;">
                      {html.escape(saving_text)} (Hedef: {_format_currency(deal['target_price_try'], currency)}) &nbsp; {_format_diff_badge(deal.get('diff_try'), currency)}
                    </div>
                  </td>
                  <td style="vertical-align:top;text-align:right;white-space:nowrap;padding-left:12px;">
                    <div style="font-size:19px;font-weight:800;color:#14532d;">
                      {_format_currency(deal['price_try'], currency)}
                    </div>
                    <div style="font-size:11px;color:#166534;margin-bottom:6px;">3 kişi toplam</div>
                    <a href="{html.escape(deal['google_flights_url'])}" target="_blank" style="display:inline-block;padding:6px 10px;background:#16a34a;color:#ffffff;text-decoration:none;border-radius:6px;font-size:12px;font-weight:600;">Uçuşu Gör</a>
                  </td>
                </tr>
              </table>
            </div>
            """
        )
    return "".join(cards)


def _render_routes_section(route_results: list[dict], currency: str, passenger_label: str) -> str:
    if not route_results:
        return (
            '<div style="padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;'
            'border-radius:10px;color:#475569;font-size:14px;">'
            "Bu çalıştırma için aktif rota bulunamadı."
            "</div>"
        )

    blocks: list[str] = []
    for route in route_results:
        header_bg = "#1e293b" if route["group"] == "domestic" else "#0f3d63"
        group_badge = "YURT İÇİ" if route["group"] == "domestic" else "YURT DIŞI"
        header_html = f"""
        <div style="margin-bottom:16px;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;background:#ffffff;">
          <div style="background:{header_bg};color:#ffffff;padding:12px 16px;">
            <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
              <tr>
                <td>
                  <span style="display:inline-block;padding:2px 6px;background:rgba(255,255,255,0.18);border-radius:4px;font-size:10px;font-weight:700;letter-spacing:0.4px;margin-right:6px;">{group_badge}</span>
                  <span style="font-size:15px;font-weight:700;">{html.escape(route['origin'])} → {html.escape(route['code'])} · {html.escape(route['name'])}</span>
                  <div style="margin-top:4px;font-size:12px;color:#cbd5e1;">
                    Kural: {html.escape(route['rule_label'])} &nbsp;|&nbsp; Hedef: {_format_currency(route['target_price_try'], currency)} ({html.escape(passenger_label)})
                  </div>
                </td>
              </tr>
            </table>
          </div>
        """

        if route["status"] != "ok":
            error_detail = html.escape(
                route.get("error") or "Veri alınamadı / kota veya bağlantı hatası"
            )
            body_html = f"""
              <div style="padding:14px 16px;background:#fef2f2;color:#991b1b;font-size:13px;">
                <strong>Veri alınamadı / kota veya bağlantı hatası:</strong> {error_detail}
              </div>
            </div>
            """
            blocks.append(header_html + body_html)
            continue

        periods = route.get("periods") or []
        if not periods:
            periods = [
                {
                    "label": "Tüm Dönem",
                    "start": "",
                    "end": "",
                    "options": route.get("options") or [],
                }
            ]

        period_blocks: list[str] = []
        for period in periods:
            p_label = html.escape(str(period.get("label", "Dönem")))
            p_start = period.get("start", "")
            p_end = period.get("end", "")
            p_range_text = ""
            if p_start and p_end:
                p_range_text = f" · {_format_tr_date(p_start)} – {_format_tr_date(p_end)}"

            sub_header = (
                '<div style="background:#e2e8f0;color:#1e293b;padding:7px 14px;'
                'font-size:12px;font-weight:700;border-top:1px solid #cbd5e1;">'
                f"{p_label}"
                f'<span style="font-weight:500;color:#475569;">{html.escape(p_range_text)}</span>'
                "</div>"
            )

            options = period.get("options") or []
            if not options:
                period_blocks.append(
                    sub_header
                    + '<div style="padding:12px 14px;background:#fffbeb;color:#92400e;font-size:12px;">'
                    "Bu dönemde filtreye uygun tarih aralığı dönmedi."
                    "</div>"
                )
                continue

            rows: list[str] = []
            for idx, opt in enumerate(options, start=1):
                is_deal = bool(opt.get("is_deal"))
                row_bg = "#f0fdf4" if is_deal else ("#ffffff" if idx % 2 == 1 else "#f8fafc")
                deal_tag = (
                    '<span style="display:inline-block;margin-left:6px;padding:1px 5px;'
                    'border-radius:4px;background:#16a34a;color:#ffffff;font-size:10px;font-weight:700;">FIRSAT</span>'
                    if is_deal
                    else ""
                )
                rows.append(
                    f"""
                    <tr style="background:{row_bg};border-top:1px solid #e2e8f0;">
                      <td style="padding:10px 10px 10px 14px;font-size:12px;font-weight:700;color:#64748b;width:24px;">#{idx}</td>
                      <td style="padding:10px 8px;font-size:13px;color:#0f172a;">
                        <div style="font-weight:600;">{_format_tr_date(opt['outbound_date'])} → {_format_tr_date(opt['return_date'])}{deal_tag}</div>
                        <div style="margin-top:3px;font-size:11px;color:#64748b;">{_format_diff_badge(opt.get('diff_try'), currency)}</div>
                      </td>
                      <td style="padding:10px 8px;text-align:right;white-space:nowrap;">
                        <div style="font-size:14px;font-weight:700;color:{'#15803d' if is_deal else '#0f172a'};">{_format_currency(opt['price_try'], currency)}</div>
                        <div style="font-size:10px;color:#64748b;">{html.escape(passenger_label)}</div>
                      </td>
                      <td style="padding:10px 14px 10px 6px;text-align:right;white-space:nowrap;">
                        <a href="{html.escape(opt['google_flights_url'])}" target="_blank" style="display:inline-block;padding:5px 9px;background:#2563eb;color:#ffffff;text-decoration:none;border-radius:6px;font-size:11px;font-weight:600;">Aç</a>
                      </td>
                    </tr>
                    """
                )

            period_blocks.append(
                sub_header
                + '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
                'style="border-collapse:collapse;">'
                "<thead>"
                '<tr style="background:#f1f5f9;color:#475569;font-size:11px;text-align:left;">'
                '<th style="padding:7px 10px 7px 14px;">#</th>'
                '<th style="padding:7px 8px;">Tarih Aralığı &amp; Değişim</th>'
                '<th style="padding:7px 8px;text-align:right;">Toplam</th>'
                '<th style="padding:7px 14px 7px 6px;text-align:right;">Link</th>'
                "</tr>"
                "</thead>"
                "<tbody>"
                + "".join(rows)
                + "</tbody></table>"
            )

        blocks.append(header_html + "".join(period_blocks) + "</div>")

    return "".join(blocks)


def _render_campaigns_section(campaigns: list[dict], lookback_days: int) -> str:
    if not campaigns:
        return (
            '<div style="padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;'
            'border-radius:10px;color:#475569;font-size:14px;">'
            f"Son {lookback_days} gün içinde eşleşen havayolu kampanyası bulunamadı."
            "</div>"
        )

    cards: list[str] = []
    for camp in campaigns:
        bg, fg = _airline_badge_style(camp.get("airline", ""))
        new_badge = (
            '<span style="display:inline-block;margin-left:6px;padding:2px 6px;'
            'border-radius:4px;background:#dc2626;color:#ffffff;font-size:10px;'
            'font-weight:700;">YENİ</span>'
            if camp.get("is_new")
            else '<span style="display:inline-block;margin-left:6px;padding:2px 6px;'
            'border-radius:4px;background:#e2e8f0;color:#475569;font-size:10px;'
            'font-weight:600;">Önceden Görüldü</span>'
        )
        cards.append(
            f"""
            <div style="margin-bottom:10px;padding:12px 14px;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;">
              <div style="margin-bottom:5px;">
                <span style="display:inline-block;padding:2px 7px;border-radius:4px;background:{bg};color:{fg};font-size:11px;font-weight:700;">{html.escape(camp.get('airline', 'Havayolu'))}</span>
                {new_badge}
                <span style="float:right;font-size:11px;color:#64748b;">{html.escape(camp.get('published_date', ''))}</span>
              </div>
              <div style="font-size:13px;font-weight:600;color:#0f172a;line-height:1.4;">
                <a href="{html.escape(camp.get('url', '#'))}" target="_blank" style="color:#0f172a;text-decoration:none;">{html.escape(camp.get('title', ''))}</a>
              </div>
              <div style="margin-top:4px;font-size:11px;color:#64748b;">
                Kaynak: {html.escape(camp.get('source', 'Bilinmiyor'))} &nbsp;·&nbsp;
                <a href="{html.escape(camp.get('url', '#'))}" target="_blank" style="color:#2563eb;text-decoration:none;">Detaya Git →</a>
              </div>
            </div>
            """
        )
    return "".join(cards)


def _render_system_section(report_data: dict) -> str:
    searches_used = report_data.get("searches_used", 0)
    max_searches = report_data.get("max_searches_per_run", 10)
    quota_hit = bool(report_data.get("quota_limit_hit"))
    mode_tag = "DRY-RUN (Örnek/Mock Veri)" if report_data.get("dry_run") else "CANLI ÇALIŞMA"

    quota_warning = ""
    if quota_hit:
        quota_warning = (
            '<div style="margin-top:10px;padding:10px 12px;background:#fef2f2;'
            'border:1px solid #fecaca;border-radius:8px;color:#991b1b;font-size:12px;">'
            "<strong>Kota Freni Devreye Girdi:</strong> Tek çalıştırma arama limiti "
            f"({max_searches}) aşıldığı için kalan aramalar durduruldu."
            "</div>"
        )

    notes_html = ""
    status_notes = report_data.get("campaign_status_notes") or []
    if status_notes:
        items = "".join(
            f'<li style="margin-bottom:4px;">{html.escape(note)}</li>' for note in status_notes
        )
        notes_html = (
            '<div style="margin-top:10px;font-size:12px;color:#334155;">'
            "<strong>Kampanya Tarayıcı Notları:</strong>"
            f'<ul style="margin:6px 0 0 18px;padding:0;">{items}</ul></div>'
        )

    errors_html = ""
    errors = report_data.get("errors") or []
    if errors:
        err_items = "".join(
            f'<li style="margin-bottom:4px;">{html.escape(err)}</li>' for err in errors
        )
        errors_html = (
            '<div style="margin-top:10px;padding:10px 12px;background:#fff7ed;'
            'border:1px solid #fed7aa;border-radius:8px;color:#9a3412;font-size:12px;">'
            "<strong>Hata / Uyarı Kayıtları:</strong>"
            f'<ul style="margin:6px 0 0 18px;padding:0;">{err_items}</ul></div>'
        )

    return f"""
    <div style="padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;font-size:13px;color:#334155;">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
        <tr>
          <td style="padding:3px 0;"><strong>Çalışma Modu:</strong></td>
          <td style="padding:3px 0;text-align:right;">{html.escape(mode_tag)}</td>
        </tr>
        <tr>
          <td style="padding:3px 0;"><strong>Rapor Zamanı:</strong></td>
          <td style="padding:3px 0;text-align:right;">{html.escape(report_data.get('run_timestamp', ''))}</td>
        </tr>
        <tr>
          <td style="padding:3px 0;"><strong>Taranan Dönem (6 Ay):</strong></td>
          <td style="padding:3px 0;text-align:right;">{html.escape(report_data.get('range_start', ''))} → {html.escape(report_data.get('range_end', ''))}</td>
        </tr>
        <tr>
          <td style="padding:3px 0;"><strong>SerpApi Kota Kullanımı:</strong></td>
          <td style="padding:3px 0;text-align:right;"><strong>{searches_used} / {max_searches}</strong> arama</td>
        </tr>
        <tr>
          <td style="padding:3px 0;"><strong>Motor &amp; Dönemleme:</strong></td>
          <td style="padding:3px 0;text-align:right;">{html.escape(report_data.get('engine', 'google_flights_calendar'))} · Her şehir için {report_data.get('period_months', 3)}'er aylık dönemlerde en ucuz {report_data.get('top_n', 5)} uçuş</td>
        </tr>
      </table>
      {quota_warning}
      {notes_html}
      {errors_html}
    </div>
    """


def render_html_report(config: dict, report_data: dict) -> str:
    """Mobilde rahat okunan 4 bölümlü HTML e-posta raporunu oluşturur."""
    currency = str(config.get("currency", "TRY"))
    pax = config.get("passengers") or {}
    adults = int(pax.get("adults", 2))
    children = int(pax.get("children", 1))
    total_pax = adults + children
    passenger_label = f"{total_pax} kişi"
    passenger_detail = f"{adults} yetişkin" + (f" + {children} çocuk" if children else "")

    lookback_days = int((config.get("campaigns") or {}).get("lookback_days", 7))
    deals = report_data.get("deals") or []
    route_results = report_data.get("route_results") or []
    campaigns = report_data.get("campaigns") or []

    dry_run_banner = ""
    if report_data.get("dry_run"):
        dry_run_banner = (
            '<div style="background:#fef3c7;color:#92400e;padding:10px 16px;'
            'font-size:12px;font-weight:600;text-align:center;border-bottom:1px solid #fcd34d;">'
            "DRY-RUN TEST RAPORU — Aşağıdaki fiyatlar ve kampanyalar örnek (mock) veridir."
            "</div>"
        )

    deals_html = _render_deals_section(deals, currency)
    routes_html = _render_routes_section(route_results, currency, passenger_label)
    campaigns_html = _render_campaigns_section(campaigns, lookback_days)
    system_html = _render_system_section(report_data)

    return f"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{html.escape(build_subject(config, report_data))}</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <div style="max-width:680px;margin:0 auto;padding:16px 10px;">
    <div style="background:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px rgba(15,23,42,0.08);border:1px solid #e2e8f0;">
      {dry_run_banner}
      <div style="background:linear-gradient(135deg,#0f172a 0%,#1d4ed8 100%);color:#ffffff;padding:22px 20px;">
        <div style="font-size:11px;text-transform:uppercase;letter-spacing:1px;color:#bfdbfe;font-weight:700;">ucus-takip · Otomatik Fiyat &amp; Kampanya Raporu</div>
        <h1 style="margin:6px 0 4px 0;font-size:21px;line-height:1.25;">{html.escape(report_data.get('scope_label', 'Tüm Rotalar'))} — {html.escape(report_data.get('run_date_display', ''))}</h1>
        <div style="font-size:13px;color:#dbeafe;">
          Çıkış: <strong>{html.escape(str(config.get('origin', 'SAW')))}</strong> &nbsp;|&nbsp;
          Yolcu: <strong>{html.escape(passenger_detail)}</strong> &nbsp;|&nbsp;
          Fırsat: <strong>{len(deals)}</strong> &nbsp;|&nbsp;
          Yeni Kampanya: <strong>{report_data.get('new_campaign_count', 0)}</strong>
        </div>
      </div>

      <div style="padding:20px 18px;">
        <h2 style="margin:0 0 10px 0;font-size:16px;color:#0f172a;border-bottom:2px solid #e2e8f0;padding-bottom:6px;">
          1. Hedef Fiyat Altı Fırsatlar ({len(deals)})
        </h2>
        {deals_html}

        <h2 style="margin:24px 0 10px 0;font-size:16px;color:#0f172a;border-bottom:2px solid #e2e8f0;padding-bottom:6px;">
          2. Günün Rota Tarama Tablosu ({report_data.get('period_months', 3)}'er Aylık Dönemde En Ucuz {report_data.get('top_n', 5)} Uçuş)
        </h2>
        {routes_html}

        <h2 style="margin:24px 0 10px 0;font-size:16px;color:#0f172a;border-bottom:2px solid #e2e8f0;padding-bottom:6px;">
          3. Son {lookback_days} Günde Yakalanan Kampanyalar ({len(campaigns)})
        </h2>
        {campaigns_html}

        <h2 style="margin:24px 0 10px 0;font-size:16px;color:#0f172a;border-bottom:2px solid #e2e8f0;padding-bottom:6px;">
          4. Sistem ve API Kota Durumu
        </h2>
        {system_html}
      </div>

      <div style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:14px 18px;text-align:center;font-size:11px;color:#64748b;">
        Fiyatlar {html.escape(passenger_label)} gidiş-dönüş toplam tutarlarıdır. Takvim API sonuçları anlık müsaitliğe göre değişebilir; satın almadan önce Google Flights üzerinden doğrulayın.
      </div>
    </div>
  </div>
</body>
</html>
"""


def send_email(subject: str, html_body: str) -> tuple[bool, str]:
    """Gmail SMTP üzerinden HTML e-posta gönderir (587 STARTTLS + 465 SSL yedekli)."""
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_APP_PASSWORD", "").strip()
    email_to_raw = os.getenv("EMAIL_TO", "").strip()
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    smtp_port = int(os.getenv("SMTP_PORT", "587").strip() or "587")

    if not smtp_user or not smtp_password or not email_to_raw:
        return (
            False,
            "SMTP_USER, SMTP_APP_PASSWORD veya EMAIL_TO ortam değişkeni eksik.",
        )

    recipients = [addr.strip() for addr in email_to_raw.split(",") if addr.strip()]
    if not recipients:
        return False, "EMAIL_TO içinde geçerli alıcı adresi bulunamadı."

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = smtp_user
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    if smtp_port == 465:
        attempts = [(465, True), (587, False)]
    elif smtp_port == 587:
        attempts = [(587, False), (465, True)]
    else:
        attempts = [(smtp_port, False)]

    context = ssl.create_default_context()
    attempt_errors: list[str] = []

    for idx, (port, use_ssl) in enumerate(attempts):
        try:
            if use_ssl:
                with smtplib.SMTP_SSL(smtp_host, port, context=context, timeout=30) as server:
                    server.login(smtp_user, smtp_password)
                    server.sendmail(smtp_user, recipients, msg.as_string())
            else:
                with smtplib.SMTP(smtp_host, port, timeout=30) as server:
                    server.ehlo()
                    server.starttls(context=context)
                    server.ehlo()
                    server.login(smtp_user, smtp_password)
                    server.sendmail(smtp_user, recipients, msg.as_string())
            return True, f"E-posta BCC olarak gönderildi ({len(recipients)} alıcı, port {port})"
        except smtplib.SMTPAuthenticationError as exc:
            return (
                False,
                f"SMTP kimlik doğrulama hatası (SMTP_USER/SMTP_APP_PASSWORD kontrol edin): {exc}",
            )
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPException, OSError) as exc:
            attempt_errors.append(f"port {port}: {type(exc).__name__}: {exc}")
            if idx < len(attempts) - 1:
                time.sleep(2)

    return False, "SMTP gönderim hatası: " + " | ".join(attempt_errors)
