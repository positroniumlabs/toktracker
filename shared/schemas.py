import re
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field, field_validator

from shared.permissions import is_valid_permission, is_valid_role, normalize_role


class StreamerCreateRequest(BaseModel):
    username: str = Field(..., description="TikTok @username (mit oder ohne @)")
    display_name: Optional[str] = Field(None, description="Optionaler Anzeigename")
    auto_track: bool = Field(True, description="Startet sofort den Hintergrund-Worker für diesen Streamer")
    auto_reconnect: bool = Field(True, description="Überwacht den Streamer dauerhaft (Auto-Polling wenn offline)")


class StreamerGroupCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=191, description="Eindeutiger Gruppenname")
    description: Optional[str] = Field(None, description="Optionale Beschreibung")
    color: Optional[str] = Field(None, description="Optionale Akzentfarbe (z. B. #58a6ff)")
    streamer_ids: List[int] = Field(default_factory=list, description="Initiale Streamer-IDs")


class StreamerGroupUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=191, description="Neuer Gruppenname")
    description: Optional[str] = Field(None, description="Neue Beschreibung")
    color: Optional[str] = Field(None, description="Neue Akzentfarbe")


class StreamerGroupMembersRequest(BaseModel):
    streamer_ids: List[int] = Field(default_factory=list, description="Vollständige Mitgliederliste")


class TrackActionRequest(BaseModel):
    action: str = Field("toggle", description="'start', 'stop' oder 'toggle'")
    auto_reconnect: bool = Field(True, description="Ob der Worker bei Offline-Status weiter pollen soll")


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=32,
        description="Eindeutiger Name des API-Keys (A-Z, a-z, 0-9, _ und -)",
    )
    scopes: Optional[List[str]] = Field(
        None,
        description="Explizite Web-Capabilities; null/omitted bedeutet Legacy-Vollzugriff",
    )


class ApiKeyScopesUpdateRequest(BaseModel):
    scopes: Optional[List[str]] = Field(
        None,
        description="Neue Capability-Liste; null stellt ausdrücklich Legacy-Vollzugriff her",
    )


class StreamerAlertCreateRequest(BaseModel):
    streamer_id: Optional[int] = Field(None, description="Interne Streamer-ID (alternativ username angeben)")
    username: Optional[str] = Field(None, description="TikTok @username des Streamers")
    chat_id: int = Field(..., description="Telegram-Chat-ID (Gruppe oder Privatchat)")
    chat_title: str = Field("", description="Anzeigename des Chats")
    created_by_telegram_id: Optional[int] = Field(None, description="Telegram-ID des Erstellers")
    created_by_username: str = Field("", description="Telegram-Username des Erstellers")


class GiftCreateRequest(BaseModel):
    streamer_id: Optional[int] = Field(None, description="Interne Streamer-ID (alternativ username angeben)")
    username: Optional[str] = Field(None, description="TikTok @username des Streamers")
    session_id: Optional[int] = Field(None, gt=0, description="Zugehörige Stream-Session (Pflicht bei Angabe: gleicher Streamer)")
    idempotency_key: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="Stabiler Client-Key gegen doppelte manuelle Buchungen",
    )
    gift_name: str = Field("Rose", min_length=1, max_length=128, description="Name des TikTok-Geschenks")
    diamond_count: int = Field(1, ge=1, description="Coin-/Diamond-Wert pro einzelnem Geschenk")
    repeat_count: int = Field(1, ge=1, description="Anzahl (Combo/Streak)")
    sender_username: str = Field("live_viewer", description="@username des Spenders")
    sender_nickname: Optional[str] = Field(None, max_length=191, description="Anzeigename des Spenders")
    source: str = Field("manual", max_length=32, description="Quelle des Eintrags (manual, webhook, tiktoklive)")

    @field_validator("sender_username")
    @classmethod
    def _validate_sender_username(cls, value: str) -> str:
        clean = str(value or "").strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9._]{1,24}", clean):
            raise ValueError(
                "sender_username enthält ungültige Zeichen; erlaubt sind 1-24 Zeichen aus A-Z, a-z, 0-9, . und _."
            )
        return clean


