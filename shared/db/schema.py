"""
TokTracker - Schema-Initialisierung und Migrationen für MariaDB/MySQL.
"""

import logging
import re
import threading
from datetime import datetime

from shared.config import config
from shared.db._base import (
    DEFAULT_SETTINGS,
    MariaDBConnection,
    _open_connection,
    get_db,
    is_duplicate_entry_error,
)

logger = logging.getLogger("toktracker.schema")

_db_init_lock = threading.Lock()


_db_initialized: bool = False


def _ddl_error_is_duplicate(exc: Exception) -> bool:
    """1060 = Duplicate column name, 1061 = Duplicate key name (MariaDB)."""
    code = getattr(exc, "args", (None,))[0]
    return code in (1060, 1061)


def _ensure_column(conn: MariaDBConnection, table: str, column: str, col_def: str) -> None:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND COLUMN_NAME = ?
        """,
        (config.mysql_database, table, column),
    ).fetchone()
    if not row or int(row[0]) == 0:
        try:
            conn.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {col_def}")
        except Exception as exc:  # noqa: BLE001
            # Mehrere Container starten parallel (App + Ingest + Bot + Scheduler):
            # Der INFORMATION_SCHEMA-Check ist nicht transaktional - ein Zweiter
            # kann die Spalte zwischen Check und DDL angelegt haben. Der
            # Duplicate-Fehler ist dann kein Defekt, sondern der gewuenschte
            # Endzustand.
            if not _ddl_error_is_duplicate(exc):
                raise
            logger.info("Spalte %s.%s existiert bereits (Parallel-Start).", table, column)


def _ensure_index(conn: MariaDBConnection, table: str, index_name: str, columns_sql: str, unique: bool = False) -> None:
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND INDEX_NAME = ?
        """,
        (config.mysql_database, table, index_name),
    ).fetchone()
    if not row or int(row[0]) == 0:
        uniq_kw = "UNIQUE " if unique else ""
        try:
            conn.execute(f"CREATE {uniq_kw}INDEX {index_name} ON {table}({columns_sql})")
        except Exception as exc:  # noqa: BLE001
            if not _ddl_error_is_duplicate(exc):
                raise
            logger.info("Index %s auf %s existiert bereits (Parallel-Start).", index_name, table)


def _drop_index(conn: MariaDBConnection, table: str, index_name: str) -> None:
    """Entfernt einen obsoleten Index (idempotent, toleriert Parallel-Start)."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND INDEX_NAME = ?
        """,
        (config.mysql_database, table, index_name),
    ).fetchone()
    if row and int(row[0]) > 0:
        try:
            conn.execute(f"DROP INDEX {index_name} ON {table}")
            logger.info("Obsoleter Index %s auf %s entfernt.", index_name, table)
        except Exception as exc:  # noqa: BLE001
            if not _ddl_error_is_duplicate(exc):
                raise


