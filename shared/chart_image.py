"""
Serverseitiges Rendering von Chart-Bildern für Telegram.

Die Karte ist eine komplett eckige, schwarze Fläche mit weißen Kennzahlen und
grüner Chart-Linie. Kein Alpha, keine runden Ecken: Das Bild bleibt bei
Telegram unabhängig von der Kompression identisch.

Das Rendering ist CPU-only (Pillow) und wird über einen LRU-Cache sowie einen
Telegram-file_id-Cache im Bot extrem günstig gehalten.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from typing import Any, Optional, Tuple

from shared.chart_views import ChartViewSeries, load_chart_view, normalize_view
from shared.config import BASE_DIR
from shared.widget_chart import (
    ChartSeries,
    chart_caption,
    format_coins,
    format_eur,
    load_chart_series,
)

IMAGE_WIDTH = 800
IMAGE_HEIGHT = 400
_SUPERSAMPLE = 2
_CACHE_TTL_SECONDS = 600.0
_CACHE_MAX_ENTRIES = 96

# Brand-Palette (TT-INTELLIGENCE Industrial Design System: --surface / --border-subtle / --muted)
_BG = (16, 21, 28)
_TEXT = (244, 248, 252)
_MUTED = (138, 151, 168)
_ACCENT = (63, 185, 80)
_GRID = (28, 35, 45)
_AREA = (22, 46, 32)

# Admin-Panel-Palette (Dashboard/Chart.js) für die zusätzlichen Ansichten.
_PALETTE = (
    (88, 166, 255),
    (63, 185, 80),
    (210, 153, 34),
    (188, 140, 255),
    (247, 120, 186),
    (57, 197, 207),
    (255, 166, 87),
    (255, 123, 114),
    (126, 231, 135),
    (121, 192, 255),
)
_PRIMARY = (88, 166, 255)
_SECONDARY = (63, 185, 80)
_GOLD = (210, 153, 34)
_PURPLE = (188, 140, 255)

_FONT_INTER = os.path.join(BASE_DIR, "static", "fonts", "inter-variable.ttf")
_FONT_MONO = os.path.join(BASE_DIR, "static", "fonts", "jetbrains-mono-variable.ttf")


class ChartImageError(RuntimeError):
    """Rendering nicht möglich (z. B. Pillow/Font fehlt)."""


@dataclass(frozen=True)
class ChartImage:
    png: bytes
    digest: str
    width: int
    height: int
    caption: str
    period: str
    metric: str
    total: float
    peak: float
    points: int
    streamer_id: Optional[int] = None
    streamer_name: str = ""
    group_id: Optional[int] = None
    group_name: str = ""
    view: str = "timeline"
    view_label: str = "VERLAUF"


_image_cache: "OrderedDict[str, Tuple[float, ChartImage]]" = OrderedDict()
_image_cache_lock = threading.Lock()


def clear_chart_image_cache() -> None:
    with _image_cache_lock:
        _image_cache.clear()


@lru_cache(maxsize=24)
def _font(mono: bool, size: int, weight: int):
    try:
        from PIL import ImageFont
    except ImportError as exc:  # pragma: no cover - Pillow ist Pflicht
        raise ChartImageError("Pillow ist nicht installiert.") from exc

    path = _FONT_MONO if mono else _FONT_INTER
    try:
        font = ImageFont.truetype(path, size)
        if weight:
            try:
                # Inter hat die Achsen (opsz, wght), JetBrains Mono nur (wght).
                font.set_variation_by_axes([weight] if mono else [14, weight])
            except Exception:
                pass
        return font
    except Exception as exc:
        raise ChartImageError(f"Font konnte nicht geladen werden: {path}") from exc


def _compact_metric(value: float, metric: str) -> str:
    """Kompakte Wert-Formatierung für Achsen- und Kachel-Labels."""
    val = max(0.0, float(value or 0.0))
    if metric == "coins":
        if val >= 1_000_000:
            return f"{val / 1_000_000:.1f}M"
        if val >= 1_000:
            return f"{val / 1_000:.1f}K"
        return str(int(round(val)))
    if val >= 10_000:
        return f"€{val / 1_000:.1f}K"
    if val >= 100:
        return f"€{val:.0f}"
    if val > 0:
        return f"€{val:.2f}".replace(".", ",")
    return "€0"


def _stamp_text() -> str:
    return datetime.now().strftime("STAND %H:%M")


def _draw_dashed_hline(
    draw: Any,
    x0: float,
    x1: float,
    y: float,
    color: Tuple[int, int, int],
    width: int,
    dash: int = 8,
    gap: int = 6,
) -> None:
    x = x0
    while x < x1:
        end = min(x1, x + dash)
        draw.line([(x, y), (end, y)], fill=color, width=width)
        x += dash + gap


def _render_png(series: Any) -> bytes:
    try:
        from PIL import Image, ImageDraw
    except ImportError as exc:  # pragma: no cover
        raise ChartImageError("Pillow ist nicht installiert.") from exc

    scale = _SUPERSAMPLE
    width, height = IMAGE_WIDTH * scale, IMAGE_HEIGHT * scale
    image = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(image)

    title = series.title_text
    total_text = series.total_text
    peak_text = series.peak_text
    count = len(series.values)
    active = sum(1 for v in series.values if float(v) > 0)
    avg_val = (sum(float(v) for v in series.values) / count) if count else 0.0
    avg_text = (
        f"€ {format_eur(avg_val)}"
        if series.metric == "eur"
        else f"{format_coins(avg_val)} Coins"
    )

    font_title = _font(False, 34, 500)
    font_big = _font(False, 84, 700)
    font_muted = _font(False, 24, 500)
    font_axis = _font(False, 24, 500)
    font_brand = _font(True, 28, 700)
    font_stamp = _font(True, 22, 500)

    pad_x = 32 * scale
    # Grüner Brand-Stripe am linken Rand + Wortmarke + Zeitstempel.
    draw.rectangle((0, 0, 4 * scale, height), fill=_ACCENT)
    draw.text(
        (pad_x, 14 * scale),
        "// TT-INTELLIGENCE",
        font=font_brand,
        fill=_ACCENT,
    )
    draw.text(
        (width - pad_x, 16 * scale),
        _stamp_text(),
        font=font_stamp,
        fill=_MUTED,
        anchor="ra",
    )
    draw.text((pad_x, 46 * scale), title, font=font_title, fill=_MUTED)
    draw.text((pad_x, 68 * scale), total_text, font=font_big, fill=_TEXT)
    is_hourly_view = getattr(series, "view", "timeline") in ("hourly_rate", "hourly_timeline")
    suffix_h = "/h" if is_hourly_view else ""
    info = (
        f"PEAK {peak_text} · Ø {avg_text}{suffix_h} · {active}/{count} AKTIV"
        if count
        else "Keine Daten im Zeitraum."
    )
    draw.text((pad_x, 126 * scale), info, font=font_muted, fill=_MUTED)

    x0, x1 = 96 * scale, width - 32 * scale
    y0, y1 = 168 * scale, 350 * scale

    peak = series.peak or 0.0
    for step in range(3):
        y = y0 + (y1 - y0) * step / 2
        draw.line([(x0, y), (x1, y)], fill=_GRID, width=scale)
        if peak > 0:
            tick_val = peak * (1.0 - step / 2.0)
            draw.text(
                (x0 - 10 * scale, y),
                _compact_metric(tick_val, series.metric),
                font=font_axis,
                fill=_MUTED,
                anchor="rm",
            )

    if count:
        scale_peak = peak or 1.0
        if count > 1 and avg_val > 0 and peak > 0:
            py_avg = y1 - (avg_val / scale_peak) * (y1 - y0)
            _draw_dashed_hline(
                draw, x0, x1, py_avg, _GOLD, max(1, scale), dash=8 * scale, gap=6 * scale
            )
            draw.text(
                (x0 - 10 * scale, py_avg),
                "Ø",
                font=font_stamp,
                fill=_GOLD,
                anchor="rm",
            )

        points = []
        for index, value in enumerate(series.values):
            px = x0 if count == 1 else x0 + (x1 - x0) * index / (count - 1)
            py = y1 - (float(value) / scale_peak) * (y1 - y0)
            points.append((px, py))

        if count > 1:
            draw.polygon(points + [(x1, y1), (x0, y1)], fill=_AREA)
            draw.line(points, fill=_ACCENT, width=3 * scale, joint="curve")

        # Peak-Punkt hervorheben
        if peak > 0:
            peak_idx = max(range(count), key=lambda i: float(series.values[i]))
            px_p, py_p = points[peak_idx]
            dot_p = 4 * scale
            draw.ellipse(
                [px_p - dot_p, py_p - dot_p, px_p + dot_p, py_p + dot_p],
                fill=_GOLD,
            )
            peak_badge = _compact_metric(peak, series.metric)
            badge_w = draw.textlength(peak_badge, font=font_stamp)
            bx = max(x0, min(x1 - badge_w, px_p - badge_w / 2))
            by = max(y0 - 2 * scale, py_p - 24 * scale)
            draw.text((bx, by), peak_badge, font=font_stamp, fill=_GOLD)

        dot_r = 4 * scale
        cx, cy = points[-1]
        draw.ellipse(
            [cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r],
            fill=_ACCENT,
        )

        # Vier Zeitlabels; bei sehr kurzen Serien entsprechend weniger.
        tick_indexes = sorted(
            {
                0,
                round((count - 1) / 3),
                round((count - 1) * 2 / 3),
                count - 1,
            }
        )
        last_right = -1e9
        for index in tick_indexes:
            label = series.labels[index] if index < len(series.labels) else ""
            if not label:
                continue
            # Bei 24h/Today reicht die Uhrzeit; Datum steht im Titel.
            if ":" in label:
                label = label[-5:]
            text_width = draw.textlength(label, font=font_axis)
            px = x0 if count == 1 else x0 + (x1 - x0) * index / (count - 1)
            if index == 0:
                tx = px
            elif index == count - 1:
                tx = px - text_width
            else:
                tx = px - text_width / 2
            if tx < last_right + 8 * scale:
                continue
            draw.text((tx, 366 * scale), label, font=font_axis, fill=_MUTED)
            last_right = tx + text_width

    resample = getattr(Image, "Resampling", Image).LANCZOS
    image = image.resize((IMAGE_WIDTH, IMAGE_HEIGHT), resample)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _shorten_text(value: str, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _draw_view_header(
    draw: Any,
    series: ChartViewSeries,
    fonts: Tuple[Any, Any, Any, Any, Any],
) -> None:
    """Zeichnet Brand-Stripe, Titel, Summe und Infozeile der Zusatz-Charts."""
    brand_font, title_font, big_font, muted_font, _ = fonts
    scale = _SUPERSAMPLE
    width = IMAGE_WIDTH * scale
    height = IMAGE_HEIGHT * scale
    pad_x = 32 * scale
    stamp_font = _font(True, 22, 500)
    draw.rectangle((0, 0, 4 * scale, height), fill=_ACCENT)
    draw.text((pad_x, 14 * scale), "// TT-INTELLIGENCE", font=brand_font, fill=_ACCENT)
    draw.text(
        (width - pad_x, 16 * scale),
        _stamp_text(),
        font=stamp_font,
        fill=_MUTED,
        anchor="ra",
    )
    draw.text((pad_x, 46 * scale), series.title_text, font=title_font, fill=_MUTED)
    draw.text((pad_x, 68 * scale), series.total_text, font=big_font, fill=_TEXT)
    if series.values:
        avg_val = sum(float(v) for v in series.values) / len(series.values)
        avg_text = (
            f"€ {format_eur(avg_val)}"
            if series.metric == "eur"
            else f"{format_coins(avg_val)} Coins"
        )
        is_hourly_view = series.view in ("hourly_rate", "hourly_timeline")
        suffix_h = "/h" if is_hourly_view else ""
        rate_part = ""
        if not is_hourly_view and getattr(series, "hourly_rate", 0.0) > 0:
            r_val = float(series.hourly_rate)
            rate_str = (
                f"€ {format_eur(r_val)}/h"
                if series.metric == "eur"
                else f"{format_coins(r_val)}/h"
            )
            rate_part = f" · {rate_str}"
        if series.view == "timeofday" and 0 <= series.highlight < len(series.labels):
            peak_lbl = series.labels[series.highlight]
            info = f"PEAK {peak_lbl} ({series.peak_text}) · Ø {avg_text}/H{rate_part}"
        elif series.subtitle:
            info = f"{series.subtitle} · PEAK {series.peak_text} · Ø {avg_text}{suffix_h}{rate_part}"
        else:
            info = f"PEAK {series.peak_text} · Ø {avg_text}{suffix_h}{rate_part}"
    else:
        info = "Keine Daten im Zeitraum."
    draw.text((pad_x, 126 * scale), info, font=muted_font, fill=_MUTED)
    draw.line([(pad_x, 152 * scale), (width - pad_x, 152 * scale)], fill=_GRID, width=scale)


def _render_hbar_png(series: ChartViewSeries) -> bytes:
    from PIL import Image, ImageDraw

    scale = _SUPERSAMPLE
    width, height = IMAGE_WIDTH * scale, IMAGE_HEIGHT * scale
    image = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(image)

    font_brand = _font(True, 28, 700)
    font_title = _font(False, 34, 500)
    font_big = _font(False, 84, 700)
    font_muted = _font(False, 24, 500)
    font_axis = _font(False, 24, 500)
    font_rank = _font(True, 20, 700)
    font_value = _font(True, 22, 500)

    _draw_view_header(
        draw, series, (font_brand, font_title, font_big, font_muted, font_axis)
    )

    if not series.values:
        resample = getattr(Image, "Resampling", Image).LANCZOS
        image = image.resize((IMAGE_WIDTH, IMAGE_HEIGHT), resample)
        buffer = BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()

    x0 = 248 * scale
    x1 = width - 32 * scale
    y0, y1 = 170 * scale, 356 * scale
    row_h = (y1 - y0) / len(series.values)
    bar_h = min(row_h * 0.5, 18 * scale)
    value_reserve = 260 * scale
    bar_max = max(x1 - x0 - value_reserve, 20 * scale)
    peak = series.peak or 1.0
    total_val = series.total if series.total > 0 else sum(series.values)
    color = _PRIMARY if series.view == "streamers" else _SECONDARY

    for index, label in enumerate(series.labels):
        cy = y0 + row_h * (index + 0.5)
        rank_color = _GOLD if index < 3 else _MUTED
        draw.text(
            (32 * scale, cy),
            f"#{index + 1}",
            font=font_rank,
            fill=rank_color,
            anchor="lm",
        )
        draw.text(
            (x0 - 12 * scale, cy),
            _shorten_text(label, 16),
            font=font_axis,
            fill=_MUTED,
            anchor="rm",
        )
        value = float(series.values[index])
        bar_w = max(2 * scale, (value / peak) * bar_max)
        draw.rectangle(
            (x0, cy - bar_h / 2, x0 + bar_w, cy + bar_h / 2),
            fill=color,
        )
        pct = (value / total_val * 100.0) if total_val > 0 else 0.0
        value_text = (
            f"€ {format_eur(value)}" if series.metric == "eur" else format_coins(value)
        )
        if series.view == "hourly_rate":
            value_text = f"{value_text}/h"
        sec_text = ""
        if index < len(series.secondary) and float(series.secondary[index] or 0.0) > 0:
            sec_val = float(series.secondary[index])
            sec_metric = "coins" if series.metric == "eur" else "eur"
            sec_unit = "/h" if series.view == "hourly_rate" else ""
            sec_text = f" · {_compact_metric(sec_val, sec_metric)}{sec_unit}"
        full_val = (
            f"{value_text}{sec_text}"
            if series.view == "hourly_rate"
            else f"{value_text} ({pct:.0f}%){sec_text}"
        )
        draw.text(
            (x1, cy),
            full_val,
            font=font_value,
            fill=_TEXT,
            anchor="rm",
        )

    resample = getattr(Image, "Resampling", Image).LANCZOS
    image = image.resize((IMAGE_WIDTH, IMAGE_HEIGHT), resample)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _render_vbar_png(series: ChartViewSeries) -> bytes:
    from PIL import Image, ImageDraw

    scale = _SUPERSAMPLE
    width, height = IMAGE_WIDTH * scale, IMAGE_HEIGHT * scale
    image = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(image)

    font_brand = _font(True, 28, 700)
    font_title = _font(False, 34, 500)
    font_big = _font(False, 84, 700)
    font_muted = _font(False, 24, 500)
    font_axis = _font(False, 22, 500)
    font_stamp = _font(True, 20, 500)

    _draw_view_header(
        draw, series, (font_brand, font_title, font_big, font_muted, font_axis)
    )

    x0, x1 = 96 * scale, width - 32 * scale
    y0, y1 = 172 * scale, 348 * scale
    peak = series.peak or 0.0
    for step in range(3):
        y = y0 + (y1 - y0) * step / 2
        draw.line([(x0, y), (x1, y)], fill=_GRID, width=scale)
        if peak > 0:
            tick_val = peak * (1.0 - step / 2.0)
            draw.text(
                (x0 - 10 * scale, y),
                _compact_metric(tick_val, series.metric),
                font=font_axis,
                fill=_MUTED,
                anchor="rm",
            )

    count = len(series.values)
    if count:
        scale_peak = peak or 1.0
        avg_val = sum(float(v) for v in series.values) / count
        if avg_val > 0 and peak > 0:
            py_avg = y1 - (avg_val / scale_peak) * (y1 - y0)
            _draw_dashed_hline(
                draw, x0, x1, py_avg, _GOLD, max(1, scale), dash=8 * scale, gap=6 * scale
            )

        slot = (x1 - x0) / count
        bar_w = slot * 0.62
        for index, value in enumerate(series.values):
            bar_h = (float(value) / scale_peak) * (y1 - y0)
            bx = x0 + slot * index + (slot - bar_w) / 2
            is_hi = index == series.highlight
            color = _GOLD if is_hi else _PURPLE
            draw.rectangle(
                (bx, y1 - bar_h, bx + bar_w, y1),
                fill=color,
            )
            if is_hi and float(value) > 0:
                hi_label = _compact_metric(float(value), series.metric)
                hi_w = draw.textlength(hi_label, font=font_stamp)
                hx = max(x0, min(x1 - hi_w, bx + bar_w / 2 - hi_w / 2))
                hy = max(y0 - 2 * scale, y1 - bar_h - 22 * scale)
                draw.text((hx, hy), hi_label, font=font_stamp, fill=_GOLD)

        last_right = -1e9
        step = max(1, count // 8)
        for index in list(range(0, count, step)) + [count - 1]:
            label = series.labels[index] if index < len(series.labels) else ""
            if not label:
                continue
            text_width = draw.textlength(label, font=font_axis)
            px = x0 + slot * (index + 0.5)
            tx = px - text_width / 2
            if tx < last_right + 8 * scale:
                continue
            draw.text((tx, 366 * scale), label, font=font_axis, fill=_MUTED)
            last_right = tx + text_width

    resample = getattr(Image, "Resampling", Image).LANCZOS
    image = image.resize((IMAGE_WIDTH, IMAGE_HEIGHT), resample)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _render_donut_png(series: ChartViewSeries) -> bytes:
    from PIL import Image, ImageDraw

    scale = _SUPERSAMPLE
    width, height = IMAGE_WIDTH * scale, IMAGE_HEIGHT * scale
    image = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(image)

    font_brand = _font(True, 28, 700)
    font_title = _font(False, 34, 500)
    font_big = _font(False, 84, 700)
    font_muted = _font(False, 24, 500)
    font_legend = _font(False, 22, 500)
    font_pct = _font(True, 20, 500)
    font_center = _font(True, 24, 700)
    font_center_sub = _font(True, 16, 500)

    _draw_view_header(
        draw, series, (font_brand, font_title, font_big, font_muted, font_legend)
    )

    total = sum(series.values)
    cx, cy = 200 * scale, 266 * scale
    radius = 86 * scale
    bbox = (cx - radius, cy - radius, cx + radius, cy + radius)

    if total > 0:
        start = -90.0
        for index, value in enumerate(series.values):
            extent = 360.0 * float(value) / total
            color = _PALETTE[index % len(_PALETTE)]
            draw.pieslice(bbox, start, start + extent, fill=color)
            start += extent
        inner = int(radius * 0.58)
        draw.ellipse((cx - inner, cy - inner, cx + inner, cy + inner), fill=_BG)
        center_val = _compact_metric(total, series.metric)
        draw.text((cx, cy - 8 * scale), center_val, font=font_center, fill=_TEXT, anchor="mm")
        draw.text((cx, cy + 14 * scale), "TOP SUMME", font=font_center_sub, fill=_MUTED, anchor="mm")

    lx = 348 * scale
    ly0, ly1 = 174 * scale, 354 * scale
    count = len(series.values)
    if count:
        row_h = (ly1 - ly0) / count
        for index, label in enumerate(series.labels):
            value = float(series.values[index])
            pct = (value / total * 100.0) if total > 0 else 0.0
            color = _PALETTE[index % len(_PALETTE)]
            cy_row = ly0 + row_h * (index + 0.5)
            box = 13 * scale
            draw.rectangle(
                (lx, cy_row - box / 2, lx + box, cy_row + box / 2),
                fill=color,
            )
            draw.text(
                (lx + 22 * scale, cy_row),
                _shorten_text(label, 16),
                font=font_legend,
                fill=_MUTED,
                anchor="lm",
            )
            val_compact = _compact_metric(value, series.metric)
            draw.text(
                (width - 32 * scale, cy_row),
                f"{val_compact} · {pct:.0f}%",
                font=font_pct,
                fill=_TEXT,
                anchor="rm",
            )

    resample = getattr(Image, "Resampling", Image).LANCZOS
    image = image.resize((IMAGE_WIDTH, IMAGE_HEIGHT), resample)
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _render_view_png(series: ChartViewSeries) -> bytes:
    if series.kind == "line":
        return _render_png(series)
    if series.kind == "vbar":
        return _render_vbar_png(series)
    if series.kind == "donut":
        return _render_donut_png(series)
    return _render_hbar_png(series)


def _view_fingerprint(series: ChartViewSeries) -> str:
    payload = json.dumps(
        [
            series.view,
            series.period,
            series.metric,
            series.streamer_id or 0,
            series.group_id or 0,
            series.group_name,
            series.labels,
            series.values,
            round(series.total, 4),
            round(series.peak, 4),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fingerprint(series: ChartSeries) -> str:
    payload = json.dumps(
        [
            series.period,
            series.metric,
            series.streamer_id or 0,
            series.group_id or 0,
            series.group_name,
            series.values,
            round(series.total, 4),
            round(series.peak, 4),
        ],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_chart_image(
    period: str = "24h",
    metric: str = "eur",
    streamer_id: Optional[int] = None,
    streamer_name: str = "",
    force_refresh: bool = False,
    view: str = "timeline",
    group_id: Optional[int] = None,
    group_name: str = "",
) -> ChartImage:
    """
    Liefert ein gecachtes PNG für die Chart-Daten.

    Der Daten-Cache liegt in ``get_chart_timeline`` (Zeitverlauf) bzw.
    ``get_analytics_data`` (Zusatz-Ansichten); hier wird zusätzlich das fertige
    PNG per Inhalts-Fingerprint gecacht. Bei unveränderten Daten kostet ein
    weiterer Aufruf praktisch nichts.
    """
    norm_view = normalize_view(view)
    if norm_view != "timeline":
        return _build_chart_view_image(
            norm_view,
            period,
            metric,
            streamer_id,
            streamer_name,
            force_refresh,
            group_id,
            group_name,
        )

    series = load_chart_series(
        period,
        metric,
        streamer_id,
        streamer_name,
        force_refresh,
        group_id,
        group_name,
    )
    key = _fingerprint(series)
    now = time.monotonic()

    with _image_cache_lock:
        cached = _image_cache.get(key)
        if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
            _image_cache.move_to_end(key)
            return cached[1]

        png = _render_png(series)
        image = ChartImage(
            png=png,
            digest=hashlib.sha256(png).hexdigest(),
            width=IMAGE_WIDTH,
            height=IMAGE_HEIGHT,
            caption=chart_caption(series),
            period=series.period,
            metric=series.metric,
            total=series.total,
            peak=series.peak,
            points=len(series.values),
            streamer_id=series.streamer_id,
            streamer_name=series.streamer_name,
            group_id=series.group_id,
            group_name=series.group_name,
        )
        _image_cache[key] = (now, image)
        while len(_image_cache) > _CACHE_MAX_ENTRIES:
            _image_cache.popitem(last=False)
        return image


def _build_chart_view_image(
    view: str,
    period: str,
    metric: str,
    streamer_id: Optional[int],
    streamer_name: str,
    force_refresh: bool,
    group_id: Optional[int] = None,
    group_name: str = "",
) -> ChartImage:
    """Rendert und cached die zusätzlichen Admin-Panel-Ansichten als PNG."""
    series = load_chart_view(
        view,
        period,
        metric,
        streamer_id,
        streamer_name,
        force_refresh,
        group_id,
        group_name,
    )
    key = _view_fingerprint(series)
    now = time.monotonic()

    with _image_cache_lock:
        cached = _image_cache.get(key)
        if cached and (now - cached[0]) < _CACHE_TTL_SECONDS:
            _image_cache.move_to_end(key)
            return cached[1]

        png = _render_view_png(series)
        image = ChartImage(
            png=png,
            digest=hashlib.sha256(png).hexdigest(),
            width=IMAGE_WIDTH,
            height=IMAGE_HEIGHT,
            caption=series.caption,
            period=series.period,
            metric=series.metric,
            total=series.total,
            peak=series.peak,
            points=len(series.values),
            streamer_id=series.streamer_id,
            streamer_name=series.streamer_name,
            group_id=series.group_id,
            group_name=series.group_name,
            view=series.view,
            view_label=series.view_label,
        )
        _image_cache[key] = (now, image)
        while len(_image_cache) > _CACHE_MAX_ENTRIES:
            _image_cache.popitem(last=False)
        return image
