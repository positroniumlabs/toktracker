import asyncio
import html
import json
import logging
import os
import shlex
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any, Deque, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote

import httpx
from telegram.request import HTTPXRequest

try:
    from telegram import (
        BotCommand,
        BotCommandScopeAllGroupChats,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeDefault,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        InputMediaPhoto,
        Update,
    )
    from telegram.constants import ChatType, ParseMode
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        filters,
    )
    PTB_AVAILABLE = True
except ImportError:
    PTB_AVAILABLE = False
    Update = Any  # type: ignore
    ContextTypes = Any  # type: ignore
    InlineKeyboardButton = Any  # type: ignore
    InlineKeyboardMarkup = Any  # type: ignore
    InputMediaPhoto = Any  # type: ignore

from config import BASE_DIR, config
from database import (
    add_streamer_alert,
    build_streamer_bot_report,
    check_telegram_user_access,
    enqueue_live_alert_deliveries,
    get_active_stream_session,
    get_all_streamers_summary,
    get_dashboard_overview,
    get_db,
    get_donor_details,
    get_donor_radar_data,
    get_group_streamer_ids,
    get_live_streamers,
    get_network_loyalty_and_overlap,
    get_previous_stream_session,
    get_recent_whale_gifts,
    get_settings,
    get_streamer_by_id_or_username,
    get_streamer_group,
    get_telegram_access_mode,
    get_telegram_user_by_identifier,
    list_pending_live_alert_deliveries,
    list_streamer_alert_subscriptions,
    list_streamer_groups,
    list_streamers_for_picker,
    list_telegram_users,
    mark_live_alert_delivery_failed,
    mark_live_alert_delivery_sent,
    mark_live_alert_delivery_skipped,
    mark_streamer_alert_notified,
    remove_streamer_alert,
    resolve_streamer_group,
    save_donor_crm,
    set_telegram_access_mode,
    toggle_donor_vip,
    upsert_streamer,
    upsert_telegram_user_permission,
    verify_telegram_identity,
)
from shared import bot_format as bf
from shared.access_policy import AccessPolicyError, assert_can_change_account
from shared.bot_format import BRAND as BOT_BRAND
from shared.bus import get_bus
from shared.chart_collage import (
    STREAMER_CARDS_VIEW,
    CollageError,
    CollageRequest,
    CollageTile,
    build_chart_collage,
    infer_grid,
    parse_collage_args,
)
from shared.chart_image import build_chart_image
from shared.chart_views import (
    CHART_VIEWS,
    is_view_alias,
    normalize_view,
)
from shared.chart_views import (
    VIEW_LABELS as CHART_VIEW_LABELS,
)
from shared.collage_sql import parse_collage_sql
from shared.contracts import CHANNEL_LIVE_STATUS, PREFIX_ALERT_STREAMS
from shared.monitor_client import monitor_client as monitor_manager
from shared.permissions import (
    PERM_BOT_ANALYTICS_VIEW,
    PERM_BOT_COLLAGE_RENDER,
    PERM_BOT_CRM_EDIT,
    PERM_BOT_PUBLIC_VIEW,
    PERM_BOT_RADAR_VIEW,
    PERM_BOT_SETTINGS_MANAGE,
    PERM_BOT_STREAMERS_MANAGE,
    PERM_BOT_STREAMURL_VIEW,
    PERM_BOT_SYSTEM_VIEW,
    PERM_BOT_USERS_MANAGE,
    ROLE_USER,
    normalize_role,
    permissions_for,
    role_label,
)
from shared.revenue import round_half_up
from shared.stream_links import sign_stream_token
from shared.streamer_grid import build_streamer_grid
from shared.widget_chart import build_chart_widget, format_coins, format_eur
from tiktok_service import fetch_live_stream_urls, fetch_tiktok_user_info

PICTURES_DIR = os.path.join(BASE_DIR, "pictures")
WELCOME_BANNER_PATH = os.path.join(PICTURES_DIR, "welcome_banner.jpg")
DAILY_REPORT_BANNER_PATH = os.path.join(PICTURES_DIR, "daily_report_banner.jpg")
BOT_AVATAR_PATH = os.path.join(PICTURES_DIR, "bot_avatar.jpg")

# Text-Befehle, die der Gruppen-Handler (Mention/Reply ohne Slash) ausführt.
# Alles andere wird bei einer Reply auf den Bot still ignoriert.
GROUP_TEXT_COMMANDS = frozenset(
    {
        "help",
        "start",
        "report",
        "bericht",
        "overview",
        "dashboard",
        "finanzen",
        "chart",
        "charts",
        "graph",
        "diagramm",
        "collage",
        "kollage",
        "collagen",
        "kollagen",
        "bildcollage",
        "bilderkollage",
        "mosaik",
        "radar",
        "whales_radar",
        "whales",
        "whale_alerts",
        "alerts",
        "donor",
        "dossier",
        "spender",
        "vip",
        "vips",
        "loyalty",
        "switchers",
        "frontenwechsler",
        "streamers",
        "channels",
        "liste",
        "gifts",
        "geschenke",
        "ticker",
        "streamer",
        "stats",
        "info",
        "status",
        "worker",
        "workers",
        "id",
        "whoami",
        "allow",
        "revoke",
        "users",
        "mode",
    }
)

logger = logging.getLogger("telegram_service")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("[%(asctime)s] [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def _target_telegram_id(
    ident: Optional[str],
    tg_id_override: Optional[int],
    target_row: Optional[Dict[str, Any]],
) -> Optional[int]:
    """Ermittelt die Telegram-ID des Zielkontos fuer den Selbstschutz der Access-Policy."""
    if target_row is not None and target_row.get("telegram_id") is not None:
        try:
            return int(target_row["telegram_id"])
        except (TypeError, ValueError):
            pass
    if tg_id_override is not None:
        return int(tg_id_override)
    clean = str(ident or "").strip().lstrip("@")
    if clean.lstrip("-").isdigit():
        return int(clean)
    return None