class SettingsUpdateRequest(BaseModel):
    usd_per_diamond: Optional[float] = Field(None, gt=0, description="Netto-Auszahlung in USD pro Coin/Diamond")
    gross_usd_per_coin: Optional[float] = Field(None, gt=0, description="Brutto-Zuschauerkaufpreis in USD pro Coin")
    usd_to_eur_rate: Optional[float] = Field(None, gt=0, description="Wechselkurs USD zu EUR")
    currency_primary: Optional[str] = Field(None, description="'EUR' oder 'USD'")
    poll_interval_seconds: Optional[int] = Field(None, ge=15, description="Polling-Intervall in Sekunden für Offline-Streamer")
    # Bewusst KEINE api_key/api_keys-Felder: API-Keys werden ausschließlich
    # über /api/api-keys verwaltet (Recht api_keys.manage). Über /api/settings
    # könnten sie sonst mit dem schwächeren settings.manage geschrieben und
    # im Klartext gelesen werden.
    telegram_access_mode: Optional[str] = Field(
        None,
        description="Telegram-Bot Zugriffsmodus: 'whitelist' (nur freigeschaltete Personen) oder 'public' (alle Nutzer)",
    )
    public_banner_enabled: Optional[Union[bool, int, str]] = Field(None, description="Öffentliches Banner ein-/ausschalten")
    public_banner_title: Optional[str] = Field(None, description="Titel des Banners")
    public_banner_text: Optional[str] = Field(None, description="Textinhalt des Banners")
    public_banner_style: Optional[str] = Field(None, description="Stil des Banners: highlight | info | success | warning")
    public_banner_btn_text: Optional[str] = Field(None, description="Beschriftung des Buttons")
    public_banner_btn_url: Optional[str] = Field(None, description="Ziel-URL des Buttons (optional)")
    public_show_donors: Optional[Union[bool, int, str]] = Field(
        None,
        description="Spender-Namen auf öffentlichen Flächen anzeigen (1) oder maskieren (0)",
    )


class PasswordLoginPayload(BaseModel):
    username: Optional[str] = Field(
        None,
        max_length=64,
        description="Lokaler Benutzername; leer nur für den deprecated ENV-Fallback",
    )
    password: str = Field(..., min_length=1, max_length=256, description="Passwort")


class AccountRequestCreatePayload(BaseModel):
    username: str = Field(
        ...,
        min_length=3,
        max_length=64,
        description="Gewünschter lokaler Benutzername",
    )
    telegram_username: str = Field(
        ...,
        min_length=5,
        max_length=191,
        description="Telegram-Benutzername mit oder ohne @",
    )
    message: Optional[str] = Field(
        None,
        max_length=2000,
        description="Optionale Nachricht an die Administratoren",
    )
    website: Optional[str] = Field(
        None,
        max_length=255,
        description="Honeypot-Feld; darf von Browsern nicht ausgefüllt werden",
    )


class AccountSetupPayload(BaseModel):
    token: str = Field(..., min_length=16, max_length=128, description="Einmal-Setup-Token")
    password: str = Field(..., min_length=12, max_length=256, description="Neues Passwort")
    password_confirm: str = Field(
        ...,
        min_length=12,
        max_length=256,
        description="Wiederholung des neuen Passworts",
    )


class AccountRequestApprovalPayload(BaseModel):
    role: str = Field(
        "user",
        description="Rolle, die nach dem erfolgreichen Passwort-Setup aktiv wird",
    )

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if not is_valid_role(value):
            raise ValueError(
                "Ungültige Rolle. Erlaubt sind: viewer, user, moderator, admin."
            )
        return normalize_role(value)


class TelegramUserPermissionRequest(BaseModel):
    identifier: str = Field(
        ...,
        description="Telegram User-ID oder @username",
    )
    role: str = Field(
        "user",
        description=(
            "Rolle: 'viewer' (nur öffentliche Inhalte), 'user' (Whitelist-Leserechte), "
            "'moderator' (Statistiken lesen, keine Schreibrechte) oder 'admin' (Vollzugriff)"
        ),
    )
    is_allowed: int = Field(
        1,
        description="1 = Freigeschaltet, 0 = Wartend/Entzogen, -1 = Gesperrt (auch im Public-Modus blockiert)",
    )
    first_name: Optional[str] = Field(None, description="Optionaler Name / Beschreibung")
    note: Optional[str] = Field(None, description="Optionale Notiz")

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if not is_valid_role(value):
            raise ValueError(
                "Ungültige Rolle. Erlaubt sind: viewer, user, moderator, admin."
            )
        return normalize_role(value)


