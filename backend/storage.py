from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .constants import IGNORABLE_MOD_WARNING_CODES, LEGACY_MOD_WARNING_CODE_ALIASES
from .games import DEFAULT_GAME_ID, game_definitions, get_game_definition
from .mod_types import (
    DEFAULT_MOD_TYPE_ID,
    DEFAULT_MOD_TYPE_IDS,
    DEFAULT_MOD_TYPE_NAMES,
    default_mod_types,
)


DEFAULT_PLAYSET_ID = "default"
DEFAULT_PLAYSET_NAME = "默认"
PLAYSET_SCHEMA_VERSION = "12"
MOD_TYPE_ORDER_STATE_KEY = "mod_type_order"


def _normalized_game_id(game_id: str | None) -> str:
    return get_game_definition(game_id).id


def _default_playset_id(game_id: str) -> str:
    return DEFAULT_PLAYSET_ID if game_id == DEFAULT_GAME_ID else f"{DEFAULT_PLAYSET_ID}:{game_id}"


def _game_state_key(prefix: str, game_id: str) -> str:
    return f"{prefix}:{game_id}"


def _sync_target_key(path: str) -> str:
    return os.path.normcase(str(Path(path).resolve(strict=False)))


class StateRepository:
    """Stores user intent only; installed pack facts are always rescanned."""

    def __init__(self, database_path: Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._transaction = threading.local()
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        current = getattr(self._transaction, "connection", None)
        if current is not None:
            yield current
            return
        connection = sqlite3.connect(self.database_path, timeout=15)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Keep related repository writes and reads on one rollback-capable connection."""
        with self._lock:
            if getattr(self._transaction, "connection", None) is not None:
                yield
                return
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self._transaction.connection = connection
                try:
                    yield
                finally:
                    del self._transaction.connection

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS system_info (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_mod_data (
                    mod_id TEXT PRIMARY KEY,
                    alias TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    mod_type TEXT NOT NULL DEFAULT 'unknown',
                    mod_types TEXT NOT NULL DEFAULT '[]',
                    published_workshop_id TEXT NOT NULL DEFAULT '',
                    hidden INTEGER NOT NULL DEFAULT 0,
                    ignored_warning_codes TEXT NOT NULL DEFAULT '[]',
                    voice_units_table_compatibility INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS custom_mod_types (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS presets (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS preset_items (
                    preset_id TEXT NOT NULL REFERENCES presets(id) ON DELETE CASCADE,
                    mod_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY (preset_id, mod_id)
                );

                CREATE TABLE IF NOT EXISTS playsets (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    show_hidden_mods INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS playset_items (
                    playset_id TEXT NOT NULL REFERENCES playsets(id) ON DELETE CASCADE,
                    mod_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY (playset_id, mod_id)
                );

                CREATE TABLE IF NOT EXISTS load_order_backups (
                    id TEXT PRIMARY KEY,
                    file_path TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    ordered_mod_ids TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS launch_history (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    game_path TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    save_name TEXT NOT NULL DEFAULT '',
                    playset_name TEXT NOT NULL DEFAULT '',
                    mod_count INTEGER NOT NULL,
                    mods TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS launch_history_game_time
                    ON launch_history(game_id, game_path, started_at DESC);

                CREATE TABLE IF NOT EXISTS data_sync_items (
                    pack_name TEXT PRIMARY KEY COLLATE NOCASE,
                    workshop_id TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_size INTEGER NOT NULL,
                    source_mtime_ns INTEGER NOT NULL,
                    target_path TEXT NOT NULL,
                    target_size INTEGER NOT NULL,
                    target_mtime_ns INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            user_data_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(user_mod_data)").fetchall()
            }
            if "mod_type" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN mod_type TEXT NOT NULL DEFAULT 'unknown'"
                )
            if "hidden" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0"
                )
            if "mod_types" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN mod_types TEXT NOT NULL DEFAULT '[]'"
                )
            if "published_workshop_id" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN published_workshop_id TEXT NOT NULL DEFAULT ''"
                )
            if "ignored_warning_codes" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN ignored_warning_codes TEXT NOT NULL DEFAULT '[]'"
                )
            if "voice_units_table_compatibility" not in user_data_columns:
                connection.execute(
                    "ALTER TABLE user_mod_data ADD COLUMN voice_units_table_compatibility INTEGER NOT NULL DEFAULT 0"
                )
            for row in connection.execute(
                "SELECT mod_id, mod_type, mod_types FROM user_mod_data"
            ).fetchall():
                selected_types = self._decode_mod_types(row["mod_types"], row["mod_type"])
                connection.execute(
                    "UPDATE user_mod_data SET mod_type = ?, mod_types = ? WHERE mod_id = ?",
                    (
                        selected_types[0],
                        json.dumps(selected_types, ensure_ascii=False),
                        row["mod_id"],
                    ),
                )
            self._ensure_data_sync_schema(connection)
            self._ensure_playset_schema(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS mod_folders (
                    id TEXT PRIMARY KEY,
                    playset_id TEXT NOT NULL REFERENCES playsets(id) ON DELETE CASCADE,
                    name TEXT NOT NULL COLLATE NOCASE,
                    collapsed_active INTEGER NOT NULL DEFAULT 0,
                    collapsed_inactive INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    UNIQUE (playset_id, name),
                    UNIQUE (playset_id, id)
                );

                CREATE TABLE IF NOT EXISTS mod_folder_items (
                    playset_id TEXT NOT NULL,
                    mod_id TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    PRIMARY KEY (playset_id, mod_id),
                    FOREIGN KEY (playset_id, folder_id)
                        REFERENCES mod_folders(playset_id, id) ON DELETE CASCADE
                );

                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS playset_hidden_mods (
                    playset_id TEXT NOT NULL REFERENCES playsets(id) ON DELETE CASCADE,
                    mod_id TEXT NOT NULL,
                    PRIMARY KEY (playset_id, mod_id)
                )
                """
            )
            self._initialize_playsets(connection)
            self._ensure_shared_mod_folders(connection)
            self._migrate_legacy_hidden_mods_to_playsets(connection)
            connection.execute(
                "INSERT OR REPLACE INTO system_info(key, value) VALUES('schema_version', ?)",
                (PLAYSET_SCHEMA_VERSION,),
            )

    @classmethod
    def _ensure_shared_mod_folders(cls, connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(mod_folders)")}
        if "game_id" in columns:
            return
        connection.execute("SAVEPOINT shared_mod_folders")
        try:
            folders = [dict(row) for row in connection.execute(
                "SELECT f.*, p.game_id FROM mod_folders f JOIN playsets p ON p.id = f.playset_id "
                "ORDER BY f.created_at, f.rowid"
            )]
            items = [dict(row) for row in connection.execute("SELECT * FROM mod_folder_items ORDER BY rowid")]
            if folders:
                # Retain the complete old configuration, including conflicting
                # per-playset memberships, before merging the shared catalog.
                connection.execute(
                    "INSERT OR IGNORE INTO system_info(key, value) VALUES(?, ?)",
                    ("mod_folders_legacy_v11", json.dumps({"folders": folders, "items": items}, ensure_ascii=False)),
                )
            current = {
                definition.id: cls._read_app_state(connection, _game_state_key("current_playset_id", definition.id))
                for definition in game_definitions()
            }
            folders.sort(key=lambda row: (
                row["playset_id"] != current.get(row["game_id"]),
                row["playset_id"] != _default_playset_id(row["game_id"]),
                row["created_at"], row["id"],
            ))
            connection.execute("ALTER TABLE mod_folder_items RENAME TO legacy_mod_folder_items")
            connection.execute("ALTER TABLE mod_folders RENAME TO legacy_mod_folders")
            connection.execute("""
                CREATE TABLE mod_folders (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    name TEXT NOT NULL COLLATE NOCASE,
                    collapsed_active INTEGER NOT NULL DEFAULT 0,
                    collapsed_inactive INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    UNIQUE (game_id, name), UNIQUE (game_id, id)
                )
            """)
            connection.execute("""
                CREATE TABLE mod_folder_items (
                    game_id TEXT NOT NULL, mod_id TEXT NOT NULL, folder_id TEXT NOT NULL,
                    PRIMARY KEY (game_id, mod_id),
                    FOREIGN KEY (game_id, folder_id) REFERENCES mod_folders(game_id, id) ON DELETE CASCADE
                )
            """)
            names: dict[tuple[str, str], str] = {}
            folder_items: dict[str, list[str]] = {}
            for item in items:
                folder_items.setdefault(item["folder_id"], []).append(item["mod_id"])
            for folder in folders:
                key = (folder["game_id"], folder["name"].casefold())
                target_id = names.get(key)
                if target_id is None:
                    target_id = folder["id"]
                    names[key] = target_id
                    connection.execute(
                        "INSERT INTO mod_folders VALUES(?, ?, ?, ?, ?, ?)",
                        (target_id, folder["game_id"], folder["name"], folder["collapsed_active"],
                         folder["collapsed_inactive"], folder["created_at"]),
                    )
                connection.executemany(
                    "INSERT OR IGNORE INTO mod_folder_items(game_id, mod_id, folder_id) VALUES(?, ?, ?)",
                    [(folder["game_id"], mod_id, target_id) for mod_id in folder_items.get(folder["id"], [])],
                )
            connection.execute("DROP TABLE legacy_mod_folder_items")
            connection.execute("DROP TABLE legacy_mod_folders")
            connection.execute("RELEASE shared_mod_folders")
        except Exception:
            connection.execute("ROLLBACK TO shared_mod_folders")
            connection.execute("RELEASE shared_mod_folders")
            raise

    @staticmethod
    def _ensure_data_sync_schema(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(data_sync_items)")}
        if "target_key" in columns:
            return
        connection.execute("SAVEPOINT migrate_data_sync")
        connection.execute("ALTER TABLE data_sync_items RENAME TO legacy_data_sync_items")
        connection.execute("""
            CREATE TABLE data_sync_items (
                game_id TEXT NOT NULL,
                target_key TEXT NOT NULL,
                pack_name TEXT NOT NULL COLLATE NOCASE,
                workshop_id TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_size INTEGER NOT NULL,
                source_mtime_ns INTEGER NOT NULL,
                target_path TEXT NOT NULL,
                target_size INTEGER NOT NULL,
                target_mtime_ns INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (game_id, target_key)
            )
        """)
        for row in connection.execute("SELECT * FROM legacy_data_sync_items").fetchall():
            # Old records contain no game identity. Only an exact target may
            # reclaim one; never assume all pre-migration records belong to WH3.
            connection.execute(
                "INSERT INTO data_sync_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("", _sync_target_key(row["target_path"]), *tuple(row)),
            )
        connection.execute("DROP TABLE legacy_data_sync_items")
        connection.execute("RELEASE SAVEPOINT migrate_data_sync")

    @classmethod
    def _ensure_playset_schema(cls, connection: sqlite3.Connection) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(playsets)").fetchall()
        }
        if "game_id" not in columns:
            cls._migrate_legacy_playsets_to_game_scope(connection)
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(playsets)").fetchall()
            }
        if "show_hidden_mods" not in columns:
            connection.execute(
                "ALTER TABLE playsets ADD COLUMN show_hidden_mods INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS playsets_game_name_unique "
            "ON playsets(game_id, name COLLATE NOCASE)"
        )

    @staticmethod
    def _migrate_legacy_playsets_to_game_scope(connection: sqlite3.Connection) -> None:
        playset_rows = connection.execute(
            "SELECT id, name, created_at, updated_at FROM playsets"
        ).fetchall()
        item_rows = connection.execute(
            "SELECT playset_id, mod_id, position FROM playset_items "
            "ORDER BY playset_id, position, mod_id"
        ).fetchall()
        connection.execute("DROP TABLE playset_items")
        connection.execute("DROP TABLE playsets")
        connection.execute(
            """
            CREATE TABLE playsets (
                id TEXT PRIMARY KEY,
                game_id TEXT NOT NULL,
                name TEXT NOT NULL,
                show_hidden_mods INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE playset_items (
                playset_id TEXT NOT NULL REFERENCES playsets(id) ON DELETE CASCADE,
                mod_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (playset_id, mod_id)
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO playsets(id, game_id, name, show_hidden_mods, created_at, updated_at)
            VALUES(?, ?, ?, 0, ?, ?)
            """,
            [
                (
                    str(row["id"]),
                    DEFAULT_GAME_ID,
                    str(row["name"]),
                    int(row["created_at"]),
                    int(row["updated_at"]),
                )
                for row in playset_rows
            ],
        )
        connection.executemany(
            "INSERT INTO playset_items(playset_id, mod_id, position) VALUES(?, ?, ?)",
            [
                (str(row["playset_id"]), str(row["mod_id"]), int(row["position"]))
                for row in item_rows
            ],
        )

    @classmethod
    def _migrate_legacy_hidden_mods_to_playsets(cls, connection: sqlite3.Connection) -> None:
        """Copy the former global hidden flags into every existing playset once."""
        migration_key = "playset_hidden_mods_migrated"
        if connection.execute(
            "SELECT 1 FROM app_state WHERE key = ?", (migration_key,)
        ).fetchone():
            return
        hidden_mod_ids = [
            str(row["mod_id"])
            for row in connection.execute(
                "SELECT mod_id FROM user_mod_data WHERE hidden = 1"
            ).fetchall()
            if str(row["mod_id"])
        ]
        playset_ids = [
            str(row["id"])
            for row in connection.execute("SELECT id FROM playsets").fetchall()
        ]
        if hidden_mod_ids and playset_ids:
            connection.executemany(
                "INSERT OR IGNORE INTO playset_hidden_mods(playset_id, mod_id) VALUES(?, ?)",
                [
                    (playset_id, mod_id)
                    for playset_id in playset_ids
                    for mod_id in hidden_mod_ids
                ],
            )
        cls._write_app_state(connection, migration_key, "1")

    @classmethod
    def _initialize_playsets(cls, connection: sqlite3.Connection) -> None:
        now = int(time.time() * 1000)
        legacy_order_row = connection.execute(
            "SELECT value FROM app_state WHERE key = 'enabled_order'"
        ).fetchone()
        legacy_order = cls._decode_order(legacy_order_row["value"] if legacy_order_row else "[]")
        legacy_current_row = connection.execute(
            "SELECT value FROM app_state WHERE key = 'current_playset_id'"
        ).fetchone()
        legacy_initialized_row = connection.execute(
            "SELECT value FROM app_state WHERE key = 'playsets_initialized'"
        ).fetchone()

        for definition in game_definitions():
            game_id = definition.id
            default_id = _default_playset_id(game_id)
            default_row = connection.execute(
                "SELECT id FROM playsets WHERE id = ? AND game_id = ?",
                (default_id, game_id),
            ).fetchone()
            if default_row:
                continue
            connection.execute(
                "INSERT INTO playsets(id, game_id, name, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
                (default_id, game_id, DEFAULT_PLAYSET_NAME, now, now),
            )
            if game_id == DEFAULT_GAME_ID:
                cls._replace_playset_items(connection, default_id, legacy_order)

        migration_row = connection.execute(
            "SELECT value FROM system_info WHERE key = 'playsets_migrated'"
        ).fetchone()
        if not migration_row:
            preset_rows = connection.execute(
                "SELECT id, name, created_at, updated_at FROM presets ORDER BY created_at, id"
            ).fetchall()
            for preset in preset_rows:
                playset_id = str(preset["id"] or uuid.uuid4().hex)
                if playset_id == _default_playset_id(DEFAULT_GAME_ID) or connection.execute(
                    "SELECT 1 FROM playsets WHERE id = ?",
                    (playset_id,),
                ).fetchone():
                    playset_id = uuid.uuid4().hex
                base_name = str(preset["name"] or "旧预设").strip() or "旧预设"
                if base_name.casefold() == DEFAULT_PLAYSET_NAME.casefold():
                    base_name = f"{DEFAULT_PLAYSET_NAME}（旧预设）"
                playset_name = cls._available_playset_name(
                    connection,
                    DEFAULT_GAME_ID,
                    base_name,
                )
                connection.execute(
                    "INSERT INTO playsets(id, game_id, name, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
                    (
                        playset_id,
                        DEFAULT_GAME_ID,
                        playset_name,
                        int(preset["created_at"] or now),
                        int(preset["updated_at"] or now),
                    ),
                )
                item_rows = connection.execute(
                    "SELECT mod_id FROM preset_items WHERE preset_id = ? ORDER BY position, mod_id",
                    (preset["id"],),
                ).fetchall()
                cls._replace_playset_items(
                    connection,
                    playset_id,
                    [str(row["mod_id"]) for row in item_rows],
                )
            connection.execute(
                "INSERT INTO system_info(key, value) VALUES('playsets_migrated', '1')"
            )

        legacy_current_id = str(
            legacy_current_row["value"] if legacy_current_row else _default_playset_id(DEFAULT_GAME_ID)
        )
        legacy_initialized = str(
            legacy_initialized_row["value"]
            if legacy_initialized_row
            else ("1" if legacy_order_row else "0")
        )
        for definition in game_definitions():
            game_id = definition.id
            default_id = _default_playset_id(game_id)
            current_key = _game_state_key("current_playset_id", game_id)
            current_row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (current_key,),
            ).fetchone()
            current_id = str(
                current_row["value"]
                if current_row
                else (legacy_current_id if game_id == DEFAULT_GAME_ID else default_id)
            )
            if not connection.execute(
                "SELECT 1 FROM playsets WHERE id = ? AND game_id = ?",
                (current_id, game_id),
            ).fetchone():
                current_id = default_id
            cls._write_app_state(connection, current_key, current_id)

            initialized_key = _game_state_key("playsets_initialized", game_id)
            if not connection.execute(
                "SELECT 1 FROM app_state WHERE key = ?",
                (initialized_key,),
            ).fetchone():
                cls._write_app_state(
                    connection,
                    initialized_key,
                    legacy_initialized if game_id == DEFAULT_GAME_ID else "0",
                )

            enabled_order_key = _game_state_key("enabled_order", game_id)
            if not connection.execute(
                "SELECT 1 FROM app_state WHERE key = ?",
                (enabled_order_key,),
            ).fetchone():
                cls._write_app_state(
                    connection,
                    enabled_order_key,
                    json.dumps(legacy_order if game_id == DEFAULT_GAME_ID else [], ensure_ascii=False),
                )

    @staticmethod
    def _decode_order(raw_value: Any) -> list[str]:
        try:
            decoded = json.loads(str(raw_value or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(decoded, list):
            return []
        return list(dict.fromkeys(str(item) for item in decoded if str(item).strip()))

    @staticmethod
    def _read_app_state(connection: sqlite3.Connection, key: str) -> str:
        row = connection.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else ""

    @staticmethod
    def _write_app_state(connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute(
            """
            INSERT INTO app_state(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    @staticmethod
    def _replace_playset_items(
        connection: sqlite3.Connection,
        playset_id: str,
        mod_ids: list[str],
    ) -> list[str]:
        normalized = list(dict.fromkeys(str(item) for item in mod_ids if str(item).strip()))
        connection.execute("DELETE FROM playset_items WHERE playset_id = ?", (playset_id,))
        connection.executemany(
            "INSERT INTO playset_items(playset_id, mod_id, position) VALUES(?, ?, ?)",
            [(playset_id, mod_id, index) for index, mod_id in enumerate(normalized)],
        )
        return normalized

    @staticmethod
    def _available_playset_name(
        connection: sqlite3.Connection,
        game_id: str,
        base_name: str,
    ) -> str:
        candidate = base_name
        suffix = 2
        while connection.execute(
            "SELECT 1 FROM playsets WHERE game_id = ? AND name = ? COLLATE NOCASE",
            (game_id, candidate),
        ).fetchone():
            candidate = f"{base_name} ({suffix})"
            suffix += 1
        return candidate

    def get_enabled_order(self, game_id: str = DEFAULT_GAME_ID) -> list[str]:
        return list(self.get_current_playset(game_id)["mod_ids"])

    def set_enabled_order(self, mod_ids: list[str], game_id: str = DEFAULT_GAME_ID) -> None:
        self.update_current_playset(mod_ids, game_id)

    def get_active_order_filename(self) -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = 'active_order_filename'"
            ).fetchone()
        value = str(row["value"] if row else "")
        return value if value in {"used_mods.txt", "my_mods.txt"} else ""

    def set_active_order_filename(self, filename: str) -> None:
        if filename not in {"used_mods.txt", "my_mods.txt"}:
            raise ValueError("不支持的加载清单文件名")
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO app_state(key, value) VALUES('active_order_filename', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (filename,),
            )

    def list_user_mod_data(self) -> dict[str, dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT mod_id, alias, notes, mod_type, mod_types, published_workshop_id, hidden, "
                "ignored_warning_codes, voice_units_table_compatibility "
                "FROM user_mod_data"
            ).fetchall()
        return {
            row["mod_id"]: {
                "alias": row["alias"] or "",
                "notes": row["notes"] or "",
                "mod_type": self._decode_mod_types(row["mod_types"], row["mod_type"])[0],
                "mod_types": self._decode_mod_types(row["mod_types"], row["mod_type"]),
                "published_workshop_id": row["published_workshop_id"] or "",
                "hidden": bool(row["hidden"]),
                "ignored_warning_codes": self._decode_ignored_warning_codes(
                    row["ignored_warning_codes"]
                ),
                "voice_units_table_compatibility": bool(
                    row["voice_units_table_compatibility"]
                ),
            }
            for row in rows
        }

    @staticmethod
    def _decode_ignored_warning_codes(raw_value: Any) -> list[str]:
        try:
            decoded = json.loads(str(raw_value or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(decoded, list):
            return []
        selected = {
            LEGACY_MOD_WARNING_CODE_ALIASES.get(str(item), str(item))
            for item in decoded
        }
        return [code for code in IGNORABLE_MOD_WARNING_CODES if code in selected]

    def save_user_mod_data(self, mod_id: str, alias: str, notes: str) -> dict[str, str]:
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO user_mod_data(mod_id, alias, notes, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    alias = excluded.alias,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (mod_id, alias.strip(), notes.strip(), now),
            )
        return {"alias": alias.strip(), "notes": notes.strip()}

    @staticmethod
    def _mod_type_records(connection: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT id, name, created_at, updated_at "
            "FROM custom_mod_types ORDER BY name COLLATE NOCASE, created_at, id"
        ).fetchall()
        return [
            *default_mod_types(),
            *[
                {
                    "id": row["id"],
                    "name": row["name"],
                    "built_in": False,
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ],
        ]

    @classmethod
    def _normalize_mod_type_order(
        cls,
        connection: sqlite3.Connection,
        requested: list[str] | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        records = cls._mod_type_records(connection)
        valid_ids = [str(item["id"]) for item in records]
        valid_set = set(valid_ids)
        if requested is None:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (MOD_TYPE_ORDER_STATE_KEY,),
            ).fetchone()
            requested = cls._decode_order(row["value"] if row else "[]")
        normalized = [
            item for item in dict.fromkeys(str(value) for value in requested)
            if item in valid_set
        ]
        normalized.extend(item for item in valid_ids if item not in normalized)
        encoded = json.dumps(normalized, ensure_ascii=False)
        row = connection.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (MOD_TYPE_ORDER_STATE_KEY,),
        ).fetchone()
        if not row or str(row["value"]) != encoded:
            cls._write_app_state(connection, MOD_TYPE_ORDER_STATE_KEY, encoded)
        return normalized, records

    def list_mod_types(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            order, records = self._normalize_mod_type_order(connection)
            by_id = {str(item["id"]): item for item in records}
            return [by_id[type_id] for type_id in order]

    def reorder_mod_types(self, type_ids: list[str]) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            order, records = self._normalize_mod_type_order(connection, type_ids)
            by_id = {str(item["id"]): item for item in records}
            return [by_id[type_id] for type_id in order]

    def create_mod_type(self, name: str) -> dict[str, Any]:
        clean_name = self._validate_mod_type_name(name)
        now = int(time.time() * 1000)
        type_id = f"custom:{uuid.uuid4().hex}"
        with self._lock, self._connect() as connection:
            self._ensure_custom_type_name_available(connection, clean_name)
            connection.execute(
                "INSERT INTO custom_mod_types(id, name, created_at, updated_at) VALUES(?, ?, ?, ?)",
                (type_id, clean_name, now, now),
            )
        return {
            "id": type_id,
            "name": clean_name,
            "built_in": False,
            "created_at": now,
            "updated_at": now,
        }

    def update_mod_type(self, type_id: str, name: str) -> dict[str, Any]:
        normalized_id = str(type_id or "").strip()
        if normalized_id in DEFAULT_MOD_TYPE_IDS:
            raise ValueError("默认类型无法修改")
        clean_name = self._validate_mod_type_name(name)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT created_at FROM custom_mod_types WHERE id = ?",
                (normalized_id,),
            ).fetchone()
            if not existing:
                raise ValueError("自定义类型不存在")
            self._ensure_custom_type_name_available(connection, clean_name, normalized_id)
            connection.execute(
                "UPDATE custom_mod_types SET name = ?, updated_at = ? WHERE id = ?",
                (clean_name, now, normalized_id),
            )
        return {
            "id": normalized_id,
            "name": clean_name,
            "built_in": False,
            "created_at": existing["created_at"],
            "updated_at": now,
        }

    def delete_mod_type(self, type_id: str) -> None:
        normalized_id = str(type_id or "").strip()
        if normalized_id in DEFAULT_MOD_TYPE_IDS:
            raise ValueError("默认类型无法删除")
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT id FROM custom_mod_types WHERE id = ?",
                (normalized_id,),
            ).fetchone()
            if not existing:
                raise ValueError("自定义类型不存在")
            rows = connection.execute(
                "SELECT mod_id, mod_type, mod_types FROM user_mod_data"
            ).fetchall()
            for row in rows:
                selected_types = [
                    item
                    for item in self._decode_mod_types(row["mod_types"], row["mod_type"])
                    if item != normalized_id
                ]
                selected_types = self._canonical_mod_types(selected_types)
                connection.execute(
                    "UPDATE user_mod_data SET mod_type = ?, mod_types = ?, updated_at = ? "
                    "WHERE mod_id = ?",
                    (
                        selected_types[0],
                        json.dumps(selected_types, ensure_ascii=False),
                        now,
                        row["mod_id"],
                    ),
                )
            connection.execute("DELETE FROM custom_mod_types WHERE id = ?", (normalized_id,))

    def set_mod_type(self, mod_id: str, type_id: str) -> str:
        return self.set_mod_types(mod_id, [type_id])[0]

    def set_mod_types(self, mod_id: str, type_ids: list[str]) -> list[str]:
        selected_types = self._canonical_mod_types(type_ids)
        with self._lock, self._connect() as connection:
            custom_ids = [item for item in selected_types if item not in DEFAULT_MOD_TYPE_IDS]
            if custom_ids:
                placeholders = ",".join("?" for _ in custom_ids)
                existing_ids = {
                    row["id"]
                    for row in connection.execute(
                        f"SELECT id FROM custom_mod_types WHERE id IN ({placeholders})",
                        custom_ids,
                    ).fetchall()
                }
                if existing_ids != set(custom_ids):
                    raise ValueError("模组类型不存在")
            now = int(time.time() * 1000)
            connection.execute(
                """
                INSERT INTO user_mod_data(mod_id, mod_type, mod_types, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    mod_type = excluded.mod_type,
                    mod_types = excluded.mod_types,
                    updated_at = excluded.updated_at
                """,
                (
                    str(mod_id),
                    selected_types[0],
                    json.dumps(selected_types, ensure_ascii=False),
                    now,
                ),
            )
        return selected_types

    def set_published_workshop_id(self, mod_id: str, workshop_id: str) -> str:
        normalized_id = str(workshop_id or "").strip()
        if normalized_id and not normalized_id.isdigit():
            raise ValueError("Workshop ID 无效")
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO user_mod_data(mod_id, published_workshop_id, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    published_workshop_id = excluded.published_workshop_id,
                    updated_at = excluded.updated_at
                """,
                (str(mod_id), normalized_id, now),
            )
        return normalized_id

    def set_mod_hidden(self, mod_id: str, hidden: bool) -> bool:
        normalized = bool(hidden)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO user_mod_data(mod_id, hidden, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    hidden = excluded.hidden,
                    updated_at = excluded.updated_at
                """,
                (str(mod_id), int(normalized), now),
            )
        return normalized

    def set_mod_warning_ignored(
        self,
        mod_id: str,
        warning_code: str,
        ignored: bool,
    ) -> list[str]:
        normalized_code = LEGACY_MOD_WARNING_CODE_ALIASES.get(
            str(warning_code or "").strip(),
            str(warning_code or "").strip(),
        )
        if normalized_code not in IGNORABLE_MOD_WARNING_CODES:
            raise ValueError("该 MOD 问题不支持忽略")
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT ignored_warning_codes FROM user_mod_data WHERE mod_id = ?",
                (str(mod_id),),
            ).fetchone()
            selected = set(
                self._decode_ignored_warning_codes(
                    row["ignored_warning_codes"] if row else "[]"
                )
            )
            if ignored:
                selected.add(normalized_code)
            else:
                selected.discard(normalized_code)
            ordered = [code for code in IGNORABLE_MOD_WARNING_CODES if code in selected]
            connection.execute(
                """
                INSERT INTO user_mod_data(mod_id, ignored_warning_codes, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    ignored_warning_codes = excluded.ignored_warning_codes,
                    updated_at = excluded.updated_at
                """,
                (str(mod_id), json.dumps(ordered, ensure_ascii=False), now),
            )
        return ordered

    def set_voice_units_table_compatibility(self, mod_id: str, enabled: bool) -> bool:
        normalized = bool(enabled)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO user_mod_data(
                    mod_id, voice_units_table_compatibility, updated_at
                )
                VALUES(?, ?, ?)
                ON CONFLICT(mod_id) DO UPDATE SET
                    voice_units_table_compatibility = excluded.voice_units_table_compatibility,
                    updated_at = excluded.updated_at
                """,
                (str(mod_id), int(normalized), now),
            )
        return normalized

    def get_data_sync_item(
        self, pack_name: str, *, game_id: str = DEFAULT_GAME_ID, target_path: str = "",
    ) -> dict[str, Any] | None:
        normalized = Path(str(pack_name)).name
        if not normalized:
            return None
        with self._lock, self._connect() as connection:
            if target_path:
                row = connection.execute(
                    """SELECT * FROM data_sync_items
                       WHERE pack_name = ? COLLATE NOCASE AND target_key = ? AND game_id IN (?, '')
                       ORDER BY (game_id = ?) DESC LIMIT 1""",
                    (normalized, _sync_target_key(target_path), game_id, game_id),
                ).fetchone()
                return dict(row) if row else None
            rows = connection.execute(
                "SELECT * FROM data_sync_items WHERE pack_name = ? COLLATE NOCASE AND game_id = ? LIMIT 2",
                (normalized, game_id),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def save_data_sync_item(
        self,
        pack_name: str,
        workshop_id: str,
        source_path: str,
        source_size: int,
        source_mtime_ns: int,
        target_path: str,
        target_size: int,
        target_mtime_ns: int,
        *,
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        normalized = Path(str(pack_name)).name
        if not normalized.casefold().endswith(".pack"):
            raise ValueError("同步记录必须使用有效的 Pack 文件名")
        now = int(time.time() * 1000)
        values = (
            game_id,
            _sync_target_key(target_path),
            normalized,
            str(workshop_id or ""),
            str(source_path),
            int(source_size),
            int(source_mtime_ns),
            str(target_path),
            int(target_size),
            int(target_mtime_ns),
            now,
        )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO data_sync_items(
                    game_id, target_key,
                    pack_name, workshop_id, source_path, source_size, source_mtime_ns,
                    target_path, target_size, target_mtime_ns, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, target_key) DO UPDATE SET
                    pack_name = excluded.pack_name,
                    workshop_id = excluded.workshop_id,
                    source_path = excluded.source_path,
                    source_size = excluded.source_size,
                    source_mtime_ns = excluded.source_mtime_ns,
                    target_path = excluded.target_path,
                    target_size = excluded.target_size,
                    target_mtime_ns = excluded.target_mtime_ns,
                    updated_at = excluded.updated_at
                """,
                values,
            )
            connection.execute(
                "DELETE FROM data_sync_items WHERE game_id = '' AND target_key = ?",
                (_sync_target_key(target_path),),
            )
        return {
            "game_id": game_id,
            "pack_name": normalized,
            "workshop_id": str(workshop_id or ""),
            "source_path": str(source_path),
            "source_size": int(source_size),
            "source_mtime_ns": int(source_mtime_ns),
            "target_path": str(target_path),
            "target_size": int(target_size),
            "target_mtime_ns": int(target_mtime_ns),
            "updated_at": now,
        }

    def delete_data_sync_item(
        self, pack_name: str, *, game_id: str = DEFAULT_GAME_ID, target_path: str = "",
    ) -> None:
        with self._lock, self._connect() as connection:
            if target_path:
                connection.execute(
                    "DELETE FROM data_sync_items WHERE pack_name = ? COLLATE NOCASE AND game_id IN (?, '') AND target_key = ?",
                    (Path(str(pack_name or "")).name, game_id, _sync_target_key(target_path)),
                )
            else:
                connection.execute(
                    "DELETE FROM data_sync_items WHERE pack_name = ? COLLATE NOCASE AND game_id = ?",
                    (Path(str(pack_name or "")).name, game_id),
                )

    @staticmethod
    def _validate_mod_type_name(name: str) -> str:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("类型名称不能为空")
        if len(clean_name) > 40:
            raise ValueError("类型名称不能超过 40 个字符")
        return clean_name

    @staticmethod
    def _canonical_mod_types(type_ids: list[str] | tuple[str, ...] | None) -> list[str]:
        normalized = list(
            dict.fromkeys(
                str(item or "").strip()
                for item in (type_ids or [])
                if str(item or "").strip()
            )
        )
        if len(normalized) > 1 and DEFAULT_MOD_TYPE_ID in normalized:
            normalized.remove(DEFAULT_MOD_TYPE_ID)
        return normalized or [DEFAULT_MOD_TYPE_ID]

    @classmethod
    def _decode_mod_types(cls, raw_value: Any, legacy_type: Any = "") -> list[str]:
        values: list[str] = []
        try:
            decoded = json.loads(str(raw_value or "[]"))
            if isinstance(decoded, list):
                values = [str(item) for item in decoded]
        except (TypeError, ValueError, json.JSONDecodeError):
            values = []
        if not values:
            values = [str(legacy_type or DEFAULT_MOD_TYPE_ID)]
        return cls._canonical_mod_types(values)

    @staticmethod
    def _ensure_custom_type_name_available(
        connection: sqlite3.Connection,
        name: str,
        excluded_id: str = "",
    ) -> None:
        if name.casefold() in DEFAULT_MOD_TYPE_NAMES:
            raise ValueError("类型名称与默认类型重复")
        row = connection.execute(
            "SELECT id FROM custom_mod_types WHERE name = ? COLLATE NOCASE AND id <> ?",
            (name, excluded_id),
        ).fetchone()
        if row:
            raise ValueError("类型名称已存在")

    @staticmethod
    def _require_playset_in_game(
        connection: sqlite3.Connection,
        playset_id: str,
        game_id: str,
    ) -> None:
        row = connection.execute(
            "SELECT game_id FROM playsets WHERE id = ?",
            (playset_id,),
        ).fetchone()
        if not row:
            raise ValueError("播放集不存在")
        if str(row["game_id"]) != game_id:
            raise ValueError("播放集不属于当前游戏")

    @staticmethod
    def _folder_name(name: str) -> str:
        clean = name.strip() if isinstance(name, str) else ""
        if not clean or len(clean) > 80:
            raise ValueError("folders.invalidName")
        return clean

    @staticmethod
    def _require_mod_folder(connection: sqlite3.Connection, game_id: str, folder_id: str) -> None:
        if not connection.execute(
            "SELECT 1 FROM mod_folders WHERE id = ? AND game_id = ?",
            (folder_id, game_id),
        ).fetchone():
            raise ValueError("folders.notFound")

    @staticmethod
    def _ensure_folder_name_available(
        connection: sqlite3.Connection, game_id: str, name: str, excluded_id: str = "",
    ) -> None:
        names = connection.execute(
            "SELECT name FROM mod_folders WHERE game_id = ? AND id <> ?",
            (game_id, excluded_id),
        ).fetchall()
        if any(str(row["name"]).casefold() == name.casefold() for row in names):
            raise ValueError("folders.duplicateName")

    @staticmethod
    def _assign_folder_items(
        connection: sqlite3.Connection, game_id: str, mod_ids: list[str], folder_id: str,
    ) -> None:
        ids = list(dict.fromkeys(str(item).strip() for item in mod_ids if str(item).strip()))
        connection.executemany(
            "DELETE FROM mod_folder_items WHERE game_id = ? AND mod_id = ?",
            [(game_id, mod_id) for mod_id in ids],
        )
        if folder_id:
            connection.executemany(
                "INSERT INTO mod_folder_items(game_id, mod_id, folder_id) VALUES(?, ?, ?)",
                [(game_id, mod_id, folder_id) for mod_id in ids],
            )

    def list_mod_folders(self, playset_id: str, game_id: str = DEFAULT_GAME_ID) -> list[dict[str, Any]]:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            rows = connection.execute(
                "SELECT * FROM mod_folders WHERE game_id = ? ORDER BY created_at, rowid",
                (game_id,),
            ).fetchall()
            items = connection.execute(
                "SELECT folder_id, mod_id FROM mod_folder_items WHERE game_id = ? ORDER BY mod_id",
                (game_id,),
            ).fetchall()
        grouped: dict[str, list[str]] = {}
        for item in items:
            grouped.setdefault(item["folder_id"], []).append(item["mod_id"])
        return [
            {"id": row["id"], "name": row["name"], "mod_ids": grouped.get(row["id"], []),
             "collapsed_active": bool(row["collapsed_active"]),
             "collapsed_inactive": bool(row["collapsed_inactive"])}
            for row in rows
        ]

    def create_mod_folder(
        self, playset_id: str, name: str, mod_ids: list[str], game_id: str = DEFAULT_GAME_ID,
    ) -> str:
        game_id = _normalized_game_id(game_id)
        clean = self._folder_name(name)
        folder_id = uuid.uuid4().hex
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            self._ensure_folder_name_available(connection, game_id, clean)
            connection.execute(
                "INSERT INTO mod_folders(id, game_id, name, created_at) VALUES(?, ?, ?, ?)",
                (folder_id, game_id, clean, int(time.time())),
            )
            self._assign_folder_items(connection, game_id, mod_ids, folder_id)
        return folder_id

    def assign_mod_folder(
        self, playset_id: str, mod_ids: list[str], folder_id: str, game_id: str = DEFAULT_GAME_ID,
    ) -> None:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            if folder_id:
                self._require_mod_folder(connection, game_id, folder_id)
            self._assign_folder_items(connection, game_id, mod_ids, folder_id)

    def rename_mod_folder(
        self, playset_id: str, folder_id: str, name: str, game_id: str = DEFAULT_GAME_ID,
    ) -> None:
        game_id = _normalized_game_id(game_id)
        clean = self._folder_name(name)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            self._require_mod_folder(connection, game_id, folder_id)
            self._ensure_folder_name_available(connection, game_id, clean, folder_id)
            connection.execute("UPDATE mod_folders SET name = ? WHERE id = ?", (clean, folder_id))

    def delete_mod_folder(
        self, playset_id: str, folder_id: str, game_id: str = DEFAULT_GAME_ID,
    ) -> None:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            self._require_mod_folder(connection, game_id, folder_id)
            connection.execute("DELETE FROM mod_folders WHERE id = ?", (folder_id,))
            for list_name in ("active", "inactive"):
                key = _game_state_key(f"mod_folder_layout_{list_name}", game_id)
                layout = self._decode_order(self._read_app_state(connection, key))
                self._write_app_state(connection, key, json.dumps(
                    [item for item in layout if item != f"folder:{folder_id}"], ensure_ascii=False
                ))

    def set_mod_folder_collapsed(
        self, playset_id: str, folder_id: str, list_name: str, collapsed: bool,
        game_id: str = DEFAULT_GAME_ID,
    ) -> None:
        if list_name not in {"active", "inactive"}:
            raise ValueError("folders.invalidList")
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            self._require_mod_folder(connection, game_id, folder_id)
            connection.execute(
                f"UPDATE mod_folders SET collapsed_{list_name} = ? WHERE id = ?",
                (int(bool(collapsed)), folder_id),
            )

    def get_mod_folder_layouts(self, game_id: str = DEFAULT_GAME_ID) -> dict[str, list[str]]:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            return {name: self._decode_order(self._read_app_state(
                connection, _game_state_key(f"mod_folder_layout_{name}", game_id)
            )) for name in ("active", "inactive")}

    def reorder_mod_folder_groups(
        self, playset_id: str, list_name: str, group_keys: list[str], game_id: str = DEFAULT_GAME_ID,
    ) -> None:
        if list_name not in {"active", "inactive"}:
            raise ValueError("folders.invalidList")
        if not isinstance(group_keys, list) or any(
            not isinstance(key, str) or not key.startswith(("folder:", "mod:"))
            or not key.split(":", 1)[1] for key in group_keys
        ) or len(set(group_keys)) != len(group_keys):
            raise ValueError("folders.invalidLayout")
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            for key in group_keys:
                if key.startswith("folder:"):
                    self._require_mod_folder(connection, game_id, key[7:])
            self._write_app_state(connection, _game_state_key(f"mod_folder_layout_{list_name}", game_id),
                                  json.dumps(group_keys, ensure_ascii=False))

    def list_playsets(self, game_id: str = DEFAULT_GAME_ID) -> list[dict[str, Any]]:
        game_id = _normalized_game_id(game_id)
        default_id = _default_playset_id(game_id)
        with self._lock, self._connect() as connection:
            playset_rows = connection.execute(
                """
                SELECT id, game_id, name, show_hidden_mods, created_at, updated_at
                FROM playsets
                WHERE game_id = ?
                ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, name COLLATE NOCASE, id
                """,
                (game_id, default_id),
            ).fetchall()
            item_rows = connection.execute(
                """
                SELECT item.playset_id, item.mod_id, item.position
                FROM playset_items AS item
                INNER JOIN playsets AS playset ON playset.id = item.playset_id
                WHERE playset.game_id = ?
                ORDER BY item.playset_id, item.position, item.mod_id
                """,
                (game_id,),
            ).fetchall()
        items_by_playset: dict[str, list[str]] = {}
        for row in item_rows:
            items_by_playset.setdefault(row["playset_id"], []).append(row["mod_id"])
        return [
            {
                "id": row["id"],
                "game_id": row["game_id"],
                "name": row["name"],
                "is_default": row["id"] == default_id,
                "show_hidden_mods": bool(row["show_hidden_mods"]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "mod_ids": items_by_playset.get(row["id"], []),
            }
            for row in playset_rows
        ]

    def get_current_playset_id(self, game_id: str = DEFAULT_GAME_ID) -> str:
        game_id = _normalized_game_id(game_id)
        default_id = _default_playset_id(game_id)
        current_key = _game_state_key("current_playset_id", game_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (current_key,),
            ).fetchone()
            playset_id = str(row["value"] if row else default_id)
            if not connection.execute(
                "SELECT 1 FROM playsets WHERE id = ? AND game_id = ?",
                (playset_id, game_id),
            ).fetchone():
                playset_id = default_id
                self._write_app_state(connection, current_key, playset_id)
        return playset_id

    def get_current_playset(self, game_id: str = DEFAULT_GAME_ID) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        current_id = self.get_current_playset_id(game_id)
        return next(item for item in self.list_playsets(game_id) if item["id"] == current_id)

    def get_playset_hidden_mod_ids(
        self,
        playset_id: str,
        game_id: str = DEFAULT_GAME_ID,
    ) -> set[str]:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            rows = connection.execute(
                "SELECT mod_id FROM playset_hidden_mods WHERE playset_id = ?",
                (playset_id,),
            ).fetchall()
        return {str(row["mod_id"]) for row in rows if str(row["mod_id"])}

    def set_playset_mod_hidden(
        self,
        playset_id: str,
        mod_id: str,
        hidden: bool,
        game_id: str = DEFAULT_GAME_ID,
    ) -> bool:
        game_id = _normalized_game_id(game_id)
        normalized_mod_id = str(mod_id or "").strip()
        if not normalized_mod_id:
            raise ValueError("MOD ID 不能为空")
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            if hidden:
                connection.execute(
                    "INSERT OR IGNORE INTO playset_hidden_mods(playset_id, mod_id) VALUES(?, ?)",
                    (playset_id, normalized_mod_id),
                )
            else:
                connection.execute(
                    "DELETE FROM playset_hidden_mods WHERE playset_id = ? AND mod_id = ?",
                    (playset_id, normalized_mod_id),
                )
            connection.execute(
                "UPDATE playsets SET updated_at = ? WHERE id = ? AND game_id = ?",
                (now, playset_id, game_id),
            )
        return bool(hidden)

    def are_playsets_initialized(self, game_id: str = DEFAULT_GAME_ID) -> bool:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (_game_state_key("playsets_initialized", game_id),),
            ).fetchone()
        return bool(row and str(row["value"]) == "1")

    def mark_playsets_initialized(self, game_id: str = DEFAULT_GAME_ID) -> None:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._write_app_state(
                connection,
                _game_state_key("playsets_initialized", game_id),
                "1",
            )

    def create_playset(
        self,
        name: str,
        mod_ids: list[str],
        game_id: str = DEFAULT_GAME_ID,
        show_hidden_mods: bool = False,
        hidden_mod_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("播放集名称不能为空")
        normalized_hidden_ids = list(
            dict.fromkeys(
                str(mod_id or "").strip()
                for mod_id in (hidden_mod_ids or [])
                if str(mod_id or "").strip()
            )
        )
        now = int(time.time() * 1000)
        playset_id = uuid.uuid4().hex
        with self._lock, self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM playsets WHERE game_id = ? AND name = ? COLLATE NOCASE",
                (game_id, clean_name),
            ).fetchone():
                raise ValueError("播放集名称已存在")
            connection.execute(
                """
                INSERT INTO playsets(id, game_id, name, show_hidden_mods, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                """,
                (playset_id, game_id, clean_name, int(bool(show_hidden_mods)), now, now),
            )
            if normalized_hidden_ids:
                connection.executemany(
                    "INSERT INTO playset_hidden_mods(playset_id, mod_id) VALUES(?, ?)",
                    [(playset_id, mod_id) for mod_id in normalized_hidden_ids],
                )
            normalized = self._replace_playset_items(connection, playset_id, mod_ids)
            self._write_app_state(
                connection,
                _game_state_key("current_playset_id", game_id),
                playset_id,
            )
            self._write_app_state(
                connection,
                _game_state_key("enabled_order", game_id),
                json.dumps(normalized, ensure_ascii=False),
            )
            self._write_app_state(
                connection,
                _game_state_key("playsets_initialized", game_id),
                "1",
            )
        return next(item for item in self.list_playsets(game_id) if item["id"] == playset_id)

    def set_playset_show_hidden_mods(
        self,
        playset_id: str,
        show_hidden_mods: bool,
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            connection.execute(
                """
                UPDATE playsets
                SET show_hidden_mods = ?, updated_at = ?
                WHERE id = ? AND game_id = ?
                """,
                (int(bool(show_hidden_mods)), now, playset_id, game_id),
            )
        return next(item for item in self.list_playsets(game_id) if item["id"] == playset_id)

    def migrate_legacy_show_hidden_mods(self, show_hidden_mods: bool) -> None:
        """Seed each existing playset from the retired global preference once."""
        migration_key = "playset_show_hidden_mods_migrated"
        with self._lock, self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM app_state WHERE key = ?", (migration_key,)
            ).fetchone():
                return
            connection.execute(
                "UPDATE playsets SET show_hidden_mods = ?",
                (int(bool(show_hidden_mods)),),
            )
            self._write_app_state(connection, migration_key, "1")

    def rename_playset(
        self,
        playset_id: str,
        name: str,
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("播放集名称不能为空")
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            if playset_id == _default_playset_id(game_id):
                raise ValueError("默认播放集无法重命名")
            if connection.execute(
                "SELECT 1 FROM playsets WHERE game_id = ? AND name = ? COLLATE NOCASE AND id <> ?",
                (game_id, clean_name, playset_id),
            ).fetchone():
                raise ValueError("播放集名称已存在")
            connection.execute(
                "UPDATE playsets SET name = ?, updated_at = ? WHERE id = ? AND game_id = ?",
                (clean_name, now, playset_id, game_id),
            )
        return next(item for item in self.list_playsets(game_id) if item["id"] == playset_id)

    def update_playset(
        self,
        playset_id: str,
        mod_ids: list[str],
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            normalized = self._replace_playset_items(connection, playset_id, mod_ids)
            connection.execute(
                "UPDATE playsets SET updated_at = ? WHERE id = ? AND game_id = ?",
                (now, playset_id, game_id),
            )
            current_row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (_game_state_key("current_playset_id", game_id),),
            ).fetchone()
            if current_row and str(current_row["value"]) == playset_id:
                self._write_app_state(
                    connection,
                    _game_state_key("enabled_order", game_id),
                    json.dumps(normalized, ensure_ascii=False),
                )
            self._write_app_state(
                connection,
                _game_state_key("playsets_initialized", game_id),
                "1",
            )
        return next(item for item in self.list_playsets(game_id) if item["id"] == playset_id)

    def update_current_playset(
        self,
        mod_ids: list[str],
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        return self.update_playset(self.get_current_playset_id(game_id), mod_ids, game_id)

    def update_multiple_playsets(
        self,
        updates: dict[str, list[str]],
        game_id: str = DEFAULT_GAME_ID,
    ) -> list[dict[str, Any]]:
        game_id = _normalized_game_id(game_id)
        if not updates:
            return self.list_playsets(game_id)
        now = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            for playset_id in updates:
                self._require_playset_in_game(connection, playset_id, game_id)
            current_row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (_game_state_key("current_playset_id", game_id),),
            ).fetchone()
            current_playset_id = str(current_row["value"]) if current_row else ""
            for playset_id, mod_ids in updates.items():
                normalized = self._replace_playset_items(connection, playset_id, mod_ids)
                connection.execute(
                    "UPDATE playsets SET updated_at = ? WHERE id = ? AND game_id = ?",
                    (now, playset_id, game_id),
                )
                if current_playset_id == playset_id:
                    self._write_app_state(
                        connection,
                        _game_state_key("enabled_order", game_id),
                        json.dumps(normalized, ensure_ascii=False),
                    )
            self._write_app_state(
                connection,
                _game_state_key("playsets_initialized", game_id),
                "1",
            )
        return self.list_playsets(game_id)

    def switch_playset(
        self,
        playset_id: str,
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            item_rows = connection.execute(
                "SELECT mod_id FROM playset_items WHERE playset_id = ? ORDER BY position, mod_id",
                (playset_id,),
            ).fetchall()
            mod_ids = [str(row["mod_id"]) for row in item_rows]
            self._write_app_state(
                connection,
                _game_state_key("current_playset_id", game_id),
                playset_id,
            )
            self._write_app_state(
                connection,
                _game_state_key("enabled_order", game_id),
                json.dumps(mod_ids, ensure_ascii=False),
            )
            self._write_app_state(
                connection,
                _game_state_key("playsets_initialized", game_id),
                "1",
            )
        return next(item for item in self.list_playsets(game_id) if item["id"] == playset_id)

    def delete_playset(
        self,
        playset_id: str,
        game_id: str = DEFAULT_GAME_ID,
    ) -> dict[str, Any]:
        game_id = _normalized_game_id(game_id)
        default_id = _default_playset_id(game_id)
        with self._lock, self._connect() as connection:
            self._require_playset_in_game(connection, playset_id, game_id)
            if playset_id == default_id:
                raise ValueError("默认播放集无法删除")
            current_row = connection.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (_game_state_key("current_playset_id", game_id),),
            ).fetchone()
            connection.execute(
                "DELETE FROM playsets WHERE id = ? AND game_id = ?",
                (playset_id, game_id),
            )
            if current_row and str(current_row["value"]) == playset_id:
                item_rows = connection.execute(
                    "SELECT mod_id FROM playset_items WHERE playset_id = ? ORDER BY position, mod_id",
                    (default_id,),
                ).fetchall()
                default_ids = [str(row["mod_id"]) for row in item_rows]
                self._write_app_state(
                    connection,
                    _game_state_key("current_playset_id", game_id),
                    default_id,
                )
                self._write_app_state(
                    connection,
                    _game_state_key("enabled_order", game_id),
                    json.dumps(default_ids, ensure_ascii=False),
                )
        return self.get_current_playset(game_id)

    def add_launch_record(self, record: dict[str, Any]) -> dict[str, Any]:
        record = dict(record, id=record.get("id") or uuid.uuid4().hex)
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO launch_history
                   (id, game_id, game_path, started_at, save_name, playset_name, mod_count, mods)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (record["id"], record["game_id"], _sync_target_key(record["game_path"]),
                 record["started_at"], record.get("save_name", ""), record.get("playset_name", ""),
                 len(record["mods"]), json.dumps(record["mods"], ensure_ascii=False)),
            )
        return record

    def list_launch_records(self, game_id: str, game_path: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT id, game_id, started_at, save_name, playset_name, mod_count
                   FROM launch_history WHERE game_id = ? AND game_path = ?
                   ORDER BY started_at DESC, rowid DESC""",
                (game_id, _sync_target_key(game_path)),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_launch_record(self, record_id: str, game_id: str, game_path: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM launch_history WHERE id = ? AND game_id = ? AND game_path = ?",
                (record_id, game_id, _sync_target_key(game_path)),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["mods"] = json.loads(record["mods"])
        return record

    def add_backup(self, file_path: str, ordered_mod_ids: list[str]) -> dict[str, Any]:
        backup_id = uuid.uuid4().hex
        created_at = int(time.time() * 1000)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO load_order_backups(id, file_path, created_at, ordered_mod_ids)
                VALUES(?, ?, ?, ?)
                """,
                (
                    backup_id,
                    file_path,
                    created_at,
                    json.dumps(ordered_mod_ids, ensure_ascii=False),
                ),
            )
        return {
            "id": backup_id,
            "file_path": file_path,
            "created_at": created_at,
            "ordered_mod_ids": list(ordered_mod_ids),
        }

    def list_backups(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, file_path, created_at, ordered_mod_ids
                FROM load_order_backups
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        result = []
        for row in rows:
            try:
                ordered_ids = json.loads(row["ordered_mod_ids"])
            except (TypeError, ValueError, json.JSONDecodeError):
                ordered_ids = []
            result.append(
                {
                    "id": row["id"],
                    "file_path": row["file_path"],
                    "created_at": row["created_at"],
                    "ordered_mod_ids": ordered_ids,
                }
            )
        return result