def _ensure_unique_index_with_dedup_hint(
    conn: MariaDBConnection,
    table: str,
    index_name: str,
    columns_sql: str,
    dedup_script: str,
) -> bool:
    """Legt einen UNIQUE-Index für Bestandsinstallationen an (F-04/F-10).

    Gibt es Bestandsduplikate (Fehler 1062), wird NIEMALS still etwas
    gelöscht: Der Fehler wird protokolliert und auf das reproduzierbare
    Migrationsskript (Dry-Run als Default, '--apply' zum Ausführen) verwiesen.
    Rückgabe: True, wenn der Index existiert, sonst False.
    """
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND INDEX_NAME = ?
        """,
        (config.mysql_database, table, index_name),
    ).fetchone()
    if row and int(row[0]) > 0:
        return True
    try:
        conn.execute(f"CREATE UNIQUE INDEX {index_name} ON {table}({columns_sql})")
        return True
    except Exception as exc:  # noqa: BLE001
        if _ddl_error_is_duplicate(exc):
            # Parallel-Start: Ein anderer Container hat den Index schon angelegt.
            return True
        if is_duplicate_entry_error(exc):
            logger.error(
                "UNIQUE-Index %s auf %s konnte nicht angelegt werden: Bestandsduplikate "
                "vorhanden. Es wurde nichts gelöscht. Bitte zuerst ein Backup der Tabelle "
                "erstellen (mysqldump) und den Bestand mit 'python %s' pruefen "
                "(Dry-Run); die bereinigende Migration laeuft mit 'python %s --apply'.",
                index_name,
                table,
                dedup_script,
                dedup_script,
            )
            return False
        raise


def _ensure_datetime_column(
    conn: MariaDBConnection,
    table: str,
    column: str,
    nullable: bool = False,
) -> None:
    """Migriert VARCHAR-Zeitstempel-Spalten idempotent auf natives DATETIME."""
    row = conn.execute(
        """
        SELECT DATA_TYPE
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND COLUMN_NAME = ?
        """,
        (config.mysql_database, table, column),
    ).fetchone()
    if not row or str(row[0]).lower() == "datetime":
        return
    if nullable:
        conn.execute(f"UPDATE {table} SET {column} = NULL WHERE {column} = ''")
    null_sql = "NULL" if nullable else "NOT NULL"
    conn.execute(f"ALTER TABLE {table} MODIFY COLUMN {column} DATETIME {null_sql}")
    logger.info("Spalte %s.%s auf DATETIME (%s) migriert.", table, column, null_sql)


def _init_schema() -> None:
    # 1. Datenbank anlegen, falls sie noch nicht existiert
    try:
        bootstrap_conn = _open_connection(include_db=False)
        try:
            with bootstrap_conn.cursor() as cur:
                db_name = re.sub(r"[^a-zA-Z0-9_]", "", config.mysql_database) or "toktracker"
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            bootstrap_conn.commit()
        finally:
            bootstrap_conn.close()
    except Exception:
        # Falls der MySQL-User keine CREATE DATABASE Rechte hat und die DB bereits existiert, normal fortfahren
        pass

    raw_conn = _open_connection(include_db=True)
    conn = MariaDBConnection(raw_conn)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                `key` VARCHAR(128) PRIMARY KEY,
                `value` TEXT NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS revenue_profiles (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(191) NOT NULL UNIQUE,
                gross_region VARCHAR(16) NOT NULL DEFAULT 'DE',
                creator_region VARCHAR(16) NOT NULL DEFAULT 'DE',
                coin_price_usd DECIMAL(14,8) NOT NULL DEFAULT 0.01050000,
                creator_share_pct DECIMAL(6,4) NOT NULL DEFAULT 0.5000,
                agency_share_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0000,
                payout_fee_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0000,
                tax_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0000,
                coin_price_uncertainty_pct DECIMAL(6,4) NOT NULL DEFAULT 0.1000,
                creator_share_uncertainty_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0500,
                agency_share_max_pct DECIMAL(6,4) NOT NULL DEFAULT 0.1000,
                tax_max_pct DECIMAL(6,4) NOT NULL DEFAULT 0.2000,
                fx_rate DECIMAL(14,8) NOT NULL DEFAULT 0.92000000,
                fx_uncertainty_pct DECIMAL(6,4) NOT NULL DEFAULT 0.0200,
                is_default TINYINT DEFAULT 0,
                valid_from VARCHAR(64) NOT NULL,
                created_at VARCHAR(64) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamers (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(191) NOT NULL UNIQUE,
                display_name VARCHAR(255),
                avatar_url TEXT,
                room_id VARCHAR(128),
                follower_count BIGINT DEFAULT 0,
                is_live TINYINT DEFAULT 0,
                is_tracking TINYINT DEFAULT 0,
                auto_monitor TINYINT DEFAULT 0,
                current_viewers INT DEFAULT 0,
                last_error TEXT,
                created_at VARCHAR(64) NOT NULL,
                last_seen_at VARCHAR(64),
                -- F-10 Fencing-Token: Owner-ID (Ingest-Instanz) der Lease.
                -- NULL = kein Owner (Monolith/Bestand, unguarded). Guards
                -- lesen die Spalte mit SELECT ... FOR UPDATE in derselben
                -- Transaktion wie den Schreibcommit (shared/db/leases.py).
                lease_owner VARCHAR(128) NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stream_sessions (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                room_id VARCHAR(128),
                title VARCHAR(512) DEFAULT '',
                started_at DATETIME NOT NULL,
                ended_at DATETIME NULL,
                peak_viewers INT DEFAULT 0,
                last_fan_tickets BIGINT DEFAULT 0,
                status VARCHAR(32) DEFAULT 'active',
                -- F-10: genau eine aktive Session pro Streamer. Die generierte
                -- Spalte ist nur bei status='active' befüllt (sonst NULL); der
                -- Unique-Index erlaubt mehrere NULLs, aber max. eine aktive
                -- Session je Streamer.
                active_streamer_id BIGINT GENERATED ALWAYS AS (
                    IF(status = 'active', streamer_id, NULL)
                ) VIRTUAL,
                UNIQUE KEY uq_stream_sessions_active (active_streamer_id),
                CONSTRAINT fk_sessions_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_events (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                session_id BIGINT NULL,
                event_uid VARCHAR(191) UNIQUE,
                sender_user_id VARCHAR(128) DEFAULT '',
                sender_username VARCHAR(191) NOT NULL,
                sender_nickname VARCHAR(255),
                is_super_fan TINYINT DEFAULT 0,
                gift_id INT DEFAULT 0,
                gift_name VARCHAR(255) NOT NULL,
                gift_icon_url TEXT,
                diamond_count INT NOT NULL,
                repeat_count INT NOT NULL DEFAULT 1,
                combo_count INT DEFAULT 1,
                group_id VARCHAR(128) DEFAULT '',
                room_fan_tickets BIGINT DEFAULT 0,
                total_coins BIGINT NOT NULL,
                usd_net DECIMAL(14,4) NOT NULL,
                eur_net DECIMAL(14,4) NOT NULL,
                usd_gross DECIMAL(14,4) NOT NULL,
                eur_gross DECIMAL(14,4) NOT NULL,
                battle_id BIGINT NULL,
                source VARCHAR(64) DEFAULT 'tiktoklive',
                created_at DATETIME NOT NULL,
                CONSTRAINT fk_gifts_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE,
                CONSTRAINT fk_gifts_session FOREIGN KEY (session_id) REFERENCES stream_sessions(id) ON DELETE SET NULL,
                KEY idx_gift_events_battle (battle_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        # Rollup-Tabellen: voraggregierte Gift-Daten für schnelle Analytics.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_daily (
                day DATE NOT NULL,
                streamer_id BIGINT NOT NULL,
                events_count BIGINT NOT NULL DEFAULT 0,
                total_gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                PRIMARY KEY (day, streamer_id),
                KEY idx_gift_daily_streamer (streamer_id, day)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_daily_sender (
                day DATE NOT NULL,
                streamer_id BIGINT NOT NULL,
                sender_username VARCHAR(191) NOT NULL,
                events_count BIGINT NOT NULL DEFAULT 0,
                gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                sender_nickname VARCHAR(255) DEFAULT '',
                is_super_fan TINYINT NOT NULL DEFAULT 0,
                PRIMARY KEY (day, streamer_id, sender_username),
                KEY idx_gift_daily_sender_streamer (streamer_id, day),
                KEY idx_gift_daily_sender_cover (
                    day, sender_username, total_coins, gifts_sent, events_count,
                    usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high
                )
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_daily_gift (
                day DATE NOT NULL,
                streamer_id BIGINT NOT NULL,
                gift_name VARCHAR(255) NOT NULL,
                diamond_count INT NOT NULL,
                gift_id INT NOT NULL DEFAULT 0,
                events_count BIGINT NOT NULL DEFAULT 0,
                gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                PRIMARY KEY (day, streamer_id, gift_name, diamond_count),
                KEY idx_gift_daily_gift_streamer (streamer_id, day)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_hourly (
                hour_start DATETIME NOT NULL,
                streamer_id BIGINT NOT NULL,
                events_count BIGINT NOT NULL DEFAULT 0,
                total_gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_gross DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                PRIMARY KEY (hour_start, streamer_id),
                KEY idx_gift_hourly_streamer (streamer_id, hour_start)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_session (
                session_id BIGINT NOT NULL PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                events_count BIGINT NOT NULL DEFAULT 0,
                total_gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                KEY idx_gift_session_streamer (streamer_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_sender_top (
                period VARCHAR(8) NOT NULL,
                sender_username VARCHAR(191) NOT NULL,
                events_count BIGINT NOT NULL DEFAULT 0,
                gifts_sent BIGINT NOT NULL DEFAULT 0,
                total_coins BIGINT NOT NULL DEFAULT 0,
                usd_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                usd_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_low DECIMAL(14,4) NOT NULL DEFAULT 0,
                eur_net_high DECIMAL(14,4) NOT NULL DEFAULT 0,
                sender_nickname VARCHAR(255) DEFAULT '',
                is_super_fan TINYINT NOT NULL DEFAULT 0,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (period, sender_username),
                KEY idx_gift_sender_top_coins (period, total_coins)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_period_stats (
                period VARCHAR(8) NOT NULL PRIMARY KEY,
                unique_gifters BIGINT NOT NULL DEFAULT 0,
                updated_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS analytics_snapshots (
                snapshot_key VARCHAR(64) NOT NULL PRIMARY KEY,
                payload LONGTEXT NOT NULL,
                updated_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telegram_users (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                telegram_id BIGINT UNIQUE,
                username VARCHAR(191),
                first_name VARCHAR(255) DEFAULT '',
                role VARCHAR(32) DEFAULT 'user',
                is_allowed TINYINT DEFAULT 0,
                note VARCHAR(512) DEFAULT '',
                created_at VARCHAR(64) NOT NULL,
                last_seen_at VARCHAR(64)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS telegram_user_permissions (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                permission VARCHAR(64) NOT NULL,
                effect VARCHAR(8) NOT NULL DEFAULT 'grant',
                created_by VARCHAR(191) DEFAULT '',
                created_at VARCHAR(64) NOT NULL,
                UNIQUE KEY uq_telegram_user_permission (user_id, permission),
                CONSTRAINT fk_tg_user_permissions_user
                    FOREIGN KEY (user_id) REFERENCES telegram_users(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS web_users (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(64) NOT NULL,
                username_normalized VARCHAR(64) NOT NULL,
                display_name VARCHAR(255) DEFAULT '',
                password_hash VARCHAR(255) NOT NULL,
                role VARCHAR(32) DEFAULT 'user',
                is_allowed TINYINT DEFAULT 0,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                last_login_at VARCHAR(64) NULL,
                UNIQUE KEY uq_web_users_username_normalized (username_normalized)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_requests (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(64) NOT NULL,
                username_normalized VARCHAR(64) NOT NULL,
                active_username_normalized VARCHAR(64) NULL,
                telegram_username_submitted VARCHAR(191) NOT NULL DEFAULT '',
                telegram_id BIGINT NULL,
                telegram_username VARCHAR(191) NULL,
                telegram_chat_id BIGINT NULL,
                active_telegram_id BIGINT NULL,
                telegram_first_name VARCHAR(255) NOT NULL DEFAULT '',
                identity_mismatch TINYINT NOT NULL DEFAULT 0,
                message TEXT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'awaiting_telegram',
                role VARCHAR(32) NULL,
                reviewed_by VARCHAR(191) NULL,
                reviewed_at DATETIME NULL,
                telegram_token_hash CHAR(64) NULL,
                telegram_token_expires_at DATETIME NULL,
                telegram_verified_at DATETIME NULL,
                approved_at DATETIME NULL,
                completed_at DATETIME NULL,
                setup_token_hash CHAR(64) NULL,
                setup_token_expires_at DATETIME NULL,
                notification_status VARCHAR(32) NOT NULL DEFAULT 'not_required',
                notification_error VARCHAR(512) NOT NULL DEFAULT '',
                notification_attempts INT NOT NULL DEFAULT 0,
                last_notification_attempt_at DATETIME NULL,
                notification_sent_at DATETIME NULL,
                web_user_id BIGINT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                UNIQUE KEY uq_account_requests_active_username (active_username_normalized),
                UNIQUE KEY uq_account_requests_active_telegram (active_telegram_id),
                UNIQUE KEY uq_account_requests_telegram_token (telegram_token_hash),
                UNIQUE KEY uq_account_requests_setup_token (setup_token_hash),
                KEY idx_account_requests_status (status),
                KEY idx_account_requests_telegram_id (telegram_id),
                KEY idx_account_requests_web_user (web_user_id),
                KEY idx_account_requests_created (created_at),
                CONSTRAINT fk_account_requests_web_user
                    FOREIGN KEY (web_user_id) REFERENCES web_users(id) ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tiktok_battles (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                session_id BIGINT NULL,
                -- F-04: leere battle_id wird als NULL gespeichert (NULL erlaubt
                -- mehrere Zeilen im Unique-Index; '' hätte kollidiert).
                battle_id VARCHAR(128) NULL,
                opponent_user_id VARCHAR(128) DEFAULT '',
                opponent_username VARCHAR(191) DEFAULT '',
                opponent_display_name VARCHAR(255) DEFAULT '',
                opponent_avatar_url TEXT,
                started_at DATETIME NOT NULL,
                ended_at DATETIME NULL,
                duration_seconds INT DEFAULT 300,
                streamer_score INT DEFAULT 0,
                opponent_score INT DEFAULT 0,
                result VARCHAR(32) DEFAULT 'ONGOING',
                streamer_mvp_name VARCHAR(255) DEFAULT '',
                streamer_mvp_score INT DEFAULT 0,
                streamer_mvp_avatar TEXT,
                opponent_mvp_name VARCHAR(255) DEFAULT '',
                opponent_mvp_score INT DEFAULT 0,
                opponent_mvp_avatar TEXT,
                coins_earned BIGINT DEFAULT 0,
                usd_net DECIMAL(14,4) DEFAULT 0.0000,
                eur_net DECIMAL(14,4) DEFAULT 0.0000,
                usd_gross DECIMAL(14,4) DEFAULT 0.0000,
                eur_gross DECIMAL(14,4) DEFAULT 0.0000,
                -- D-03: Revenue-Snapshot bei Battle-Start, damit spaetere
                -- Profiländerungen den Abschluss nicht rueckwirkend veraendern.
                revenue_profile_id BIGINT NULL,
                coin_price_usd DECIMAL(14,8) NULL,
                creator_share_pct DECIMAL(6,4) NULL,
                agency_share_pct DECIMAL(6,4) NULL,
                payout_fee_pct DECIMAL(6,4) NULL,
                tax_pct DECIMAL(6,4) NULL,
                fx_rate DECIMAL(14,8) NULL,
                status VARCHAR(32) DEFAULT 'active',
                raw_data_json MEDIUMTEXT,
                created_at DATETIME NOT NULL,
                -- F-04: ein Battle pro (Streamer, battle_id); NULL-battle_id
                -- Zeilen bleiben bewusst mehrfach erlaubt.
                UNIQUE KEY uq_battles_streamer_battle (streamer_id, battle_id),
                CONSTRAINT fk_battles_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE,
                CONSTRAINT fk_battles_session FOREIGN KEY (session_id) REFERENCES stream_sessions(id) ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamer_alerts (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                chat_title VARCHAR(255) DEFAULT '',
                created_by_telegram_id BIGINT NULL,
                created_by_username VARCHAR(191) DEFAULT '',
                enabled TINYINT DEFAULT 1,
                last_notified_session_id BIGINT NULL,
                last_notified_at VARCHAR(64),
                created_at VARCHAR(64) NOT NULL,
                UNIQUE KEY uq_streamer_alert (streamer_id, chat_id),
                CONSTRAINT fk_streamer_alerts_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS live_alert_deliveries (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                alert_id BIGINT NOT NULL,
                session_id BIGINT NOT NULL,
                streamer_id BIGINT NOT NULL,
                username VARCHAR(191) NOT NULL,
                display_name VARCHAR(255) NOT NULL DEFAULT '',
                avatar_url TEXT,
                title VARCHAR(512) NOT NULL DEFAULT '',
                room_id VARCHAR(128) NOT NULL DEFAULT '',
                event_timestamp VARCHAR(64) NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'pending',
                attempts INT NOT NULL DEFAULT 0,
                last_error VARCHAR(1024) NOT NULL DEFAULT '',
                available_at DATETIME NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                sent_at DATETIME NULL,
                UNIQUE KEY uq_live_alert_delivery (alert_id, session_id),
                KEY idx_live_alert_delivery_pending
                    (status, available_at, created_at, id),
                KEY idx_live_alert_delivery_session (session_id),
                CONSTRAINT fk_live_alert_delivery_alert
                    FOREIGN KEY (alert_id) REFERENCES streamer_alerts(id) ON DELETE CASCADE,
                CONSTRAINT fk_live_alert_delivery_session
                    FOREIGN KEY (session_id) REFERENCES stream_sessions(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamer_groups (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(191) NOT NULL UNIQUE,
                description VARCHAR(512) DEFAULT '',
                color VARCHAR(16) DEFAULT '',
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS streamer_group_members (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                group_id BIGINT NOT NULL,
                streamer_id BIGINT NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                UNIQUE KEY uq_group_streamer (group_id, streamer_id),
                CONSTRAINT fk_group_members_group FOREIGN KEY (group_id) REFERENCES streamer_groups(id) ON DELETE CASCADE,
                CONSTRAINT fk_group_members_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS page_views (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                path VARCHAR(255) NOT NULL,
                visitor_hash VARCHAR(64) NOT NULL,
                user_agent VARCHAR(512) DEFAULT '',
                device_type VARCHAR(32) DEFAULT 'desktop',
                referrer VARCHAR(512) DEFAULT '',
                status_code INT DEFAULT 200,
                response_time_ms DOUBLE DEFAULT 0.0,
                created_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_sessions (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                session_type VARCHAR(32) NOT NULL,
                telegram_id BIGINT NULL,
                username VARCHAR(191) DEFAULT '',
                first_name VARCHAR(255) DEFAULT '',
                client_ip_hash VARCHAR(64) DEFAULT '',
                status VARCHAR(32) DEFAULT 'active',
                details_json TEXT,
                created_at VARCHAR(64) NOT NULL,
                last_active_at VARCHAR(64) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                streamer_id BIGINT NOT NULL,
                session_id BIGINT NULL,
                user_id VARCHAR(128) DEFAULT '',
                username VARCHAR(191) NOT NULL,
                nickname VARCHAR(255) DEFAULT '',
                avatar_url TEXT,
                comment TEXT NOT NULL,
                is_whale TINYINT DEFAULT 0,
                whale_tier VARCHAR(32) DEFAULT '',
                created_at DATETIME NOT NULL,
                CONSTRAINT fk_chat_streamer FOREIGN KEY (streamer_id) REFERENCES streamers(id) ON DELETE CASCADE,
                CONSTRAINT fk_chat_session FOREIGN KEY (session_id) REFERENCES stream_sessions(id) ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS donor_crm (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(191) NOT NULL UNIQUE,
                is_vip TINYINT DEFAULT 0,
                tags TEXT,
                notes TEXT,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_calls (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                endpoint VARCHAR(191) NOT NULL,
                method VARCHAR(16) NOT NULL DEFAULT 'GET',
                status_code INT NOT NULL DEFAULT 200,
                response_time_ms FLOAT NOT NULL DEFAULT 0.0,
                client_ip VARCHAR(64) DEFAULT '',
                ip_hash VARCHAR(64) DEFAULT '',
                user_agent VARCHAR(500) DEFAULT '',
                auth_type VARCHAR(32) DEFAULT 'none',
                api_key_name VARCHAR(64) DEFAULT '',
                is_external TINYINT NOT NULL DEFAULT 1,
                query_params VARCHAR(500) DEFAULT '',
                created_at DATETIME NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        # Scoped API-Keys (Vorbereitung; Auth-Anbindung erfolgt in der API-Schicht).
        # Gespeichert wird nur der SHA-256-Hash + ein Hint, niemals das Secret.
        # scopes = '' bedeutet Legacy-Vollzugriff; sonst Komma-liste von Capabilities.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(191) NOT NULL,
                secret_hash CHAR(64) NOT NULL,
                secret_hint VARCHAR(32) NOT NULL DEFAULT '',
                scopes TEXT NOT NULL,
                created_by VARCHAR(191) NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL,
                last_used_at DATETIME NULL,
                enabled TINYINT NOT NULL DEFAULT 1,
                UNIQUE KEY uq_api_keys_name (name),
                UNIQUE KEY uq_api_keys_secret_hash (secret_hash)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )

        _ensure_column(conn, "tiktok_battles", "battle_mode", "VARCHAR(32) DEFAULT '1v1'")
        _ensure_column(conn, "tiktok_battles", "teammate_user_id", "VARCHAR(128) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "teammate_username", "VARCHAR(191) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "teammate_display_name", "VARCHAR(255) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "teammate_avatar_url", "TEXT")
        _ensure_column(conn, "tiktok_battles", "teammate_score", "BIGINT DEFAULT 0")
        _ensure_column(conn, "tiktok_battles", "opponent2_user_id", "VARCHAR(128) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent2_username", "VARCHAR(191) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent2_display_name", "VARCHAR(255) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent2_avatar_url", "TEXT")
        _ensure_column(conn, "tiktok_battles", "opponent2_score", "BIGINT DEFAULT 0")
        _ensure_column(conn, "tiktok_battles", "opponent3_user_id", "VARCHAR(128) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent3_username", "VARCHAR(191) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent3_display_name", "VARCHAR(255) DEFAULT ''")
        _ensure_column(conn, "tiktok_battles", "opponent3_avatar_url", "TEXT")
        _ensure_column(conn, "tiktok_battles", "opponent3_score", "BIGINT DEFAULT 0")
        _ensure_column(conn, "tiktok_battles", "streamer_rank", "INT DEFAULT 0")

        _ensure_column(conn, "streamers", "revenue_profile_id", "BIGINT NULL")
        # F-10: Fencing-Token für Multi-Ingest-Betrieb (idempotent für Bestands-DBs).
        _ensure_column(conn, "streamers", "lease_owner", "VARCHAR(128) NULL")
        _ensure_column(conn, "gift_events", "revenue_profile_id", "BIGINT NULL")
        _ensure_column(conn, "gift_events", "revenue_model", "VARCHAR(32) DEFAULT 'legacy'")
        _ensure_column(conn, "gift_events", "coin_price_usd", "DECIMAL(14,8) NULL")
        _ensure_column(conn, "gift_events", "creator_share_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "gift_events", "agency_share_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "gift_events", "payout_fee_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "gift_events", "tax_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "gift_events", "fx_rate", "DECIMAL(14,8) NULL")
        _ensure_column(conn, "gift_events", "usd_net_low", "DECIMAL(14,4) NULL")
        _ensure_column(conn, "gift_events", "usd_net_high", "DECIMAL(14,4) NULL")
        _ensure_column(conn, "gift_events", "eur_net_low", "DECIMAL(14,4) NULL")
        _ensure_column(conn, "gift_events", "eur_net_high", "DECIMAL(14,4) NULL")

        _ensure_index(conn, "gift_events", "idx_gift_events_session", "session_id")
        _ensure_index(conn, "gift_events", "idx_gift_events_sender", "sender_username")
        _ensure_index(conn, "gift_events", "idx_gift_events_streamer_gift", "streamer_id, gift_name, total_coins, repeat_count")
        _ensure_index(conn, "gift_events", "idx_gift_events_streamer_sender", "streamer_id, sender_username, total_coins")
        # Beide Indizes sind KEINE redundanten Praefixe: Der MariaDB-
        # Optimizer plant ORDER BY created_at LIMIT-Queries ohne den
        # created_at-Index als Full-Join+Filesort (Production: 330s statt
        # 5ms). (streamer_id, created_at) deckt Per-Streamer-Zeitraeume, die
        # die created_at-Composites nicht abdecken.
        _ensure_index(conn, "gift_events", "idx_gift_events_created", "created_at")
        _drop_index(conn, "gift_events", "idx_gift_events_streamer_date")
        _ensure_index(
            conn,
            "gift_events",
            "idx_gift_events_created_streamer_sender",
            "created_at, streamer_id, sender_username, total_coins",
        )
        _ensure_index(
            conn,
            "gift_events",
            "idx_gift_events_created_streamer_counts",
            "created_at, streamer_id, repeat_count",
        )
        _ensure_index(
            conn,
            "gift_events",
            "idx_gift_events_created_streamer_gift",
            "created_at, streamer_id, gift_name, total_coins, repeat_count",
        )
        _ensure_index(
            conn,
            "gift_events",
            "idx_gift_events_revenue_cover",
            "streamer_id, created_at, total_coins, usd_net, eur_net, usd_gross, eur_gross, "
            "usd_net_low, usd_net_high, eur_net_low, eur_net_high",
        )
        _ensure_index(conn, "stream_sessions", "idx_stream_sessions_streamer", "streamer_id, started_at")
        _ensure_index(conn, "telegram_users", "idx_telegram_users_username", "username")
        _ensure_index(conn, "account_requests", "idx_account_requests_status", "status")
        _ensure_index(conn, "account_requests", "idx_account_requests_telegram_id", "telegram_id")
        _ensure_index(conn, "account_requests", "idx_account_requests_web_user", "web_user_id")
        _ensure_index(conn, "account_requests", "idx_account_requests_created", "created_at")
        _ensure_index(conn, "tiktok_battles", "idx_battles_streamer", "streamer_id, created_at")
        _ensure_index(conn, "tiktok_battles", "idx_battles_battle_id", "battle_id")
        _ensure_index(conn, "tiktok_battles", "idx_battles_result", "result")
        _ensure_index(conn, "tiktok_battles", "idx_battles_opponent", "opponent_username")
        _drop_index(conn, "gift_daily_sender", "idx_gift_daily_sender_sender")
        _ensure_index(
            conn,
            "gift_daily_sender",
            "idx_gift_daily_sender_cover",
            "day, sender_username, total_coins, gifts_sent, events_count, "
            "usd_net, eur_net, usd_net_low, usd_net_high, eur_net_low, eur_net_high",
        )
        _ensure_index(conn, "streamer_alerts", "idx_streamer_alerts_chat", "chat_id")
        _ensure_index(
            conn,
            "live_alert_deliveries",
            "uq_live_alert_delivery",
            "alert_id, session_id",
            unique=True,
        )
        _ensure_index(
            conn,
            "live_alert_deliveries",
            "idx_live_alert_delivery_pending",
            "status, available_at, created_at, id",
        )
        _ensure_index(
            conn,
            "live_alert_deliveries",
            "idx_live_alert_delivery_session",
            "session_id",
        )
        _drop_index(conn, "streamer_group_members", "idx_group_members_group")
        _ensure_index(conn, "streamer_group_members", "idx_group_members_streamer", "streamer_id")
        _drop_index(conn, "telegram_user_permissions", "idx_telegram_user_permissions_user")
        _ensure_index(conn, "page_views", "idx_page_views_created", "created_at")
        _ensure_index(conn, "page_views", "idx_page_views_path", "path")
        _ensure_index(conn, "page_views", "idx_page_views_visitor", "visitor_hash, created_at")
        _ensure_index(conn, "bot_sessions", "idx_bot_sessions_type", "session_type, created_at")
        _ensure_index(conn, "bot_sessions", "idx_bot_sessions_telegram_id", "telegram_id")
        _ensure_index(conn, "chat_messages", "idx_chat_messages_streamer_created", "streamer_id, created_at")
        _ensure_index(conn, "chat_messages", "idx_chat_messages_created", "created_at")
        _ensure_index(conn, "chat_messages", "idx_chat_messages_username", "username")
        _ensure_index(conn, "chat_messages", "idx_chat_messages_whale", "is_whale, streamer_id")
        _ensure_index(conn, "chat_messages", "idx_chat_messages_session", "session_id")
        _drop_index(conn, "donor_crm", "idx_donor_crm_username")
        _ensure_index(conn, "donor_crm", "idx_donor_crm_vip", "is_vip")
        _ensure_index(conn, "api_calls", "idx_api_calls_created", "created_at")
        _ensure_index(conn, "api_calls", "idx_api_calls_endpoint", "endpoint")
        _ensure_index(conn, "api_calls", "idx_api_calls_external", "is_external, created_at")
        _ensure_index(conn, "api_calls", "idx_api_calls_status", "status_code")

        # --- F-04/D-03/D-11/F-10: Nach migrations für Bestandsinstallationen ---
        # D-03/D-11: stabile Battle-Zuordnung der Gifts.
        _ensure_column(conn, "gift_events", "battle_id", "BIGINT NULL")
        _ensure_index(conn, "gift_events", "idx_gift_events_battle", "battle_id")
        # D-03: Revenue-Snapshot am Battle-Start.
        _ensure_column(conn, "tiktok_battles", "revenue_profile_id", "BIGINT NULL")
        _ensure_column(conn, "tiktok_battles", "coin_price_usd", "DECIMAL(14,8) NULL")
        _ensure_column(conn, "tiktok_battles", "creator_share_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "tiktok_battles", "agency_share_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "tiktok_battles", "payout_fee_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "tiktok_battles", "tax_pct", "DECIMAL(6,4) NULL")
        _ensure_column(conn, "tiktok_battles", "fx_rate", "DECIMAL(14,8) NULL")

        # F-04: battle_id nullable machen und leere IDs auf NULL normalisieren,
        # damit der Unique-Index (streamer_id, battle_id) nicht an ''-Duplikaten
        # scheitert. NULL ist im Unique-Index mehrfach erlaubt.
        battle_id_col = conn.execute(
            """
            SELECT IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = 'tiktok_battles' AND COLUMN_NAME = 'battle_id'
            """,
            (config.mysql_database,),
        ).fetchone()
        if battle_id_col and str(battle_id_col[0]).upper() == "NO":
            conn.execute(
                "ALTER TABLE tiktok_battles MODIFY COLUMN battle_id VARCHAR(128) NULL"
            )
            logger.info("tiktok_battles.battle_id auf NULL migriert (F-04).")
        normalized = conn.execute(
            "UPDATE tiktok_battles SET battle_id = NULL WHERE battle_id = ''"
        )
        if int(normalized.rowcount or 0) > 0:
            logger.info(
                "tiktok_battles: %s leere battle_id-Werte auf NULL normalisiert (F-04).",
                int(normalized.rowcount or 0),
            )
        _ensure_unique_index_with_dedup_hint(
            conn,
            "tiktok_battles",
            "uq_battles_streamer_battle",
            "streamer_id, battle_id",
            "migrate_battles_dedup.py",
        )

        # F-10: genau eine aktive Session pro Streamer (generierte Spalte + Unique).
        _ensure_column(
            conn,
            "stream_sessions",
            "active_streamer_id",
            "BIGINT GENERATED ALWAYS AS (IF(status = 'active', streamer_id, NULL)) VIRTUAL",
        )
        _ensure_unique_index_with_dedup_hint(
            conn,
            "stream_sessions",
            "uq_stream_sessions_active",
            "active_streamer_id",
            "migrate_sessions_dedup.py",
        )

        for tbl, col, nullable in (
            ("stream_sessions", "started_at", False),
            ("stream_sessions", "ended_at", True),
            ("gift_events", "created_at", False),
            ("tiktok_battles", "started_at", False),
            ("tiktok_battles", "ended_at", True),
            ("tiktok_battles", "created_at", False),
            ("page_views", "created_at", False),
            ("chat_messages", "created_at", False),
            ("api_calls", "created_at", False),
        ):
            _ensure_datetime_column(conn, tbl, col, nullable=nullable)


        # Bestehende Legacy-Zeilen ohne Bandbreite: exakter Wert als Unter-/Obergrenze.
        # Einmalig pro Installation (Settings-Flag): Das UPDATE ohne Index auf
        # usd_net_low war sonst bei JEDEM Container-Start ein Vollscan.
        legacy_row = conn.execute(
            "SELECT value FROM settings WHERE `key` = 'legacy_money_backfill_done'"
        ).fetchone()
        if not legacy_row:
            conn.execute(
                """
                UPDATE gift_events
                SET usd_net_low = COALESCE(usd_net_low, usd_net),
                    usd_net_high = COALESCE(usd_net_high, usd_net),
                    eur_net_low = COALESCE(eur_net_low, eur_net),
                    eur_net_high = COALESCE(eur_net_high, eur_net),
                    revenue_model = COALESCE(revenue_model, 'legacy')
                WHERE usd_net_low IS NULL
                   OR usd_net_high IS NULL
                   OR eur_net_low IS NULL
                   OR eur_net_high IS NULL
                   OR revenue_model IS NULL
                """
            )
            conn.execute(
                """
                INSERT INTO settings (`key`, value)
                VALUES ('legacy_money_backfill_done', '1')
                ON DUPLICATE KEY UPDATE value = VALUES(value)
                """
            )
        conn.commit()
    finally:
        raw_conn.close()


def init_db(force: bool = False) -> None:
    global _db_initialized
    with _db_init_lock:
        if _db_initialized and not force:
            return
        # Schema-Migrationen + Revenue-Profile über MariaDB-Lock serialisieren,
        # damit parallele Container-Starts (app, ingest, bot, scheduler) nicht
        # mit Error 1020 ("Record has changed since last read") kollidieren.
        lock_name = f"toktracker_init_db_{config.mysql_database}"
        lock_conn = _open_connection(include_db=False)
        acquired = False
        try:
            with lock_conn.cursor() as cur:
                cur.execute("SELECT GET_LOCK(%s, 60) AS acquired", (lock_name,))
                row = cur.fetchone()
                val = row["acquired"] if isinstance(row, dict) else (row[0] if row else 0)
                acquired = bool(int(val or 0) == 1)

            # D-08: fail-closed. Ohne den Lock dürfen keine DDL/Migrationen
            # laufen (parallele Container würden sonst gleichzeitig am Schema
            # arbeiten); _db_initialized wird erst nach erfolgloser Initialisierung
            # auf True gesetzt.
            if not acquired:
                raise RuntimeError(
                    f"init_db: MariaDB-Lock '{lock_name}' konnte nicht acquired werden "
                    "(Timeout nach 60s). Initialisierung abgebrochen, um parallele "
                    "Schema-Migrationen zu verhindern. Bitte erneut versuchen."
                )

            _init_schema()

            with get_db() as conn:
                for k, v in DEFAULT_SETTINGS.items():
                    conn.execute(
                        "INSERT IGNORE INTO settings (`key`, `value`) VALUES (?, ?)", (k, v)
                    )

                # S-10: Env-Admins werden genau einmal initial provisioniert.
                # Danach sind Revokes UND Löschungen autoritativ; weder init_db
                # noch der Telegram-Access-Check reaktivieren sie still. Der
                # explizite One-Shot 'env_admin_break_glass=1' reaktiviert oder
                # provisioniert Env-IDs erneut und setzt sich selbst zurück.
                now = datetime.now().isoformat(timespec="seconds")
                break_glass_row = conn.execute(
                    "SELECT value FROM settings WHERE `key` = 'env_admin_break_glass'"
                ).fetchone()
                provisioned_row = conn.execute(
                    "SELECT value FROM settings WHERE `key` = 'env_admin_provisioned'"
                ).fetchone()
                break_glass = bool(
                    break_glass_row and str(break_glass_row["value"]).strip() == "1"
                )
                already_provisioned = bool(
                    provisioned_row and str(provisioned_row["value"]).strip() == "1"
                )
                env_admin_ids = config.env_allowed_telegram_ids
                provision_env_admins = bool(env_admin_ids) and (
                    break_glass or not already_provisioned
                )
                if provision_env_admins:
                    for tg_id in env_admin_ids:
                        existing = conn.execute(
                            "SELECT id FROM telegram_users WHERE telegram_id = ?", (tg_id,)
                        ).fetchone()
                        if existing:
                            if break_glass:
                                conn.execute(
                                    "UPDATE telegram_users SET is_allowed = 1, role = 'admin' WHERE id = ?",
                                    (existing["id"],),
                                )
                                logger.warning(
                                    "BREAK-GLASS: Env-Admin %s wurde explizit reaktiviert "
                                    "(env_admin_break_glass).", tg_id,
                                )
                        else:
                            conn.execute(
                                """
                                INSERT INTO telegram_users (telegram_id, username, first_name, role, is_allowed, note, created_at, last_seen_at)
                                VALUES (?, '', 'ENV Admin', 'admin', 1, 'Aus .env geladen', ?, ?)
                                """,
                                (tg_id, now, now),
                            )
                            if break_glass:
                                logger.warning(
                                    "BREAK-GLASS: Env-Admin %s wurde explizit neu provisioniert.",
                                    tg_id,
                                )
                    conn.execute(
                        "UPDATE settings SET value = '1' WHERE `key` = 'env_admin_provisioned'"
                    )
                if break_glass:
                    conn.execute(
                        "UPDATE settings SET value = '0' WHERE `key` = 'env_admin_break_glass'"
                    )

                # Username-only-Legacy-Zeilen koennen nicht mehr sicher einer
                # Person zugeordnet werden. Sie werden fail-closed deaktiviert,
                # bis ein Admin sie explizit mit einer numerischen Telegram-ID
                # neu provisioniert.
                conn.execute(
                    "UPDATE telegram_users SET is_allowed = 0, role = 'viewer' "
                    "WHERE telegram_id IS NULL"
                )
                if config.env_allowed_telegram_usernames:
                    logger.warning(
                        "TELEGRAM_ALLOWED_USERS enthaelt Usernamen; diese werden "
                        "nicht mehr autorisiert. Bitte numerische Telegram-IDs eintragen."
                    )
                conn.commit()

                from shared.db.revenue import ensure_revenue_profiles

                try:
                    ensure_revenue_profiles()
                except Exception as exc:
                    logger.warning("Revenue-Profile konnten nicht vollständig initialisiert werden: %s", exc)
        finally:
            if acquired:
                try:
                    with lock_conn.cursor() as cur:
                        cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass
            try:
                lock_conn.close()
            except Exception:
                pass
        _db_initialized = True