def generate_full_report_data(
    hours: int = 24,
    only_active: bool = False,
    group_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Erzeugt den vollständigen Bericht für alle Streamer (wird sowohl von der FastAPI-Route
    als auch vom Telegram-Bot für den 24h-Job genutzt).

    Mit ``group_id`` wird der Bericht auf die Mitglieder einer Streamer-Gruppe
    eingeschränkt.
    """
    cfg = get_settings()
    now = datetime.now()
    cutoff = (now - timedelta(hours=hours)).isoformat(timespec="seconds")

    with get_db() as conn:
        rows = conn.execute("SELECT * FROM streamers ORDER BY username ASC").fetchall()
    if group_id:
        allowed = set(get_group_streamer_ids(int(group_id)))
        rows = [r for r in rows if int(r["id"]) in allowed]
    group = get_streamer_group(int(group_id)) if group_id else None

    cards: List[Dict[str, Any]] = []
    for r in rows:
        s_dict = dict(r)
        uname = s_dict["username"]
        is_tracking = monitor_manager.is_tracking(uname)
        diag = monitor_manager.get_worker_diagnostics(uname)
        worker_state = (
            diag["state"]
            if diag
            else ("live" if s_dict.get("is_live") else "stopped")
        )
        card = build_streamer_bot_report(
            streamer_row=s_dict,
            hours=hours,
            is_tracking_active=is_tracking,
            worker_state=worker_state,
        )
        if only_active and card["period_coins"] == 0 and not card["is_live"]:
            continue
        cards.append(card)

    cards.sort(key=lambda c: (c["period_coins"], c["alltime_coins"]), reverse=True)

    total_period_coins = sum(c["period_coins"] for c in cards)
    total_period_usd_net = round_half_up(sum(c["period_usd_net"] for c in cards), 2)
    total_period_eur_net = round_half_up(sum(c["period_eur_net"] for c in cards), 2)
    total_period_usd_gross = round_half_up(sum(c["period_usd_gross"] for c in cards), 2)
    total_period_eur_gross = round_half_up(sum(c["period_eur_gross"] for c in cards), 2)
    total_gifts_sent = sum(c["period_gifts_sent"] for c in cards)
    live_now = sum(1 for c in cards if c["is_live"])

    group_label = f" – Gruppe {group['name']}" if group else ""
    md_lines = [
        f"*{BOT_BRAND} – Streamer Einnahmen-Report ({hours}h){group_label}*",
        f"Stand: `{now.strftime('%d.%m.%Y %H:%M')}`",
        f"Gesamt Netto ({hours}h): `{total_period_eur_net:,.2f} €` (`${total_period_usd_net:,.2f}`)",
        f"Gesamt Coins ({hours}h): `{total_period_coins:,}` ({total_gifts_sent:,} Gifts)",
        f"Streamer: {len(cards)} überwacht ({live_now} aktuell LIVE)",
        "────────────────────────",
    ]
    html_lines = [
        bf.header(bf.SEC_STATS, f"📋 REPORT / {hours}H")
        + (f"\nGRUPPE · {html.escape(str(group['name']))}" if group else ""),
        bf.kv_table(
            [
                ("STAND", now.strftime("%d.%m.%Y %H:%M")),
                ("NETTO", f"€ {total_period_eur_net:,.2f}"),
                ("USD", f"$ {total_period_usd_net:,.2f}"),
                ("COINS", f"{total_period_coins:,}"),
                ("GIFTS", f"{total_gifts_sent:,}"),
                ("STREAMER", f"{len(cards)} · {live_now} LIVE"),
            ]
        ),
        bf.rule(),
    ]

    for idx, c in enumerate(cards, start=1):
        status_dot = "🟢" if c["is_live"] else "⚪"
        top_g = (
            f"{c['top_gifts'][0]['gift_name']} ({c['top_gifts'][0]['total_coins']:,})"
            if c["top_gifts"]
            else "-"
        )
        top_u = (
            f"@{c['top_gifters'][0]['sender_username']} ({c['top_gifters'][0]['total_coins']:,})"
            if c["top_gifters"]
            else "-"
        )

        md_lines.append(
            f"*{idx:02d}  {c['display_name']}* (@{c['username']}) {status_dot}\n"
            f"   • {hours}h Netto: *{c['period_eur_net']:,.2f} €* (`${c['period_usd_net']:,.2f}`) | `{c['period_coins']:,}` Coins\n"
            f"   • Top Gift: {top_g} | Top Gifter: {top_u}\n"
            f"   • All-Time: {c['alltime_eur_net']:,.2f} € ({c['alltime_coins']:,} Coins)"
        )
        html_lines.append(
            f"<b>{idx:02d}  {html.escape(str(c['display_name']))}</b> {bf.handle(c['username'])} {status_dot}\n"
            f"▪ {hours}H: <b>{c['period_eur_net']:,.2f} €</b> (<code>${c['period_usd_net']:,.2f}</code>) · <code>{c['period_coins']:,}</code> Coins\n"
            f"▪ TOP: {html.escape(top_g)} · {html.escape(top_u)}\n"
            f"▪ ALL: {c['alltime_eur_net']:,.2f} € · {c['alltime_coins']:,} Coins"
        )

    html_lines.append(bf.footer(now))

    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "period_hours": hours,
        "group_id": group_id,
        "group_name": group["name"] if group else "",
        "cutoff_timestamp": cutoff,
        "currency_primary": cfg["currency_primary"],
        "totals": {
            "streamers_count": len(cards),
            "live_count": live_now,
            "period_coins": total_period_coins,
            "period_gifts_sent": total_gifts_sent,
            "period_usd_net": total_period_usd_net,
            "period_eur_net": total_period_eur_net,
            "period_usd_gross": total_period_usd_gross,
            "period_eur_gross": total_period_eur_gross,
        },
        "streamers": cards,
        "telegram_markdown": "\n\n".join(md_lines),
        "telegram_html": "\n\n".join(html_lines),
    }


class TelegramBotService:
    """
    Vollständig entkoppelter Telegram-Bot-Service auf Basis des offiziellen
    `python-telegram-bot` (v22+) SDKs inkl. `JobQueue` für den automatischen 24h-Bericht,
    Gruppen-Support (`/befehl@BotName` & `@BotName befehl`) sowie mehrstufiger
    Zugriffskontrolle (`whitelist` per `[@]username` oder `id` vs. `public`).
    """

    def __init__(self) -> None:
        self._app: Optional[Any] = None
        self._state: str = "disabled"
        self._last_error: str = ""
        self._bot_username: str = ""
        self._bot_username_raw: str = ""
        self._started_at: Optional[str] = None
        self._last_report_sent_at: Optional[str] = None
        self._last_disk_alert_time: float = 0.0
        self._disk_alert_active: bool = False
        self._logs: Deque[Dict[str, str]] = deque(maxlen=40)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._live_alert_subscribed: bool = False
        self._live_alert_lock: Optional[asyncio.Lock] = None
        self._chart_file_ids: "OrderedDict[str, str]" = OrderedDict()
        self._collage_lock: Optional[asyncio.Lock] = None
        self._collage_last_run: Dict[int, float] = {}

    def _log(self, level: str, msg: str) -> None:
        ts = datetime.now().isoformat(timespec="seconds")
        self._logs.appendleft({"timestamp": ts, "level": level, "message": msg})
        if level == "ERROR":
            logger.error("%s", msg)
        else:
            logger.info("%s", msg)

    def get_diagnostics(self) -> Dict[str, Any]:
        try:
            mode = get_telegram_access_mode()
            users = list_telegram_users()
            allowed_count = sum(1 for u in users if int(u.get("is_allowed", 0)) == 1)
            pending_count = sum(1 for u in users if int(u.get("is_allowed", 0)) == 0)
        except Exception:
            mode = config.telegram_access_mode
            allowed_count = 0
            pending_count = 0

        return {
            "sdk_available": PTB_AVAILABLE,
            "state": self._state,
            "bot_username": self._bot_username,
            "has_token": bool(config.telegram_bot_token),
            "default_chat_id": config.telegram_chat_id,
            "access_mode": mode,
            "group_support": True,
            "allowed_users_count": allowed_count,
            "pending_users_count": pending_count,
            "started_at": self._started_at,
            "last_report_sent_at": self._last_report_sent_at,
            "last_error": self._last_error,
            "pictures": {
                "welcome_banner": os.path.exists(WELCOME_BANNER_PATH),
                "daily_report_banner": os.path.exists(DAILY_REPORT_BANNER_PATH),
                "bot_avatar": os.path.exists(BOT_AVATAR_PATH),
            },
            "logs": list(self._logs)[:15],
        }

    async def start(self) -> None:
        if not PTB_AVAILABLE:
            self._state = "disabled"
            self._log("INFO", "python-telegram-bot SDK nicht installiert – Bot deaktiviert.")
            return

        token = (config.telegram_bot_token or "").strip()
        if not token or token.startswith("123456789:"):
            self._state = "disabled"
            self._log(
                "INFO",
                "Kein TELEGRAM_BOT_TOKEN in .env hinterlegt – Bot im Standby (API & Web laufen normal).",
            )
            return

        self._state = "starting"
        self._last_error = ""
        try:
            request = HTTPXRequest(
                connection_pool_size=16,
                read_timeout=20.0,
                write_timeout=20.0,
                connect_timeout=10.0,
                pool_timeout=10.0,
                )
            builder = Application.builder().token(token).request(request)
            self._app = builder.build()

            # Lese- & Analyse-Befehle
            self._app.add_handler(CommandHandler(["start", "help"], self._cmd_help))
            self._app.add_handler(CommandHandler(["id", "whoami"], self._cmd_whoami))
            self._app.add_handler(CommandHandler(["overview", "dashboard", "finanzen"], self._cmd_overview))
            self._app.add_handler(
                CommandHandler(["chart", "charts", "graph", "diagramm"], self._cmd_chart)
            )
            self._app.add_handler(
                CommandHandler(
                    [
                        "collage",
                        "kollage",
                        "collagen",
                        "kollagen",
                        "bildcollage",
                        "bilderkollage",
                        "mosaik",
                        "mosaic",
                    ],
                    self._cmd_collage,
                )
            )
            self._app.add_handler(CommandHandler(["radar", "whales_radar"], self._cmd_radar))
            self._app.add_handler(CommandHandler(["whales", "whale_alerts", "alerts"], self._cmd_whales))
            self._app.add_handler(CommandHandler(["donor", "dossier", "spender"], self._cmd_donor))
            self._app.add_handler(CommandHandler(["vip", "vips"], self._cmd_vip))
            self._app.add_handler(CommandHandler(["loyalty", "switchers", "frontenwechsler"], self._cmd_loyalty))
            self._app.add_handler(CommandHandler(["streamers", "channels", "liste"], self._cmd_streamers))
            self._app.add_handler(CommandHandler("live", self._cmd_live))
            self._app.add_handler(CommandHandler(["gifts", "geschenke", "ticker"], self._cmd_gifts))
            self._app.add_handler(CommandHandler("report", self._cmd_report))
            self._app.add_handler(CommandHandler(["streamer", "stats"], self._cmd_streamer))
            self._app.add_handler(CommandHandler("status", self._cmd_status))

            # Schreib- & Verwaltungs-Befehle (immer nur für Admins)
            self._app.add_handler(CommandHandler("add", self._cmd_add_streamer))
            self._app.add_handler(CommandHandler("track", self._cmd_track_streamer))
            self._app.add_handler(CommandHandler("stop", self._cmd_stop_streamer))
            self._app.add_handler(CommandHandler("allow", self._cmd_allow_user))
            self._app.add_handler(CommandHandler("revoke", self._cmd_revoke_user))
            self._app.add_handler(CommandHandler("users", self._cmd_list_users))
            self._app.add_handler(CommandHandler("mode", self._cmd_access_mode))
            self._app.add_handler(CommandHandler(["alert", "livealert", "livealerts"], self._cmd_alert))
            self._app.add_handler(CommandHandler(["streamurl", "streamurls"], self._cmd_streamurl))

            # Callback-Handler für Stream-URLs bei Live-Alerts
            self._app.add_handler(
                CallbackQueryHandler(self._on_alert_urls_callback, pattern=r"^alert_urls:")
            )
            # Callback-Handler für interaktive Buttons (Overview, Radar, Whales, Donor VIP, Loyalty etc.)
            self._app.add_handler(
                CallbackQueryHandler(
                    self._on_interactive_callback,
                    pattern=r"^(overview_period|chart_view|chart_gview|chart_pick|chart_page|chart_stream|chart_group|chart_cancel|chart_collage|collage_cfg|collage_run|collage_cards|collage_pick|collage_page|collage_edit|collage_help|collage_cancel|radar_tier|whales_min|donor_vip_toggle|donor_refresh|loyalty_days|streamers_list|gifts_refresh|live_refresh|overview_streamer):"
                )
            )

            # Gruppen-Mention-Handler
            self._app.add_handler(
                MessageHandler(
                    filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND,
                    self._on_group_mention,
                )
            )

            await self._app.initialize()
            bot_me = await self._app.bot.get_me()
            self._bot_username_raw = (bot_me.username or "").lower()
            self._bot_username = f"@{bot_me.username}" if bot_me.username else str(bot_me.id)

            await self._register_bot_commands()

            await self._app.start()
            self._loop = asyncio.get_running_loop()
            await self._ensure_live_alert_subscription()
            if self._app.updater:
                await self._app.updater.start_polling(
                    drop_pending_updates=True,
                    allowed_updates=Update.ALL_TYPES,
                )

            # Der 24h-Bericht wird NUR vom Scheduler-Service getriggert
            # (Leader-Lock, persistent ueber Neustarts, siehe
            # services/scheduler/main.py). Im Microservice-Betrieb wuerde dieser
            # PTB-Job Duplikate senden; im Monolith-Modus (ohne Scheduler-
            # Container) uebernimmt der Bot die Verantwortung selbst.
            if self._app.job_queue and config.telegram_chat_id and config.service_role in ("all", "monolith"):
                self._app.job_queue.run_repeating(
                    self._scheduled_24h_report_job,
                    interval=timedelta(hours=24),
                    first=timedelta(hours=24),
                    name="daily_24h_tiktok_report",
                )
                self._log(
                    "INFO",
                    f"24h-Automatik-Bericht für Chat-ID {config.telegram_chat_id} geplant (Monolith-Modus).",
                )

            if self._app.job_queue:
                self._app.job_queue.run_repeating(
                    self._scheduled_disk_health_monitor_job,
                    interval=timedelta(minutes=15),
                    first=timedelta(seconds=45),
                    name="disk_health_monitor",
                )
                self._log(
                    "INFO",
                    "Speicherplatz-Überwachung aktiv (Intervall: alle 15 Min, Alarm bei >=85%).",
                )

            if self._app.job_queue:
                # F-11 Teil 3: offene Live-Alert-Deliveries regelmäßig nachholen.
                self._app.job_queue.run_repeating(
                    self._scheduled_live_alert_retry_job,
                    interval=timedelta(seconds=15),
                    first=timedelta(seconds=5),
                    name="live_alert_delivery_retry",
                )
                self._log("INFO", "Live-Alert-Delivery-Retry aktiv (Intervall: alle 15 Sek.).")

            self._state = "running"
            self._started_at = datetime.now().isoformat(timespec="seconds")
            self._log(
                "INFO",
                f"toktracker Telegram-Bot ({self._bot_username}) gestartet [Modus: {get_telegram_access_mode().upper()}].",
            )

            # Start-Catch-up: während des Downtimes angefallene Deliveries sofort
            # nachholen; Fehler dürfen den Start nicht abbrechen.
            try:
                await self._retry_live_alert_deliveries()
            except Exception as exc:
                self._log("ERROR", f"Live-Alert Start-Catch-up fehlgeschlagen: {exc}")

        except Exception as exc:
            self._state = "error"
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._log(
                "ERROR",
                f"Telegram-Bot konnte nicht gestartet werden ({self._last_error}). FastAPI & Web laufen weiter.",
            )
            await self._safe_cleanup()

    async def _register_bot_commands(self) -> None:
        if not self._app:
            return
        commands = [
            BotCommand("start", "🏠 Hauptmenü & Befehlsübersicht öffnen"),
            BotCommand("overview", "📊 Finanz-Dashboard (Heute, 24h, 7d; optional gruppe:<name>)"),
            BotCommand("chart", "📈 Charts: Verlauf, Streamer, Tageszeit, Geschenke, Spender"),
            BotCommand("collage", "🖼️ [Admin] Bilderkollage aus mehreren Chart-Ansichten"),
            BotCommand("radar", "🎯 Spender-Radar & Rangliste nach Tiers (Whales, Sharks)"),
            BotCommand("whales", "🐋 Live-Stream der neuesten Großspenden"),
            BotCommand("donor", "👤 Spender-Dossier, Stammkanal & VIP (<username>)"),
            BotCommand("vip", "⭐ VIP-Watchlist anzeigen oder Spender markieren"),
            BotCommand("loyalty", "🔀 Frontenwechsler & Streamer-Überschneidungen"),
            BotCommand("streamers", "📺 Alle Kanäle mit Live-Status & Zuschauern"),
            BotCommand("live", "🟢 Aktuell live Streamer anzeigen"),
            BotCommand("gifts", "🎁 Live Gift-Ticker der letzten Geschenke"),
            BotCommand("streamer", "🔍 Einzelabfrage für einen Streamer (<username>)"),
            BotCommand("report", "📋 24h-Gesamtbericht (optional gruppe:<name>)"),
            BotCommand("status", "⚙️ Laufzeit-Status aller aktiven TikTokLive-Worker"),
            BotCommand("id", "📌 Eigene Telegram-ID, Gruppen-ID & Berechtigung"),
            BotCommand("add", "➕ [Admin] Streamer hinzufügen & Live-Worker starten"),
            BotCommand("track", "▶️ [Admin] Live-Überwachung für einen Streamer starten"),
            BotCommand("stop", "⏹️ [Admin] Live-Überwachung für einen Streamer stoppen"),
            BotCommand("allow", "✅ [Admin] Nutzer freischalten (viewer|user|moderator|admin)"),
            BotCommand("revoke", "🚫 [Admin] Nutzer-Berechtigung entziehen / sperren"),
            BotCommand("users", "👥 [Admin] Freigeschaltete Nutzer & offene Anfragen auflisten"),
            BotCommand("mode", "🔐 [Admin] Zugriffsmodus wechseln (whitelist oder public)"),
            BotCommand("alert", "🔔 [Admin] Live-Alert für Streamer in diesem Chat verwalten"),
            BotCommand("streamurl", "📺 [Admin] Direkte FLV-/HLS-Stream-URLs für einen Streamer abrufen"),
        ]
        try:
            await self._app.bot.set_my_commands(commands, scope=BotCommandScopeDefault())
            await self._app.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
            await self._app.bot.set_my_commands(commands, scope=BotCommandScopeAllGroupChats())
        except Exception as exc:
            self._log("INFO", f"Hinweis bei set_my_commands: {exc}")

    async def _ensure_live_alert_subscription(self) -> None:
        """Abonniert Live-Status-Events des Ingest-Workers (einmal pro Prozess)."""
        if self._live_alert_subscribed:
            return
        try:
            await get_bus().subscribe(CHANNEL_LIVE_STATUS, self._on_live_status_event)
            self._live_alert_subscribed = True
            self._log("INFO", "Live-Status-Alerts abonniert.")
        except Exception as exc:
            self._log("ERROR", f"Live-Status-Alerts konnten nicht abonniert werden: {exc}")

    def _on_live_status_event(self, payload: Dict[str, Any]) -> None:
        """Sync-Handler: leitet das Event thread-sicher in den Bot-Event-Loop."""
        if self._state != "running" or not self._loop or self._loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_live_status_alert(payload),
                self._loop,
            )
        except Exception as exc:
            self._log("ERROR", f"Live-Status-Event konnte nicht eingeplant werden: {exc}")

    async def _send_live_status_alert(self, payload: Dict[str, Any]) -> None:
        """Serialisiert die Alert-Zustellung, damit parallele Events nicht doppelt senden.

        F-11 Teil 3: Redis-PubSub bleibt die Sofortbenachrichtigung. Zusaetzlich
        wird jede Zustellung pro Abo+Session persistent in ``live_alert_deliveries``
        angelegt (idempotent via UNIQUE(alert_id, session_id)) und aus den pending
        Rows versendet, damit Zustellungen bei Fehlern/Neustart wiederholt werden
        koennen. Bei fehlender Session-ID oder einem Persistenzfehler faellt der
        Sofortpfad kontrollierbar auf das bisherige Direktverhalten zurueck.
        """
        if self._live_alert_lock is None:
            self._live_alert_lock = asyncio.Lock()
        async with self._live_alert_lock:
            if (
                enqueue_live_alert_deliveries is None
                or list_pending_live_alert_deliveries is None
            ):
                await self._dispatch_live_status_alert(payload)
                return
            try:
                session_id = int(payload.get("session_id") or 0)
            except (TypeError, ValueError):
                session_id = 0
            if session_id <= 0:
                await self._dispatch_live_status_alert(payload)
                return
            try:
                await asyncio.to_thread(enqueue_live_alert_deliveries, payload)
            except Exception as exc:
                # Ohne Persistenz gibt es keine Retry-Grundlage: Direktversand
                # wie bisher, damit die Benachrichtigung nicht verloren geht.
                self._log(
                    "ERROR",
                    f"Live-Alert-Deliveries konnten nicht angelegt werden: {exc}",
                )
                await self._dispatch_live_status_alert(payload)
                return
            try:
                pending = await asyncio.to_thread(
                    list_pending_live_alert_deliveries,
                    limit=50,
                    session_id=session_id,
                )
            except Exception as exc:
                # Die Rows existieren bereits; der Retry-Job stellt sie zu.
                self._log("ERROR", f"Pending Live-Alert-Deliveries nicht ladbar: {exc}")
                return
            for row in pending or []:
                row_payload = dict(payload)
                row_payload["_delivery"] = row
                try:
                    await self._dispatch_live_status_alert(row_payload)
                except Exception as exc:
                    self._log(
                        "ERROR",
                        f"Live-Alert-Dispatch fuer Delivery {row.get('delivery_id')} "
                        f"fehlgeschlagen: {exc}",
                    )

    async def _dispatch_live_status_alert(self, payload: Dict[str, Any]) -> None:
        """Verschickt einen Live-Alert an alle abonnierten Chats eines Streamers.

        Mit internem Key ``_delivery`` (persistente Row aus
        ``live_alert_deliveries``, F-11 Teil 3) wird genau diese eine Row
        zugestellt und ihr Status quittiert; ohne ``_delivery`` bleibt das
        bisherige Verhalten fuer Bestands-/Direkttests erhalten.
        """
        if not self._app or self._state != "running":
            return
        delivery = payload.get("_delivery")
        if not isinstance(delivery, dict):
            delivery = None

        async def _skip_delivery(reason: str) -> None:
            if delivery is not None and delivery.get("delivery_id") is not None:
                await self._mark_delivery(
                    mark_live_alert_delivery_skipped,
                    int(delivery["delivery_id"]),
                    reason,
                )

        try:
            streamer_id = int(
                payload.get("streamer_id") or (delivery or {}).get("streamer_id") or 0
            )
            session_id = int(
                payload.get("session_id") or (delivery or {}).get("session_id") or 0
            )
        except (TypeError, ValueError):
            await _skip_delivery("ungueltige streamer_id/session_id")
            return
        if not streamer_id or not session_id:
            await _skip_delivery("ungueltige streamer_id/session_id")
            return

        def _meta(key: str) -> Any:
            # Persistente Row-Metadaten haben Vorrang (Retry ohne PubSub-Payload),
            # frische Payload-Werte dienen als Fallback. FLV/HLS sind bewusst
            # nie Bestandteil der Row und kommen ausschließlich aus dem Payload.
            if delivery is not None and delivery.get(key) not in (None, ""):
                return delivery.get(key)
            return payload.get(key)

        username = str(_meta("username") or "").strip().lstrip("@")
        if not username:
            await _skip_delivery("username fehlt")
            return
        display_name = str(_meta("display_name") or username)
        title = str(_meta("title") or "").strip()
        avatar_url = str(_meta("avatar_url") or "").strip()

        if delivery is not None:
            alerts = [delivery]
            if int(delivery.get("alert_enabled", 1) or 0) == 0:
                await _skip_delivery("Alert-Abo deaktiviert")
                return
        else:
            alerts = await asyncio.to_thread(
                list_streamer_alert_subscriptions,
                streamer_id=streamer_id,
            )
        if not alerts:
            return

        # Nur alarmieren, wenn der Streamer zuvor ausreichend lange offline war.
        # Kurze Stream-Neustarts/Reconnects sollen keinen neuen Alert auslösen,
        # aber neu angelegte Abos (ohne bisherigen Alert) oder Chats, deren
        # letzter Alert länger zurückliegt, sollen nicht blockiert werden.
        min_offline_minutes = max(0, int(config.live_alert_min_offline_minutes or 0))
        previous_session = await asyncio.to_thread(
            get_previous_stream_session,
            streamer_id,
            session_id,
        )
        offline_seconds: Optional[float] = None
        if previous_session and previous_session.get("ended_at"):
            try:
                ended_at = datetime.fromisoformat(str(previous_session["ended_at"]))
                offline_seconds = max(0.0, (datetime.now() - ended_at).total_seconds())
            except (TypeError, ValueError):
                offline_seconds = None
        prev_session_id = (
            int(previous_session["id"])
            if previous_session and previous_session.get("id") is not None
            else None
        )

        safe_username = quote(username, safe="")
        tiktok_web_url = f"https://www.tiktok.com/@{safe_username}/live"
        room_id = str(_meta("room_id") or "").strip()
        public_base_url = config.resolve_public_base_url()
        if public_base_url and room_id.isdigit():
            join_url = f"{public_base_url}/go/live/{safe_username}?room_id={quote(room_id, safe='')}"
        else:
            join_url = tiktok_web_url

        flv_url = str(payload.get("flv_url") or "").strip()
        if not flv_url.startswith(("http://", "https://")) or len(flv_url) > 2048:
            flv_url = ""
        hls_url = str(payload.get("hls_url") or "").strip()
        if not hls_url.startswith(("http://", "https://")) or len(hls_url) > 2048:
            hls_url = ""

        if flv_url or hls_url:
            try:
                stream_meta = json.dumps(
                    {
                        "username": username,
                        "display_name": display_name,
                        "room_id": room_id,
                        "flv_url": flv_url,
                        "hls_url": hls_url,
                    },
                    ensure_ascii=False,
                )
                await get_bus().set_kv(
                    f"{PREFIX_ALERT_STREAMS}{session_id}",
                    stream_meta,
                    ttl=21600,
                )
            except Exception:
                pass

        started_at = datetime.now()
        text_lines = [
            bf.header(bf.SEC_ALERT, "Live-Alert"),
            bf.blockquote(
                f"{bf.LIVE} · <b>{html.escape(display_name)}</b> {bf.handle(username)}"
            ),
        ]
        if title:
            text_lines.append(f"<i>{html.escape(title)}</i>")
        text_lines.append(bf.footer(started_at))
        text = "\n".join(text_lines)

        keyboard_rows: List[List[InlineKeyboardButton]] = [
            [InlineKeyboardButton("▶️ TikTok Live", url=join_url)]
        ]
        if flv_url or hls_url:
            stream_row: List[InlineKeyboardButton] = []
            if flv_url:
                stream_row.append(InlineKeyboardButton("📺 FLV", url=flv_url))
            if hls_url:
                stream_row.append(InlineKeyboardButton("📡 HLS", url=hls_url))
            keyboard_rows.append(stream_row)

            tools_row: List[InlineKeyboardButton] = []
            if public_base_url:
                token = sign_stream_token(session_id)
                m3u_url = f"{public_base_url}/go/stream/{session_id}.m3u?token={token}"
                tools_row.append(InlineKeyboardButton("🎬 VLC (.m3u)", url=m3u_url))
            tools_row.append(
                InlineKeyboardButton("📋 Stream-URLs", callback_data=f"alert_urls:{session_id}")
            )
            keyboard_rows.append(tools_row)

        markup = InlineKeyboardMarkup(keyboard_rows)

        for alert in alerts:
            alert_id = alert.get("alert_id") or alert.get("id")
            raw_delivery_id = alert.get("delivery_id")
            delivery_id = int(raw_delivery_id) if raw_delivery_id is not None else None
            try:
                last_session = alert.get("last_notified_session_id")
                if last_session is not None and int(last_session) == session_id:
                    if delivery_id is not None:
                        await self._mark_delivery(
                            mark_live_alert_delivery_skipped,
                            delivery_id,
                            "bereits fuer diese Session benachrichtigt",
                        )
                    continue

                chat_id = int(alert.get("chat_id"))
                if (
                    min_offline_minutes > 0
                    and offline_seconds is not None
                    and offline_seconds < min_offline_minutes * 60
                    and last_session is not None
                ):
                    notified_recently = False
                    last_notified_raw = alert.get("last_notified_at")
                    if last_notified_raw:
                        try:
                            last_notified_dt = datetime.fromisoformat(str(last_notified_raw))
                            notified_recently = (
                                (datetime.now() - last_notified_dt).total_seconds()
                                < min_offline_minutes * 60
                            )
                        except (TypeError, ValueError):
                            notified_recently = False
                    if notified_recently or (
                        prev_session_id is not None and int(last_session) == prev_session_id
                    ):
                        offline_label = (
                            f"{int(offline_seconds)} Sek."
                            if offline_seconds < 60
                            else f"{offline_seconds / 60:.1f}".replace(".", ",") + " Min."
                        )
                        self._log(
                            "INFO",
                            f"Live-Alert für @{username} an Chat {chat_id} übersprungen: "
                            f"nur {offline_label} offline (Minimum {min_offline_minutes} Min.).",
                        )
                        if delivery_id is not None:
                            await self._mark_delivery(
                                mark_live_alert_delivery_skipped,
                                delivery_id,
                                f"nur {offline_label} offline "
                                f"(Minimum {min_offline_minutes} Min.)",
                            )
                        continue

                sent = False
                if avatar_url.startswith(("http://", "https://")):
                    try:
                        await self._app.bot.send_photo(
                            chat_id=chat_id,
                            photo=avatar_url,
                            caption=text,
                            parse_mode=ParseMode.HTML,
                            reply_markup=markup,
                        )
                        sent = True
                    except Exception:
                        sent = False
                if not sent:
                    await self._app.bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=False,
                    )
                await asyncio.to_thread(
                    mark_streamer_alert_notified,
                    int(alert_id),
                    session_id,
                )
            except Exception as exc:
                if delivery_id is not None:
                    # Versand fehlgeschlagen: Row bleibt fuer den Retry offen.
                    await self._mark_delivery(
                        mark_live_alert_delivery_failed, delivery_id, str(exc)
                    )
                self._log(
                    "ERROR",
                    f"Live-Alert für @{username} an Chat {alert.get('chat_id')} fehlgeschlagen: {exc}",
                )
                continue
            if delivery_id is not None:
                # Niemals vor dem erfolgreichen Versand als zugestellt markieren.
                await self._mark_delivery(mark_live_alert_delivery_sent, delivery_id)
            self._log(
                "INFO",
                f"Live-Alert für @{username} an Chat {chat_id} gesendet.",
            )

    async def _mark_delivery(self, mark_fn: Any, delivery_id: int, *args: Any) -> None:
        """Quittiert eine Delivery (sent/failed/skipped); Fehler werden nur geloggt.

        Eine fehlgeschlagene Status-Markierung blockiert weder den Versand noch
        andere Deliveries; die Row bleibt dann pending und wird vom Retry-Job
        erneut verarbeitet (At-least-once-Zustellung).
        """
        if mark_fn is None:
            return
        try:
            await asyncio.to_thread(mark_fn, delivery_id, *args)
        except Exception as exc:
            self._log(
                "ERROR", f"Delivery-Markierung fuer {delivery_id} fehlgeschlagen: {exc}"
            )

    async def _retry_live_alert_deliveries(self) -> None:
        """Holt offene Live-Alert-Zustellungen nach (F-11 Teil 3).

        Wird vom Retry-Job (alle 15 Sekunden) und einmal beim Start aufgerufen.
        Eine fehlerhafte Row blockiert dabei niemals die uebrigen.
        """
        if list_pending_live_alert_deliveries is None:
            return
        if self._live_alert_lock is None:
            self._live_alert_lock = asyncio.Lock()
        async with self._live_alert_lock:
            try:
                pending = await asyncio.to_thread(
                    list_pending_live_alert_deliveries, limit=50
                )
            except Exception as exc:
                self._log("ERROR", f"Pending Live-Alert-Deliveries nicht ladbar: {exc}")
                return
            for row in pending or []:
                try:
                    payload = self._live_alert_retry_payload(row)
                    await self._load_live_alert_stream_meta(
                        payload, int(row.get("session_id") or 0)
                    )
                    payload["_delivery"] = row
                    await self._dispatch_live_status_alert(payload)
                except Exception as exc:
                    self._log(
                        "ERROR",
                        f"Live-Alert-Retry fuer Delivery {row.get('delivery_id')} "
                        f"fehlgeschlagen: {exc}",
                    )

    def _live_alert_retry_payload(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Baut aus einer Delivery-Row ein Dispatch-Payload (bewusst ohne FLV/HLS)."""
        return {
            "streamer_id": row.get("streamer_id"),
            "session_id": row.get("session_id"),
            "username": row.get("username") or "",
            "display_name": row.get("display_name") or "",
            "avatar_url": row.get("avatar_url") or "",
            "title": row.get("title") or "",
            "room_id": row.get("room_id") or "",
            "timestamp": row.get("timestamp"),
        }

    async def _load_live_alert_stream_meta(
        self, payload: Dict[str, Any], session_id: int
    ) -> None:
        """Laedt FLV/HLS/Room-Meta best effort aus Redis nach (nie in der DB)."""
        if session_id <= 0:
            return
        try:
            raw = await get_bus().get_kv(f"{PREFIX_ALERT_STREAMS}{session_id}")
        except Exception:
            return
        if not raw:
            return
        try:
            meta = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return
        if not isinstance(meta, dict):
            return
        for key in ("flv_url", "hls_url", "room_id"):
            value = str(meta.get(key) or "").strip()
            if value and not str(payload.get(key) or "").strip():
                payload[key] = value

    async def _scheduled_live_alert_retry_job(
        self, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """JobQueue-Einstieg: wiederholte Zustellung offener Live-Alert-Deliveries."""
        try:
            await self._retry_live_alert_deliveries()
        except Exception as exc:
            self._log("ERROR", f"Live-Alert-Retry-Job fehlgeschlagen: {exc}")

    async def _on_alert_urls_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Sendet FLV-/HLS-URLs als kopierbare Code-Blöcke für VLC & andere Mediaplayer."""
        query = update.callback_query
        if not query or not query.data:
            return
        parts = query.data.split(":", 1)
        try:
            session_id = int(parts[1]) if len(parts) > 1 else 0
        except (TypeError, ValueError):
            session_id = 0
        if session_id <= 0:
            await query.answer("Ungültige Session-ID.", show_alert=True)
            return

        raw = None
        try:
            raw = await get_bus().get_kv(f"{PREFIX_ALERT_STREAMS}{session_id}")
        except Exception:
            raw = None

        if not raw:
            await query.answer("⏳ Stream-URLs für diese Session sind abgelaufen.", show_alert=True)
            return

        try:
            meta = json.loads(raw)
        except (TypeError, ValueError):
            await query.answer("⚠️ Stream-URLs konnten nicht geladen werden.", show_alert=True)
            return

        username = str(meta.get("username") or "").strip()
        flv_url = str(meta.get("flv_url") or "").strip()
        hls_url = str(meta.get("hls_url") or "").strip()
        if not flv_url and not hls_url:
            await query.answer("Keine FLV/HLS-URLs verfügbar.", show_alert=True)
            return

        lines = [bf.header(bf.SEC_ALERT, "Stream-URLs")]
        if username:
            lines.append(bf.blockquote(f"{bf.LIVE} · {bf.handle(username)}"))
        if hls_url:
            lines.append(f"<b>HLS (M3U8)</b>\n<code>{html.escape(hls_url)}</code>")
        if flv_url:
            lines.append(f"<b>FLV</b>\n<code>{html.escape(flv_url)}</code>")
        lines.append("<i>VLC: Medien → Netzwerkstream öffnen</i>")
        lines.append(bf.footer())

        if query.message:
            await query.message.reply_text(
                "\n".join(lines),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        await query.answer("Stream-URLs gesendet.")

    async def stop(self) -> None:
        if not self._app:
            return
        self._log("INFO", "Stoppe Telegram-Bot...")
        await self._safe_cleanup()
        self._state = "stopped"

    async def _safe_cleanup(self) -> None:
        if not self._app:
            return
        try:
            if self._app.updater and self._app.updater.running:
                await self._app.updater.stop()
        except Exception:
            pass
        try:
            if self._app.running:
                await self._app.stop()
        except Exception:
            pass
        try:
            await self._app.shutdown()
        except Exception:
            pass
        self._app = None
        # Locks sind an den laufenden Event-Loop gebunden; ein Neustart des
        # Bots darf keinen Lock aus einem geschlossenen Loop wiederverwenden.
        self._collage_lock = None
        self._live_alert_lock = None

    # =================================================================
    # ADMIN-CHAT-IDS (operative Alerts, z.B. Speicherplatz-Warnungen)
    # =================================================================

    def _resolve_admin_chat_ids(self, identifier_hint: Optional[str] = None) -> List[int]:
        """
        Ermittelt alle bekannten privaten Telegram-Chat-IDs von berechtigten Administratoren.
        """
        users = list_telegram_users()
        hint = (identifier_hint or "").strip().lstrip("@").lower()
        matched_ids: Set[int] = set()
        all_admin_ids: Set[int] = set()

        # Env-IDs sind seit S-10 nur noch eine Provisionierungsquelle für
        # init_db()/Break-Glass, keine eigene Empfänger-Autorität. So wirken
        # Revokes und Löschungen auch bei operativen Warnungen.
        for u in users:
            if int(u.get("is_allowed", 0)) == 1 and normalize_role(u.get("role")) == "admin":
                tg_id = u.get("telegram_id")
                uname = str(u.get("username") or "").strip().lstrip("@").lower()
                if tg_id and int(tg_id) > 0:
                    all_admin_ids.add(int(tg_id))
                    if hint and (hint == uname or hint == str(tg_id)):
                        matched_ids.add(int(tg_id))

        if hint and matched_ids:
            return sorted(matched_ids)
        return sorted(all_admin_ids)

    # =================================================================
    # ZUGRIFFSKONTROLLE & AUTORISIERUNG (PRIVATCHAT & GRUPPEN)
    # =================================================================

    @staticmethod
    def _is_group_chat(update: Update) -> bool:
        if not update.effective_chat:
            return False
        return update.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)

    async def _resolve_access(
        self,
        tg_user: Any,
        chat_id: int,
        chat_title: str = "",
    ) -> Dict[str, Any]:
        """Loest Whitelist-Zugriff, Rolle und effektive Rechte eines Telegram-Nutzers auf.

        Zentraler Helfer fuer Command- und Callback-Handler: Das Ergebnis enthaelt
        neben den Feldern aus check_telegram_user_access() die normalisierte Rolle
        ("role") und die effektiven Rechte ("permissions") als Set.
        """
        access = await asyncio.to_thread(
            check_telegram_user_access,
            int(tg_user.id),
            tg_user.username or "",
            tg_user.first_name or "",
            int(chat_id),
            chat_title or "",
        )
        access["role"] = normalize_role(access.get("role"))
        access["permissions"] = set(
            permissions_for(
                access["role"],
                1 if access.get("allowed") else 0,
                access.get("permission_grants") or (),
                access.get("permission_denies") or (),
            )
        )
        return access

    async def _authorize(
        self,
        update: Update,
        require_admin: bool = False,
        require_permission: Optional[str] = None,
        require_any_permission: Optional[Set[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not update.effective_user or not update.effective_message or not update.effective_chat:
            return None

        tg_user = update.effective_user
        tg_chat = update.effective_chat
        access = await self._resolve_access(tg_user, int(tg_chat.id), tg_chat.title or "")

        uname_display = (
            f"@{tg_user.username}"
            if tg_user.username
            else (tg_user.first_name or str(tg_user.id))
        )
        chat_context = (
            f" in Gruppe '{tg_chat.title}' ({tg_chat.id})"
            if self._is_group_chat(update)
            else ""
        )

        if not access["allowed"]:
            self._log(
                "INFO",
                f"Zugriff verweigert für {uname_display} (ID: {tg_user.id}){chat_context} [Modus: {access['mode']}].",
            )
            allow_hint = (
                f"<code>/allow @{html.escape(tg_user.username)}</code> oder <code>/allow {tg_user.id}</code>"
                if tg_user.username
                else f"<code>/allow {tg_user.id}</code>"
            )
            await update.effective_message.reply_text(
                bf.header(bf.SEC_ADMIN, "🔒 ZUGRIFF BESCHRÄNKT")
                + "\n<b>WHITELIST AKTIV</b>\n\n"
                "Du bist noch nicht für diesen Bot freigeschaltet.\n\n"
                + bf.kv_table(
                    [
                        ("USER-ID", str(tg_user.id)),
                        ("USERNAME", uname_display),
                    ]
                )
                + f"\n<i>Freischaltung über das Web-Interface, per Reply mit <code>/allow</code> oder {allow_hint}.</i>\n"
                + bf.footer(),
                parse_mode=ParseMode.HTML,
            )
            return None

        if require_admin and not access["is_admin"]:
            self._log(
                "INFO",
                f"Admin-Befehl verweigert für {uname_display} (ID: {tg_user.id}){chat_context}.",
            )
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Keine Berechtigung",
                    "Dieser Verwaltungsbefehl ist Administratoren vorbehalten.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return None

        missing_permission = None
        if require_permission and require_permission not in access["permissions"]:
            missing_permission = require_permission
        elif require_any_permission and not (access["permissions"] & set(require_any_permission)):
            missing_permission = ", ".join(sorted(require_any_permission))

        if missing_permission:
            self._log(
                "INFO",
                f"Befehl verweigert für {uname_display} (ID: {tg_user.id}){chat_context} "
                f"[Rolle: {access['role']}, fehlt: {missing_permission}].",
            )
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Keine Berechtigung",
                    f"Deine Rolle <code>{html.escape(role_label(access['role']))}</code> "
                    "darf diesen Befehl nicht ausführen.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return None

        return access

    async def _send_with_optional_banner(
        self,
        bot: Any,
        chat_id: str | int,
        html_text: str,
        banner_path: str,
        reply_to_message_id: Optional[int] = None,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> None:
        chunks = list(bf.chunk_message(html_text))
        single = len(chunks) == 1

        if os.path.exists(banner_path):
            with open(banner_path, "rb") as photo_file:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_file,
                    caption=chunks[0] if single and len(chunks[0]) <= 1000 else None,
                    parse_mode=ParseMode.HTML if single and len(chunks[0]) <= 1000 else None,
                    reply_to_message_id=reply_to_message_id,
                    reply_markup=reply_markup if single and len(chunks[0]) <= 1000 else None,
                )
            if single and len(chunks[0]) <= 1000:
                return

        for index, chunk in enumerate(chunks):
            await bot.send_message(
                chat_id=chat_id,
                text=chunk,
                parse_mode=ParseMode.HTML,
                reply_to_message_id=reply_to_message_id if index == 0 else None,
                reply_markup=reply_markup if index == len(chunks) - 1 else None,
                disable_web_page_preview=True,
            )

    async def send_report_now(
        self, chat_id: Optional[str] = None, hours: int = 24
    ) -> Dict[str, Any]:
        target_chat = (chat_id or config.telegram_chat_id or "").strip()
        if self._state != "running" or not self._app:
            return {
                "ok": False,
                "error": f"Telegram-Bot läuft aktuell nicht (Status: {self._state}). Bitte TELEGRAM_BOT_TOKEN in .env prüfen.",
            }
        if not target_chat:
            return {
                "ok": False,
                "error": "Keine TELEGRAM_CHAT_ID in .env angegeben.",
            }

        try:
            report = await asyncio.to_thread(generate_full_report_data, hours, False)
            await self._send_with_optional_banner(
                bot=self._app.bot,
                chat_id=target_chat,
                html_text=report["telegram_html"],
                banner_path=DAILY_REPORT_BANNER_PATH,
            )
            self._last_report_sent_at = datetime.now().isoformat(timespec="seconds")
            self._log("INFO", f"{hours}h-Report manuell an Chat {target_chat} gesendet.")
            return {"ok": True, "chat_id": target_chat, "hours": hours}
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self._log("ERROR", f"Fehler beim Senden des Reports: {err}")
            return {"ok": False, "error": err}

    async def _scheduled_24h_report_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        target_chat = (config.telegram_chat_id or "").strip()
        if not target_chat:
            return
        try:
            report = await asyncio.to_thread(generate_full_report_data, 24, False)
            await self._send_with_optional_banner(
                bot=context.bot,
                chat_id=target_chat,
                html_text=report["telegram_html"],
                banner_path=DAILY_REPORT_BANNER_PATH,
            )
            self._last_report_sent_at = datetime.now().isoformat(timespec="seconds")
            self._log("INFO", f"Automatischer 24h-Bericht an Chat {target_chat} gesendet.")
        except Exception as exc:
            self._log("ERROR", f"Fehler im 24h-Report-Job: {exc}")

    async def _scheduled_disk_health_monitor_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            from system_service import get_system_health

            health = await asyncio.to_thread(get_system_health, True)
            disk = health.get("host", {}).get("disk", {})
            pct = float(disk.get("percent", 0.0))
            free_gb = float(disk.get("free_gb", 0.0))
            total_gb = float(disk.get("total_gb", 0.0))
            used_gb = float(disk.get("used_gb", 0.0))

            now = time.time()
            if pct >= 85.0:
                if not self._disk_alert_active or (now - self._last_disk_alert_time) > 14400:
                    self._disk_alert_active = True
                    self._last_disk_alert_time = now

                    docker_info = health.get("docker", {})
                    containers = docker_info.get("containers", [])
                    volumes = docker_info.get("volumes", [])

                    cont_lines = []
                    for c in containers:
                        cont_lines.append(
                            f"▪ <b>{html.escape(c.get('name', ''))}</b> · "
                            f"<code>{c.get('memory_used_mb', 0)} MB</code> RAM "
                            f"({c.get('memory_percent', 0)}%) · "
                            f"<code>{c.get('cpu_percent', 0)}%</code> CPU"
                        )

                    vol_lines = []
                    for v in volumes[:4]:
                        vol_lines.append(
                            f"▪ <code>{html.escape(v.get('name', ''))}</code> · <b>{v.get('size_mb', 0):.1f} MB</b>"
                        )

                    msg = (
                        bf.header(bf.SEC_ALERT, "🚨 WARNUNG · SPEICHERPLATZ")
                        + "\n<b>KRITISCHER SPEICHERPLATZ</b>\n"
                        + bf.kv_table(
                            [
                                ("DISK", f"{pct:.1f}% · {used_gb:.1f}/{total_gb:.1f} GB"),
                                ("FREI", f"{free_gb:.1f} GB"),
                            ]
                        )
                        + "\n"
                        + bf.eyebrow("🐳 DOCKER CONTAINER")
                        + "\n"
                        + ("\n".join(cont_lines) if cont_lines else "<i>Keine Container erfasst</i>")
                        + "\n\n"
                        + bf.eyebrow("📦 VOLUMES")
                        + "\n"
                        + ("\n".join(vol_lines) if vol_lines else "<i>Keine Volumes</i>")
                        + "\n\n"
                        + "<i>Tipp: Ungenutzte Images/Build-Caches mit <code>docker system prune -a</code> bereinigen.</i>"
                        + "\n"
                        + bf.footer()
                    )

                    admin_ids = self._resolve_admin_chat_ids()
                    if config.telegram_chat_id:
                        try:
                            admin_ids.append(int(config.telegram_chat_id))
                        except Exception:
                            pass
                    for target_id in set(admin_ids):
                        try:
                            await context.bot.send_message(
                                chat_id=target_id,
                                text=msg,
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception as send_err:
                            self._log("DEBUG", f"Konnte Speicher-Warnung nicht an {target_id} senden: {send_err}")

            elif pct < 78.0 and self._disk_alert_active:
                self._disk_alert_active = False
                recovery_msg = (
                    bf.header(bf.SEC_ALERT, "✅ ENTWARNUNG · SPEICHERPLATZ")
                    + "\n\nSpeicherplatz wieder normalisiert.\n\n"
                    + bf.kv_table(
                        [
                            ("DISK", f"{pct:.1f}% BELEGT"),
                            ("FREI", f"{free_gb:.1f} GB / {total_gb:.1f} GB"),
                        ]
                    )
                    + "\n"
                    + bf.footer()
                )
                admin_ids = self._resolve_admin_chat_ids()
                if config.telegram_chat_id:
                    try:
                        admin_ids.append(int(config.telegram_chat_id))
                    except Exception:
                        pass
                for target_id in set(admin_ids):
                    try:
                        await context.bot.send_message(
                            chat_id=target_id,
                            text=recovery_msg,
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass

        except Exception as exc:
            self._log("DEBUG", f"Fehler im Disk-Health-Job: {exc}")

    # =================================================================
    # GRUPPEN-MENTION HANDLER
    # =================================================================

    async def _on_group_mention(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_message.text:
            return

        text = update.effective_message.text.strip()
        bot_tag = f"@{self._bot_username_raw}" if self._bot_username_raw else ""

        is_mentioned = bool(bot_tag and bot_tag in text.lower())
        is_reply_to_bot = bool(
            update.effective_message.reply_to_message
            and update.effective_message.reply_to_message.from_user
            and self._bot_username_raw
            and (update.effective_message.reply_to_message.from_user.username or "").lower()
            == self._bot_username_raw
        )

        if not is_mentioned and not is_reply_to_bot:
            return

        cleaned = text
        if bot_tag:
            for token in text.split():
                if token.lower().lstrip("/") == bot_tag:
                    cleaned = cleaned.replace(token, "", 1).strip()

        parts = cleaned.split(None, 1)
        cmd = parts[0].lower().lstrip("/") if parts else "help"
        raw_args = parts[1] if len(parts) > 1 else ""
        try:
            context.args = shlex.split(raw_args)
        except ValueError:
            context.args = raw_args.split()

        if cmd not in GROUP_TEXT_COMMANDS:
            # Replies auf Bot-Nachrichten ohne echten Befehl bleiben stumm.
            if is_reply_to_bot:
                return
            await self._cmd_help(update, context)
            return

        if cmd in ("report", "bericht"):
            await self._cmd_report(update, context)
        elif cmd in ("overview", "dashboard", "finanzen"):
            await self._cmd_overview(update, context)
        elif cmd in ("chart", "charts", "graph", "diagramm"):
            await self._cmd_chart(update, context)
        elif cmd in (
            "collage",
            "kollage",
            "collagen",
            "kollagen",
            "bildcollage",
            "bilderkollage",
            "mosaik",
            "mosaic",
        ):
            await self._cmd_collage(update, context)
        elif cmd in ("radar", "whales_radar"):
            await self._cmd_radar(update, context)
        elif cmd in ("whales", "whale_alerts", "alerts"):
            await self._cmd_whales(update, context)
        elif cmd in ("donor", "dossier", "spender"):
            await self._cmd_donor(update, context)
        elif cmd in ("vip", "vips"):
            await self._cmd_vip(update, context)
        elif cmd in ("loyalty", "switchers", "frontenwechsler"):
            await self._cmd_loyalty(update, context)
        elif cmd in ("streamers", "channels", "liste"):
            await self._cmd_streamers(update, context)
        elif cmd in ("gifts", "geschenke", "ticker"):
            await self._cmd_gifts(update, context)
        elif cmd in ("streamer", "stats", "info"):
            await self._cmd_streamer(update, context)
        elif cmd in ("status", "worker", "workers"):
            await self._cmd_status(update, context)
        elif cmd in ("id", "whoami"):
            await self._cmd_whoami(update, context)
        elif cmd == "allow":
            await self._cmd_allow_user(update, context)
        elif cmd == "revoke":
            await self._cmd_revoke_user(update, context)
        elif cmd == "users":
            await self._cmd_list_users(update, context)
        elif cmd == "mode":
            await self._cmd_access_mode(update, context)
        else:
            await self._cmd_help(update, context)

    # =================================================================
    # TELEGRAM BOT COMMAND HANDLERS
    # =================================================================

    async def _cmd_whoami(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message or not update.effective_chat:
            return
        tg_user = update.effective_user
        tg_chat = update.effective_chat
        access = await self._resolve_access(tg_user, int(tg_chat.id), tg_chat.title or "")
        role_display = (
            role_label(access.get("role"))
            if access["allowed"]
            else "Gesperrt / Wartend"
        )
        profile_rows = [
            ("USER-ID", str(tg_user.id)),
            ("USERNAME", f"@{tg_user.username or '-'}"),
        ]
        if self._is_group_chat(update):
            profile_rows.extend(
                [
                    ("GRUPPE", tg_chat.title or "-"),
                    ("CHAT-ID", str(tg_chat.id)),
                ]
            )
        profile_rows.append(("STATUS", role_display.upper()))
        profile_rows.append(("MODUS", str(access["mode"]).upper()))
        await update.effective_message.reply_text(
            bf.header(bf.SEC_PUBLIC, "👤 PROFIL")
            + "\n"
            + bf.kv_table(profile_rows)
            + "\n"
            + bf.footer(),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_account_request_start(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        token: str,
    ) -> None:
        """Verknüpft einen Kontoantrag, ohne die normale Bot-Whitelist anzufassen."""
        if not update.effective_message or not update.effective_chat or not update.effective_user:
            return
        chat = update.effective_chat
        user = update.effective_user
        if chat.type != ChatType.PRIVATE:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_PUBLIC,
                    bf.AREA_PUBLIC,
                    "info",
                    "Privatchat erforderlich",
                    "Bitte öffne den Antrags-Link und starte den Bot im Privatchat.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            request_row = await asyncio.to_thread(
                verify_telegram_identity,
                token,
                int(user.id),
                user.username or "",
                int(chat.id),
                user.first_name or "",
                True,
            )
        except ValueError as exc:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_PUBLIC,
                    bf.AREA_PUBLIC,
                    "error",
                    "Verknüpfung fehlgeschlagen",
                    html.escape(str(exc)),
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:
            self._log("ERROR", f"Kontoantrag-Verknüpfung fehlgeschlagen: {type(exc).__name__}")
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_PUBLIC,
                    bf.AREA_PUBLIC,
                    "error",
                    "Verknüpfung nicht verfügbar",
                    "Die Verknüpfung ist vorübergehend nicht verfügbar. "
                    "Bitte versuche es später erneut.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        username = str(request_row.get("username") or "")
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_PUBLIC,
                bf.AREA_PUBLIC,
                "ok",
                "Telegram-Identität verknüpft",
                f"Dein Antrag für <code>{html.escape(username)}</code> wartet jetzt auf die Admin-Freigabe.\n"
                "Es wurden keine Bot-Rechte vergeben und noch kein Login aktiviert.",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def send_account_setup_message(
        self,
        chat_id: int,
        username: str,
        setup_url: str,
    ) -> Dict[str, Any]:
        """Sendet den Einmal-Link nur an die zuvor verifizierte private Chat-ID."""
        if self._state != "running" or not self._app:
            return {"ok": False, "error": "Telegram-Bot ist nicht verbunden."}
        if int(chat_id) <= 0 or not str(setup_url).startswith(("https://", "http://")):
            return {"ok": False, "error": "Ungültiger Empfänger oder Setup-Link."}
        if len(str(setup_url)) > 2048 or any(ch in str(setup_url) for ch in ("\r", "\n")):
            return {"ok": False, "error": "Ungültiger Setup-Link."}

        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Passwort setzen", url=str(setup_url))]]
        )
        text = bf.notice(
            bf.SEC_PUBLIC,
            bf.AREA_PUBLIC,
            "ok",
            "Web-Konto freigegeben",
            f"Dein Antrag für <code>{html.escape(str(username))}</code> wurde freigegeben.\n"
            "Setze über den Button dein Passwort. Der Link ist kurzlebig und nur einmal gültig.\n"
            "Erst danach ist die Anmeldung möglich.",
        )
        try:
            await self._app.bot.send_message(
                chat_id=int(chat_id),
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            self._log("ERROR", f"Account-Setup-Versand fehlgeschlagen: {type(exc).__name__}")
            return {
                "ok": False,
                "error": f"Telegram-Versand fehlgeschlagen ({type(exc).__name__}).",
            }
        return {"ok": True}

    async def _cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_chat or not update.effective_user:
            return
        args = list(getattr(context, "args", None) or [])
        message_text = str(update.effective_message.text or "")
        command = message_text.split(None, 1)[0].split("@", 1)[0].lower() if message_text else ""
        if command == "/start" and args and str(args[0]).startswith("account_"):
            await self._cmd_account_request_start(
                update,
                context,
                str(args[0])[len("account_"):],
            )
            return
        access = await self._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW)
        if not access:
            return

        chat_id = update.effective_chat.id
        user_id = update.effective_user.id
        is_grp = self._is_group_chat(update)

        perms = access.get("permissions", set())
        sections: List[str] = []

        identity_rows = [("USER-ID", str(user_id))]
        if is_grp:
            identity_rows.insert(0, ("CHAT-ID", str(chat_id)))
        identity_rows.append(("ROLLE", role_label(access.get("role")).upper()))
        identity_rows.append(("MODUS", str(access["mode"]).upper()))

        public_lines = [
            "▪ 📺 <code>/streamers</code> — Kanäle mit Live-Status &amp; Zuschauern",
            "▪ 🟢 <code>/live</code> — aktuell live Streamer anzeigen",
            "▪ 🎁 <code>/gifts [streamer]</code> — Gift-Ticker der letzten Geschenke",
            "▪ 📌 <code>/id</code> — eigene User- und Gruppen-ID prüfen",
        ]
        sections.append(bf.eyebrow("🌐 01 / ÖFFENTLICH") + "\n" + "\n".join(public_lines))

        if PERM_BOT_ANALYTICS_VIEW in perms:
            sections.append(
                bf.eyebrow("📊 02 / STATISTIK") + "\n"
                "▪ 📊 <code>/overview [heute|24h|7d|30d|all] [gruppe:&lt;name&gt;]</code> — Finanz-Dashboard\n"
                "▪ 📈 <code>/chart [@streamer|gruppe:&lt;name&gt;] [today|24h|7d|30d|gesamt] [eur|coins] [verlauf|streamer|tageszeit|geschenke|spender]</code> — Chart (Picker via 📺)\n"
                "▪ 📋 <code>/report [stunden] [gruppe:&lt;name&gt;]</code> — Gesamtbericht (optional je Gruppe)\n"
                "▪ 🔍 <code>/streamer &lt;username&gt; [stunden]</code> — Detailbericht\n"
                "▪ ⚙️ <code>/status</code> — Laufzeit-Status der TikTokLive-Worker"
            )

        if PERM_BOT_RADAR_VIEW in perms:
            sections.append(
                bf.eyebrow("🎯 03 / RADAR") + "\n"
                "▪ 🎯 <code>/radar [all|whale|shark|dolphin|vip]</code> — Spender-Radar\n"
                "▪ 🐋 <code>/whales [min_coins]</code> — Feed der Großspenden\n"
                "▪ 👤 <code>/donor &lt;username&gt;</code> — Spender-Dossier\n"
                "▪ ⭐ <code>/vip [add|remove &lt;user&gt;]</code> — VIP-Watchlist\n"
                "▪ 🔀 <code>/loyalty [tage]</code> — Frontenwechsler &amp; Überschneidungen"
            )

        admin_lines: List[str] = []
        if PERM_BOT_COLLAGE_RENDER in perms:
            admin_lines.append(
                "▪ 🖼️ <code>/collage</code> — Bilderkollage-Builder &amp; Presets (<code>/collage help</code> für SQL)"
            )
        if PERM_BOT_STREAMERS_MANAGE in perms:
            admin_lines.append("▪ ➕ <code>/add &lt;username&gt;</code> — Streamer anlegen")
            admin_lines.append("▪ ▶️ <code>/track</code> | ⏹️ <code>/stop &lt;username&gt;</code> — Worker steuern")
            admin_lines.append("▪ 🔔 <code>/alert &lt;@username&gt;</code> — Live-Alert in diesem Chat")
        if PERM_BOT_USERS_MANAGE in perms:
            admin_lines.append("▪ ✅ <code>/allow &lt;id|@user&gt; [rolle]</code> — Nutzer freischalten")
            admin_lines.append("▪ 🚫 <code>/revoke &lt;id|@user&gt;</code> — Zugriff entziehen")
            admin_lines.append("▪ 👥 <code>/users</code> — Nutzerliste &amp; Anfragen")
        if PERM_BOT_SETTINGS_MANAGE in perms:
            admin_lines.append("▪ 🔐 <code>/mode &lt;whitelist|public&gt;</code> — Zugriffsmodus")
        if admin_lines:
            sections.append(bf.eyebrow("🔐 04 / VERWALTUNG") + "\n" + "\n".join(admin_lines))

        text = (
            bf.eyebrow("📡 LIVE EARNINGS INTELLIGENCE")
            + "\n<b>🚀 WILLKOMMEN BEI TT-INTELLIGENCE</b>\n\n"
            "Echtzeit-Tracking von TikTok-Livestreams: Geschenke, Coins und "
            "Netto-Auszahlungen in <b>EUR (€)</b> und <b>USD ($)</b>.\n\n"
            + bf.kv_table(identity_rows)
            + "\n"
            + bf.rule()
            + "\n"
            + "\n\n".join(sections)
            + "\n\n"
            + bf.rule()
            + "\n"
            + bf.footer()
        )

        buttons = []
        webapp_url = (config.telegram_webapp_url or "").strip()
        if webapp_url:
            # Bewusst nur ein normaler URL-Button aufs Web-Panel: Die
            # Telegram-Mini-App (web_app-Button) wurde entfernt,
            # TELEGRAM_WEBAPP_URL bleibt als Web-Panel-Link erhalten.
            buttons.append([
                InlineKeyboardButton(
                    text="🌐 WEB-PANEL ÖFFNEN",
                    url=webapp_url,
                )
            ])

        reply_markup = InlineKeyboardMarkup(buttons) if buttons else None

        await self._send_with_optional_banner(
            bot=context.bot,
            chat_id=chat_id,
            html_text=text,
            banner_path=WELCOME_BANNER_PATH,
            reply_to_message_id=update.effective_message.message_id if is_grp else None,
            reply_markup=reply_markup,
        )

    async def _cmd_report(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_chat:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_ANALYTICS_VIEW):
            return

        hours = 24
        group: Optional[Dict[str, Any]] = None
        group_error = ""
        group_ref = ""
        group_parts: List[str] = []
        for raw in context.args or []:
            token = str(raw).strip()
            if token.isdigit():
                hours = max(1, min(720, int(token)))
                continue
            reference = self._group_reference(token)
            if reference:
                group_ref = reference
                group_parts = [reference]
            elif group_ref:
                group_parts.append(token)

        if group_parts:
            group_ref = " ".join(group_parts)
        if group_ref:
            group = await asyncio.to_thread(resolve_streamer_group, group_ref)
            if not group:
                group_error = group_ref

        if group_error:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_STATS,
                    bf.AREA_STATS,
                    "error",
                    "Gruppe nicht gefunden",
                    f"<code>{html.escape(str(group_error))}</code> ist keine bekannte Gruppe.\n"
                    "Gruppen werden im Web-Panel unter <b>Streamer-Gruppen</b> verwaltet.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        is_grp = self._is_group_chat(update)
        report = await asyncio.to_thread(
            generate_full_report_data, hours, False, (group or {}).get("id")
        )
        await self._send_with_optional_banner(
            bot=context.bot,
            chat_id=update.effective_chat.id,
            html_text=report["telegram_html"],
            banner_path=DAILY_REPORT_BANNER_PATH,
            reply_to_message_id=update.effective_message.message_id if is_grp else None,
        )

    async def _cmd_streamer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_ANALYTICS_VIEW):
            return

        if not context.args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_STATS,
                    bf.AREA_STATS,
                    ["<code>/streamer &lt;username&gt; [stunden]</code> — Detailbericht je Kanal"],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        identifier = context.args[0].strip().lstrip("@")
        hours = 24
        if len(context.args) > 1 and context.args[1].isdigit():
            hours = max(1, min(8760, int(context.args[1])))

        s_row = await asyncio.to_thread(get_streamer_by_id_or_username, identifier)
        if not s_row:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_STATS,
                    bf.AREA_STATS,
                    "error",
                    "Streamer nicht gefunden",
                    f"<code>@{html.escape(identifier)}</code> ist nicht in der Datenbank.\n"
                    "Verfügbare Streamer: <code>/streamers</code>",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        uname = s_row["username"]
        is_tracking = monitor_manager.is_tracking(uname)
        diag = monitor_manager.get_worker_diagnostics(uname)
        worker_state = diag["state"] if diag else ("live" if s_row.get("is_live") else "stopped")

        card = await asyncio.to_thread(
            build_streamer_bot_report,
            s_row,
            hours,
            is_tracking,
            worker_state,
        )

        live_str = bf.LIVE if card["is_live"] else bf.worker_status(card["worker_state"])
        top_g = (
            " · ".join(
                f"{g['gift_name']} ({g['total_coins']:,})" for g in card["top_gifts"][:3]
            )
            or "Keine"
        )
        top_u = (
            " · ".join(
                f"@{u['sender_username']} ({u['total_coins']:,})"
                for u in card["top_gifters"][:3]
            )
            or "Keine"
        )

        msg = (
            bf.header(bf.SEC_STATS, f"📊 STREAMER · {card['display_name']}")
            + f"\n{bf.handle(uname)} · {live_str} · {card['current_viewers']:,} Viewer\n"
            + bf.kv_table(
                [
                    ("NETTO", f"€ {card['period_eur_net']:,.2f}"),
                    ("USD", f"$ {card['period_usd_net']:,.2f}"),
                    ("BRUTTO", f"€ {card['period_eur_gross']:,.2f}"),
                    ("COINS", f"{card['period_coins']:,}"),
                    ("GIFTS", f"{card['period_gifts_sent']:,} / {card['period_unique_gifters']} GIFTER"),
                    ("PEAK", f"{card['period_peak_viewers']:,}"),
                    ("ZEITRAUM", f"{hours}H"),
                ]
            )
            + f"\n<b>TOP GIFTS</b>\n{html.escape(top_g)}\n"
            + f"<b>TOP SPENDER</b>\n{html.escape(top_u)}\n"
            + bf.rule()
            + f"\nALL-TIME: <code>{card['alltime_eur_net']:,.2f} €</code> · <code>{card['alltime_coins']:,}</code> Coins\n"
            + bf.footer()
        )
        await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @staticmethod
    def _format_relative_time(dt_val: Any) -> str:
        if not dt_val:
            return "nie"
        try:
            # Zeitstempel liegen als lokale (naive) Zeit in der DB – daher
            # datetime.now() statt utcnow(), sonst ist jede Relativzeit 1h falsch.
            now = datetime.now()
            if isinstance(dt_val, (int, float)):
                dt = datetime.fromtimestamp(dt_val)
            elif isinstance(dt_val, datetime):
                dt = dt_val.replace(tzinfo=None) if dt_val.tzinfo else dt_val
            elif isinstance(dt_val, str):
                clean = dt_val.replace("T", " ").replace("Z", "").split("+")[0].split(".")[0]
                dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S")
            else:
                return str(dt_val)

            diff = now - dt
            secs = max(0, int(diff.total_seconds()))
            if secs < 60:
                return f"vor {secs}s"
            mins = secs // 60
            if mins < 60:
                return f"vor {mins}m"
            hours = mins // 60
            if hours < 24:
                return f"vor {hours}h"
            days = hours // 24
            return f"vor {days}d"
        except Exception:
            return str(dt_val)

    # -----------------------------------------------------------------
    # INTERAKTIVE DASHBOARD & FINANZ-ÜBERSICHT (/overview)
    # -----------------------------------------------------------------
    def _format_overview_view(
        self, period: str = "today", group_id: Optional[int] = None
    ) -> Tuple[str, InlineKeyboardMarkup]:
        norm_period = period if period in ("today", "24h", "7d", "30d", "all") else "today"
        data = get_dashboard_overview(
            period=norm_period, force_refresh=True, group_id=group_id
        )
        totals = data.get("totals", {})
        streamers = data.get("streamers", [])
        group = data.get("selected_group") or {}
        group_name = str(group.get("name") or "")
        scope_suffix = f":{int(group_id)}" if group_id else ""

        period_labels = {
            "today": "Heute (seit 00:00 Uhr)",
            "24h": "Letzte 24 Stunden",
            "7d": "Letzte 7 Tage",
            "30d": "Letzte 30 Tage",
            "all": "Gesamt (All-Time)",
        }
        p_label = period_labels.get(norm_period, norm_period)

        eur_net = totals.get("eur_net", 0.0)
        usd_net = totals.get("usd_net", 0.0)
        eur_gross = totals.get("eur_gross", 0.0)
        usd_gross = totals.get("usd_gross", 0.0)
        total_coins = totals.get("total_coins", 0)
        live_count = totals.get("live_count", 0)
        streamer_count = totals.get("streamer_count", 0)
        total_gifts = totals.get("total_gifts_sent", 0)

        kpi_rows = [("ZEITRAUM", p_label.upper())]
        if group_name:
            kpi_rows.append(("GRUPPE", group_name.upper()))
        kpi_rows.extend(
            [
                ("NETTO", f"€ {eur_net:,.2f}"),
                ("USD", f"$ {usd_net:,.2f}"),
                ("BRUTTO", f"€ {eur_gross:,.2f}"),
                ("BRUTTO USD", f"$ {usd_gross:,.2f}"),
                ("COINS", f"{total_coins:,}"),
                ("GIFTS", f"{total_gifts:,}"),
                ("STREAMER", f"{live_count} LIVE / {streamer_count}"),
            ]
        )

        lines = [
            bf.header(bf.SEC_STATS, "📊 FINANZEN"),
            bf.kv_table(kpi_rows),
            bf.rule(),
            bf.eyebrow(
                f"🏆 TOP STREAMER · {p_label}"
                + (f" · GRUPPE {group_name.upper()}" if group_name else "")
            ),
        ]

        sorted_streamers = sorted(streamers, key=lambda s: int(s.get("total_coins") or 0), reverse=True)
        active_sorted = [s for s in sorted_streamers if int(s.get("total_coins") or 0) > 0]
        if not active_sorted:
            lines.append("<i>Keine Einnahmen in diesem Zeitraum verzeichnet.</i>")
        else:
            for idx, s in enumerate(active_sorted[:5], start=1):
                live_badge = " 🟢" if s.get("is_live") else ""
                s_coins = int(s.get("total_coins") or 0)
                s_eur = float(s.get("eur_net") or 0.0)
                lines.append(
                    f"<b>{bf.rank(idx)}</b>  {html.escape(s.get('display_name') or s['username'])}{live_badge}  "
                    f"<code>{s_eur:,.2f} €</code> · <code>{s_coins:,}</code>"
                )

        lines.append("\n" + bf.footer())
        text = "\n".join(lines)

        buttons = [
            [
                InlineKeyboardButton(f"{'✅ ' if norm_period == 'today' else '📅 '}HEUTE", callback_data=f"overview_period:today{scope_suffix}"),
                InlineKeyboardButton(f"{'✅ ' if norm_period == '24h' else '⏱ '}24H", callback_data=f"overview_period:24h{scope_suffix}"),
                InlineKeyboardButton(f"{'✅ ' if norm_period == '7d' else '🗓 '}7 TAGE", callback_data=f"overview_period:7d{scope_suffix}"),
            ],
            [
                InlineKeyboardButton(f"{'✅ ' if norm_period == '30d' else '🗓 '}30 TAGE", callback_data=f"overview_period:30d{scope_suffix}"),
                InlineKeyboardButton(f"{'✅ ' if norm_period == 'all' else '📈 '}GESAMT", callback_data=f"overview_period:all{scope_suffix}"),
                InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"overview_period:{norm_period}{scope_suffix}"),
            ],
        ]
        return text, InlineKeyboardMarkup(buttons)

    @staticmethod
    def _group_reference(token: Any) -> str:
        """Liest ``gruppe:<name>`` / ``group:<name>`` / ``g:<name>`` aus einem Argument."""
        text = str(token or "").strip()
        lowered = text.lower()
        for prefix in ("gruppe:", "group:", "g:"):
            if lowered.startswith(prefix):
                return text[len(prefix):].strip()
        return ""

    async def _cmd_overview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_ANALYTICS_VIEW):
            return

        period = "today"
        group: Optional[Dict[str, Any]] = None
        group_error = ""
        group_ref = ""
        group_parts: List[str] = []
        for raw in context.args or []:
            token = str(raw).strip()
            arg = token.lower()
            reference = self._group_reference(token)
            if reference:
                group_ref = reference
                group_parts = [reference]
            elif arg in ("today", "24h", "7d", "30d", "all"):
                period = arg
            elif arg in ("heute", "day"):
                period = "today"
            elif arg in ("woche", "week"):
                period = "7d"
            elif arg in ("monat", "month"):
                period = "30d"
            elif arg in ("gesamt", "total"):
                period = "all"
            elif group_ref:
                group_parts.append(token)

        if group_parts:
            group_ref = " ".join(group_parts)
        if group_ref:
            group = await asyncio.to_thread(resolve_streamer_group, group_ref)
            if not group:
                group_error = group_ref

        if group_error:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_STATS,
                    bf.AREA_STATS,
                    "error",
                    "Gruppe nicht gefunden",
                    f"<code>{html.escape(str(group_error))}</code> ist keine bekannte Gruppe.\n"
                    "Gruppen werden im Web-Panel unter <b>Streamer-Gruppen</b> verwaltet.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        text, markup = await asyncio.to_thread(
            self._format_overview_view, period, (group or {}).get("id")
        )
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # EINNAHMEN-CHART ALS TELEGRAM-HTML-WIDGET (/chart)
    # -----------------------------------------------------------------
    def _chart_file_id(self, digest: str) -> Optional[str]:
        file_id = self._chart_file_ids.get(digest)
        if file_id:
            self._chart_file_ids.move_to_end(digest)
        return file_id

    def _remember_chart_file_id(self, digest: str, file_id: Optional[str]) -> None:
        if not file_id:
            return
        self._chart_file_ids[digest] = file_id
        self._chart_file_ids.move_to_end(digest)
        while len(self._chart_file_ids) > 128:
            self._chart_file_ids.popitem(last=False)

    def _chart_bytes_io(self, image: Any) -> BytesIO:
        buffer = BytesIO(image.png)
        buffer.name = "chart.png"
        return buffer

    async def _send_chart_image(
        self,
        bot: Any,
        chat_id: int,
        image: Any,
        keyboard: Optional[InlineKeyboardMarkup] = None,
    ) -> Any:
        cached = self._chart_file_id(image.digest)
        try:
            message = await bot.send_photo(
                chat_id=chat_id,
                photo=cached or self._chart_bytes_io(image),
                caption=image.caption,
                reply_markup=keyboard,
            )
        except Exception:
            if not cached:
                raise
            self._chart_file_ids.pop(image.digest, None)
            message = await bot.send_photo(
                chat_id=chat_id,
                photo=self._chart_bytes_io(image),
                caption=image.caption,
                reply_markup=keyboard,
            )
        photos = getattr(message, "photo", None)
        if photos:
            self._remember_chart_file_id(image.digest, photos[-1].file_id)
        return message

    async def _edit_chart_image(
        self,
        bot: Any,
        chat_id: int,
        message_id: int,
        image: Any,
        keyboard: InlineKeyboardMarkup,
    ) -> bool:
        cached = self._chart_file_id(image.digest)
        sources: List[Tuple[str, Any]] = []
        if cached:
            sources.append(("file_id", cached))
        sources.append(("bytes", None))

        last_error: Optional[Exception] = None
        for kind, value in sources:
            media_source = value if kind == "file_id" else self._chart_bytes_io(image)
            try:
                result = await bot.edit_message_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    media=InputMediaPhoto(
                        media=media_source,
                        caption=image.caption,
                    ),
                    reply_markup=keyboard,
                )
                photos = getattr(result, "photo", None)
                if photos:
                    self._remember_chart_file_id(image.digest, photos[-1].file_id)
                return True
            except Exception as exc:
                if "not modified" in str(exc).lower():
                    return True
                if kind == "file_id":
                    self._chart_file_ids.pop(image.digest, None)
                last_error = exc
        if last_error:
            self._log("DEBUG", f"Chart-Bild konnte nicht editiert werden: {last_error}")
        return False

    async def _replace_chart_image(
        self,
        bot: Any,
        chat_id: int,
        old_message_id: int,
        image: Any,
        keyboard: InlineKeyboardMarkup,
    ) -> Any:
        if old_message_id and await self._edit_chart_image(
            bot, chat_id, old_message_id, image, keyboard
        ):
            return None
        message = await self._send_chart_image(bot, chat_id, image, keyboard)
        if old_message_id and message:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=old_message_id)
            except Exception as exc:
                self._log("DEBUG", f"Altes Chart-Bild konnte nicht gelöscht werden: {exc}")
        return message

    @staticmethod
    def _chart_view_suffix(view: str) -> str:
        norm_view = normalize_view(view)
        return "" if norm_view == "timeline" else f":{norm_view}"

    @staticmethod
    def _chart_scope_label(streamer_name: str, group_name: str) -> str:
        if group_name:
            return f"GRUPPE {group_name.upper()}"
        return f"@{streamer_name}" if streamer_name else "ALLE"

    def _chart_callback(
        self,
        streamer_id: Optional[int],
        period: str,
        metric: str,
        view: str,
        refresh: int = 0,
        group_id: Optional[int] = None,
    ) -> str:
        prefix = "chart_gview" if group_id else "chart_view"
        scope_id = int(group_id) if group_id else int(streamer_id or 0)
        return (
            f"{prefix}:{scope_id}:{period}:{metric}:{int(refresh)}"
            + self._chart_view_suffix(view)
        )

    def _chart_keyboard(
        self,
        period: str,
        metric: str,
        streamer_id: Optional[int] = None,
        view: str = "timeline",
        group_id: Optional[int] = None,
    ) -> InlineKeyboardMarkup:
        sid = int(streamer_id or 0)
        gid = int(group_id) if group_id else None
        norm_view = normalize_view(view)
        period_buttons = [
            InlineKeyboardButton(
                ("✅ " if key == period else "") + label,
                callback_data=self._chart_callback(sid, key, metric, norm_view, group_id=gid),
            )
            for key, label in (
                ("today", "HEUTE"),
                ("24h", "24H"),
                ("7d", "7 TAGE"),
                ("30d", "30 TAGE"),
            )
        ]
        metric_buttons = [
            InlineKeyboardButton(
                ("✅ " if metric == "eur" else "") + "€ NETTO",
                callback_data=self._chart_callback(sid, period, "eur", norm_view, group_id=gid),
            ),
            InlineKeyboardButton(
                ("✅ " if metric == "coins" else "") + "🪙 COINS",
                callback_data=self._chart_callback(sid, period, "coins", norm_view, group_id=gid),
            ),
            InlineKeyboardButton(
                "🔄",
                callback_data=self._chart_callback(
                    sid, period, metric, norm_view, refresh=1, group_id=gid
                ),
            ),
        ]
        rows: List[List[InlineKeyboardButton]] = [period_buttons, metric_buttons]

        view_buttons = [
            InlineKeyboardButton(
                ("✅ " if key == norm_view else "") + CHART_VIEW_LABELS[key],
                callback_data=self._chart_callback(sid, period, metric, key, group_id=gid),
            )
            for key in CHART_VIEWS
        ]
        rows.append(view_buttons[:3])
        rows.append(view_buttons[3:])

        picker_row = [
            InlineKeyboardButton(
                "📺 STREAMER",
                callback_data=(
                    f"chart_pick:{period}:{metric}"
                    + self._chart_view_suffix(norm_view)
                ),
            ),
            InlineKeyboardButton(
                "🖼️ KOLLAGE",
                callback_data=(
                    f"chart_collage:{self._encode_collage_scope(sid or None, gid)}:{period}:{metric}"
                ),
            ),
        ]
        if sid or gid:
            picker_row.append(
                InlineKeyboardButton(
                    "🌐 ALLE",
                    callback_data=self._chart_callback(0, period, metric, norm_view),
                )
            )
        rows.append(picker_row)
        return InlineKeyboardMarkup(rows)

    def _format_chart_picker(
        self,
        period: str,
        metric: str,
        page: int = 0,
        chart_message_id: int = 0,
        view: str = "timeline",
    ) -> Tuple[str, InlineKeyboardMarkup]:
        streamers = list_streamers_for_picker()
        groups = [g for g in list_streamer_groups() if g.get("member_count")]
        norm_view = normalize_view(view)
        suffix = self._chart_view_suffix(norm_view)
        entries: List[Tuple[str, Dict[str, Any]]] = [
            ("group", g) for g in groups
        ] + [("streamer", streamer) for streamer in streamers]
        page_size = 8
        total_pages = max(1, (len(entries) + page_size - 1) // page_size)
        page = max(0, min(int(page), total_pages - 1))
        start = page * page_size
        visible = entries[start : start + page_size]

        period_label = {
            "today": "HEUTE",
            "24h": "24 H",
            "7d": "7 TAGE",
            "30d": "30 TAGE",
        }.get(period, period.upper())
        metric_label = "NETTO (EUR)" if metric == "eur" else "COINS"

        text = "\n".join(
            [
                bf.header(bf.SEC_STATS, "📺 STREAMER"),
                "<b>CHART NACH STREAMER</b>",
                bf.kv_table(
                    [
                        ("ZEITRAUM", period_label),
                        ("METRIK", metric_label),
                        ("ANSICHT", CHART_VIEW_LABELS.get(norm_view, "VERLAUF")),
                        ("GRUPPEN", str(len(groups))),
                        ("STREAMER", str(len(streamers))),
                        ("SEITE", f"{page + 1}/{total_pages}"),
                    ]
                ),
                "<i>Wähle eine Gruppe oder einen Streamer für die grafische Ansicht.</i>",
            ]
        )

        buttons: List[List[InlineKeyboardButton]] = []
        row: List[InlineKeyboardButton] = []
        for kind, item in visible:
            if kind == "group":
                gid = int(item.get("id") or 0)
                name = str(item.get("name") or "").strip()
                label = f"👥 {name} ({int(item.get('member_count') or 0)})"
                if len(label) > 30:
                    label = label[:29] + "…"
                callback = f"chart_group:{gid}:{period}:{metric}:{chart_message_id}{suffix}"
            else:
                sid = int(item.get("id") or 0)
                username = str(item.get("username") or "").strip()
                label = ("🟢 " if item.get("is_live") else "") + f"@{username}"
                if len(label) > 30:
                    label = label[:29] + "…"
                callback = f"chart_stream:{sid}:{period}:{metric}:{chart_message_id}{suffix}"
            row.append(InlineKeyboardButton(label, callback_data=callback))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        nav: List[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    "◀️",
                    callback_data=f"chart_page:{page - 1}:{period}:{metric}:{chart_message_id}{suffix}",
                )
            )
        if page < total_pages - 1:
            nav.append(
                InlineKeyboardButton(
                    "▶️",
                    callback_data=f"chart_page:{page + 1}:{period}:{metric}:{chart_message_id}{suffix}",
                )
            )
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("✖️ ABBRECHEN", callback_data="chart_cancel:0")])
        return text, InlineKeyboardMarkup(buttons)

    def _format_chart_summary(self, chart: Any, note: str = "") -> str:
        metric_value = (
            f"€ {format_eur(chart.total)}"
            if chart.metric == "eur"
            else f"{format_coins(chart.total)} Coins"
        )
        peak_value = (
            f"€ {format_eur(chart.peak)}"
            if chart.metric == "eur"
            else f"{format_coins(chart.peak)} Coins"
        )
        lines = [
            bf.header(bf.SEC_STATS, "📈 EINNAHMEN-CHART"),
            bf.kv_table(
                [
                    *(
                        [("GRUPPE", str(getattr(chart, "group_name", "")))]
                        if getattr(chart, "group_name", "")
                        else []
                    ),
                    *(
                        [("STREAMER", f"@{chart.streamer_name}")]
                        if getattr(chart, "streamer_name", "")
                        else []
                    ),
                    ("ANSICHT", getattr(chart, "view_label", "VERLAUF")),
                    ("ZEITRAUM", chart.period_label),
                    ("METRIK", chart.metric_label),
                    ("SUMME", metric_value),
                    ("PEAK", peak_value),
                    ("PUNKTE", str(chart.points)),
                ]
            ),
        ]
        if note:
            lines.extend([bf.rule(), note])
        lines.extend(["\n" + bf.footer()])
        return "\n".join(lines)

    def _build_chart_summary(
        self,
        period: str,
        metric: str,
        streamer_id: Optional[int] = None,
        streamer_name: str = "",
        note: str = "",
        view: str = "timeline",
        group_id: Optional[int] = None,
        group_name: str = "",
    ) -> str:
        return self._format_chart_summary(
            build_chart_widget(
                period,
                metric,
                streamer_id,
                streamer_name,
                view=view,
                group_id=group_id,
                group_name=group_name,
            ),
            note,
        )

    async def _send_chart_widget(
        self,
        bot: Any,
        chat_id: int,
        chart: Any,
        keyboard: InlineKeyboardMarkup,
    ) -> Optional[int]:
        # PTB 22.8 kennt sendWidget (Bot API 10.4) noch nicht; do_api_request
        # ist der offizielle Weg für neue Methoden.
        result = await bot.do_api_request(
            "sendWidget",
            api_kwargs={
                "chat_id": chat_id,
                "html": chart.html,
                "caption": chart.caption,
                "height": chart.height,
                "reply_markup": keyboard,
            },
        )
        if isinstance(result, dict) and result.get("message_id"):
            return int(result["message_id"])
        return None

    async def _replace_chart_widget(
        self,
        bot: Any,
        chat_id: int,
        old_message_id: int,
        chart: Any,
        keyboard: InlineKeyboardMarkup,
    ) -> None:
        new_message_id = await self._send_chart_widget(bot, chat_id, chart, keyboard)
        if not new_message_id or not old_message_id:
            return
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old_message_id)
        except Exception as exc:
            self._log("DEBUG", f"Altes Chart-Widget konnte nicht gelöscht werden: {exc}")

    async def _render_chart_scope(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        query: Any,
        period: str,
        metric: str,
        view: str,
        *,
        streamer_id: Optional[int] = None,
        group_id: Optional[int] = None,
        force_refresh: bool = False,
        chart_message_id: Optional[int] = None,
        delete_picker: bool = False,
    ) -> None:
        """Rendert ein Chart für Streamer, Gruppe oder Gesamt-Scope neu."""
        if not query.message:
            return
        streamer_name = ""
        group_name = ""
        try:
            if group_id:
                group = await asyncio.to_thread(get_streamer_group, group_id)
                if not group:
                    await query.answer("Gruppe nicht gefunden.", show_alert=True)
                    return
                group_name = str(group.get("name") or "")
            elif streamer_id:
                streamer_row = await asyncio.to_thread(
                    get_streamer_by_id_or_username, streamer_id
                )
                if not streamer_row:
                    await query.answer(
                        "Streamer nicht gefunden. Bitte /streamers prüfen.",
                        show_alert=True,
                    )
                    return
                streamer_name = str(streamer_row.get("username") or "")
        except Exception as exc:
            self._log("ERROR", f"Chart-Scope-Auflösung fehlgeschlagen: {exc}")
            return

        target_message_id = (
            int(chart_message_id)
            if chart_message_id is not None
            else int(query.message.message_id)
        )
        chat_id = int(query.message.chat_id)
        try:
            keyboard = self._chart_keyboard(
                period, metric, streamer_id, view, group_id
            )
            if config.telegram_chart_renderer == "image":
                image = await asyncio.to_thread(
                    build_chart_image,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    force_refresh,
                    view,
                    group_id,
                    group_name,
                )
                await self._replace_chart_image(
                    context.bot, chat_id, target_message_id, image, keyboard
                )
            else:
                chart = await asyncio.to_thread(
                    build_chart_widget,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    force_refresh,
                    view,
                    group_id,
                    group_name,
                )
                await self._replace_chart_widget(
                    context.bot, chat_id, target_message_id, chart, keyboard
                )
            if delete_picker:
                try:
                    await context.bot.delete_message(
                        chat_id=chat_id,
                        message_id=int(query.message.message_id),
                    )
                except Exception as exc:
                    self._log("DEBUG", f"Picker konnte nicht gelöscht werden: {exc}")
        except Exception as exc:
            self._log("ERROR", f"Chart-Update fehlgeschlagen: {type(exc).__name__}: {exc}")

    def _parse_chart_args(
        self, args: Optional[List[str]]
    ) -> Tuple[str, str, Optional[str], str, str]:
        period = "24h"
        metric = "eur"
        streamer: Optional[str] = None
        view = "timeline"
        group_ref = ""
        group_parts: List[str] = []
        for raw in args or []:
            text = str(raw).strip()
            arg = text.lower()
            reference = self._group_reference(text)
            if reference:
                group_ref = reference
                group_parts = [reference]
            elif arg in ("today", "heute", "day"):
                period = "today"
            elif arg in ("24h", "24"):
                period = "24h"
            elif arg in ("7d", "woche", "week"):
                period = "7d"
            elif arg in ("30d", "monat", "month"):
                period = "30d"
            elif arg in ("gesamt", "total", "alltime", "all-time"):
                period = "all"
            elif arg in ("eur", "euro", "€", "netto"):
                metric = "eur"
            elif arg in ("coins", "coin", "diamonds"):
                metric = "coins"
            elif arg in ("all", "alle", "global"):
                streamer = None
            elif not text.startswith("@") and is_view_alias(arg):
                view = normalize_view(arg)
            elif group_ref:
                # Mehrwortige Gruppennamen: /chart gruppe:Team Alpha 7d
                group_parts.append(text)
            elif streamer is None:
                streamer = arg.lstrip("@")
        return (
            period,
            metric,
            streamer,
            view,
            " ".join(group_parts) if group_parts else group_ref,
        )

    async def _cmd_chart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_chat:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_ANALYTICS_VIEW):
            return

        period, metric, streamer_arg, view, group_ref = self._parse_chart_args(context.args)
        streamer_id: Optional[int] = None
        streamer_name = ""
        group_id: Optional[int] = None
        group_name = ""
        if group_ref:
            group = await asyncio.to_thread(resolve_streamer_group, group_ref)
            if not group:
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_STATS,
                        bf.AREA_STATS,
                        "error",
                        "Gruppe nicht gefunden",
                        f"<b>{html.escape(group_ref)}</b> ist keine bekannte Gruppe.\n\n"
                        "Gruppen werden im Web-Panel unter <b>Streamer-Gruppen</b> verwaltet.",
                    ),
                    parse_mode=ParseMode.HTML,
                )
                return
            group_id = int(group["id"])
            group_name = str(group.get("name") or "")
        elif streamer_arg:
            streamer_row = await asyncio.to_thread(
                get_streamer_by_id_or_username, streamer_arg
            )
            if not streamer_row:
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_STATS,
                        bf.AREA_STATS,
                        "error",
                        "Streamer nicht gefunden",
                        f"<b>@{html.escape(streamer_arg)}</b> ist nicht in der Datenbank.\n\n"
                        "Verfügbare Streamer: <code>/streamers</code>\n"
                        "Globaler Chart: <code>/chart</code>",
                    ),
                    parse_mode=ParseMode.HTML,
                )
                return
            streamer_id = int(streamer_row["id"])
            streamer_name = str(streamer_row.get("username") or streamer_arg)

        chat_type = getattr(update.effective_chat, "type", "")

        if not config.telegram_widget_charts:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_STATS,
                    bf.AREA_STATS,
                    "warn",
                    "Charts deaktiviert",
                    "Aktiviere <code>TELEGRAM_WIDGET_CHARTS=1</code>, um Charts zu nutzen.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        use_image = config.telegram_chart_renderer == "image"

        # Widgets sind in Produktion ausschliesslich im Privatchat verfuegbar.
        # Bilder (PNG) funktionieren dagegen in jedem Chat.
        if not use_image and str(chat_type) != "private":
            try:
                chart = await asyncio.to_thread(
                    build_chart_widget,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    False,
                    view,
                    group_id,
                    group_name,
                )
                text = self._format_chart_summary(
                    chart,
                    "<i>Interaktive Widget-Charts sind in Produktion nur im "
                    "Privatchat mit dem Bot verfügbar. Öffne <code>/chart</code> "
                    "dort für die grafische Ansicht.</i>",
                )
            except Exception as exc:
                self._log("ERROR", f"Chart-Fallback fehlgeschlagen: {type(exc).__name__}: {exc}")
                text = self._chart_failure_text(period)
            await update.effective_message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        try:
            try:
                await context.bot.send_chat_action(
                    chat_id=int(update.effective_chat.id),
                    action="upload_photo",
                )
            except Exception:
                pass
            started_at = time.perf_counter()
            keyboard = self._chart_keyboard(
                period, metric, streamer_id, view, group_id
            )
            if use_image:
                image = await asyncio.to_thread(
                    build_chart_image,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    False,
                    view,
                    group_id,
                    group_name,
                )
                elapsed = time.perf_counter() - started_at
                self._log(
                    "DEBUG",
                    f"Chart-Bild {view}/{period}/{metric} "
                    f"für {self._chart_scope_label(streamer_name, group_name)} "
                    f"geladen in {elapsed:.2f}s "
                    f"({image.points} Punkte, {len(image.png)} Bytes).",
                )
                await self._send_chart_image(
                    context.bot,
                    int(update.effective_chat.id),
                    image,
                    keyboard,
                )
            else:
                chart = await asyncio.to_thread(
                    build_chart_widget,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    False,
                    view,
                    group_id,
                    group_name,
                )
                elapsed = time.perf_counter() - started_at
                self._log(
                    "DEBUG",
                    f"Chart-Widget {view}/{period}/{metric} "
                    f"für {self._chart_scope_label(streamer_name, group_name)} "
                    f"geladen in {elapsed:.2f}s ({chart.points} Punkte).",
                )
                await self._send_chart_widget(
                    context.bot,
                    int(update.effective_chat.id),
                    chart,
                    keyboard,
                )
        except Exception as exc:
            self._log("ERROR", f"Chart-Versand fehlgeschlagen: {type(exc).__name__}: {exc}")
            try:
                text = await asyncio.to_thread(
                    self._build_chart_summary,
                    period,
                    metric,
                    streamer_id,
                    streamer_name,
                    "<i>Das Chart konnte nicht gesendet werden. "
                    "Hier die Kennzahlen als Text.</i>",
                    view,
                    group_id,
                    group_name,
                )
            except Exception:
                text = self._chart_failure_text(period)
            await update.effective_message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

    @staticmethod
    def _raw_command_args(update: Update, context: ContextTypes.DEFAULT_TYPE) -> List[str]:
        """Liest Argumente möglichst quote-sicher aus dem Rohtext eines Slash-Befehls."""
        message = getattr(update, "effective_message", None)
        text = str(getattr(message, "text", "") or "").strip()
        if text.startswith("/"):
            parts = text.split(None, 1)
            rest = parts[1] if len(parts) > 1 else ""
            try:
                return shlex.split(rest)
            except ValueError:
                pass
        return list(context.args or [])

    @staticmethod
    def _sql_quote(value: str) -> str:
        """Quoted-Bezeichner für die SQL-DSL (shlex-kompatibel)."""
        text = str(value or "").replace("\\", "\\\\").replace('"', '\\"')
        return f'"{text}"'

    def _collage_examples(
        self,
        streamers: Optional[List[Dict[str, Any]]] = None,
        groups: Optional[List[Dict[str, Any]]] = None,
    ) -> List[str]:
        """Erzeugt SQL-Beispiele aus den tatsächlich vorhandenen Daten."""
        streamer_names: List[str] = []
        for row in streamers or []:
            username = str(row.get("username") or "").strip().lstrip("@")
            if username and username not in streamer_names:
                streamer_names.append(username)

        group_names: List[str] = []
        for group in groups or []:
            name = str(group.get("name") or "").strip()
            if (
                name
                and int(group.get("member_count") or 0) > 0
                and name not in group_names
            ):
                group_names.append(name)

        examples: List[str] = []
        if streamer_names:
            first = html.escape(streamer_names[0], quote=False)
            examples.append(
                f"▪ <code>/collage SELECT verlauf, streamer, tageszeit, geschenke "
                f"FROM @{first} WHERE 7d AND eur GRID 2x2</code>"
            )
            examples.append(
                "▪ <code>/collage SELECT cards FROM ALL WHERE all AND eur "
                "TITLE 'ALLE STREAMER · GESAMT'</code>"
            )
        if group_names:
            group = html.escape(self._sql_quote(group_names[0]), quote=False)
            examples.append(
                f"▪ <code>/collage SELECT streamer, geschenke, spender "
                f"FROM GROUP {group} WHERE 30d AND coins</code>"
            )
        if len(streamer_names) >= 2:
            first = html.escape(streamer_names[0], quote=False)
            second = html.escape(streamer_names[1], quote=False)
            examples.append(
                f"▪ <code>/collage SELECT verlauf AS 'TOP 1' FROM @{first} "
                f"WHERE 24h AND eur UNION ALL SELECT verlauf AS 'TOP 2' "
                f"FROM @{second} WHERE 24h AND coins GRID 2x1</code>"
            )
        if not examples:
            examples.append(
                "▪ Noch keine Streamer oder Gruppen vorhanden. "
                "Nach <code>/add</code> erscheinen hier automatisch echte Beispiele."
            )
        return examples

    def _collage_help_text(
        self,
        streamers: Optional[List[Dict[str, Any]]] = None,
        groups: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        max_tiles = int(config.telegram_collage_max_tiles or 9)
        cooldown = int(config.telegram_collage_cooldown_seconds or 0)
        return "\n".join(
            [
                bf.header(bf.SEC_ADMIN, "🖼️ BILDERKOLLAGE"),
                "<b>MEHRERE CHART-ANSICHTEN IN EINEM BILD</b>",
                bf.kv_table(
                    [
                        ("RECHT", "bot.collage.render"),
                        ("MAX KACHELN", str(max_tiles)),
                        ("RASTER", "1x1 bis 3x3"),
                        ("COOLDOWN", f"{cooldown} s"),
                    ]
                ),
                bf.rule(),
                "<b>SQL-MODUS</b>",
                "<code>/collage SELECT ansichten FROM scope "
                "WHERE 7d AND eur GRID 2x2 TITLE '...'</code>",
                "▪ <b>Ansichten:</b> <code>verlauf, streamer, tageszeit, "
                "geschenke, spender, stundenlohn</code>",
                "▪ <b>Scope:</b> <code>@name</code>, <code>STREAMER name</code>, "
                "<code>GROUP \"Team Name\"</code>, <code>ALL</code>",
                "▪ <b>WHERE:</b> <code>period=7d AND metric=eur</code> "
                "oder kurz <code>7d AND eur</code>; Zeiträume "
                "<code>today, 24h, 7d, 30d, all</code>",
                "▪ <b>STREAMER-GRID:</b> <code>SELECT cards FROM ALL WHERE all AND eur</code> "
                "— alle Streamer als Karten auf einem Bild",
                "▪ <b>UNION ALL:</b> weitere Kacheln mit eigenem "
                "<code>FROM</code>/<code>WHERE</code> und <code>AS 'Label'</code>",
                "▪ <b>Optional:</b> <code>GRID</code>/<code>LAYOUT</code>, "
                "<code>TITLE</code>, <code>REFRESH</code>",
                "<i>Die klassische Syntax <code>/collage @name 7d eur 2x2</code> "
                "bleibt weiterhin gültig.</i>",
                "",
                "<b>BEISPIELE AUS DEINER INSTANZ</b>",
                *self._collage_examples(streamers, groups),
            ]
        )

    async def _resolve_collage_tiles(
        self, request: CollageRequest
    ) -> List[CollageTile]:
        """Löst Scope-Referenzen der Kacheln gegen die Datenbank auf."""
        group_cache: Dict[str, Any] = {}
        streamer_cache: Dict[str, Any] = {}
        resolved: List[CollageTile] = []

        for tile in request.tiles:
            scope = str(tile.scope_ref or "").strip()
            streamer_id: Optional[int] = None
            streamer_name = ""
            group_id: Optional[int] = None
            group_name = ""
            lowered = scope.lower()

            if lowered.startswith(("gruppe:", "group:", "g:")):
                name = scope.split(":", 1)[1].strip()
                key = name.lower()
                if key not in group_cache:
                    group_cache[key] = await asyncio.to_thread(
                        resolve_streamer_group, name
                    )
                group = group_cache[key]
                if not group:
                    raise CollageError(f"Gruppe '{name}' nicht gefunden.")
                group_id = int(group["id"])
                group_name = str(group.get("name") or name)
            elif scope:
                username = scope.lstrip("@").strip()
                key = username.lower()
                if key not in streamer_cache:
                    streamer_cache[key] = await asyncio.to_thread(
                        get_streamer_by_id_or_username, username
                    )
                row = streamer_cache[key]
                if not row:
                    raise CollageError(f"Streamer @{username} nicht gefunden.")
                streamer_id = int(row["id"])
                streamer_name = str(row.get("username") or username)

            resolved.append(
                CollageTile(
                    view=tile.view,
                    period=tile.period,
                    metric=tile.metric,
                    streamer_id=streamer_id,
                    streamer_name=streamer_name,
                    group_id=group_id,
                    group_name=group_name,
                    label=tile.label,
                )
            )
        return resolved

    _COLLAGE_DEFAULT_MASK = 15

    @staticmethod
    def _encode_collage_scope(
        streamer_id: Optional[int], group_id: Optional[int]
    ) -> str:
        if group_id:
            return f"g{int(group_id)}"
        if streamer_id:
            return f"s{int(streamer_id)}"
        return "a"

    @staticmethod
    def _decode_collage_scope(scope_token: str) -> Tuple[Optional[int], Optional[int]]:
        tok = str(scope_token or "").strip().lower()
        if tok.startswith("g") and tok[1:].isdigit():
            val = int(tok[1:])
            return None, val or None
        if tok.startswith("s") and tok[1:].isdigit():
            val = int(tok[1:])
            return val or None, None
        return None, None

    @staticmethod
    def _collage_views_from_mask(mask: int) -> List[str]:
        views = [view for idx, view in enumerate(CHART_VIEWS) if mask & (1 << idx)]
        return views or ["timeline"]

    @staticmethod
    def _collage_mask_from_views(views: Sequence[str]) -> int:
        mask = 0
        for idx, view in enumerate(CHART_VIEWS):
            if view in views:
                mask |= 1 << idx
        return mask or 1

    def _collage_result_keyboard(
        self,
        scope_token: str,
        period: str,
        metric: str,
        mask: int,
        *,
        is_cards: bool = False,
    ) -> InlineKeyboardMarkup:
        periods = (
            ("today", "HEUTE"),
            ("24h", "24H"),
            ("7d", "7 TAGE"),
            ("30d", "30 TAGE"),
            ("all", "GESAMT"),
        )
        if is_cards:
            period_row = [
                InlineKeyboardButton(
                    ("✅ " if p == period else "") + lbl,
                    callback_data=f"collage_cards:{p}:{metric}:0",
                )
                for p, lbl in periods
            ]
            action_row = [
                InlineKeyboardButton(
                    ("✅ " if metric == "eur" else "") + "€ NETTO",
                    callback_data=f"collage_cards:{period}:eur:0",
                ),
                InlineKeyboardButton(
                    ("✅ " if metric == "coins" else "") + "🪙 COINS",
                    callback_data=f"collage_cards:{period}:coins:0",
                ),
                InlineKeyboardButton(
                    "🔄",
                    callback_data=f"collage_cards:{period}:{metric}:1",
                ),
                InlineKeyboardButton(
                    "🎛️ MENÜ",
                    callback_data=f"collage_edit:a:{period}:{metric}:{self._COLLAGE_DEFAULT_MASK}",
                ),
            ]
            return InlineKeyboardMarkup([period_row, action_row])

        period_row = [
            InlineKeyboardButton(
                ("✅ " if p == period else "") + lbl,
                callback_data=f"collage_run:{scope_token}:{p}:{metric}:{mask}:0",
            )
            for p, lbl in periods
        ]
        action_row = [
            InlineKeyboardButton(
                ("✅ " if metric == "eur" else "") + "€ NETTO",
                callback_data=f"collage_run:{scope_token}:{period}:eur:{mask}:0",
            ),
            InlineKeyboardButton(
                ("✅ " if metric == "coins" else "") + "🪙 COINS",
                callback_data=f"collage_run:{scope_token}:{period}:coins:{mask}:0",
            ),
            InlineKeyboardButton(
                "🔄",
                callback_data=f"collage_run:{scope_token}:{period}:{metric}:{mask}:1",
            ),
            InlineKeyboardButton(
                "🎛️ ANPASSEN",
                callback_data=f"collage_edit:{scope_token}:{period}:{metric}:{mask}",
            ),
        ]
        return InlineKeyboardMarkup([period_row, action_row])

    def _resolve_scope_display(self, scope_token: str) -> str:
        streamer_id, group_id = self._decode_collage_scope(scope_token)
        if group_id:
            group = get_streamer_group(group_id)
            if group:
                return f"GRUPPE {group.get('name') or group_id}"
        elif streamer_id:
            row = get_streamer_by_id_or_username(streamer_id)
            if row:
                return f"@{row.get('username') or streamer_id}"
        return "ALLE STREAMER"

    def _format_collage_builder(
        self,
        scope_token: str = "a",
        period: str = "24h",
        metric: str = "eur",
        mask: int = _COLLAGE_DEFAULT_MASK,
    ) -> Tuple[str, InlineKeyboardMarkup]:
        views = self._collage_views_from_mask(mask)
        norm_mask = self._collage_mask_from_views(views)
        cols, rows = infer_grid(len(views))
        scope_label = self._resolve_scope_display(scope_token)
        period_label = {
            "today": "HEUTE",
            "24h": "24 H",
            "7d": "7 TAGE",
            "30d": "30 TAGE",
            "all": "GESAMT",
        }.get(period, period.upper())
        metric_label = "NETTO (EUR)" if metric == "eur" else "COINS"
        view_names = ", ".join(CHART_VIEW_LABELS.get(v, v.upper()) for v in views)

        text = "\n".join(
            [
                bf.header(bf.SEC_ADMIN, "🖼️ BILDERKOLLAGE"),
                "<b>SCHNELLSTART &amp; KONFIGURATOR</b>",
                bf.kv_table(
                    [
                        ("SCOPE", scope_label),
                        ("ZEITRAUM", period_label),
                        ("METRIK", metric_label),
                        ("ANSICHTEN", f"{len(views)} ({view_names})"),
                        ("RASTER", f"{cols}×{rows}"),
                    ]
                ),
                "<i>Wähle ein Preset für 1-Tap-Erstellung oder passe Scope, Zeitraum und Ansichten an.</i>",
            ]
        )

        presets_row = [
            InlineKeyboardButton(
                "📊 2×2 STANDARD",
                callback_data=f"collage_run:{scope_token}:{period}:{metric}:15:0",
            ),
            InlineKeyboardButton(
                "🏆 6er-KOMPLETT",
                callback_data=f"collage_run:{scope_token}:{period}:{metric}:63:0",
            ),
            InlineKeyboardButton(
                "🃏 STREAMER-GRID",
                callback_data=f"collage_cards:{period}:{metric}:0",
            ),
        ]
        period_row = [
            InlineKeyboardButton(
                ("✅ " if p == period else "") + lbl,
                callback_data=f"collage_cfg:{scope_token}:{p}:{metric}:{norm_mask}",
            )
            for p, lbl in (
                ("today", "HEUTE"),
                ("24h", "24H"),
                ("7d", "7 TAGE"),
                ("30d", "30 TAGE"),
                ("all", "GESAMT"),
            )
        ]
        scope_row = [
            InlineKeyboardButton(
                ("✅ " if metric == "eur" else "") + "€ NETTO",
                callback_data=f"collage_cfg:{scope_token}:{period}:eur:{norm_mask}",
            ),
            InlineKeyboardButton(
                ("✅ " if metric == "coins" else "") + "🪙 COINS",
                callback_data=f"collage_cfg:{scope_token}:{period}:coins:{norm_mask}",
            ),
            InlineKeyboardButton(
                "📺 SCOPE",
                callback_data=f"collage_pick:0:{period}:{metric}:{norm_mask}",
            ),
        ]
        if scope_token != "a":
            scope_row.append(
                InlineKeyboardButton(
                    "🌐 ALLE",
                    callback_data=f"collage_cfg:a:{period}:{metric}:{norm_mask}",
                )
            )

        view_buttons = [
            InlineKeyboardButton(
                ("✅ " if (norm_mask & (1 << idx)) else "⬜ ") + CHART_VIEW_LABELS[view],
                callback_data=f"collage_cfg:{scope_token}:{period}:{metric}:{norm_mask ^ (1 << idx) or (1 << idx)}",
            )
            for idx, view in enumerate(CHART_VIEWS)
        ]
        action_row = [
            InlineKeyboardButton(
                f"🖼️ ERSTELLEN ({cols}×{rows})",
                callback_data=f"collage_run:{scope_token}:{period}:{metric}:{norm_mask}:0",
            ),
            InlineKeyboardButton("📖 SQL-HILFE", callback_data="collage_help:0"),
            InlineKeyboardButton("✖️", callback_data="collage_cancel:0"),
        ]
        buttons = [
            presets_row,
            period_row,
            scope_row,
            view_buttons[:3],
            view_buttons[3:],
            action_row,
        ]
        return text, InlineKeyboardMarkup(buttons)

    def _format_collage_picker(
        self,
        page: int,
        period: str,
        metric: str,
        mask: int,
    ) -> Tuple[str, InlineKeyboardMarkup]:
        streamers = list_streamers_for_picker()
        groups = [g for g in list_streamer_groups() if g.get("member_count")]
        entries: List[Tuple[str, Dict[str, Any]]] = [
            ("group", g) for g in groups
        ] + [("streamer", s) for s in streamers]
        page_size = 8
        total_pages = max(1, (len(entries) + page_size - 1) // page_size)
        page = max(0, min(int(page), total_pages - 1))
        visible = entries[page * page_size : (page + 1) * page_size]

        text = "\n".join(
            [
                bf.header(bf.SEC_ADMIN, "📺 SCOPE WÄHLEN"),
                "<b>KOLLAGE NACH STREAMER ODER GRUPPE</b>",
                bf.kv_table(
                    [
                        ("GRUPPEN", str(len(groups))),
                        ("STREAMER", str(len(streamers))),
                        ("SEITE", f"{page + 1}/{total_pages}"),
                    ]
                ),
            ]
        )
        buttons: List[List[InlineKeyboardButton]] = []
        row: List[InlineKeyboardButton] = []
        for kind, item in visible:
            if kind == "group":
                gid = int(item.get("id") or 0)
                name = str(item.get("name") or "").strip()
                label = f"👥 {name} ({int(item.get('member_count') or 0)})"
                if len(label) > 30:
                    label = label[:29] + "…"
                cb = f"collage_cfg:g{gid}:{period}:{metric}:{mask}"
            else:
                sid = int(item.get("id") or 0)
                username = str(item.get("username") or "").strip()
                label = ("🟢 " if item.get("is_live") else "") + f"@{username}"
                if len(label) > 30:
                    label = label[:29] + "…"
                cb = f"collage_cfg:s{sid}:{period}:{metric}:{mask}"
            row.append(InlineKeyboardButton(label, callback_data=cb))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        nav: List[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    "◀️",
                    callback_data=f"collage_page:{page - 1}:{period}:{metric}:{mask}",
                )
            )
        if page < total_pages - 1:
            nav.append(
                InlineKeyboardButton(
                    "▶️",
                    callback_data=f"collage_page:{page + 1}:{period}:{metric}:{mask}",
                )
            )
        if nav:
            buttons.append(nav)
        buttons.append(
            [
                InlineKeyboardButton(
                    "🌐 ALLE STREAMER",
                    callback_data=f"collage_cfg:a:{period}:{metric}:{mask}",
                ),
                InlineKeyboardButton("✖️ ABBRECHEN", callback_data="collage_cancel:0"),
            ]
        )
        return text, InlineKeyboardMarkup(buttons)

    async def _render_collage_from_state(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        user_id: int,
        scope_token: str,
        period: str,
        metric: str,
        mask: int,
        *,
        is_cards: bool = False,
        force_refresh: bool = False,
        edit_message_id: Optional[int] = None,
        delete_message_id: Optional[int] = None,
        reply_target: Any = None,
    ) -> None:
        now = time.monotonic()
        cooldown = int(config.telegram_collage_cooldown_seconds or 0)
        last_run = self._collage_last_run.get(user_id, 0.0)
        if cooldown and (now - last_run) < cooldown:
            remaining = cooldown - (now - last_run)
            if reply_target:
                await reply_target.answer(
                    f"Bitte {remaining:.1f} s warten.", show_alert=True
                )
            return

        if self._collage_lock is None:
            self._collage_lock = asyncio.Lock()
        if self._collage_lock.locked():
            if reply_target:
                await reply_target.answer(
                    "Eine Kollage wird bereits gerendert.", show_alert=True
                )
            return

        async with self._collage_lock:
            self._collage_last_run[user_id] = time.monotonic()
            try:
                await context.bot.send_chat_action(
                    chat_id=chat_id, action="upload_photo"
                )
            except Exception:
                pass

            try:
                if is_cards:
                    image = await asyncio.to_thread(
                        build_streamer_grid,
                        period,
                        metric,
                        "",
                        force_refresh,
                    )
                    keyboard = self._collage_result_keyboard(
                        "a", period, metric, self._COLLAGE_DEFAULT_MASK, is_cards=True
                    )
                else:
                    streamer_id, group_id = self._decode_collage_scope(scope_token)
                    streamer_name = ""
                    group_name = ""
                    if group_id:
                        grp = await asyncio.to_thread(get_streamer_group, group_id)
                        if not grp:
                            raise CollageError("Gruppe nicht gefunden.")
                        group_name = str(grp.get("name") or "")
                    elif streamer_id:
                        s_row = await asyncio.to_thread(
                            get_streamer_by_id_or_username, streamer_id
                        )
                        if not s_row:
                            raise CollageError("Streamer nicht gefunden.")
                        streamer_name = str(s_row.get("username") or "")

                    views = self._collage_views_from_mask(mask)
                    tiles = [
                        CollageTile(
                            view=v,
                            period=period,
                            metric=metric,
                            streamer_id=streamer_id,
                            streamer_name=streamer_name,
                            group_id=group_id,
                            group_name=group_name,
                        )
                        for v in views
                    ]
                    cols, rows = infer_grid(len(tiles))
                    image = await asyncio.to_thread(
                        build_chart_collage,
                        tiles,
                        rows,
                        cols,
                        "",
                        force_refresh,
                    )
                    keyboard = self._collage_result_keyboard(
                        scope_token, period, metric, mask, is_cards=False
                    )

                if edit_message_id:
                    await self._replace_chart_image(
                        context.bot, chat_id, edit_message_id, image, keyboard
                    )
                else:
                    await self._send_chart_image(
                        context.bot, chat_id, image, keyboard
                    )
                if delete_message_id:
                    try:
                        await context.bot.delete_message(
                            chat_id=chat_id, message_id=delete_message_id
                        )
                    except Exception:
                        pass
            except Exception as exc:
                self._log("ERROR", f"Interaktive Kollage fehlgeschlagen: {exc}")
                if reply_target:
                    try:
                        await reply_target.answer(
                            f"Kollage fehlgeschlagen: {exc}", show_alert=True
                        )
                    except Exception:
                        pass

    async def _cmd_collage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message or not update.effective_chat:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_COLLAGE_RENDER):
            return

        args = self._raw_command_args(update, context)
        if not args or str(args[0]).lower() in ("menu", "builder", "neu"):
            if not config.telegram_widget_charts:
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_ADMIN,
                        bf.AREA_ADMIN,
                        "warn",
                        "Charts deaktiviert",
                        "Aktiviere <code>TELEGRAM_WIDGET_CHARTS=1</code>, um Kollagen zu nutzen.",
                    ),
                    parse_mode=ParseMode.HTML,
                )
                return
            text, markup = await asyncio.to_thread(self._format_collage_builder)
            await update.effective_message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return

        if str(args[0]).lower() in ("help", "hilfe", "?", "h"):
            streamers: List[Dict[str, Any]] = []
            groups: List[Dict[str, Any]] = []
            try:
                streamers, groups = await asyncio.gather(
                    asyncio.to_thread(list_streamers_for_picker),
                    asyncio.to_thread(list_streamer_groups),
                )
            except Exception as exc:
                self._log(
                    "DEBUG",
                    f"Kollagen-Beispiele konnten nicht geladen werden: {exc}",
                )
            await update.effective_message.reply_text(
                self._collage_help_text(streamers, groups),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return

        if not config.telegram_widget_charts:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "warn",
                    "Charts deaktiviert",
                    "Aktiviere <code>TELEGRAM_WIDGET_CHARTS=1</code>, um Kollagen zu nutzen.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            max_tiles = int(config.telegram_collage_max_tiles or 9)
            first_arg = str(args[0]).lower() if args else ""
            if first_arg in ("select", "sql", "query"):
                request = parse_collage_sql(args, max_tiles=max_tiles)
            else:
                request = parse_collage_args(args, max_tiles=max_tiles)
        except CollageError as exc:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "warn",
                    "Kollage-Parameter",
                    f"<b>{html.escape(str(exc))}</b>\n\nHilfe: <code>/collage help</code>",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        user_id = int(update.effective_user.id) if update.effective_user else 0
        now = time.monotonic()
        cooldown = int(config.telegram_collage_cooldown_seconds or 0)
        last_run = self._collage_last_run.get(user_id, 0.0)
        if cooldown and (now - last_run) < cooldown:
            remaining = cooldown - (now - last_run)
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "warn",
                    "Bitte warten",
                    f"Die nächste Kollage ist in <b>{remaining:.1f} s</b> möglich.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        if self._collage_lock is None:
            self._collage_lock = asyncio.Lock()
        if self._collage_lock.locked():
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "warn",
                    "Render läuft bereits",
                    "Bitte warte, bis die aktuelle Kollage fertig ist.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        async with self._collage_lock:
            self._collage_last_run[user_id] = time.monotonic()
            if len(self._collage_last_run) > 256:
                cutoff = now - 3600
                self._collage_last_run = {
                    uid: ts
                    for uid, ts in self._collage_last_run.items()
                    if ts >= cutoff
                }

            try:
                await context.bot.send_chat_action(
                    chat_id=int(update.effective_chat.id),
                    action="upload_photo",
                )
            except Exception:
                pass

            started_at = time.perf_counter()
            try:
                card_tiles = [
                    tile
                    for tile in request.tiles
                    if tile.view == STREAMER_CARDS_VIEW
                ]
                result_keyboard: Optional[InlineKeyboardMarkup] = None
                if card_tiles:
                    if len(request.tiles) != 1:
                        raise CollageError(
                            "CARDS muss allein in SELECT stehen. "
                            "Nutze z. B. SELECT cards FROM ALL WHERE all AND eur."
                        )
                    card_tile = request.tiles[0]
                    if card_tile.scope_ref:
                        raise CollageError(
                            "Der Streamer-Grid-Modus unterstützt aktuell nur FROM ALL."
                        )
                    image = await asyncio.to_thread(
                        build_streamer_grid,
                        card_tile.period,
                        card_tile.metric,
                        request.title,
                        request.force_refresh,
                    )
                    rendered_label = f"Streamer-Grid mit {image.count} Karten"
                    result_keyboard = self._collage_result_keyboard(
                        "a",
                        card_tile.period,
                        card_tile.metric,
                        self._COLLAGE_DEFAULT_MASK,
                        is_cards=True,
                    )
                else:
                    tiles = await self._resolve_collage_tiles(request)
                    image = await asyncio.to_thread(
                        build_chart_collage,
                        tiles,
                        request.rows,
                        request.cols,
                        request.title,
                        request.force_refresh,
                    )
                    rendered_label = (
                        f"Bilderkollage {request.cols}x{request.rows} "
                        f"mit {len(tiles)} Kacheln"
                    )
                    scopes = {
                        (t.streamer_id, t.group_id) for t in tiles
                    }
                    periods = {t.period for t in tiles}
                    metrics = {t.metric for t in tiles}
                    if len(scopes) == 1 and len(periods) == 1 and len(metrics) == 1:
                        sid, gid = next(iter(scopes))
                        result_keyboard = self._collage_result_keyboard(
                            self._encode_collage_scope(sid, gid),
                            next(iter(periods)),
                            next(iter(metrics)),
                            self._collage_mask_from_views([t.view for t in tiles]),
                            is_cards=False,
                        )
                elapsed = time.perf_counter() - started_at
                self._log(
                    "DEBUG",
                    f"{rendered_label} gerendert in {elapsed:.2f}s "
                    f"({len(image.png)} Bytes).",
                )
                await self._send_chart_image(
                    context.bot,
                    int(update.effective_chat.id),
                    image,
                    result_keyboard,
                )
            except CollageError as exc:
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_ADMIN,
                        bf.AREA_ADMIN,
                        "warn",
                        "Kollage nicht möglich",
                        f"<b>{html.escape(str(exc))}</b>\n\nHilfe: <code>/collage help</code>",
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception as exc:
                self._log(
                    "ERROR",
                    f"Bilderkollage fehlgeschlagen: {type(exc).__name__}: {exc}",
                )
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_ADMIN,
                        bf.AREA_ADMIN,
                        "error",
                        "Kollage fehlgeschlagen",
                        "Die Kollage konnte nicht gerendert werden.\n"
                        "Bitte Parameter prüfen oder später erneut versuchen.",
                    ),
                    parse_mode=ParseMode.HTML,
                )

    def _chart_failure_text(self, period: str) -> str:
        try:
            return self._format_overview_view(period)
        except Exception:
            return bf.notice(
                bf.SEC_STATS,
                bf.AREA_STATS,
                "error",
                "Chart nicht verfügbar",
                "Die Kennzahlen konnten aktuell nicht geladen werden.",
            )

    # -----------------------------------------------------------------
    # SPENDER-RADAR & CRM (/radar)
    # -----------------------------------------------------------------
    def _format_radar_view(self, tier: str = "all", period: str = "all") -> Tuple[str, InlineKeyboardMarkup]:
        norm_tier = tier if tier in ("all", "whale", "shark", "dolphin") else "all"
        min_tier_param = None if norm_tier == "all" else norm_tier
        data = get_donor_radar_data(period=period, min_tier=min_tier_param, limit=10, offset=0)
        kpis = data.get("kpis", {})
        donors = data.get("donors", [])

        tier_labels = {
            "all": "ALLE SPENDER",
            "whale": "WHALE ≥ 10K",
            "shark": "SHARK ≥ 2.5K",
            "dolphin": "DOLPHIN ≥ 500",
        }
        tier_title = tier_labels.get(norm_tier, "ALLE SPENDER")

        lines = [
            bf.header(bf.SEC_RADAR, "🎯 SPENDER-RADAR"),
            bf.kv_table(
                [
                    ("FILTER", tier_title),
                    ("WHALES", str(kpis.get("whales", 0))),
                    ("SHARKS", str(kpis.get("sharks", 0))),
                    ("DOLPHINS", str(kpis.get("dolphins", 0))),
                    ("CROSS", str(kpis.get("cross_streamer_whales", 0))),
                    ("VIP", str(kpis.get("vip_donors", 0))),
                    ("WAL-VOLUMEN", f"€ {kpis.get('whale_eur_net', 0.0):,.2f}"),
                ]
            ),
            bf.rule(),
            bf.eyebrow("🏆 TOP SPENDER"),
        ]

        if not donors:
            lines.append("<i>Keine Spender in dieser Kategorie erfasst.</i>")
        else:
            for idx, d in enumerate(donors[:8], 1):
                vip_star = " · VIP" if d.get("is_vip") else ""
                d_coins = int(d.get("total_coins") or 0)
                d_eur = float(d.get("total_net_eur") or 0.0)
                s_count = int(d.get("streamer_count") or 1)
                lines.append(
                    f"<b>{bf.rank(idx)}</b>  @{html.escape(d['username'])}{vip_star}\n"
                    f"    <code>{d_coins:,}</code> Coins · <code>{d_eur:,.2f} €</code> · {s_count} Streamer"
                )

        lines.append("\nDossier: <code>/donor &lt;username&gt;</code>")
        lines.append(bf.footer())
        text = "\n".join(lines)

        buttons = [
            [
                InlineKeyboardButton(f"{'✅ ' if norm_tier == 'all' else '👥 '}ALLE", callback_data="radar_tier:all"),
                InlineKeyboardButton(f"{'✅ ' if norm_tier == 'whale' else '🐋 '}WHALE", callback_data="radar_tier:whale"),
                InlineKeyboardButton(f"{'✅ ' if norm_tier == 'shark' else '🦈 '}SHARK", callback_data="radar_tier:shark"),
            ],
            [
                InlineKeyboardButton(f"{'✅ ' if norm_tier == 'dolphin' else '🐬 '}DOLPHIN", callback_data="radar_tier:dolphin"),
                InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"radar_tier:{norm_tier}"),
            ],
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_radar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_RADAR_VIEW):
            return

        tier = "all"
        if context.args:
            arg = context.args[0].lower().strip()
            if arg in ("whale", "whales", "wal", "wale"):
                tier = "whale"
            elif arg in ("shark", "sharks", "hai", "haie"):
                tier = "shark"
            elif arg in ("dolphin", "dolphins", "delfin", "delfine"):
                tier = "dolphin"

        text, markup = await asyncio.to_thread(self._format_radar_view, tier)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # WHALE GIFT TICKER (/whales)
    # -----------------------------------------------------------------
    def _format_whales_view(self, min_coins: int = 1000) -> Tuple[str, InlineKeyboardMarkup]:
        val_min = min_coins if min_coins in (1000, 5000, 10000, 30000) else min_coins
        alerts = get_recent_whale_gifts(min_coins=val_min, limit=10)
        lines = [
            bf.header(bf.SEC_RADAR, "🐋 WHALE-TICKER"),
            bf.kv_table([("SCHWELLE", f"≥ {val_min:,} Coins"), ("EINTRÄGE", str(len(alerts)))]),
            bf.rule(),
        ]

        if not alerts:
            lines.append(f"<i>Keine Geschenke ab {val_min:,} Coins in der Historie verzeichnet.</i>")
        else:
            for a in alerts[:8]:
                rel = self._format_relative_time(a.get("created_at"))
                vip_star = " · VIP" if a.get("is_vip") else ""
                a_coins = int(a.get("total_coins") or 0)
                a_eur = float(a.get("eur_net") or 0.0)
                repeat = f" ×{a['repeat_count']}" if int(a.get("repeat_count") or 1) > 1 else ""
                lines.append(
                    f"<b>@{html.escape(a['sender_username'])}</b>{vip_star} → {bf.handle(a['streamer_username'])}\n"
                    f"    {html.escape(a['gift_name'])}{repeat} · <code>{a_coins:,}</code> Coins · <code>{a_eur:,.2f} €</code> · {rel}"
                )

        lines.append("\nAnalyse: <code>/donor &lt;username&gt;</code>")
        lines.append(bf.footer())
        text = "\n".join(lines)

        buttons = [
            [
                InlineKeyboardButton(f"{'✅ ' if val_min == 1000 else '🐋 '}≥ 1K", callback_data="whales_min:1000"),
                InlineKeyboardButton(f"{'✅ ' if val_min == 5000 else '🐋 '}≥ 5K", callback_data="whales_min:5000"),
                InlineKeyboardButton(f"{'✅ ' if val_min == 10000 else '🐋 '}≥ 10K", callback_data="whales_min:10000"),
                InlineKeyboardButton(f"{'✅ ' if val_min == 30000 else '🐋 '}≥ 30K", callback_data="whales_min:30000"),
            ],
            [
                InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"whales_min:{val_min}"),
            ],
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_whales(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_RADAR_VIEW):
            return

        min_coins = 1000
        if context.args:
            try:
                val = int(context.args[0].strip().replace(".", "").replace(",", ""))
                if val > 0:
                    min_coins = val
            except Exception:
                pass

        text, markup = await asyncio.to_thread(self._format_whales_view, min_coins)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # SPENDER-DOSSIER & CRM (/donor)
    # -----------------------------------------------------------------
    def _format_donor_view(
        self, username: str, can_edit_crm: bool = True
    ) -> Tuple[str, InlineKeyboardMarkup]:
        clean_uname = username.strip().lstrip("@").lower()
        data = get_donor_details(clean_uname)
        if not data or not data.get("profile"):
            text = bf.notice(
                bf.SEC_RADAR,
                bf.AREA_RADAR,
                "error",
                "Spender nicht gefunden",
                f"Für <code>@{html.escape(clean_uname)}</code> liegen noch keine Geschenke-Daten vor.\n"
                "Sobald dieser Nutzer in einem überwachten Livestream schenkt, "
                "wird sein Dossier automatisch angelegt.",
            )
            buttons = [
                [InlineKeyboardButton("🎯 ZUM SPENDER-RADAR", callback_data="radar_tier:all")]
            ]
            return text, InlineKeyboardMarkup(buttons)

        p = data["profile"]
        tier = p.get("tier", "fish")
        is_vip = bool(p.get("is_vip"))
        vip_str = "VIP" if is_vip else "STANDARD"

        rel_first = self._format_relative_time(p.get("first_seen"))
        rel_last = self._format_relative_time(p.get("last_seen"))

        loyalty = data.get("loyalty") or {}
        loyalty_badge = loyalty.get("badge", "Keine Einstufung")
        loyalty_label = loyalty.get("label", "")

        lines = [
            bf.header(bf.SEC_RADAR, "👤 SPENDER-DOSSIER"),
            f"<b>@{html.escape(p['username'])}</b> · {html.escape(p.get('display_name') or p['username'])}\n"
            f"<code>{str(tier).upper()}</code> · <code>{vip_str}</code>",
            bf.rule(),
            bf.kv_table(
                [
                    ("COINS", f"{int(p.get('total_coins') or 0):,}"),
                    ("NETTO", f"€ {float(p.get('total_eur_net') or 0.0):,.2f}"),
                    ("USD", f"$ {float(p.get('total_usd_net') or 0.0):,.2f}"),
                    ("GIFTS", f"{int(p.get('total_gifts') or 0):,}"),
                    ("ZUERST", rel_first.upper()),
                    ("ZULETZT", rel_last.upper()),
                ]
            ),
            bf.rule(),
            f"LOYALITÄT: <b>{html.escape(str(loyalty_badge)).upper()}</b>",
        ]
        if loyalty_label:
            lines.append(f"<i>{html.escape(loyalty_label)}</i>")

        streamers = data.get("streamers", [])
        if streamers:
            lines.append("\n" + bf.eyebrow(f"📡 KANÄLE · {len(streamers)}"))
            total_coins = max(1, int(p.get("total_coins") or 0))
            for s in streamers[:4]:
                c_given = int(s.get("coins_given") or 0)
                pct = round((c_given / total_coins) * 100, 1)
                lines.append(
                    f"▪ {bf.handle(s['streamer_username'])} · <code>{c_given:,}</code> Coins ({pct}%) · "
                    f"<code>{float(s.get('eur_net') or 0.0):,.2f} €</code>"
                )

        top_gifts = data.get("top_gifts", [])
        if top_gifts:
            lines.append("\n" + bf.eyebrow("🎁 TOP GESCHENKE"))
            g_strs = [
                f"{html.escape(g['gift_name'])} ({int(g.get('total_coins') or 0):,})"
                for g in top_gifts[:3]
            ]
            lines.append("▪ " + " · ".join(g_strs))

        if p.get("notes"):
            lines.append(f"\n<b>CRM-NOTIZ</b>\n<i>{html.escape(p['notes'])}</i>")

        lines.append("\n" + bf.footer())
        text = "\n".join(lines)

        first_row = [
            InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"donor_refresh:{p['username']}"),
        ]
        if can_edit_crm:
            vip_btn_label = "☆ VIP ENTFERNEN" if is_vip else "⭐ ALS VIP MARKIEREN"
            first_row.insert(
                0,
                InlineKeyboardButton(vip_btn_label, callback_data=f"donor_vip_toggle:{p['username']}"),
            )
        buttons = [
            first_row,
            [
                InlineKeyboardButton("🎯 ZUM SPENDER-RADAR", callback_data="radar_tier:all"),
            ],
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_donor(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        access = await self._authorize(update, require_permission=PERM_BOT_RADAR_VIEW)
        if not access:
            return

        if not context.args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_RADAR,
                    bf.AREA_RADAR,
                    [
                        "<code>/donor &lt;username&gt;</code> — Spender-Dossier öffnen",
                        "Beispiel: <code>/donor montanablack</code>",
                    ],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        uname = context.args[0].strip().lstrip("@").lower()
        text, markup = await asyncio.to_thread(
            self._format_donor_view,
            uname,
            PERM_BOT_CRM_EDIT in access["permissions"],
        )
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # VIP MANAGEMENT (/vip)
    # -----------------------------------------------------------------
    async def _cmd_vip(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_RADAR_VIEW):
            return

        args = context.args or []
        if not args:
            radar_data = await asyncio.to_thread(
                get_donor_radar_data,
                vip_only=True,
                limit=25,
            )
            vips = radar_data.get("donors", [])
            if not vips:
                msg = (
                    bf.header(bf.SEC_RADAR, "⭐ VIP-WATCHLIST")
                    + "\n\nEs sind aktuell keine Spender als VIP markiert.\n\n"
                    "<i>Hinzufügen:</i> <code>/vip add &lt;username&gt;</code>\n"
                    + bf.footer()
                )
            else:
                lines = [
                    bf.header(bf.SEC_RADAR, "⭐ VIP-WATCHLIST"),
                    bf.kv_table([("EINTRÄGE", str(len(vips)))]),
                    bf.rule(),
                ]
                for idx, v in enumerate(vips, 1):
                    lines.append(
                        f"<b>{bf.rank(idx)}</b>  @{html.escape(v['username'])} · <code>{v['total_coins']:,}</code> Coins · "
                        f"<code>{v['total_net_eur']:,.2f} €</code> · {v['streamer_count']} Streamer"
                    )
                lines.append("\nDossier: <code>/donor &lt;username&gt;</code>")
                lines.append(bf.footer())
                msg = "\n".join(lines)
            await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        if not await self._authorize(update, require_permission=PERM_BOT_CRM_EDIT):
            return

        first = args[0].lower().strip()
        if first in ("add", "set") and len(args) > 1:
            target_uname = args[1].strip().lstrip("@").lower()
            await asyncio.to_thread(save_donor_crm, target_uname, is_vip=True)
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_RADAR,
                    bf.AREA_RADAR,
                    "ok",
                    "VIP markiert",
                    f"<b>@{html.escape(target_uname)}</b> ist jetzt als <b>VIP</b> markiert.",
                ),
                parse_mode=ParseMode.HTML,
            )
        elif first in ("remove", "delete", "del") and len(args) > 1:
            target_uname = args[1].strip().lstrip("@").lower()
            await asyncio.to_thread(save_donor_crm, target_uname, is_vip=False)
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_RADAR,
                    bf.AREA_RADAR,
                    "ok",
                    "VIP entfernt",
                    f"VIP-Status für <b>@{html.escape(target_uname)}</b> entfernt.",
                ),
                parse_mode=ParseMode.HTML,
            )
        else:
            target_uname = first.lstrip("@").lower()
            new_status = await asyncio.to_thread(toggle_donor_vip, target_uname)
            st_str = "VIP" if new_status else "STANDARD"
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_RADAR,
                    bf.AREA_RADAR,
                    "ok",
                    "VIP-Status",
                    f"Status für <b>@{html.escape(target_uname)}</b>: <b>{st_str}</b>.",
                ),
                parse_mode=ParseMode.HTML,
            )

    # -----------------------------------------------------------------
    # LOYALITÄT & FRONTENWECHSLER (/loyalty)
    # -----------------------------------------------------------------
    def _format_loyalty_view(self, days: int = 14) -> Tuple[str, InlineKeyboardMarkup]:
        norm_days = days if days in (7, 14, 30) else 14
        data = get_network_loyalty_and_overlap(days_recent=norm_days)
        shifters = data.get("frontenwechsler", [])
        overlaps = data.get("overlap_matrix", [])

        lines = [
            bf.header(bf.SEC_RADAR, "🔀 LOYALITÄT"),
            bf.kv_table(
                [
                    ("ZEITRAUM", f"{norm_days} TAGE"),
                    ("WECHSEL", str(len(shifters))),
                    ("OVERLAPS", str(len(overlaps))),
                ]
            ),
            bf.rule(),
            bf.eyebrow("⚡ FRONTENWECHSLER"),
        ]

        if not shifters:
            lines.append("<i>Keine markanten Wechsel im gewählten Zeitraum festgestellt.</i>")
        else:
            for s in shifters[:5]:
                fw = s.get("frontenwechsel", {})
                old_s = fw.get("old_streamer", "?")
                new_s = fw.get("new_streamer", "?")
                vol_coins = int(s.get("shift_volume_coins") or 0)
                vol_eur = float(s.get("shift_volume_eur") or 0.0)
                vip = " · VIP" if s.get("is_vip") else ""
                lines.append(
                    f"▪ <b>@{html.escape(s['username'])}</b>{vip} · <code>{html.escape(str(s.get('migration_type', 'Wechsel')))}</code>\n"
                    f"    {bf.handle(old_s)} → {bf.handle(new_s)} · <code>{vol_coins:,}</code> Coins · <code>{vol_eur:,.2f} €</code>"
                )

        lines.append("\n" + bf.eyebrow("🤝 STREAMER-OVERLAPS"))
        if not overlaps:
            lines.append("<i>Keine geteilten Spender verzeichnet.</i>")
        else:
            for o in overlaps[:4]:
                s1 = o.get("s1_username", "?")
                s2 = o.get("s2_username", "?")
                count = int(o.get("shared_donors_count") or 0)
                vol = float(o.get("shared_volume_eur") or 0.0)
                lines.append(
                    f"▪ {bf.handle(s1)} &amp; {bf.handle(s2)} · <b>{count}</b> geteilte Spender · <code>{vol:,.2f} €</code>"
                )

        lines.append("\n" + bf.footer())
        text = "\n".join(lines)

        buttons = [
            [
                InlineKeyboardButton(f"{'✅ ' if norm_days == 7 else '🗓 '}7 TAGE", callback_data="loyalty_days:7"),
                InlineKeyboardButton(f"{'✅ ' if norm_days == 14 else '🗓 '}14 TAGE", callback_data="loyalty_days:14"),
                InlineKeyboardButton(f"{'✅ ' if norm_days == 30 else '🗓 '}30 TAGE", callback_data="loyalty_days:30"),
            ],
            [
                InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"loyalty_days:{norm_days}"),
            ],
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_loyalty(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_RADAR_VIEW):
            return

        days = 14
        if context.args:
            try:
                val = int(context.args[0].strip())
                if val in (7, 14, 30, 60, 90):
                    days = val
            except Exception:
                pass

        text, markup = await asyncio.to_thread(self._format_loyalty_view, days)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # LIVE JETZT (/live)
    # -----------------------------------------------------------------
    async def _fetch_live_streamers(self) -> Tuple[List[Dict[str, Any]], str]:
        """
        Holt die Live-Liste bevorzugt aus der App-API.
        Ist die API nicht erreichbar, wird direkt aus der DB gelesen.
        """
        base = (config.internal_api_url or "").strip().rstrip("/")
        if base:
            headers = {"Accept": "application/json"}
            primary_api_key = config.primary_api_key
            if primary_api_key:
                headers["X-API-Key"] = primary_api_key
            try:
                async with httpx.AsyncClient(timeout=6.0) as client:
                    res = await client.get(f"{base}/api/v1/live", headers=headers)
                    res.raise_for_status()
                    payload = res.json()
                    rows = payload.get("streamers") or []
                    return [dict(row) for row in rows], "API"
            except Exception as exc:
                logger.warning(
                    "Live-API unter %s nicht erreichbar (%s) – nutze DB-Fallback.",
                    base,
                    exc,
                )

        rows = await asyncio.to_thread(get_live_streamers)
        return list(rows), "DB"

    async def _format_live_view(self) -> Tuple[str, InlineKeyboardMarkup]:
        streamers, source = await self._fetch_live_streamers()
        lines = [
            bf.header(bf.SEC_PUBLIC, "Live jetzt"),
            bf.kv_table(
                [
                    ("Live", str(len(streamers))),
                    ("Quelle", source),
                ]
            ),
            bf.rule(),
        ]

        if not streamers:
            lines.append("⚪ <i>Aktuell ist kein überwachter Streamer live.</i>")
        else:
            for streamer in streamers:
                uname = str(streamer.get("username") or "")
                display = str(streamer.get("display_name") or uname)
                viewers = int(streamer.get("current_viewers") or 0)
                safe_uname = html.escape(uname, quote=True)
                lines.append(
                    f"{bf.LIVE} · <b>{html.escape(display)}</b> {bf.handle(uname)}\n"
                    f"    👀 <code>{viewers:,}</code> · "
                    f'<a href="https://www.tiktok.com/@{safe_uname}/live">Öffnen →</a>'
                )

        lines.append("\n" + bf.footer())
        buttons = [
            [InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data="live_refresh:")]
        ]
        return "\n".join(lines), InlineKeyboardMarkup(buttons)

    async def _cmd_live(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW):
            return

        text, markup = await self._format_live_view()
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # STREAMER-MONITOR & LISTE (/streamers)
    # -----------------------------------------------------------------
    def _format_streamers_view(self) -> Tuple[str, InlineKeyboardMarkup]:
        streamers = get_all_streamers_summary()
        lines = [
            bf.header(bf.SEC_PUBLIC, "Streamer-Monitor"),
            bf.kv_table([("Kanäle", str(len(streamers)))]),
            bf.rule(),
        ]

        if not streamers:
            lines.append("<i>Keine Streamer hinterlegt. Anlegen mit <code>/add &lt;username&gt;</code>.</i>")
        else:
            for s in streamers[:12]:
                is_live = bool(s.get("is_live"))
                status_icon = bf.status(is_live)
                viewers = f" · {int(s.get('current_viewers') or 0):,} Viewer" if is_live else ""
                coins = int(s.get("today_coins") or 0)
                eur = float(s.get("today_eur_net") or 0.0)
                lines.append(
                    f"{status_icon}{viewers} · <b>{html.escape(s.get('display_name') or s['username'])}</b> {bf.handle(s['username'])}\n"
                    f"    Heute: <code>{coins:,}</code> Coins · <code>{eur:,.2f} €</code>"
                )

        lines.append("\nEinzelabfrage: <code>/streamer &lt;username&gt;</code>")
        lines.append(bf.footer())
        text = "\n".join(lines)

        buttons = [
            [InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data="streamers_list:all")]
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_streamers(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW):
            return

        text, markup = await asyncio.to_thread(self._format_streamers_view)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # GESCHENKE-FEED (/gifts)
    # -----------------------------------------------------------------
    def _format_gifts_view(self, streamer_ident: Optional[str] = None) -> Tuple[str, InlineKeyboardMarkup]:
        streamer_row = None
        if streamer_ident:
            streamer_row = get_streamer_by_id_or_username(streamer_ident)

        if streamer_row:
            s_id = streamer_row["id"]
            gifts = get_recent_whale_gifts(min_coins=1, streamer_id=s_id, limit=10)
            header = (
                bf.header(bf.SEC_PUBLIC, "Gift-Ticker")
                + f"\n{bf.handle(streamer_row['username'])} · {html.escape(streamer_row.get('display_name') or streamer_row['username'])}"
            )
        else:
            gifts = get_recent_whale_gifts(min_coins=100, limit=10)
            header = bf.header(bf.SEC_PUBLIC, "Gift-Ticker") + "\n<b>Netzwerkweit · ≥ 100 Coins</b>"

        lines = [
            header,
            bf.rule(),
        ]

        if not gifts:
            lines.append("<i>Noch keine Geschenke im Erfassungszeitraum eingetroffen.</i>")
        else:
            for g in gifts[:8]:
                rel = self._format_relative_time(g.get("created_at"))
                vip = " · VIP" if g.get("is_vip") else ""
                coins = int(g.get("total_coins") or 0)
                eur = float(g.get("eur_net") or 0.0)
                repeat = f" ×{g['repeat_count']}" if int(g.get("repeat_count") or 1) > 1 else ""
                lines.append(
                    f"<b>@{html.escape(g['sender_username'])}</b>{vip} → {bf.handle(g['streamer_username'])}\n"
                    f"    {html.escape(g['gift_name'])}{repeat} · <code>{coins:,}</code> Coins · <code>{eur:,.2f} €</code> · {rel}"
                )

        lines.append("\nAnalyse: <code>/donor &lt;username&gt;</code>")
        lines.append(bf.footer())
        text = "\n".join(lines)

        val = streamer_row["username"] if streamer_row else "all"
        buttons = [
            [InlineKeyboardButton("🔄 AKTUALISIEREN", callback_data=f"gifts_refresh:{val}")]
        ]
        return text, InlineKeyboardMarkup(buttons)

    async def _cmd_gifts(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_PUBLIC_VIEW):
            return

        streamer_ident = context.args[0].strip().lstrip("@") if context.args else None
        text, markup = await asyncio.to_thread(self._format_gifts_view, streamer_ident)
        await update.effective_message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    # -----------------------------------------------------------------
    # INTERAKTIVE CALLBACK DISPATCHER
    # -----------------------------------------------------------------
    async def _on_interactive_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data or not update.effective_user:
            return

        tg_user = update.effective_user
        access = await self._resolve_access(
            tg_user,
            int(update.effective_chat.id) if update.effective_chat else int(tg_user.id),
            update.effective_chat.title if update.effective_chat else "",
        )
        if not access.get("allowed"):
            await query.answer("⛔ Kein Zugriff (Whitelist aktiv).", show_alert=True)
            return

        data = query.data
        parts = data.split(":", 1)
        action = parts[0]
        val = parts[1] if len(parts) > 1 else ""

        access_role = access["role"]
        access_perms = access["permissions"]

        async def _deny_permission(permission: str) -> None:
            await query.answer(
                f"⛔ Deine Rolle ({role_label(access_role)}) darf diese Aktion nicht ausführen.",
                show_alert=True,
            )

        text = None
        markup = None

        if action in (
            "chart_collage",
            "collage_cfg",
            "collage_run",
            "collage_cards",
            "collage_pick",
            "collage_page",
            "collage_edit",
            "collage_help",
            "collage_cancel",
        ) and PERM_BOT_COLLAGE_RENDER not in access_perms:
            await _deny_permission(PERM_BOT_COLLAGE_RENDER)
            return
        if action in (
            "overview_period",
            "overview_streamer",
            "chart_view",
            "chart_gview",
            "chart_pick",
            "chart_page",
            "chart_stream",
            "chart_group",
            "chart_cancel",
        ) and PERM_BOT_ANALYTICS_VIEW not in access_perms:
            await _deny_permission(PERM_BOT_ANALYTICS_VIEW)
            return
        if action in (
            "chart_collage",
            "collage_cfg",
            "collage_run",
            "collage_cards",
            "collage_pick",
            "collage_page",
            "collage_edit",
            "collage_help",
            "collage_cancel",
        ) and PERM_BOT_COLLAGE_RENDER not in access_perms:
            await _deny_permission(PERM_BOT_COLLAGE_RENDER)
            return
        if action in ("radar_tier", "whales_min", "donor_refresh", "loyalty_days") and PERM_BOT_RADAR_VIEW not in access_perms:
            await _deny_permission(PERM_BOT_RADAR_VIEW)
            return
        if action == "donor_vip_toggle" and PERM_BOT_CRM_EDIT not in access_perms:
            await _deny_permission(PERM_BOT_CRM_EDIT)
            return

        if action == "overview_period":
            await query.answer()
            period, _, group_part = (val or "").partition(":")
            group_id = int(group_part) if group_part.isdigit() and int(group_part) > 0 else None
            text, markup = await asyncio.to_thread(
                self._format_overview_view, period or "today", group_id
            )
        elif action in ("chart_view", "chart_gview"):
            try:
                await query.answer()
            except Exception as exc:
                # Callback-Queries verfallen; ein verspäteter Klick darf keinen
                # unhandled BadRequest im Bot-Log erzeugen.
                self._log("DEBUG", f"Chart-Callback konnte nicht bestätigt werden: {exc}")
            if not config.telegram_widget_charts:
                return
            if not query.message:
                return
            parts = (val or "").split(":")
            streamer_id: Optional[int] = None
            group_id: Optional[int] = None
            view = "timeline"
            force_refresh = False
            if parts and parts[0].lstrip("-").isdigit():
                scope_id = int(parts[0] or 0)
                if action == "chart_gview":
                    group_id = scope_id or None
                else:
                    streamer_id = scope_id or None
                period = parts[1] if len(parts) > 1 and parts[1] else "24h"
                metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
                force_refresh = len(parts) > 3 and parts[3] == "1"
                view = normalize_view(parts[4]) if len(parts) > 4 else "timeline"
            else:
                # Kompatibilität mit Widgets aus der ersten Version
                # (chart_view:<period>:<metric>).
                period = parts[0] if parts and parts[0] else "24h"
                metric = parts[1] if len(parts) > 1 and parts[1] else "eur"
                if len(parts) > 2 and is_view_alias(parts[2]):
                    view = normalize_view(parts[2])
            await self._render_chart_scope(
                context,
                query,
                period,
                metric,
                view,
                streamer_id=streamer_id,
                group_id=group_id,
                force_refresh=force_refresh,
            )
            return
        elif action == "chart_pick":
            try:
                await query.answer()
            except Exception:
                pass
            if not query.message:
                return
            parts = (val or "").split(":")
            period = parts[0] if parts and parts[0] else "24h"
            metric = parts[1] if len(parts) > 1 and parts[1] else "eur"
            view = normalize_view(parts[2]) if len(parts) > 2 else "timeline"
            chart_message_id = int(query.message.message_id)
            try:
                picker_text, picker_markup = await asyncio.to_thread(
                    self._format_chart_picker,
                    period,
                    metric,
                    0,
                    chart_message_id,
                    view,
                )
                await context.bot.send_message(
                    chat_id=int(query.message.chat_id),
                    text=picker_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=picker_markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                self._log("ERROR", f"Streamer-Picker fehlgeschlagen: {type(exc).__name__}: {exc}")
            return
        elif action == "chart_page":
            try:
                await query.answer()
            except Exception:
                pass
            if not query.message:
                return
            parts = (val or "").split(":")
            try:
                page = int(parts[0]) if parts and parts[0] else 0
            except ValueError:
                page = 0
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            chart_message_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            view = normalize_view(parts[4]) if len(parts) > 4 else "timeline"
            try:
                picker_text, picker_markup = await asyncio.to_thread(
                    self._format_chart_picker,
                    period,
                    metric,
                    page,
                    chart_message_id,
                    view,
                )
                await query.edit_message_text(
                    text=picker_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=picker_markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                if "not modified" not in str(exc).lower():
                    self._log("ERROR", f"Streamer-Picker-Seite fehlgeschlagen: {exc}")
            return
        elif action in ("chart_stream", "chart_group"):
            if not query.message:
                return
            parts = (val or "").split(":")
            scope_id = int(parts[0]) if parts and parts[0].isdigit() else 0
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            chart_message_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            view = normalize_view(parts[4]) if len(parts) > 4 else "timeline"
            if not scope_id:
                try:
                    await query.answer(
                        "Eintrag nicht gefunden. Bitte /streamers prüfen.",
                        show_alert=True,
                    )
                except Exception:
                    pass
                return
            try:
                await query.answer()
            except Exception:
                pass
            await self._render_chart_scope(
                context,
                query,
                period,
                metric,
                view,
                streamer_id=scope_id if action == "chart_stream" else None,
                group_id=scope_id if action == "chart_group" else None,
                chart_message_id=chart_message_id,
                delete_picker=True,
            )
            return
        elif action == "chart_cancel":
            try:
                await query.answer()
            except Exception:
                pass
            if query.message:
                try:
                    await context.bot.delete_message(
                        chat_id=int(query.message.chat_id),
                        message_id=int(query.message.message_id),
                    )
                except Exception as exc:
                    self._log("DEBUG", f"Streamer-Picker konnte nicht geschlossen werden: {exc}")
            return
        elif action == "chart_collage":
            if not config.telegram_widget_charts or not query.message:
                return
            try:
                await query.answer()
            except Exception:
                pass
            parts = (val or "").split(":")
            scope_tok = parts[0] if parts and parts[0] else "a"
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            await self._render_collage_from_state(
                context,
                int(query.message.chat_id),
                int(tg_user.id),
                scope_tok,
                period,
                metric,
                self._COLLAGE_DEFAULT_MASK,
                reply_target=query,
            )
            return
        elif action == "collage_cfg":
            try:
                await query.answer()
            except Exception:
                pass
            parts = (val or "").split(":")
            scope_tok = parts[0] if parts and parts[0] else "a"
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            mask = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else self._COLLAGE_DEFAULT_MASK
            text, markup = await asyncio.to_thread(
                self._format_collage_builder, scope_tok, period, metric, mask
            )
        elif action == "collage_edit":
            try:
                await query.answer()
            except Exception:
                pass
            if not query.message:
                return
            parts = (val or "").split(":")
            scope_tok = parts[0] if parts and parts[0] else "a"
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            mask = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else self._COLLAGE_DEFAULT_MASK
            b_text, b_markup = await asyncio.to_thread(
                self._format_collage_builder, scope_tok, period, metric, mask
            )
            await context.bot.send_message(
                chat_id=int(query.message.chat_id),
                text=b_text,
                parse_mode=ParseMode.HTML,
                reply_markup=b_markup,
                disable_web_page_preview=True,
            )
            return
        elif action == "collage_run":
            if not config.telegram_widget_charts or not query.message:
                return
            try:
                await query.answer()
            except Exception:
                pass
            parts = (val or "").split(":")
            scope_tok = parts[0] if parts and parts[0] else "a"
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            mask = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else self._COLLAGE_DEFAULT_MASK
            force_refresh = len(parts) > 4 and parts[4] == "1"
            is_photo = bool(getattr(query.message, "photo", None))
            await self._render_collage_from_state(
                context,
                int(query.message.chat_id),
                int(tg_user.id),
                scope_tok,
                period,
                metric,
                mask,
                force_refresh=force_refresh,
                edit_message_id=int(query.message.message_id) if is_photo else None,
                delete_message_id=None if is_photo else int(query.message.message_id),
                reply_target=query,
            )
            return
        elif action == "collage_cards":
            if not config.telegram_widget_charts or not query.message:
                return
            try:
                await query.answer()
            except Exception:
                pass
            parts = (val or "").split(":")
            period = parts[0] if parts and parts[0] else "all"
            metric = parts[1] if len(parts) > 1 and parts[1] else "eur"
            force_refresh = len(parts) > 2 and parts[2] == "1"
            is_photo = bool(getattr(query.message, "photo", None))
            await self._render_collage_from_state(
                context,
                int(query.message.chat_id),
                int(tg_user.id),
                "a",
                period,
                metric,
                self._COLLAGE_DEFAULT_MASK,
                is_cards=True,
                force_refresh=force_refresh,
                edit_message_id=int(query.message.message_id) if is_photo else None,
                delete_message_id=None if is_photo else int(query.message.message_id),
                reply_target=query,
            )
            return
        elif action in ("collage_pick", "collage_page"):
            try:
                await query.answer()
            except Exception:
                pass
            parts = (val or "").split(":")
            page = int(parts[0]) if parts and parts[0].isdigit() else 0
            period = parts[1] if len(parts) > 1 and parts[1] else "24h"
            metric = parts[2] if len(parts) > 2 and parts[2] else "eur"
            mask = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else self._COLLAGE_DEFAULT_MASK
            text, markup = await asyncio.to_thread(
                self._format_collage_picker, page, period, metric, mask
            )
        elif action == "collage_help":
            try:
                await query.answer()
            except Exception:
                pass
            streamers, groups = await asyncio.gather(
                asyncio.to_thread(list_streamers_for_picker),
                asyncio.to_thread(list_streamer_groups),
            )
            text = self._collage_help_text(streamers, groups)
            markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🎛️ ZURÜCK ZUM BUILDER",
                            callback_data=f"collage_cfg:a:24h:eur:{self._COLLAGE_DEFAULT_MASK}",
                        ),
                        InlineKeyboardButton("✖️", callback_data="collage_cancel:0"),
                    ]
                ]
            )
        elif action == "collage_cancel":
            try:
                await query.answer()
            except Exception:
                pass
            if query.message:
                try:
                    await context.bot.delete_message(
                        chat_id=int(query.message.chat_id),
                        message_id=int(query.message.message_id),
                    )
                except Exception:
                    pass
            return
        elif action == "radar_tier":
            await query.answer()
            tier = val or "all"
            text, markup = await asyncio.to_thread(self._format_radar_view, tier)
        elif action == "whales_min":
            await query.answer()
            try:
                min_coins = int(val)
            except Exception:
                min_coins = 1000
            text, markup = await asyncio.to_thread(self._format_whales_view, min_coins)
        elif action == "donor_vip_toggle":
            uname = val.strip().lower()
            new_vip = await asyncio.to_thread(toggle_donor_vip, uname)
            alert_msg = f"@{uname} ist jetzt VIP." if new_vip else f"VIP-Status für @{uname} entfernt."
            await query.answer(alert_msg)
            text, markup = await asyncio.to_thread(self._format_donor_view, uname, True)
        elif action == "donor_refresh":
            await query.answer("Aktualisiert")
            uname = val.strip().lower()
            text, markup = await asyncio.to_thread(
                self._format_donor_view,
                uname,
                PERM_BOT_CRM_EDIT in access_perms,
            )
        elif action == "loyalty_days":
            await query.answer()
            try:
                days = int(val)
            except Exception:
                days = 14
            text, markup = await asyncio.to_thread(self._format_loyalty_view, days)
        elif action == "streamers_list":
            await query.answer("Aktualisiert")
            text, markup = await asyncio.to_thread(self._format_streamers_view)
        elif action == "gifts_refresh":
            await query.answer("Aktualisiert")
            ident = None if val == "all" else val
            text, markup = await asyncio.to_thread(self._format_gifts_view, ident)
        elif action == "live_refresh":
            await query.answer("Aktualisiert")
            text, markup = await self._format_live_view()

        if text and markup:
            try:
                await query.edit_message_text(
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                if "not modified" not in str(exc).lower():
                    logger.warning(f"Fehler beim Aktualisieren der Telegram-Nachricht: {exc}")

    async def _cmd_add_streamer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_STREAMERS_MANAGE):
            return

        if not context.args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    ["<code>/add &lt;username&gt;</code> — Streamer anlegen & Worker starten"],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        username = context.args[0].strip().lstrip("@").lower()
        profile = await asyncio.to_thread(fetch_tiktok_user_info, username)
        streamer = await asyncio.to_thread(
            upsert_streamer,
            username,
            profile.get("display_name") or username,
            profile.get("avatar_url"),
            profile.get("room_id"),
            profile.get("follower_count"),
            profile.get("is_live"),
            True,
        )
        monitor_manager.start_tracking(streamer["id"], streamer["username"], auto_reconnect=True)
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Streamer gespeichert",
                f"▪ {bf.handle(streamer['username'])} angelegt · Live-Worker gestartet.",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_track_streamer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_STREAMERS_MANAGE):
            return
        if not context.args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    ["<code>/track &lt;username&gt;</code> — Live-Worker starten"],
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        s_row = await asyncio.to_thread(get_streamer_by_id_or_username, context.args[0])
        if not s_row:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Streamer nicht gefunden",
                    "Lege den Kanal zuerst mit <code>/add &lt;username&gt;</code> an.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        res = monitor_manager.start_tracking(s_row["id"], s_row["username"], auto_reconnect=True)
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Worker gestartet",
                f"▪ {bf.handle(s_row['username'])} · {html.escape(str(res.get('message') or ''))}",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_stop_streamer(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_STREAMERS_MANAGE):
            return
        if not context.args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    ["<code>/stop &lt;username&gt;</code> — Live-Worker stoppen"],
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        s_row = await asyncio.to_thread(get_streamer_by_id_or_username, context.args[0])
        if not s_row:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Streamer nicht gefunden",
                    "Lege den Kanal zuerst mit <code>/add &lt;username&gt;</code> an.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return
        res = monitor_manager.stop_tracking(s_row["username"])
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Worker gestoppt",
                f"▪ {bf.handle(s_row['username'])} · {html.escape(str(res.get('message') or ''))}",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_SYSTEM_VIEW):
            return
        diag = await asyncio.to_thread(monitor_manager.get_all_diagnostics)
        workers = diag.get("workers", [])
        lines = [
            bf.header(bf.SEC_STATS, "⚙️ SYSTEM-STATUS"),
            bf.kv_table(
                [
                    ("MODUS", (await asyncio.to_thread(get_telegram_access_mode)).upper()),
                    ("WORKER", str(diag["workers_running"])),
                    ("VERBUNDEN", str(diag["workers_connected"])),
                ]
            ),
            bf.rule(),
        ]
        for w in workers:
            worker_state = str(w["state"]).lower()
            state_glyph = bf.worker_status(worker_state)
            lines.append(
                f"{state_glyph} · {bf.handle(w['username'])} · "
                f"{w['current_viewers']} Viewer · {w['coins_received_session']:,} Coins"
            )

        try:
            from system_service import get_system_health

            h = await asyncio.to_thread(get_system_health)
            d = h.get("host", {}).get("disk", {})
            m = h.get("host", {}).get("memory", {})
            c = h.get("host", {}).get("cpu", {})
            lines.append("\n" + bf.eyebrow("🖥️ SERVER-RESSOURCEN"))
            lines.append(
                bf.kv_table(
                    [
                        ("DISK", f"{d.get('percent', 0)}% · {d.get('used_gb', 0):.1f}/{d.get('total_gb', 0):.1f} GB"),
                        ("RAM", f"{m.get('percent', 0)}% · {m.get('used_mb', 0):.0f}/{m.get('total_mb', 0):.0f} MB"),
                        ("CPU", f"{c.get('percent', 0)}% · LOAD {c.get('load_1m', 0)}"),
                    ]
                )
            )
        except Exception:
            pass

        lines.append("\n" + bf.footer())
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def _cmd_allow_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        access = await self._authorize(update, require_permission=PERM_BOT_USERS_MANAGE)
        if not access:
            return

        reply_msg = update.effective_message.reply_to_message
        ident: Optional[str] = None
        tg_id_override: Optional[int] = None
        uname_override: Optional[str] = None
        fname_override: Optional[str] = None
        role = ROLE_USER
        allowed_roles = ("viewer", "user", "moderator", "admin")

        if reply_msg and reply_msg.from_user and not reply_msg.from_user.is_bot:
            target_u = reply_msg.from_user
            ident = str(target_u.id)
            tg_id_override = int(target_u.id)
            uname_override = target_u.username or None
            fname_override = target_u.first_name or None
            if context.args and context.args[0].lower() in allowed_roles:
                role = context.args[0].lower()
        elif context.args:
            ident = context.args[0].strip()
            if len(context.args) > 1 and context.args[1].lower() in allowed_roles:
                role = context.args[1].lower()

        if not ident:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    [
                        "<code>/allow &lt;telegram_id_oder_@username&gt; [viewer|user|moderator|admin]</code>",
                        "Oder in einer Gruppe auf die Nachricht einer Person mit <code>/allow</code> antworten.",
                    ],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        role = normalize_role(role)

        # Zentrale Access-Policy (Audit F-01): kein Selbst-Rollen-/Statuswechsel,
        # keine Verwaltung höherprivilegierter Ziele, admin nur durch admin,
        # keine Rolle über der eigenen – auch bei delegiertem bot.users.manage.
        target_row = await asyncio.to_thread(get_telegram_user_by_identifier, ident)
        try:
            assert_can_change_account(
                actor_role=access.get("role"),
                actor_record_id=(access.get("user") or {}).get("id"),
                actor_telegram_id=int(update.effective_user.id),
                target_row=target_row,
                target_telegram_id=_target_telegram_id(ident, tg_id_override, target_row),
                requested_role=role,
                requested_is_allowed=1,
            )
        except AccessPolicyError as exc:
            self._log(
                "INFO",
                f"/allow verweigert für Aktor {update.effective_user.id} "
                f"(Ziel {ident}): {exc.code} – {exc}",
            )
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Aktion nicht erlaubt",
                    html.escape(str(exc)),
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        row = await asyncio.to_thread(
            upsert_telegram_user_permission,
            ident,
            1,
            role,
            fname_override,
            "Freigeschaltet via /allow",
            tg_id_override,
            uname_override,
        )
        label = f"@{row['username']}" if row.get("username") else str(row.get("telegram_id"))
        self._log("INFO", f"Telegram-Nutzer {label} als {role.upper()} freigeschaltet.")
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Nutzer freigeschaltet",
                f"▪ <b>{html.escape(label)}</b> · ID <code>{row.get('telegram_id') or 'PENDING'}</code> "
                f"· Rolle <code>{role.upper()}</code>",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_revoke_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        access = await self._authorize(update, require_permission=PERM_BOT_USERS_MANAGE)
        if not access:
            return

        reply_msg = update.effective_message.reply_to_message
        ident: Optional[str] = None
        tg_id_override: Optional[int] = None
        uname_override: Optional[str] = None

        if reply_msg and reply_msg.from_user and not reply_msg.from_user.is_bot:
            target_u = reply_msg.from_user
            ident = str(target_u.id)
            tg_id_override = int(target_u.id)
            uname_override = target_u.username or None
        elif context.args:
            ident = context.args[0].strip()

        if not ident:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    [
                        "<code>/revoke &lt;telegram_id_oder_@username&gt;</code>",
                        "Oder in einer Gruppe auf die Nachricht einer Person mit <code>/revoke</code> antworten.",
                    ],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        # Gleiche zentrale Access-Policy wie /allow: /revoke darf weder das
        # eigene Konto sperren noch höherprivilegierte Konten treffen.
        target_row = await asyncio.to_thread(get_telegram_user_by_identifier, ident)
        try:
            assert_can_change_account(
                actor_role=access.get("role"),
                actor_record_id=(access.get("user") or {}).get("id"),
                actor_telegram_id=int(update.effective_user.id),
                target_row=target_row,
                target_telegram_id=_target_telegram_id(ident, tg_id_override, target_row),
                requested_role="user",
                requested_is_allowed=-1,
            )
        except AccessPolicyError as exc:
            self._log(
                "INFO",
                f"/revoke verweigert für Aktor {update.effective_user.id} "
                f"(Ziel {ident}): {exc.code} – {exc}",
            )
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Aktion nicht erlaubt",
                    html.escape(str(exc)),
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        row = await asyncio.to_thread(
            upsert_telegram_user_permission,
            ident,
            -1,
            "user",
            None,
            "Gesperrt via /revoke",
            tg_id_override,
            uname_override,
        )
        label = f"@{row['username']}" if row.get("username") else str(row.get("telegram_id"))
        self._log("INFO", f"Telegram-Nutzer {label} wurde gesperrt.")
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Zugriff entzogen",
                f"▪ <b>{html.escape(label)}</b> ist jetzt gesperrt.",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_list_users(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_USERS_MANAGE):
            return

        users = await asyncio.to_thread(list_telegram_users)
        mode = await asyncio.to_thread(get_telegram_access_mode)
        lines = [
            bf.header(bf.SEC_ADMIN, "Nutzerverwaltung"),
            bf.kv_table([("Modus", mode.upper()), ("Erfasst", str(len(users)))]),
            bf.rule(),
        ]
        for u in users[:30]:
            st = int(u.get("is_allowed", 0))
            badge = "✅" if st == 1 else ("⏳" if st == 0 else "🚫")
            role_tag = f" [{role_label(u.get('role')).upper()}]"
            uname = f"@{u['username']}" if u.get("username") else (u.get("first_name") or "-")
            tg_id = u.get("telegram_id") or "-"
            lines.append(
                f"{badge} <code>{tg_id}</code> · <b>{html.escape(uname)}</b>{role_tag}"
            )
        lines.append(bf.footer())
        await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def _cmd_alert(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if (
            not update.effective_message
            or not update.effective_chat
            or not update.effective_user
        ):
            return
        if not await self._authorize(update, require_permission=PERM_BOT_STREAMERS_MANAGE):
            return

        chat = update.effective_chat
        chat_id = int(chat.id)
        chat_title = (
            (chat.title or str(chat_id))
            if self._is_group_chat(update)
            else "Privatchat"
        )
        tg_user = update.effective_user
        args = context.args or []

        if not args or args[0].lower() in ("list", "status", "show"):
            subscriptions = await asyncio.to_thread(
                list_streamer_alert_subscriptions,
                chat_id=chat_id,
            )
            if not subscriptions:
                await update.effective_message.reply_text(
                    bf.notice(
                        bf.SEC_ADMIN,
                        bf.AREA_ADMIN,
                        "info",
                        "Keine Live-Alerts",
                        "Für diesen Chat sind noch keine Streamer-Alerts aktiv.\n"
                        "Aktivieren mit <code>/alert &lt;@username&gt;</code>.",
                    ),
                    parse_mode=ParseMode.HTML,
                )
                return
            lines = [
                bf.header(bf.SEC_ADMIN, "Live-Alerts · Dieser Chat"),
                bf.kv_table([("Abos", str(len(subscriptions)))]),
                bf.rule(),
            ]
            for sub in subscriptions:
                uname = str(sub.get("streamer_username") or "").lstrip("@")
                live_tag = " " + bf.LIVE if int(sub.get("streamer_is_live") or 0) else ""
                lines.append(f"▪ {bf.handle(uname)}{live_tag}")
            lines.append(
                "\nEntfernen mit <code>/alert off &lt;@username&gt;</code>.\n" + bf.footer()
            )
            await update.effective_message.reply_text(
                "\n".join(lines), parse_mode=ParseMode.HTML
            )
            return

        action = "add"
        target = args[0]
        first = target.lower()
        off_words = ("off", "remove", "del", "delete", "stop", "aus")
        on_words = ("on", "add", "set", "an")
        if first in off_words:
            action = "remove"
            target = args[1] if len(args) > 1 else ""
        elif first in on_words:
            target = args[1] if len(args) > 1 else ""
        elif len(args) > 1 and args[1].lower() in off_words:
            action = "remove"
        elif len(args) > 1 and args[1].lower() in on_words:
            action = "add"

        if not target:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    [
                        "<code>/alert &lt;@username&gt;</code> — Live-Alert in diesem Chat aktivieren",
                        "<code>/alert off &lt;@username&gt;</code> — Live-Alert deaktivieren",
                        "<code>/alert list</code> — aktive Alerts anzeigen",
                    ],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        streamer = await asyncio.to_thread(get_streamer_by_id_or_username, target)
        if not streamer:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Streamer nicht gefunden",
                    f"<code>{html.escape(str(target).lstrip('@'))}</code> wurde nicht gefunden.\n"
                    "Zuerst mit <code>/add &lt;username&gt;</code> anlegen.",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        uname = str(streamer.get("username") or target).lstrip("@")
        if action == "remove":
            removed = await asyncio.to_thread(
                remove_streamer_alert,
                int(streamer["id"]),
                chat_id,
            )
            if removed:
                msg = bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "ok",
                    "Live-Alert deaktiviert",
                    f"▪ Live-Alert für {bf.handle(uname)} deaktiviert.",
                )
            else:
                msg = bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "info",
                    "Kein Alert aktiv",
                    f"▪ Für {bf.handle(uname)} war kein Live-Alert aktiv.",
                )
            await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
            return

        await asyncio.to_thread(
            add_streamer_alert,
            int(streamer["id"]),
            chat_id,
            chat_title,
            int(tg_user.id),
            (tg_user.username or "").lstrip("@"),
        )
        live_hint = ""
        if int(streamer.get("is_live") or 0):
            live_url = f"https://www.tiktok.com/@{quote(uname, safe='')}/live"
            live_hint = (
                f"\n\n{bf.LIVE} Aktuell bereits live: "
                f'<a href="{html.escape(live_url, quote=True)}">TikTok Live öffnen →</a>'
            )
        warning = ""
        if not int(streamer.get("auto_monitor") or 0):
            warning = (
                "\n\n<i>Hinweis: Der Streamer ist nicht für Auto-Monitoring markiert. "
                f"Überwachung starten mit</i> <code>/track @{html.escape(uname)}</code>."
            )
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Live-Alert aktiviert",
                f"▪ Live-Alert für {bf.handle(uname)} aktiviert."
                f"{live_hint}"
                f"{warning}",
            ),
            parse_mode=ParseMode.HTML,
        )

    async def _cmd_streamurl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if (
            not update.effective_message
            or not update.effective_chat
            or not update.effective_user
        ):
            return
        if not await self._authorize(update, require_permission=PERM_BOT_STREAMURL_VIEW):
            return

        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                bf.usage(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    ["<code>/streamurl &lt;@username&gt;</code> — FLV-/HLS-URLs für VLC & Mediaplayer"],
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        username = args[0].strip().lstrip("@").lower()
        if not username:
            await update.effective_message.reply_text(
                bf.notice(
                    bf.SEC_ADMIN,
                    bf.AREA_ADMIN,
                    "error",
                    "Ungültiger Username",
                    "Beispiel: <code>/streamurl @supergirl0584</code>",
                ),
                parse_mode=ParseMode.HTML,
            )
            return

        streamer = await asyncio.to_thread(get_streamer_by_id_or_username, username)
        known_room_id = str((streamer or {}).get("room_id") or "").strip()
        active_session = (
            await asyncio.to_thread(get_active_stream_session, int(streamer["id"]))
            if streamer
            else None
        )

        res = await fetch_live_stream_urls(username, room_id=known_room_id)
        flv_url = str(res.get("flv_url") or "").strip()
        hls_url = str(res.get("hls_url") or "").strip()
        resolved_room_id = str(res.get("room_id") or known_room_id or "").strip()
        display_name = str(res.get("display_name") or (streamer or {}).get("display_name") or username)
        title = str(res.get("title") or "").strip()

        cache_id = 0
        if active_session and active_session.get("id"):
            cache_id = int(active_session["id"])
        elif resolved_room_id.isdigit():
            cache_id = int(resolved_room_id)

        if not flv_url and not hls_url and cache_id > 0:
            try:
                cached_raw = await get_bus().get_kv(f"{PREFIX_ALERT_STREAMS}{cache_id}")
                if cached_raw:
                    cached_meta = json.loads(cached_raw)
                    flv_url = str(cached_meta.get("flv_url") or "").strip()
                    hls_url = str(cached_meta.get("hls_url") or "").strip()
                    if not display_name or display_name == username:
                        display_name = str(cached_meta.get("display_name") or display_name)
            except Exception:
                pass

        safe_user = quote(username, safe="")
        public_base_url = config.resolve_public_base_url()
        if public_base_url and resolved_room_id.isdigit():
            join_url = f"{public_base_url}/go/live/{safe_user}?room_id={quote(resolved_room_id, safe='')}"
        else:
            join_url = f"https://www.tiktok.com/@{safe_user}/live"

        if not flv_url and not hls_url:
            err_hint = str(res.get("error") or "").strip()
            body = f"▪ {bf.handle(username)} — aktuell sind keine FLV-/HLS-URLs verfügbar."
            if err_hint:
                body += f"\n<i>Grund: {html.escape(err_hint)}</i>"
            await update.effective_message.reply_text(
                bf.notice(bf.SEC_ADMIN, bf.AREA_ADMIN, "warn", "Keine Stream-URLs", body),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("▶️ TikTok Live", url=join_url)]]
                ),
            )
            return

        if cache_id > 0:
            try:
                stream_meta = json.dumps(
                    {
                        "username": username,
                        "display_name": display_name,
                        "room_id": resolved_room_id,
                        "flv_url": flv_url,
                        "hls_url": hls_url,
                    },
                    ensure_ascii=False,
                )
                await get_bus().set_kv(
                    f"{PREFIX_ALERT_STREAMS}{cache_id}",
                    stream_meta,
                    ttl=21600,
                )
            except Exception:
                pass

        lines = [
            bf.header(bf.SEC_ADMIN, "Stream-URLs"),
            bf.blockquote(
                f"{bf.LIVE} · <b>{html.escape(display_name)}</b> {bf.handle(username)}"
            ),
        ]
        if title:
            lines.append(f"<i>{html.escape(title)}</i>")
        if hls_url:
            lines.append(f"<b>HLS (M3U8)</b>\n<code>{html.escape(hls_url)}</code>")
        if flv_url:
            lines.append(f"<b>FLV</b>\n<code>{html.escape(flv_url)}</code>")
        lines.append("<i>VLC: Medien → Netzwerkstream öffnen</i>")
        lines.append(bf.footer())

        rows: List[List[InlineKeyboardButton]] = [
            [InlineKeyboardButton("▶️ TikTok Live", url=join_url)]
        ]
        stream_row: List[InlineKeyboardButton] = []
        if flv_url:
            stream_row.append(InlineKeyboardButton("📺 FLV", url=flv_url))
        if hls_url:
            stream_row.append(InlineKeyboardButton("📡 HLS", url=hls_url))
        if stream_row:
            rows.append(stream_row)
        if public_base_url and cache_id > 0:
            token = sign_stream_token(cache_id)
            m3u_url = f"{public_base_url}/go/stream/{cache_id}.m3u?token={token}"
            rows.append([InlineKeyboardButton("🎬 VLC (.m3u)", url=m3u_url)])

        await update.effective_message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def _cmd_access_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_message:
            return
        if not await self._authorize(update, require_permission=PERM_BOT_SETTINGS_MANAGE):
            return

        if not context.args or context.args[0].lower() not in ("whitelist", "public"):
            curr = await asyncio.to_thread(get_telegram_access_mode)
            await update.effective_message.reply_text(
                bf.header(bf.SEC_ADMIN, "Zugriffsmodus")
                + f"\n\nAktuell: <b>{curr.upper()}</b>\n\n"
                "▪ <code>/mode whitelist</code> — nur freigeschaltete Personen\n"
                "▪ <code>/mode public</code> — alle Nutzer als Viewer\n"
                + bf.footer(),
                parse_mode=ParseMode.HTML,
            )
            return

        new_mode = await asyncio.to_thread(set_telegram_access_mode, context.args[0].lower())
        self._log("INFO", f"Telegram-Zugriffsmodus geändert auf: {new_mode.upper()}")
        await update.effective_message.reply_text(
            bf.notice(
                bf.SEC_ADMIN,
                bf.AREA_ADMIN,
                "ok",
                "Zugriffsmodus geändert",
                f"▪ Neu: <b>{new_mode.upper()}</b>",
            ),
            parse_mode=ParseMode.HTML,
        )


telegram_bot_service = TelegramBotService()