class TelegramUserPermissionsUpdateRequest(BaseModel):
    grants: List[str] = Field(
        default_factory=list,
        description="Persönlich erteilte Capabilities (zusätzlich zur Rolle)",
    )
    denies: List[str] = Field(
        default_factory=list,
        description="Persönlich entzogene Capabilities (überstimmen Rolle und Grants)",
    )

    @field_validator("grants", "denies")
    @classmethod
    def _validate_permissions(cls, values: List[str]) -> List[str]:
        cleaned: List[str] = []
        for value in values or []:
            key = str(value or "").strip()
            if not is_valid_permission(key):
                raise ValueError(f"Unbekanntes Recht: {key}")
            if key not in cleaned:
                cleaned.append(key)
        return cleaned


class GiftStatItem(BaseModel):
    gift_name: str
    diamond_count: int = 0
    total_quantity: int
    total_coins: int
    events_count: int = 0
    usd_net: float
    eur_net: float


class GifterStatItem(BaseModel):
    sender_username: str
    sender_nickname: str
    is_super_fan: bool = False
    total_coins: int
    gifts_sent: int
    transactions: int = 1
    usd_net: float
    eur_net: float


class StreamerReportCard(BaseModel):
    streamer_id: int
    username: str
    display_name: str
    is_live: bool
    is_tracking_active: bool
    worker_state: str
    current_viewers: int
    follower_count: int
    # Zeitraum-Werte (z.B. letzte 24h)
    period_hours: int
    period_coins: int
    period_gifts_sent: int
    period_gift_events: int
    period_unique_gifters: int
    period_usd_net: float
    period_eur_net: float
    period_usd_gross: float
    period_eur_gross: float
    period_sessions_count: int
    period_peak_viewers: int
    # All-Time Vergleichswerte
    alltime_coins: int
    alltime_usd_net: float
    alltime_eur_net: float
    # Top-Listen im Zeitraum
    top_gifts: List[GiftStatItem] = []
    top_gifters: List[GifterStatItem] = []
    # Vorformatierter Text für Telegram-Nachrichten
    telegram_text: str


class DailyBotReportResponse(BaseModel):
    generated_at: str
    period_hours: int
    cutoff_timestamp: str
    currency_primary: str
    totals: Dict[str, Any]
    streamers: List[StreamerReportCard]
    telegram_markdown: str
    telegram_html: str


class DonorCRMUpdateRequest(BaseModel):
    is_vip: Optional[bool] = Field(None, description="VIP / Watchlist-Status")
    tags: Optional[List[str]] = Field(None, description="Liste von Tags / Labels")
    notes: Optional[str] = Field(None, description="Interne Admin-Notizen zum Spender")


class CollageRenderRequest(BaseModel):
    mode: str = Field("charts", description="Modus: charts, cards oder sql")
    scope_type: str = Field("all", description="Scope-Typ: all, streamer oder group")
    streamer_id: Optional[int] = Field(None, description="Optionale Streamer-ID")
    group_id: Optional[int] = Field(None, description="Optionale Gruppen-ID")
    period: str = Field("24h", description="Zeitraum: today, 24h, 7d, 30d, all")
    metric: str = Field("eur", description="Metrik: eur oder coins")
    views: List[str] = Field(
        default_factory=lambda: ["timeline", "streamers", "timeofday", "gifts"],
        description="Ausgewählte Chart-Ansichten",
    )
    layout: Optional[str] = Field(None, description="Optionales Raster wie 2x2 oder 3x2")
    title: str = Field("", max_length=80, description="Optionaler Titel")
    sql: str = Field("", max_length=800, description="SQL-DSL-Query für mode=sql")
    force_refresh: bool = Field(False, description="Cache umgehen")


