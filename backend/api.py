from __future__ import annotations

import base64
import logging
import mimetypes
import os
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from io import BytesIO
from functools import wraps
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from PIL import Image, ImageOps

from .app_settings import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    SettingsService,
    default_data_dir,
)
from .ai_service import generate_mod_user_data, recognize_mod_types, validate_ai_settings
from .mod_ai_analysis import ModAIAnalysisService
from .battle_probe import MEMREADER_PLUS_WORKSHOP_ID, memreader_plus_enabled
from .changelog import get_all_changelogs
from .constants import (
    APP_NAME,
    APP_VERSION,
    GAME_DATA_FEATURE_WORKSHOP_ITEMS,
    INTERNAL_FEATURE_PACK_NAMES,
    INTERNAL_FEATURE_WORKSHOP_IDS,
    INTERNAL_RUNTIME_PACK_NAMES,
    SOURCE_DATA,
    SOURCE_WORKSHOP,
    UNIT_DATA_FEATURE_PACK_NAME,
    UNIT_DATA_FEATURE_TITLE,
    VARIANT_SELECTOR_FEATURE_PACK_NAME,
    VARIANT_SELECTOR_FEATURE_TITLE,
    TIER5_COMPATIBILITY_PATCH_NAME,
    VOICE_COMPATIBILITY_PATCH_NAME,
    VOICE_FEATURE_PACK_NAME,
    VOICE_FEATURE_TITLE,
    VOICE_FEATURE_WORKSHOP_ID,
)
from .file_operations import (
    build_delete_preview,
    execute_delete_preview,
    workshop_item_directory,
)
from .diagnostics_api import ModDiagnosticsService
from .game_data_patch_state import (
    ensure_game_data_patch,
    game_data_settings_requested,
    load_manifest_subscription_state,
)
from .launcher import is_game_running, launch_game, terminate_game
from .launch_history import LaunchHistoryService
from .launch_paths import LaunchPathAliases
from .load_order import (
    LoadOrderService,
    current_order_path,
    default_load_order_key,
    file_token,
    insert_by_default_load_order,
)
from .games import GameDefinition
from .models import GamePaths, ModAsset
from .multiplayer import restore_launcher_packs, suspend_launcher_packs
from .mod_types import workshop_category_for_mod_types
from .mod_profiles import existing_profile_directory, parse_mod_profile
from .mod_watcher import ModChangeMonitor
from .pack_reader import read_pack_index, read_pack_layout
from .schema_update import db_table_name, installed_definitions, update_mod_schema
from .table_schema import load_latest_schema
from .scanner import ModScanner, _asset_id, is_internal_feature_mod
from .sfo_patch import SFO_PACK, build_sfo_patch
from .save_games import SaveGameService
from .share import (
    export_share,
    parse_pending_workshop_mod_id,
    parse_share,
    resolve_share,
    resolve_share_with_pending,
)
from .workshop_collections import fetch_workshop_collection
from .storage import StateRepository
from .start_options import (
    DYNAMIC_ROR_COMPATIBILITY_PATCH_NAME,
    GAME_DATA_PATCH_NAME,
    RUNTIME_PACK_NAME,
    UNIT_DATA_PATCH_NAME,
    VARIANT_SELECTOR_COMPATIBILITY_PATCH_NAME,
    build_runtime_options_pack,
    collect_game_data_source_snapshot,
    remove_disabled_runtime_options,
    write_pfh5_pack,
)
from .dynamic_ror_patch_state import ensure_dynamic_ror_compatibility_patch
from .variant_selector_patch_state import ensure_variant_selector_compatibility_patch
from .tier5_feature import tier5_feature_status
from .tier5_patch_state import ensure_tier5_compatibility_patch
from .voice_patch_state import ensure_voice_compatibility_patch
from .voice_compatibility import VoiceCompatibilityError
from .unit_data import (
    _display_source_name,
    build_unit_table_snapshot,
    collect_unit_name_map,
)
from .unit_data_state import (
    ensure_unit_data_patch,
    load_unit_data_edits,
    save_unit_data_edits,
)
from .unit_encyclopedia import load_catalogue, catalogue_fingerprint
from .steamworks_bridge import (
    SteamworksBridgeError,
    get_current_user,
    get_subscribed_workshop_items,
    perform_workshop_operation,
    publish_workshop_item,
    query_workshop_subscription_status,
    subscribe_workshop_items,
)
from .update_service import UpdateService
from .workshop import (
    ENGLISH_STEAM_LANGUAGE,
    WorkshopMetadataService,
    interface_language_for_steam,
    steam_language_for_interface,
)


logger = logging.getLogger(__name__)
GAME_DATA_SETTING_KEYS = frozenset(
    {
        "unit_model_multiplier",
        "unit_recruitment_capacity_multiplier",
        "single_entity_unit_mode",
        "artillery_unit_mode",
        "war_machine_unit_mode",
        "scale_lord_hero_health",
        "disable_unit_friendly_fire",
        "disable_spell_friendly_fire",
    }
)
MAX_WORKSHOP_COVER_BYTES = 1_024 * 1_024


def _requires_idle_game(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        # Launch and file changes share this lock, so a launch cannot slip
        # between the running check and the write. Game switching also uses it.
        with self._file_operation_lock:
            if self.detect_game_running():
                raise ValueError("游戏运行期间不能修改 MOD 文件")
            return method(self, *args, **kwargs)
    return guarded


def _changes_game_context(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._file_operation_lock, self._context_lock:
            self._game_context_revision += 1
            self._thumbnail_cache.clear()
            with self._delete_preview_lock:
                self._delete_previews.clear()
            return method(self, *args, **kwargs)
    return guarded


def _require_workshop_cover(source_pack: Path) -> Path:
    cover_path = source_pack.with_suffix(".png")
    if not cover_path.is_file():
        raise ValueError(
            f"MOD 封面必须与 Pack 同目录且同名：{cover_path.name}"
        )
    try:
        cover_size = cover_path.stat().st_size
    except OSError as exc:
        raise ValueError(f"无法读取 MOD 封面：{cover_path}") from exc
    if cover_size > MAX_WORKSHOP_COVER_BYTES:
        raise ValueError("MOD 封面图不能超过 1 MB")
    return cover_path


def _stage_workshop_upload_file(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


class API:
    """Application services behind an explicit RPC allowlist."""

    def __init__(self, data_dir: str | Path | None = None):
        self.data_dir = Path(data_dir or default_data_dir())
        self.settings_service = SettingsService(self.data_dir)
        self.update_service = UpdateService(self.data_dir, self.settings_service)
        self.state_repository = StateRepository(self.data_dir / "state.db")
        self.workshop_service = WorkshopMetadataService(self.data_dir / "workshop_cache.json")
        self.scanner = ModScanner(self.workshop_service)
        self.load_order = LoadOrderService(self.data_dir / "backups")
        self.launch_path_aliases = LaunchPathAliases()
        self._sync_save_games()
        self._assets: dict[str, ModAsset] = {}
        self._asset_aliases: dict[str, str] = {}
        self._thumbnail_cache: dict[str, tuple[str, str]] = {}
        self._encyclopedia_views: dict[str, Any] = {}
        self._encyclopedia_editors: dict[str, Any] = {}
        self._scan_lock = threading.Lock()
        self._workshop_refresh_lock = threading.Lock()
        self._context_lock = threading.RLock()
        self._file_operation_lock = threading.RLock()
        self._game_context_revision = 0
        self._order_lock = threading.Lock()
        self._delete_preview_lock = threading.Lock()
        self._delete_previews: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mod_revision_lock = threading.Lock()
        self._mod_revision = 0
        self._runtime_lock = threading.Lock()
        self._last_runtime_running: bool | None = None
        self._game_executable_lock = threading.Lock()
        self._game_executable_cache: str | None = None
        self._game_data_subscription_lock = threading.Lock()
        self._game_data_subscription_cache: dict[str, dict[str, Any]] = {}
        self._game_data_subscription_cache_known = False
        self._game_data_patch_lock = threading.Lock()
        self._voice_patch_subscribed = False
        self._internal_feature_mod_ids: set[str] = set()
        self.mod_monitor = ModChangeMonitor(self._record_mod_change)
        self._window: Any | None = None
        self._exit_low_consumption_callback: Callable[[], bool] | None = None
        self._last_order_token = "missing"
        self.diagnostics = ModDiagnosticsService(self)
        self.mod_ai_analysis = ModAIAnalysisService(self.data_dir / "mod_ai_analysis_cache")
        self.launch_history = LaunchHistoryService(self)
        self._rpc: dict[str, Callable[..., Any]] = {
            "get_crash_diagnosis": self.diagnostics.diagnosis,
            "start_mod_ai_analysis": self._start_mod_ai_analysis,
            "get_mod_ai_analysis": self.mod_ai_analysis.status,
            "cancel_mod_ai_analysis": self.mod_ai_analysis.cancel,
            "dismiss_crash_diagnosis": self.diagnostics.dismiss,
            "start_mod_diagnostics": self.diagnostics.start,
            "get_mod_diagnostics": self.diagnostics.status,
            "confirm_diagnostic_trial": self.diagnostics.session.confirm,
            "cancel_mod_diagnostics": self.diagnostics.session.cancel,
            "get_diagnostics_history": self.diagnostics.history,
            "apply_diagnostics_result": self.diagnostics.apply,
            "get_bootstrap": self._get_bootstrap,
            "detect_paths": self._detect_paths,
            "save_settings": self._save_settings,
            "set_search_highlight_mode": self._set_search_highlight_mode,
            "save_game_data_settings": self._save_game_data_settings,
            "save_compatibility_patch_settings": self._save_compatibility_patch_settings,
            "get_game_data_feature_status": self._get_game_data_feature_status,
            "get_unit_data_feature_status": self._get_unit_data_feature_status,
            "get_variant_selector_feature_status": self._get_variant_selector_feature_status,
            "get_voice_feature_status": self._get_voice_feature_status,
            "get_unit_data_list": self._get_unit_data_list,
            "get_unit_encyclopedia": self._get_unit_encyclopedia,
            "get_unit_encyclopedia_images": self._get_unit_encyclopedia_images,
            "save_unit_data_edits": self._save_unit_data_edits,
            "check_for_updates": self._check_for_updates,
            "download_update": self._download_update,
            "install_update": self._install_update,
            "ignore_update": self._ignore_update,
            "get_changelog": self._get_changelog,
            "acknowledge_changelog": self._acknowledge_changelog,
            "select_directory": self._select_directory,
            "select_rpfm_executable": self._select_rpfm_executable,
            "select_mod_profile": self._select_mod_profile,
            "scan_mods": self._scan_mods,
            "refresh_workshop_metadata": self._refresh_workshop_metadata,
            "save_mod_user_data": self._save_mod_user_data,
            "generate_mod_user_data": self._generate_mod_user_data,
            "recognize_mod_types": self._recognize_mod_types,
            "list_mod_types": self._list_mod_types,
            "reorder_mod_types": self._reorder_mod_types,
            "create_mod_type": self._create_mod_type,
            "update_mod_type": self._update_mod_type,
            "delete_mod_type": self._delete_mod_type,
            "set_mod_type": self._set_mod_type,
            "set_mod_types": self._set_mod_types,
            "set_mod_hidden": self._set_mod_hidden,
            "set_mod_warning_ignored": self._set_mod_warning_ignored,
            "set_voice_units_table_compatibility": self._set_voice_units_table_compatibility,
            "preview_load_order": self._preview_load_order,
            "save_load_order": self._save_load_order,
            "launch_game": self._launch_game,
            "set_multiplayer_mode": self._set_multiplayer_mode,
            "terminate_game": self._terminate_game,
            "continue_game": self._continue_game,
            "list_save_games": self._list_save_games,
            "get_save_mods": self._get_save_mods,
            "get_last_launch_mods": self.diagnostics.last_launch_mods,
            "list_launch_history": self.launch_history.list,
            "get_launch_record": self.launch_history.get,
            "load_launch_record": self.launch_history.load,
            "get_runtime_status": self._get_runtime_status,
            "exit_low_consumption_mode": self._exit_low_consumption_mode,
            "exit_app": self._exit_app,
            "list_playsets": self._list_playsets,
            "create_playset": self._create_playset,
            "rename_playset": self._rename_playset,
            "update_playset": self._update_playset,
            "add_mods_to_playsets": self._add_mods_to_playsets,
            "set_playset_show_hidden_mods": self._set_playset_show_hidden_mods,
            "delete_playset": self._delete_playset,
            "switch_playset": self._switch_playset,
            "create_mod_folder": self._create_mod_folder,
            "reorder_mod_folder_groups": self._reorder_mod_folder_groups,
            "assign_mod_folder": self._assign_mod_folder,
            "rename_mod_folder": self._rename_mod_folder,
            "delete_mod_folder": self._delete_mod_folder,
            "set_mod_folder_collapsed": self._set_mod_folder_collapsed,
            "list_backups": self._list_backups,
            "export_share": self._export_share,
            "preview_import_share": self._preview_import_share,
            "import_share": self._import_share,
            "import_workshop_collection": self._import_workshop_collection,
            "preview_mod_profile": self._preview_mod_profile,
            "import_mod_profile": self._import_mod_profile,
            "subscribe_workshop_items": self._subscribe_workshop_items,
            "get_mod_preview": self._get_mod_preview,
            "get_mod_thumbnails": self._get_mod_thumbnails,
            "open_mod_folder": self._open_mod_folder,
            "open_workshop_folder": self._open_workshop_folder,
            "open_game_folder": self._open_game_folder,
            "open_workshop_page": self._open_workshop_page,
            "open_workshop_client": self._open_workshop_client,
            "open_external_url": self._open_external_url,
            "preview_delete_mod_files": self._preview_delete_mod_files,
            "delete_mod_files": self._delete_mod_files,
            "unsubscribe_workshop_mod": self._unsubscribe_workshop_mod,
            "unsubscribe_workshop_mods": self._unsubscribe_workshop_mods,
            "force_update_workshop_mod": self._force_update_workshop_mod,
            "get_workshop_update_eligibility": self._get_workshop_update_eligibility,
            "get_workshop_publish_copy": self._get_workshop_publish_copy,
            "publish_workshop_item": self._publish_workshop_item,
            "open_mod_in_rpfm": self._open_mod_in_rpfm,
            "update_mod_table_schemas": self._update_mod_table_schemas,
            "create_sfo_patch": self._create_sfo_patch,
            "copy_mod_to_data": self._copy_mod_to_data,
            "sync_workshop_to_data": self._sync_workshop_to_data,
        }

    @property
    def rpc_methods(self) -> frozenset[str]:
        return frozenset(self._rpc)

    def bind_window(self, window: Any) -> None:
        self._window = window

    def bind_low_consumption_exit(self, callback: Callable[[], bool]) -> None:
        self._exit_low_consumption_callback = callback

    def interface_language(self) -> str:
        return str(self.settings_service.get().get("language") or DEFAULT_LANGUAGE)

    def _apply_internal_asset_metadata(self, assets: Mapping[str, ModAsset]) -> None:
        self.scanner._apply_internal_pack_metadata(assets, self.interface_language(), self._active_game().id)

    def low_consumption_enabled(self) -> bool:
        return not self.diagnostics.running and bool(
            self.settings_service.get().get("auto_low_consumption_mode", True)
        )

    def _active_game(self) -> GameDefinition:
        return self.settings_service.selected_game_definition()

    def _sync_save_games(self) -> None:
        self.save_games = SaveGameService(game_id=self._active_game().id)

    def _require_game_capability(self, capability: str, feature: str) -> None:
        if not bool(getattr(self._active_game(), capability, False)):
            raise ValueError(f"{feature} is only available for Total War: WARHAMMER III")

    def _require_pack_mod_format(self, feature: str) -> None:
        if self._active_game().mod_format != "pack":
            raise ValueError(f"{feature} 不支持 Rome Remastered 目录式 MOD")

    def close(self) -> None:
        self.mod_ai_analysis.close()
        self.diagnostics.session.close()
        self.mod_monitor.stop()
        self._exit_low_consumption_callback = None

    def _exit_low_consumption_mode(self) -> dict[str, bool]:
        callback = self._exit_low_consumption_callback
        if callback is None:
            raise ValueError("低消耗模式控制器尚未就绪")
        return {"restored": bool(callback())}

    def _exit_app(self) -> dict[str, bool]:
        window = self._window
        if window is None:
            raise ValueError("应用窗口尚未就绪")

        def destroy() -> None:
            try:
                window.destroy()
            except Exception:
                traceback.print_exc()

        timer = threading.Timer(0.05, destroy)
        timer.daemon = True
        timer.start()
        return {"closing": True}

    def call(
        self,
        method: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The only method exposed through the desktop bridge."""
        handler = self._rpc.get(str(method))
        if handler is None:
            return {
                "ok": False,
                "error": {"code": "METHOD_NOT_ALLOWED", "message": "该操作未开放"},
            }
        try:
            # Keep normal concurrent reads/scans intact, but reserve the captured
            # game/Pack/playset context for the duration of a diagnostic run.
            with self.diagnostics.rpc_scope(str(method)):
                data = handler(*(args or []), **(kwargs or {}))
            return {"ok": True, "data": data}
        except (ValueError, OSError) as exc:
            error = {"code": exc.__class__.__name__.upper(), "message": str(exc)}
            if isinstance(exc, VoiceCompatibilityError):
                error["voice_compatibility"] = exc.details
            return {
                "ok": False,
                "error": error,
            }
        except Exception as exc:
            traceback.print_exc()
            return {
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"操作失败：{exc}",
                },
            }

    def _get_bootstrap(self) -> dict[str, Any]:
        settings = self.settings_service.get_public()
        self.state_repository.migrate_legacy_show_hidden_mods(
            bool(settings.get("show_hidden_mods"))
        )
        paths = self.settings_service.resolve_game_paths()
        game_id = paths.game_id
        target = self._active_order_path(paths.game_path) if paths.game_path else Path()
        self._last_order_token = file_token(target) if paths.game_path else "missing"
        current_playset = self.state_repository.get_current_playset(game_id)
        current_playset["hidden_mod_ids"] = sorted(
            self.state_repository.get_playset_hidden_mod_ids(current_playset["id"], game_id)
        )
        private_settings = self.settings_service.get()
        running = self._current_runtime_running()
        return {
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "settings": settings,
            "paths": paths.to_dict(),
            "path_health": self._path_health(paths),
            "enabled_order": current_playset["mod_ids"],
            "playsets": self.state_repository.list_playsets(game_id),
            "current_playset": current_playset,
            "mod_folders": self._mod_folders_payload(game_id, current_playset["id"]),
            "mod_folder_layouts": self.state_repository.get_mod_folder_layouts(game_id),
            "backups": self.state_repository.list_backups(),
            "mod_types": self.state_repository.list_mod_types(),
            "order_token": self._last_order_token,
            "runtime": self._runtime_payload(running),
            "changelog": get_all_changelogs(str(settings.get("language") or DEFAULT_LANGUAGE)),
            "show_changelog": private_settings.get("last_seen_app_version") != APP_VERSION,
            "auto_update_due": self.update_service.should_check_automatically(private_settings),
            "update_install_error": self.update_service.consume_install_error(),
            "unit_data_feature": self._unit_data_feature_status(paths),
            "variant_selector_feature": self._variant_selector_feature_status(paths),
            "voice_feature": self._voice_feature_status(paths),
        }

    @staticmethod
    def _unit_data_feature_status(paths: GamePaths) -> dict[str, Any]:
        if paths.game_definition.supports_unit_data_modification and (
            paths.game_definition.id == "three_kingdoms"
        ):
            return {
                "pack_name": "",
                "title": "",
                "subscribed": True,
                "required": False,
            }
        workshop_path = Path(paths.workshop_path) if paths.workshop_path else None
        subscribed = False
        if workshop_path and workshop_path.is_dir():
            try:
                for item_dir in workshop_path.iterdir():
                    if not item_dir.is_dir() or not item_dir.name.isdigit():
                        continue
                    if any(
                        item.is_file()
                        and item.name.casefold() == UNIT_DATA_FEATURE_PACK_NAME.casefold()
                        for item in item_dir.iterdir()
                    ):
                        subscribed = True
                        break
            except OSError:
                subscribed = False
        return {
            "pack_name": UNIT_DATA_FEATURE_PACK_NAME,
            "title": UNIT_DATA_FEATURE_TITLE,
            "subscribed": subscribed,
        }

    def _get_unit_data_feature_status(self) -> dict[str, Any]:
        self._require_game_capability(
            "supports_unit_data_modification",
            "Unit data modification",
        )
        return self._unit_data_feature_status(self.settings_service.resolve_game_paths())

    @staticmethod
    def _variant_selector_feature_status(paths: GamePaths) -> dict[str, Any]:
        """Return the subscription status for the hidden Variant Selector patch."""
        if not paths.game_definition.supports_game_data_modification:
            return {
                "pack_name": VARIANT_SELECTOR_FEATURE_PACK_NAME,
                "title": VARIANT_SELECTOR_FEATURE_TITLE,
                "base_pack_name": "!marthvariantselector.pack",
                "subscribed": False,
                "required": False,
            }
        workshop_path = Path(paths.workshop_path) if paths.workshop_path else None
        subscribed = False
        if workshop_path and workshop_path.is_dir():
            try:
                for item_dir in workshop_path.iterdir():
                    if not item_dir.is_dir() or not item_dir.name.isdigit():
                        continue
                    if any(
                        item.is_file()
                        and item.name.casefold() == VARIANT_SELECTOR_FEATURE_PACK_NAME.casefold()
                        for item in item_dir.iterdir()
                    ):
                        subscribed = True
                        break
            except OSError:
                subscribed = False
        return {
            "pack_name": VARIANT_SELECTOR_FEATURE_PACK_NAME,
            "title": VARIANT_SELECTOR_FEATURE_TITLE,
            "base_pack_name": "!marthvariantselector.pack",
            "subscribed": subscribed,
            "required": True,
        }

    def _get_variant_selector_feature_status(self) -> dict[str, Any]:
        self._require_game_capability(
            "supports_game_data_modification",
            "Variant Selector compatibility patch",
        )
        return self._variant_selector_feature_status(
            self.settings_service.resolve_game_paths()
        )

    def _voice_feature_status(self, paths: GamePaths, *, refresh: bool = False) -> dict[str, Any]:
        required = paths.game_id == "warhammer3"
        if required and refresh:
            try:
                self._voice_patch_subscribed = VOICE_FEATURE_WORKSHOP_ID in get_subscribed_workshop_items(
                    app_id=int(paths.game_definition.app_id), timeout_seconds=20,
                )
            except SteamworksBridgeError as exc:
                self._voice_patch_subscribed = False
                logger.warning("Voice patch subscription could not be verified: %s", exc)
        return {
            "pack_name": VOICE_FEATURE_PACK_NAME, "title": VOICE_FEATURE_TITLE,
            "workshop_id": VOICE_FEATURE_WORKSHOP_ID,
            "subscribed": required and self._voice_patch_subscribed, "required": required,
        }

    def _get_voice_feature_status(self) -> dict[str, Any]:
        self._require_game_capability("supports_game_data_modification", "Voice compatibility patch")
        return self._voice_feature_status(self.settings_service.resolve_game_paths(), refresh=True)

    def _get_game_data_feature_status(self) -> dict[str, Any]:
        self._require_game_capability("supports_game_data_modification", "Game data modification")
        workshop_ids = [
            item["workshop_id"]
            for item in GAME_DATA_FEATURE_WORKSHOP_ITEMS.values()
        ]
        warning = ""
        live_success = False
        language = steam_language_for_interface(self.interface_language())
        try:
            statuses = query_workshop_subscription_status(
                workshop_ids,
                language,
                app_id=int(self._active_game().app_id),
            )
        except SteamworksBridgeError as exc:
            warning = f"无法刷新游戏数据功能的 Workshop 订阅状态：{exc}"
        else:
            live_success = True
            status_by_id = {
                str(item.get("workshop_id") or ""): item
                for item in statuses
                if isinstance(item, dict)
            }
            with self._game_data_subscription_lock:
                self._game_data_subscription_cache = {
                    item["workshop_id"]: {
                        "subscribed": bool(
                            status_by_id.get(item["workshop_id"], {}).get("subscribed")
                        ),
                        "title": str(
                            status_by_id.get(item["workshop_id"], {}).get("title") or item["title"]
                        ).strip(),
                    }
                    for item in GAME_DATA_FEATURE_WORKSHOP_ITEMS.values()
                }
                self._game_data_subscription_cache_known = True

        with self._game_data_subscription_lock:
            cached = {
                workshop_id: dict(status)
                for workshop_id, status in self._game_data_subscription_cache.items()
            }
            known = self._game_data_subscription_cache_known
        source = "live" if live_success else ("memory" if known else "unavailable")
        if not known:
            local = self._local_game_data_feature_status()
            if local is not None:
                cached = local
                known = True
                source = "local"
        return {
            "items": {
                key: {
                    **item,
                    "title": str(
                        cached.get(item["workshop_id"], {}).get("title") or item["title"]
                    ),
                    "subscribed": bool(
                        cached.get(item["workshop_id"], {}).get("subscribed")
                    ),
                }
                for key, item in GAME_DATA_FEATURE_WORKSHOP_ITEMS.items()
            },
            "warning": warning,
            "known": known,
            "source": source,
        }

    def _local_game_data_feature_status(self) -> dict[str, dict[str, Any]] | None:
        workshop_path = self.settings_service.resolve_game_paths().workshop_path
        if not workshop_path:
            return None
        workshop_root = Path(workshop_path)
        if not workshop_root.is_dir():
            return None
        return {
            item["workshop_id"]: {
                "subscribed": (
                    workshop_root
                    / item["workshop_id"]
                    / item["pack_name"]
                ).is_file(),
                "title": item["title"],
            }
            for item in GAME_DATA_FEATURE_WORKSHOP_ITEMS.values()
        }

    def _check_for_updates(self, manual: bool = True) -> dict[str, Any]:
        result = self.update_service.check(manual=bool(manual))
        language = str(self.settings_service.get().get("language") or DEFAULT_LANGUAGE)
        local_release = next(
            (
                release
                for release in get_all_changelogs(language)
                if release["version"] == result.get("version")
            ),
            None,
        )
        if local_release:
            result["entries"] = local_release["entries"]
        return result

    def _download_update(self, version: str = "") -> dict[str, Any]:
        return self.update_service.download(version)

    def _install_update(self, version: str = "") -> dict[str, Any]:
        return self.update_service.install_and_restart(version)

    def _ignore_update(self, version: str) -> dict[str, Any]:
        return self.update_service.ignore(version)

    def _get_changelog(self) -> dict[str, Any]:
        language = str(self.settings_service.get().get("language") or DEFAULT_LANGUAGE)
        return {"items": get_all_changelogs(language), "current_version": APP_VERSION}

    def _acknowledge_changelog(self) -> dict[str, str]:
        self.settings_service.save({"last_seen_app_version": APP_VERSION})
        return {"last_seen_app_version": APP_VERSION}

    @_changes_game_context
    def _detect_paths(self, game_id: str = "") -> dict[str, Any]:
        result = self.settings_service.detect_and_save(str(game_id or ""))
        self._sync_save_games()
        result["settings"] = self.settings_service.get_public()
        raw_paths = result.get("paths")
        if isinstance(raw_paths, dict):
            paths = GamePaths(
                game_id=str(raw_paths.get("game_id") or self._active_game().id),
                game_path=str(raw_paths.get("game_path") or ""),
                data_path=str(raw_paths.get("data_path") or ""),
                workshop_path=str(raw_paths.get("workshop_path") or ""),
                steam_root=str(raw_paths.get("steam_root") or ""),
                steam_library=str(raw_paths.get("steam_library") or ""),
                detected_by=str(raw_paths.get("detected_by") or ""),
            )
        else:
            paths = self.settings_service.resolve_game_paths()
            result["paths"] = paths.to_dict()
        result["path_health"] = self._path_health(paths)
        self._assets.clear()
        self._asset_aliases.clear()
        self._invalidate_game_executable_cache()
        self._sync_runtime_services(self.detect_game_running(), force=True)
        return result

    @_changes_game_context
    def _save_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        self.settings_service.save(changes)
        self._sync_save_games()
        settings = self.settings_service.get_public()
        paths = self.settings_service.resolve_game_paths()
        self._assets.clear()
        self._asset_aliases.clear()
        self._invalidate_game_executable_cache()
        running = self.detect_game_running()
        if (
            paths.game_definition.supports_game_data_modification
            and not running
            and any(option in changes for option in (
                "custom_battle_all_units_as_lords", "enable_script_logging", "skip_intro_movies",
                "enable_exception_probe",
            ))
        ):
            remove_disabled_runtime_options(self.data_dir / "runtime", paths.data_path, settings)
        self._sync_runtime_services(running, force=True)
        return {
            "settings": settings,
            "paths": paths.to_dict(),
            "path_health": self._path_health(paths),
        }

    @_requires_idle_game
    def _set_multiplayer_mode(self, enabled: bool) -> dict[str, Any]:
        self.settings_service.save({"multiplayer_mode": bool(enabled)})
        return {"settings": self.settings_service.get_public()}

    def _set_search_highlight_mode(self, enabled: bool, list_name: str = "") -> dict[str, Any]:
        mode = bool(enabled)
        if list_name in {"active", "inactive"}:
            self.settings_service.save({f"{list_name}_search_highlight_mode": mode})
        else:
            # Keep older clients functional while migrating their shared
            # preference to both independently controlled list settings.
            self.settings_service.save(
                {
                    "search_highlight_mode": mode,
                    "active_search_highlight_mode": mode,
                    "inactive_search_highlight_mode": mode,
                }
            )
        return {"settings": self.settings_service.get_public()}

    def _save_game_data_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        self._require_game_capability("supports_game_data_modification", "Game data modification")
        filtered = self._game_data_setting_changes(changes)
        self.settings_service.save(filtered)
        return {"settings": self.settings_service.get_public()}

    def _save_compatibility_patch_settings(
        self,
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_game_capability(
            "supports_game_data_modification",
            "Compatibility patch",
        )
        if not isinstance(changes, dict):
            raise ValueError("兼容补丁设置必须是对象")
        def coerce(value: Any) -> bool:
            if isinstance(value, str):
                return value.strip().casefold() in {"1", "true", "yes", "on"}
            return bool(value)

        filtered = {
            key: coerce(changes[key])
            for key in (
                "dynamic_ror_compatibility_patch_enabled",
                "variant_selector_compatibility_patch_enabled",
                "tier5_compatibility_patch_enabled",
                "tower_compatibility_patch_enabled",
                "voice_compatibility_patch_enabled",
            )
            if key in changes
        }
        if filtered.get("tier5_compatibility_patch_enabled"):
            filtered["tier5_compatibility_patch_enabled"] = tier5_feature_status(
                self._assets, self._current_enabled_mod_ids(),
            )["available"]
        if filtered.get("voice_compatibility_patch_enabled"):
            filtered["voice_compatibility_patch_enabled"] = self._get_voice_feature_status()["subscribed"]
        if filtered.get("tower_compatibility_patch_enabled"):
            filtered["tower_compatibility_patch_enabled"] = self._tower_compatibility_available()
        self.settings_service.save(filtered)
        return {"settings": self.settings_service.get_public()}

    def _current_enabled_mod_ids(self) -> list[str]:
        game_id = self._active_game().id
        current_playset = self.state_repository.get_current_playset(game_id)
        raw_ids = list(current_playset.get("mod_ids") or [])
        return self._canonicalize_mod_ids(raw_ids)

    def _tower_compatibility_available(self) -> bool:
        tower_pack = "wyccc_roguelike_tower.pack"
        tower_names = ("standalone roguelike sts mode", "独立肉鸽爬塔模式")
        for mod_id in self._current_enabled_mod_ids():
            asset = self._assets.get(mod_id)
            if asset is None:
                continue
            if str(asset.pack_name or "").casefold() == tower_pack:
                return True
            if str(asset.workshop_id or "") == "3825304740":
                return True
            names = f"{asset.effective_name} {asset.display_name}".casefold()
            if any(name in names for name in tower_names):
                return True
        return False

    def _unit_data_source_ids(self) -> list[str]:
        """Enabled mods excluding Wyccc's internal runtime/feature Packs so the
        unit table and its stats never include the game-data patch itself."""
        excluded: set[str] = set()
        if self._active_game().id == "warhammer3":
            excluded.update(INTERNAL_FEATURE_PACK_NAMES)
        result: list[str] = []
        for mod_id in self._current_enabled_mod_ids():
            asset = self._assets.get(mod_id)
            if asset is None:
                continue
            if Path(asset.path).name.casefold() in excluded:
                continue
            if asset.pack_name.casefold() == UNIT_DATA_PATCH_NAME.casefold() and asset.is_launcher_runtime_pack:
                continue
            result.append(mod_id)
        return result

    def _get_unit_data_list(self, encyclopedia_token: str = "", unit_key: str = "") -> dict[str, Any]:
        self._require_game_capability(
            "supports_unit_data_modification",
            "Unit data modification",
        )
        paths = self.settings_service.resolve_game_paths()
        if not paths.data_path:
            raise ValueError("尚未设置游戏数据目录")
        active_ids = self._unit_data_source_ids()
        edits = load_unit_data_edits(self.data_dir / "runtime", paths.game_id)
        if encyclopedia_token and paths.game_id == "warhammer3":
            with self._context_lock:
                cached = self._encyclopedia_editors.get(str(encyclopedia_token))
                if (cached and cached["revision"] == self._game_context_revision
                        and cached["edits"] == edits
                        and cached["fingerprint"] == catalogue_fingerprint(
                            paths.data_path, self._assets, active_ids, self.interface_language())):
                    return self._unit_editor_response(cached["data"], edits, unit_key)
        snapshot = collect_game_data_source_snapshot(
            paths.data_path,
            self._assets,
            active_ids,
            game_id=paths.game_id,
        )
        mod_loc_files = [
            Path(self._assets[mod_id].path)
            for mod_id in active_ids
            if mod_id in self._assets
            and Path(self._assets[mod_id].path).is_file()
        ]
        name_map, culture_map = collect_unit_name_map(
            paths.data_path,
            mod_loc_files,
            self.interface_language(),
        )
        result = build_unit_table_snapshot(
            snapshot.sources,
            edits,
            name_map=name_map,
            culture_map=culture_map,
            source_names=[
                _display_source_name(source) for source in snapshot.sources
            ],
            game_id=self._active_game().id,
        )
        result["source_count"] = len(snapshot.entries)
        result["source_pack_names"] = [
            entry.spec.path.name for entry in snapshot.entries
        ]
        return self._unit_editor_response(result, edits, unit_key)

    @staticmethod
    def _unit_editor_response(data, edits, unit_key):
        if not unit_key:
            return {**data, "saved_edits": edits, "partial": False}
        return {**data, "units": [row for row in data["units"] if row["key"] == unit_key],
                "saved_edits": edits, "partial": True}

    def _get_unit_encyclopedia(self) -> dict[str, Any]:
        with self._context_lock:
            paths = self.settings_service.resolve_game_paths()
            if paths.game_id != "warhammer3":
                raise ValueError("Unit encyclopedia is available for Warhammer III")
            if not paths.data_path:
                raise ValueError("尚未设置游戏数据目录")
            revision = self._game_context_revision
            active_ids = self._unit_data_source_ids()
            mods = dict(self._assets)
            language = self.interface_language()
            edits = load_unit_data_edits(self.data_dir / "runtime", paths.game_id)
            fingerprint = catalogue_fingerprint(paths.data_path, mods, active_ids, language)
        result, assets = load_catalogue(paths.data_path, mods, active_ids, edits, language)
        editor = result.pop("_editor_data", None)
        with self._context_lock:
            if revision != self._game_context_revision or active_ids != self._unit_data_source_ids():
                raise ValueError("The MOD list changed; refresh the unit encyclopedia")
            token = uuid.uuid4().hex
            self._encyclopedia_views[token] = assets
            if editor is not None:
                self._encyclopedia_editors[token] = {
                    "revision": revision, "fingerprint": fingerprint, "edits": edits,
                    "data": {**editor, "source_count": result["source_count"],
                             "source_pack_names": result["source_pack_names"]},
                }
            while len(self._encyclopedia_views) > 2:
                expired = next(iter(self._encyclopedia_views))
                del self._encyclopedia_views[expired]
                self._encyclopedia_editors.pop(expired, None)
        return {**result, "token": token}

    def _get_unit_encyclopedia_images(self, token: str, names: list[str]) -> dict[str, str]:
        with self._context_lock:
            assets = self._encyclopedia_views.get(str(token))
        if assets is None:
            raise ValueError("The unit encyclopedia has expired; refresh it")
        return assets.read(names)

    @_requires_idle_game
    def _save_unit_data_edits(self, edits: dict[str, Any]) -> dict[str, Any]:
        self._require_game_capability(
            "supports_unit_data_modification",
            "Unit data modification",
        )
        if not isinstance(edits, dict):
            raise ValueError("单位数据修改必须是对象")
        paths = self.settings_service.resolve_game_paths()
        active_ids = self._unit_data_source_ids()
        settings = self.settings_service.get()
        saved = save_unit_data_edits(
            self.data_dir / "runtime",
            edits,
            self._active_game().id,
        )
        patch = ensure_unit_data_patch(
            output_dir=self.data_dir / "runtime",
            data_path=paths.data_path,
            assets=self._assets,
            active_ids=active_ids,
            playset_id=self.state_repository.get_current_playset_id(
                self._active_game().id
            ),
            settings=settings,
            game_id=self._active_game().id,
        )
        return {**saved, "patch": patch}

    @staticmethod
    def _game_data_setting_changes(changes: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(changes, dict):
            raise ValueError("游戏数据设置必须是对象")
        return {key: value for key, value in changes.items() if key in GAME_DATA_SETTING_KEYS}

    def _resolve_game_data_subscription_state(
        self,
        settings: dict[str, Any],
    ) -> dict[str, bool]:
        feature_status = self._get_game_data_feature_status()
        warning = str(feature_status.get("warning") or "")
        requested = game_data_settings_requested(settings)
        known = bool(feature_status.get("known"))
        if known:
            subscription_state = {
                str(item.get("workshop_id") or ""): bool(item.get("subscribed"))
                for item in feature_status.get("items", {}).values()
                if str(item.get("workshop_id") or "")
            }
            if warning:
                logger.warning(
                    "Game data patch status=subscription_error source=%s requested=%s detail=%s",
                    feature_status.get("source") or "memory",
                    str(requested).lower(),
                    warning,
                )
            return subscription_state

        manifest_state = load_manifest_subscription_state(self.data_dir / "runtime")
        if manifest_state is not None:
            logger.warning(
                "Game data patch status=subscription_error source=manifest requested=%s detail=%s",
                str(requested).lower(),
                warning or "subscription state unavailable",
            )
            return manifest_state
        if requested:
            logger.error(
                "Game data patch status=subscription_error source=unavailable requested=true detail=%s",
                warning or "subscription state unavailable",
            )
            raise ValueError("无法确认游戏数据功能的 Workshop 订阅状态，已取消启动")
        logger.warning(
            "Game data patch status=subscription_error source=unavailable requested=false action=zero_modification detail=%s",
            warning or "subscription state unavailable",
        )
        return {}

    def _select_directory(self, kind: str) -> dict[str, str]:
        if kind not in {"game", "workshop"}:
            raise ValueError("不支持的目录类型")
        try:
            import tkinter
            from tkinter import filedialog

            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            title = (
                f"选择 {self._active_game().title} 游戏目录"
                if kind == "game"
                else "选择 Workshop 目录"
            )
            selected = filedialog.askdirectory(title=title)
            root.destroy()
            return {"path": str(selected or "")}
        except Exception as exc:
            raise ValueError(f"无法打开目录选择器：{exc}") from exc

    def _select_rpfm_executable(self) -> dict[str, str]:
        try:
            import tkinter
            from tkinter import filedialog

            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askopenfilename(
                title="选择 RPFM 可执行文件",
                filetypes=(
                    ("RPFM", "rpfm_ui.exe rpfm_cli.exe"),
                    ("可执行文件", "*.exe"),
                    ("所有文件", "*.*"),
                ),
            )
            root.destroy()
            return {"path": str(selected or "")}
        except Exception as exc:
            raise ValueError(f"无法打开 RPFM 文件选择器：{exc}") from exc

    def _select_mod_profile(self) -> dict[str, str]:
        self._require_game_capability(
            "supports_official_profile_import",
            "Official launcher profile import",
        )
        try:
            import tkinter
            from tkinter import filedialog

            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askopenfilename(
                title="选择官方 MOD 启动器配置",
                initialdir=str(existing_profile_directory()),
                filetypes=(
                    ("Total War MOD 配置", "*.twmods"),
                    ("所有文件", "*.*"),
                ),
            )
            root.destroy()
            return {"path": str(selected or "")}
        except Exception as exc:
            raise ValueError(f"无法打开官方配置选择器：{exc}") from exc

    def _refresh_workshop_metadata(
        self, workshop_ids: list[str] | None = None, game_id: str = "", only_stale: bool = False
    ) -> dict[str, Any]:
        with self._context_lock:
            revision = self._game_context_revision
            settings = self.settings_service.get()
            definition = self._active_game()
        discarded = {"discarded": True, "game_id": definition.id, "context_revision": revision}
        if game_id and game_id != definition.id:
            return discarded
        if workshop_ids is None:
            snapshot = self._scan_mods(False)
            if snapshot.get("discarded"):
                return snapshot
        elif not isinstance(workshop_ids, list):
            raise ValueError("Workshop IDs must be a list")
        with self._context_lock:
            if revision != self._game_context_revision:
                return discarded
            installed = {asset.workshop_id for asset in self._assets.values() if asset.workshop_id.isdigit()}
        ids = sorted(installed) if workshop_ids is None else list(
            dict.fromkeys(str(value) for value in workshop_ids if str(value) in installed)
        )
        # Network waits must not own the local scan lock. Serialize cache writers separately.
        with self._workshop_refresh_lock:
            with self._context_lock:
                if revision != self._game_context_revision:
                    return discarded
            warning = ""
            if only_stale:
                ids = self.workshop_service.pending_refresh_ids(
                    ids, str(settings.get("language") or DEFAULT_LANGUAGE), app_id=int(definition.app_id)
                )
            if ids:
                started = time.monotonic()
                try:
                    self.workshop_service.refresh(
                        ids, str(settings.get("language") or DEFAULT_LANGUAGE), app_id=int(definition.app_id),
                        steamworks_first=workshop_ids is not None or only_stale,
                    )
                    warning = self.workshop_service.last_refresh_warning
                except Exception as exc:
                    warning = f"工坊在线信息刷新失败：{exc}"
                logger.info("Workshop metadata refresh game=%s requested=%s incremental=%s elapsed=%.3fs",
                    definition.id, len(ids), workshop_ids is not None, time.monotonic() - started)
            with self._context_lock:
                if revision != self._game_context_revision:
                    return discarded
            result = self._scan_mods(False)
            if result.get("context_revision") != revision:
                return discarded
            if warning and not result.get("discarded"):
                result["warnings"].append({"code": "workshop_dependency_refresh", "severity": "warning",
                    "message": warning, "ignorable": True})
            return result

    def _scan_mods(self, refresh_workshop: bool = False) -> dict[str, Any]:
        if refresh_workshop:
            return self._refresh_workshop_metadata()
        with self._context_lock:
            context_revision = self._game_context_revision
            settings = self.settings_service.get()
            paths = self.settings_service.resolve_game_paths()
        game_id = paths.game_id
        discarded = {"discarded": True, "game_id": game_id, "context_revision": context_revision}
        # Queue the new game's scan instead of rejecting it while the previous
        # game's request finishes. Obsolete queued requests do no work.
        with self._scan_lock:
            with self._context_lock:
                if context_revision != self._game_context_revision:
                    return discarded
                scan_revision = self._mod_revision_value()
                current_playset = self.state_repository.get_current_playset(game_id)
                hidden_mod_ids = self.state_repository.get_playset_hidden_mod_ids(
                    current_playset["id"], game_id
                )
                health = self._path_health(paths)
                if not health["game_ready"]:
                    raise ValueError("游戏目录无效，请先在设置中自动检测或手动指定")
            scan_result = self.scanner.scan(paths, settings, bool(refresh_workshop))
            with self._context_lock:
                if context_revision != self._game_context_revision:
                    return discarded
                user_data = self.state_repository.list_user_mod_data()
                self._internal_feature_mod_ids = {
                    mod_id
                    for mod_id, custom in user_data.items()
                    if game_id == "warhammer3"
                    and str(custom.get("published_workshop_id") or "") in INTERNAL_FEATURE_WORKSHOP_IDS
                }
                legacy_owned_candidates: list[tuple[ModAsset, dict[str, Any]]] = []
                for mod in scan_result.mods:
                    custom = user_data.get(mod.id, {})
                    if not custom:
                        custom = next(
                            (user_data[alias] for alias in mod.alternate_ids if alias in user_data),
                            {},
                        )
                    has_update_warning = any(
                        str(warning.get("code") or "") == "workshop_update_available"
                        for warning in mod.warnings
                        if isinstance(warning, dict)
                    )
                    if (
                        has_update_warning
                        and not str(custom.get("published_workshop_id") or "").strip()
                        and SOURCE_DATA in (mod.sources or [mod.source])
                        and mod.workshop_id.isdigit()
                        and str(mod.creator_id or "").isdigit()
                    ):
                        legacy_owned_candidates.append((mod, custom))
                if legacy_owned_candidates:
                    try:
                        current_user = get_current_user(
                            app_id=int(self._active_game().app_id)
                        )
                    except SteamworksBridgeError:
                        current_user = {}
                    current_steam_id = str(current_user.get("steam_id") or "").strip()
                    if current_steam_id.isdigit():
                        for mod, custom in legacy_owned_candidates:
                            if str(mod.creator_id).strip() != current_steam_id:
                                continue
                            published_workshop_id = self.state_repository.set_published_workshop_id(
                                mod.id,
                                mod.workshop_id,
                            )
                            user_data[mod.id] = {
                                **custom,
                                "published_workshop_id": published_workshop_id,
                            }
                published_assets: list[ModAsset] = []
                for mod in scan_result.mods:
                    custom = user_data.get(mod.id, {})
                    if not custom:
                        custom = next(
                            (user_data[alias] for alias in mod.alternate_ids if alias in user_data),
                            {},
                        )
                    mod.alias = str(custom.get("alias") or "")
                    mod.notes = str(custom.get("notes") or "")
                    raw_types = custom.get("mod_types")
                    mod.mod_types = list(raw_types) if isinstance(raw_types, list) else [
                        str(custom.get("mod_type") or "unknown")
                    ]
                    mod.mod_type = mod.mod_types[0] if mod.mod_types else "unknown"
                    if not mod.workshop_id and str(custom.get("published_workshop_id") or "").isdigit():
                        mod.workshop_id = str(custom["published_workshop_id"])
                        mod.workshop_url = (
                            "https://steamcommunity.com/sharedfiles/filedetails/"
                            f"?id={mod.workshop_id}"
                        )
                        published_assets.append(mod)
                    published_workshop_id = str(custom.get("published_workshop_id") or "").strip()
                    if (
                        published_workshop_id
                        and SOURCE_DATA in (mod.sources or [mod.source])
                    ):
                        mod.warnings = [
                            warning
                            for warning in mod.warnings
                            if str(warning.get("code") or "") != "workshop_update_available"
                        ]
                    mod.hidden = bool(
                        is_internal_feature_mod(mod, game_id)
                        or hidden_mod_ids.intersection([mod.id, *mod.alternate_ids])
                    )
                    raw_ignored_warning_codes = custom.get("ignored_warning_codes")
                    mod.ignored_warning_codes = (
                        list(raw_ignored_warning_codes)
                        if isinstance(raw_ignored_warning_codes, list)
                        else []
                    )
                    mod.voice_units_table_compatibility = bool(
                        custom.get("voice_units_table_compatibility", False)
                    )
                if published_assets:
                    # These links are restored after the scanner reads Workshop metadata.
                    # Restore ownership from the same cache, including after an online refresh.
                    published_metadata = self.workshop_service.get_many(
                        list(dict.fromkeys(mod.workshop_id for mod in published_assets)),
                        str(settings.get("language") or DEFAULT_LANGUAGE),
                        app_id=int(paths.game_definition.app_id),
                    )
                    for mod in published_assets:
                        mod.creator_id = str(
                            published_metadata.get(mod.workshop_id, {}).get("creator_id") or ""
                        )
                self._assets = {mod.id: mod for mod in scan_result.mods}
                self._asset_aliases = {
                    alias: mod.id
                    for mod in scan_result.mods
                    for alias in mod.alternate_ids
                }
                self._thumbnail_cache = {
                    mod_id: cached
                    for mod_id, cached in self._thumbnail_cache.items()
                    if mod_id in self._assets
                }

                current_playset = self.state_repository.get_current_playset(game_id)
                original_order = list(current_playset["mod_ids"])
                if not self.state_repository.are_playsets_initialized(game_id):
                    original_order = self.load_order.import_disk_order(
                        paths.game_path,
                        scan_result.mods,
                        self.state_repository.get_active_order_filename(),
                    )
                    self.state_repository.update_current_playset(original_order, game_id)
                    self.state_repository.mark_playsets_initialized(game_id)
                stored_order = self._canonicalize_mod_ids(original_order)
                if stored_order != original_order:
                    self.state_repository.update_current_playset(stored_order, game_id)
                present_order = [mod_id for mod_id in stored_order if mod_id in self._assets]
                missing_order = [mod_id for mod_id in stored_order if mod_id not in self._assets]
                self._refresh_missing_dependency_warnings(present_order)
                target = self._active_order_path(paths.game_path)
                self._last_order_token = file_token(target)
                payload = scan_result.to_dict()
                payload.update(
                    {
                        "game_id": game_id,
                        "context_revision": context_revision,
                        "enabled_order": present_order,
                        "missing_enabled_ids": missing_order,
                        "order_token": self._last_order_token,
                        "playsets": self.state_repository.list_playsets(game_id),
                        "current_playset": self.state_repository.get_current_playset(game_id),
                        "mod_folders": self._mod_folders_payload(
                            game_id, self.state_repository.get_current_playset_id(game_id)
                        ),
                        "mod_folder_layouts": self.state_repository.get_mod_folder_layouts(game_id),
                        # A filesystem event arriving during this scan must remain
                        # visible to the frontend so it schedules one follow-up scan.
                        "mod_revision": scan_revision,
                        "unit_data_feature": self._unit_data_feature_status(paths),
                        "variant_selector_feature": self._variant_selector_feature_status(paths),
                        "voice_feature": self._voice_feature_status(paths),
                    }
                )
                return payload

    def _save_mod_user_data(self, mod_id: str, alias: str = "", notes: str = "") -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        saved = self.state_repository.save_user_mod_data(asset.id, alias, notes)
        asset.alias = saved["alias"]
        asset.notes = saved["notes"]
        return asset.to_dict()

    def _generate_mod_user_data(self, mod_id: str) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        generated = generate_mod_user_data(asset, self.settings_service.get())
        return self._save_mod_user_data(asset.id, generated["alias"], generated["notes"])

    def _list_mod_types(self) -> list[dict[str, Any]]:
        return self.state_repository.list_mod_types()

    def _recognize_mod_types(self, mod_id: str) -> dict[str, Any]:
        with self._context_lock:
            asset = replace(self._require_asset(mod_id))
            revision = self._game_context_revision
            settings = self.settings_service.get()
            app_id = int(self._active_game().app_id)
        validate_ai_settings(settings)
        if asset.workshop_id:
            # Fetch the description directly; the service retains cached copy
            # when Steam is unavailable. No dependency or author refresh needed.
            with self._workshop_refresh_lock:
                item = self.workshop_service.refresh_localized(
                    [asset.workshop_id],
                    str(settings.get("language") or DEFAULT_LANGUAGE),
                    app_id=app_id,
                ).get(asset.workshop_id, {})
            asset.display_name = str(item.get("title") or asset.display_name)
            asset.description = str(item.get("description") or asset.description)
            if not asset.description.strip():
                raise ValueError("无法读取该 MOD 的描述，请刷新工坊信息后重试")
        selected = recognize_mod_types(asset, settings, self.state_repository.list_mod_types())
        with self._context_lock:
            if revision != self._game_context_revision:
                raise ValueError("游戏已切换，未应用 AI 识别结果")
            return self._set_mod_types(asset.id, selected)

    def _start_mod_ai_analysis(self, mod_ids: list[str]) -> dict[str, Any]:
        if not isinstance(mod_ids, list) or any(not isinstance(value, str) for value in mod_ids):
            raise ValueError("aiAnalysis.invalidSelection")
        with self._context_lock:
            canonical_ids = self._canonicalize_mod_ids(mod_ids)
            assets = [self._require_asset(value) for value in dict.fromkeys(canonical_ids)]
            game = self._active_game()
            return self.mod_ai_analysis.start(assets, self.settings_service.get(), game.id, int(game.app_id))

    def _reorder_mod_types(self, type_ids: list[str]) -> dict[str, Any]:
        return {"items": self.state_repository.reorder_mod_types(type_ids)}

    def _create_mod_type(self, name: str) -> dict[str, Any]:
        created = self.state_repository.create_mod_type(name)
        return {"item": created, "items": self.state_repository.list_mod_types()}

    def _update_mod_type(self, type_id: str, name: str) -> dict[str, Any]:
        updated = self.state_repository.update_mod_type(type_id, name)
        return {"item": updated, "items": self.state_repository.list_mod_types()}

    def _delete_mod_type(self, type_id: str) -> dict[str, Any]:
        self.state_repository.delete_mod_type(type_id)
        for asset in self._assets.values():
            asset.mod_types = [item for item in asset.mod_types if item != type_id] or ["unknown"]
            asset.mod_type = asset.mod_types[0]
        return {"items": self.state_repository.list_mod_types()}

    def _set_mod_type(self, mod_id: str, type_id: str) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        asset.mod_type = self.state_repository.set_mod_type(asset.id, type_id)
        asset.mod_types = [asset.mod_type]
        return asset.to_dict()

    def _set_mod_types(self, mod_id: str, type_ids: list[str]) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        asset.mod_types = self.state_repository.set_mod_types(asset.id, type_ids)
        asset.mod_type = asset.mod_types[0]
        return asset.to_dict()

    def _set_mod_hidden(self, mod_id: str, hidden: bool) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        game_id = self._active_game().id
        managed = is_internal_feature_mod(asset, game_id)
        effective_hidden = bool(hidden) or managed
        playset_id = self.state_repository.get_current_playset_id(game_id)
        asset.hidden = self.state_repository.set_playset_mod_hidden(
            playset_id,
            asset.id,
            effective_hidden,
            game_id,
        )
        if not effective_hidden:
            for alternate_id in asset.alternate_ids:
                self.state_repository.set_playset_mod_hidden(playset_id, alternate_id, False, game_id)
        return asset.to_dict()

    def _set_mod_warning_ignored(
        self,
        mod_id: str,
        warning_code: str,
        ignored: bool,
    ) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        asset.ignored_warning_codes = self.state_repository.set_mod_warning_ignored(
            asset.id,
            warning_code,
            bool(ignored),
        )
        return asset.to_dict()

    def _set_voice_units_table_compatibility(
        self,
        mod_id: str,
        enabled: bool,
    ) -> dict[str, Any]:
        self._require_game_capability(
            "supports_game_data_modification",
            "Voice/unit table compatibility",
        )
        asset = self._require_asset(mod_id)
        asset.voice_units_table_compatibility = (
            self.state_repository.set_voice_units_table_compatibility(
                asset.id,
                bool(enabled),
            )
        )
        return asset.to_dict()

    def _preview_load_order(self, ordered_mod_ids: list[str]) -> dict[str, Any]:
        paths = self.settings_service.resolve_game_paths()
        if not paths.game_definition.uses_mod_list:
            return self._directory_mod_plan(ordered_mod_ids)
        path_map = self.launch_path_aliases.prepare(
            paths.game_path,
            paths.workshop_path,
        )
        ordered_mod_ids = self._canonicalize_mod_ids(ordered_mod_ids)
        plan = self.load_order.build_plan(
            paths.game_path,
            paths.data_path,
            self._assets,
            ordered_mod_ids,
            path_mapper=path_map.map_path,
        )
        return plan.to_dict()

    def _save_load_order(
        self,
        ordered_mod_ids: list[str],
        expected_token: str = "",
    ) -> dict[str, Any]:
        with self._order_lock, self._context_lock:
            return self._save_load_order_locked(ordered_mod_ids, expected_token)

    def _save_load_order_locked(
        self,
        ordered_mod_ids: list[str],
        expected_token: str = "",
    ) -> dict[str, Any]:
        paths = self.settings_service.resolve_game_paths()
        ordered_mod_ids = [
            mod_id for mod_id in self._canonicalize_mod_ids(ordered_mod_ids)
            if not parse_pending_workshop_mod_id(mod_id)
        ]
        if not paths.game_definition.uses_mod_list:
            plan = self._directory_mod_plan(ordered_mod_ids)
            game_id = paths.game_id
            current_playset = self.state_repository.get_current_playset(game_id)
            current_ids = self._canonicalize_mod_ids(current_playset["mod_ids"])
            missing_ids = {mod_id for mod_id in current_ids if mod_id not in self._assets}
            active_queue = list(plan["ordered_mod_ids"])
            playset_order: list[str] = []
            for mod_id in current_ids:
                if mod_id in missing_ids:
                    playset_order.append(mod_id)
                elif active_queue:
                    playset_order.append(active_queue.pop(0))
            playset_order.extend(active_queue)
            self.state_repository.update_current_playset(
                list(dict.fromkeys(playset_order)),
                game_id,
            )
            self._refresh_missing_dependency_warnings(plan["ordered_mod_ids"])
            self._last_order_token = f"managed:{game_id}"
            return {
                "plan": plan,
                "backup": None,
                "order_token": self._last_order_token,
            }
        path_map = self.launch_path_aliases.prepare(
            paths.game_path,
            paths.workshop_path,
        )
        game_id = paths.game_id
        plan = self.load_order.build_plan(
            paths.game_path,
            paths.data_path,
            self._assets,
            ordered_mod_ids,
            path_mapper=path_map.map_path,
        )
        comparison_path = self._active_order_path(paths.game_path)
        previous_order = self.load_order.import_order_file(
            comparison_path,
            list(self._assets.values()),
        )
        written_plan, backup_path, token = self.load_order.write_plan(
            plan,
            expected_token or self._last_order_token,
            comparison_path,
            encoding=paths.game_definition.mod_list_encoding,
        )
        current_playset = self.state_repository.get_current_playset(game_id)
        current_ids = self._canonicalize_mod_ids(current_playset["mod_ids"])
        missing_ids = {
            mod_id
            for mod_id in current_ids
            if mod_id not in self._assets
        }
        active_queue = list(written_plan.ordered_mod_ids)
        playset_order: list[str] = []
        for mod_id in current_ids:
            if mod_id in missing_ids:
                playset_order.append(mod_id)
            elif active_queue:
                playset_order.append(active_queue.pop(0))
        playset_order.extend(active_queue)
        self.state_repository.update_current_playset(
            list(dict.fromkeys(playset_order)), game_id
        )
        self._refresh_missing_dependency_warnings(written_plan.ordered_mod_ids)
        self.state_repository.set_active_order_filename(Path(written_plan.target_path).name)
        backup = None
        if backup_path:
            backup = self.state_repository.add_backup(
                backup_path,
                previous_order,
            )
        self._last_order_token = token
        return {
            "plan": written_plan.to_dict(),
            "backup": backup,
            "order_token": token,
        }

    def _directory_mod_plan(self, ordered_mod_ids: list[str]) -> dict[str, Any]:
        normalized_ids = self._canonicalize_mod_ids(ordered_mod_ids)
        selected: list[ModAsset] = []
        missing_ids: list[str] = []
        for mod_id in normalized_ids:
            asset = self._assets.get(mod_id)
            if not asset or not Path(asset.path).is_dir():
                missing_ids.append(mod_id)
            else:
                selected.append(asset)
        if missing_ids:
            raise ValueError(f"以下启用项已不存在：{', '.join(missing_ids[:5])}")
        return {
            "ordered_mod_ids": [asset.id for asset in selected],
            "working_directories": [asset.path for asset in selected],
            "pack_names": [asset.pack_name for asset in selected],
            "content": "",
            "target_path": "",
            "activation": "external_launcher",
        }

    @_requires_idle_game
    def _launch_game(
        self,
        ordered_mod_ids: list[str],
        expected_token: str = "",
        save_name: str = "",
    ) -> dict[str, Any]:
        self.diagnostics.require_idle()
        before = self.diagnostics.before_launch()
        if not self._game_data_patch_lock.acquire(blocking=False):
            raise ValueError("游戏数据补丁正在生成，暂时无法启动游戏")
        try:
            result = self._launch_game_when_patch_idle(
                ordered_mod_ids,
                expected_token,
                save_name,
            )
            try:
                self.launch_history.remember(result, before)
            except Exception:
                logger.exception("Unable to persist launch history")
            try:
                self.diagnostics.remember_launch(result, before)
            except (OSError, ValueError, KeyError):
                logger.exception("Unable to persist launch diagnostics")
            return result
        finally:
            self._game_data_patch_lock.release()

    def _launch_game_when_patch_idle(
        self,
        ordered_mod_ids: list[str],
        expected_token: str,
        save_name: str,
    ) -> dict[str, Any]:
        with self._order_lock:
            if save_name and not self._active_game().supports_save_games:
                raise ValueError("当前游戏不支持从管理器直接载入存档")
            selected_save = self.save_games.require(save_name) if save_name else None
            paths = self.settings_service.resolve_game_paths()
            restored_names: set[str] = set()
            if paths.game_definition.uses_mod_list and paths.game_path and paths.data_path:
                restored_names = restore_launcher_packs(paths.data_path)
            saved = self._save_load_order_locked(ordered_mod_ids, expected_token)
            saved["mod_snapshot"] = [
                {"id": asset.id, "pack_name": asset.pack_name, "effective_name": asset.effective_name,
                 "source": asset.source, "workshop_id": asset.workshop_id}
                for mod_id in saved["plan"]["ordered_mod_ids"]
                if (asset := self._assets.get(mod_id)) is not None
            ]
            saved["launch_playset_name"] = self.state_repository.get_current_playset(self._active_game().id)["name"]
            path_map = self.launch_path_aliases.prepare(
                paths.game_path,
                paths.workshop_path,
            )
            settings = self.settings_service.get()
            if settings.get("multiplayer_mode") and paths.game_definition.uses_mod_list:
                excluded_names = suspend_launcher_packs(
                    paths.data_path, paths.game_id, self._assets.values(), restored_names,
                )
                selected_ids = [
                    mod_id for mod_id in saved["plan"]["ordered_mod_ids"]
                    if self._assets[mod_id].pack_name.casefold() not in excluded_names
                ]
                plan = self.load_order.build_plan(
                    paths.game_path, paths.data_path, self._assets, selected_ids,
                    target_name="wyccc_launch_mods.txt", path_mapper=path_map.map_path,
                )
                self.load_order._atomic_write(
                    Path(plan.target_path), plan.content, encoding=paths.game_definition.mod_list_encoding,
                )
                saved["plan"] = plan.to_dict()
                saved["mod_snapshot"] = [mod for mod in saved["mod_snapshot"] if mod["id"] in selected_ids]
                result = self._launch_game_without_runtime_packs(paths, saved, selected_save)
                result["multiplayer_mode"] = True
                for key in (
                    "unit_data_patch", "game_data_patch", "dynamic_ror_compatibility_patch",
                    "variant_selector_compatibility_patch", "tier5_compatibility_patch",
                    "voice_compatibility_patch", "runtime_options",
                ):
                    result[key] = {"status": "disabled_multiplayer", "path": "", "entry_count": 0, "options": []}
                return result
            if not paths.game_definition.supports_unit_data_modification:
                return self._launch_game_without_runtime_packs(
                    paths,
                    saved,
                    selected_save,
                )
            if not paths.game_definition.supports_game_data_modification:
                return self._launch_game_with_unit_data_patch(
                    paths,
                    saved,
                    selected_save,
                    settings,
                    path_map,
                )
            subscription_state = self._resolve_game_data_subscription_state(settings)
            game_data_settings = dict(settings)
            if not self._tower_compatibility_available():
                game_data_settings["tower_compatibility_patch_enabled"] = False
            try:
                unit_data_patch = ensure_unit_data_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=settings,
                    game_id=paths.game_id,
                )
            except Exception:
                logger.exception("Unit data patch status=generation_failed")
                raise
            logger.info(
                "Unit data patch status=%s fingerprint=%s entries=%s stats=%s",
                unit_data_patch["status"],
                str(unit_data_patch.get("fingerprint") or "")[:12],
                unit_data_patch.get("entry_count", 0),
                unit_data_patch.get("stats", {}),
            )
            data_root = Path(paths.data_path).resolve(strict=False)
            unit_data_path = self._stage_runtime_pack_in_data(
                str(unit_data_patch.get("path") or ""),
                data_root,
                UNIT_DATA_PATCH_NAME,
            )
            try:
                game_data_patch = ensure_game_data_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=game_data_settings,
                    subscription_state=subscription_state,
                    unit_data_patch_path=unit_data_path,
                    game_id=paths.game_id,
                )
            except Exception:
                logger.exception("Game data patch status=generation_failed")
                raise
            logger.info(
                "Game data patch status=%s fingerprint=%s changed_inputs=%s entries=%s game_data=%s sources=%s auto_movie_packs=%s output_tables=%s",
                game_data_patch["status"],
                str(game_data_patch.get("fingerprint") or "")[:12],
                ",".join(game_data_patch.get("changed_inputs", [])) or "none",
                game_data_patch.get("entry_count", 0),
                game_data_patch.get("game_data", {}),
                game_data_patch.get("source_diagnostics", {}).get("source_pack_names", []),
                game_data_patch.get("source_diagnostics", {}).get("auto_movie_pack_names", []),
                game_data_patch.get("source_diagnostics", {}).get("output_table_names", []),
            )
            try:
                dynamic_ror_patch = ensure_dynamic_ror_compatibility_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=settings,
                )
            except Exception:
                logger.exception(
                    "Dynamic RoR compatibility patch status=generation_failed"
                )
                raise
            logger.info(
                "Dynamic RoR compatibility patch status=%s fingerprint=%s entries=%s stats=%s sources=%s",
                dynamic_ror_patch["status"],
                str(dynamic_ror_patch.get("fingerprint") or "")[:12],
                dynamic_ror_patch.get("entry_count", 0),
                dynamic_ror_patch.get("stats", {}),
                dynamic_ror_patch.get("source_diagnostics", {}).get(
                    "source_pack_names", []
                ),
            )
            try:
                variant_selector_patch = ensure_variant_selector_compatibility_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=settings,
                    subscribed=self._variant_selector_feature_status(paths)["subscribed"],
                )
            except Exception:
                logger.exception(
                    "Variant Selector compatibility patch status=generation_failed"
                )
                raise
            logger.info(
                "Variant Selector compatibility patch status=%s fingerprint=%s entries=%s stats=%s sources=%s",
                variant_selector_patch["status"],
                str(variant_selector_patch.get("fingerprint") or "")[:12],
                variant_selector_patch.get("entry_count", 0),
                variant_selector_patch.get("stats", {}),
                variant_selector_patch.get("source_diagnostics", {}).get(
                    "source_pack_names", []
                ),
            )
            try:
                tier5_patch = ensure_tier5_compatibility_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=settings,
                )
            except Exception:
                logger.exception("Tier5 compatibility patch status=generation_failed")
                raise
            logger.info(
                "Tier5 compatibility patch status=%s reason=%s fingerprint=%s entries=%s stats=%s",
                tier5_patch["status"], tier5_patch.get("reason", ""),
                str(tier5_patch.get("fingerprint") or "")[:12],
                tier5_patch.get("entry_count", 0), tier5_patch.get("stats", {}),
            )
            try:
                voice_patch = ensure_voice_compatibility_patch(
                    output_dir=self.data_dir / "runtime",
                    data_path=paths.data_path,
                    assets=self._assets,
                    active_ids=saved["plan"]["ordered_mod_ids"],
                    playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                    settings=settings,
                    subscribed=self._voice_feature_status(paths, refresh=True)["subscribed"]
                    if settings.get("voice_compatibility_patch_enabled") else False,
                )
            except Exception:
                logger.exception("Voice compatibility patch status=generation_failed")
                raise
            logger.info(
                "Voice compatibility patch status=%s reason=%s fingerprint=%s entries=%s stats=%s",
                voice_patch["status"], voice_patch.get("reason", ""),
                str(voice_patch.get("fingerprint") or "")[:12],
                voice_patch.get("entry_count", 0), voice_patch.get("stats", {}),
            )
            runtime_settings = dict(settings)
            probe_subscribed = False
            if settings.get("enable_exception_probe") and memreader_plus_enabled(
                self._assets, saved["plan"]["ordered_mod_ids"]
            ):
                try:
                    subscriptions = query_workshop_subscription_status(
                        [MEMREADER_PLUS_WORKSHOP_ID],
                        steam_language_for_interface(self.interface_language()),
                        app_id=int(paths.game_definition.app_id),
                    )
                except SteamworksBridgeError:
                    logger.warning("Exception probe skipped: unable to verify Memreader Plus subscription", exc_info=True)
                else:
                    probe_subscribed = any(
                        str(item.get("workshop_id")) == MEMREADER_PLUS_WORKSHOP_ID
                        and bool(item.get("subscribed"))
                        for item in subscriptions
                        if isinstance(item, dict)
                    )
            runtime_settings["enable_exception_probe"] = bool(
                settings.get("enable_exception_probe") and probe_subscribed
            )
            runtime = build_runtime_options_pack(
                self.data_dir / "runtime",
                paths.data_path,
                self._assets,
                saved["plan"]["ordered_mod_ids"],
                runtime_settings,
            )
            runtime.setdefault("exception_probe", {}).update({
                "requested": bool(settings.get("enable_exception_probe")),
                "subscribed": probe_subscribed,
            })
            game_data_path = self._stage_runtime_pack_in_data(
                str(game_data_patch.get("path") or ""),
                data_root,
                GAME_DATA_PATCH_NAME,
            )
            dynamic_ror_path = self._stage_runtime_pack_in_data(
                str(dynamic_ror_patch.get("path") or ""),
                data_root,
                DYNAMIC_ROR_COMPATIBILITY_PATCH_NAME,
            )
            variant_selector_path = self._stage_runtime_pack_in_data(
                str(variant_selector_patch.get("path") or ""),
                data_root,
                VARIANT_SELECTOR_COMPATIBILITY_PATCH_NAME,
            )
            tier5_path = self._stage_runtime_pack_in_data(
                str(tier5_patch.get("path") or ""), data_root, TIER5_COMPATIBILITY_PATCH_NAME,
            )
            voice_path = self._stage_runtime_pack_in_data(
                str(voice_patch.get("path") or ""), data_root, VOICE_COMPATIBILITY_PATCH_NAME,
            )
            runtime_path = self._stage_runtime_pack_in_data(
                str(runtime.get("path") or ""),
                data_root,
                RUNTIME_PACK_NAME,
            )
            logger.info(
                "Runtime options all_units_as_lords=%s script_logging=%s skip_intro_movies=%s exception_probe=%s "
                "entries=%s generated_pack=%s staged_pack=%s",
                bool(settings.get("custom_battle_all_units_as_lords")),
                bool(settings.get("enable_script_logging")),
                bool(settings.get("skip_intro_movies")),
                runtime.get("exception_probe", {}),
                runtime.get("entry_count", 0),
                runtime.get("path") or "none",
                runtime_path or "none",
            )
            launch_plan = saved["plan"]
            launch_path = saved["plan"]["target_path"]

            internal_assets: dict[str, ModAsset] = {}
            internal_ids: list[str] = []
            unit_data_id = ""
            if unit_data_path is not None:
                unit_data_id = "runtime:unit-data-patch"
                internal_assets[unit_data_id] = ModAsset(
                    id=unit_data_id,
                    pack_name=UNIT_DATA_PATCH_NAME,
                    display_name="Wyccc 单位数据补丁",
                    path=str(unit_data_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                )
                internal_ids.append(unit_data_id)
            game_data_id = ""
            if game_data_path is not None:
                game_data_id = "runtime:game-data-patch"
                internal_assets[game_data_id] = ModAsset(
                    id=game_data_id,
                    pack_name=GAME_DATA_PATCH_NAME,
                    display_name="Wyccc 游戏数据补丁",
                    path=str(game_data_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                )
                internal_ids.append(game_data_id)
            dynamic_ror_id = ""
            if dynamic_ror_path is not None:
                dynamic_ror_id = "runtime:dynamic-ror-compatibility"
                internal_assets[dynamic_ror_id] = ModAsset(
                    id=dynamic_ror_id,
                    pack_name=DYNAMIC_ROR_COMPATIBILITY_PATCH_NAME,
                    display_name="Wyccc Dynamic RoR 兼容补丁",
                    path=str(dynamic_ror_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                )
                internal_ids.append(dynamic_ror_id)
            variant_selector_id = ""
            if variant_selector_path is not None:
                variant_selector_id = "runtime:variant-selector-compatibility"
                internal_assets[variant_selector_id] = ModAsset(
                    id=variant_selector_id,
                    pack_name=VARIANT_SELECTOR_COMPATIBILITY_PATCH_NAME,
                    display_name="Dynamic Variant Selector Patch",
                    path=str(variant_selector_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                )
                internal_ids.append(variant_selector_id)
            tier5_id = ""
            if tier5_path is not None:
                tier5_id = "runtime:tier5-compatibility"
                internal_assets[tier5_id] = ModAsset(
                    id=tier5_id, pack_name=TIER5_COMPATIBILITY_PATCH_NAME,
                    display_name="五级小城美化兼容补丁", path=str(tier5_path),
                    directory=str(data_root), source=SOURCE_DATA, sources=[SOURCE_DATA],
                )
                internal_ids.append(tier5_id)
            if voice_path is not None:
                voice_id = "runtime:voice-compatibility"
                internal_assets[voice_id] = ModAsset(
                    id=voice_id, pack_name=VOICE_COMPATIBILITY_PATCH_NAME,
                    display_name="Dynamic Voice Compatibility Patch", path=str(voice_path),
                    directory=str(data_root), source=SOURCE_DATA, sources=[SOURCE_DATA],
                )
                internal_ids.append(voice_id)
            if runtime_path is not None:
                runtime_id = "runtime:start-options"
                internal_assets[runtime_id] = ModAsset(
                    id=runtime_id,
                    pack_name=RUNTIME_PACK_NAME,
                    display_name="Wyccc 启动选项",
                    path=str(runtime_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                )
                internal_ids.append(runtime_id)

            self._apply_internal_asset_metadata(internal_assets)
            if internal_ids:
                runtime_assets = {**self._assets, **internal_assets}
                runtime_plan = self.load_order.build_plan(
                    paths.game_path,
                    paths.data_path,
                    runtime_assets,
                    [*internal_ids, *saved["plan"]["ordered_mod_ids"]],
                    target_name="wyccc_launch_mods.txt",
                    path_mapper=path_map.map_path,
                )
                self.load_order._atomic_write(Path(runtime_plan.target_path), runtime_plan.content)
                launch_plan = runtime_plan.to_dict()
                launch_path = runtime_plan.target_path
                if unit_data_id in runtime_plan.ordered_mod_ids:
                    logger.info(
                        "Unit data patch launch placement pack=%s position=%s/%s",
                        UNIT_DATA_PATCH_NAME,
                        runtime_plan.ordered_mod_ids.index(unit_data_id) + 1,
                        len(runtime_plan.ordered_mod_ids),
                    )
                if game_data_id in runtime_plan.ordered_mod_ids:
                    logger.info(
                        "Game data patch launch placement pack=%s position=%s/%s",
                        GAME_DATA_PATCH_NAME,
                        runtime_plan.ordered_mod_ids.index(game_data_id) + 1,
                        len(runtime_plan.ordered_mod_ids),
                    )
                if dynamic_ror_id in runtime_plan.ordered_mod_ids:
                    logger.info(
                        "Dynamic RoR compatibility patch launch placement pack=%s position=%s/%s",
                        DYNAMIC_ROR_COMPATIBILITY_PATCH_NAME,
                        runtime_plan.ordered_mod_ids.index(dynamic_ror_id) + 1,
                        len(runtime_plan.ordered_mod_ids),
                    )
                if variant_selector_id in runtime_plan.ordered_mod_ids:
                    logger.info(
                        "Variant Selector compatibility patch launch placement pack=%s position=%s/%s",
                        VARIANT_SELECTOR_COMPATIBILITY_PATCH_NAME,
                        runtime_plan.ordered_mod_ids.index(variant_selector_id) + 1,
                        len(runtime_plan.ordered_mod_ids),
                    )
            process = launch_game(
                path_map.map_path(paths.game_path),
                launch_path,
                str(selected_save["name"]) if selected_save else "",
                executable_name=paths.game_definition.executable_name,
                process_name=paths.game_definition.process_name,
                app_id=paths.game_definition.app_id,
                enable_audio_pool_expansion=bool(settings.get("enable_audio_pool_expansion")),
            )
            self.set_game_running(True, force=True)
            return {
                **saved,
                "process": process,
                "unit_data_patch": unit_data_patch,
                "game_data_patch": game_data_patch,
                "dynamic_ror_compatibility_patch": dynamic_ror_patch,
                "variant_selector_compatibility_patch": variant_selector_patch,
                "tier5_compatibility_patch": tier5_patch,
                "voice_compatibility_patch": voice_patch,
                "runtime_options": runtime,
                "launch_plan": launch_plan,
                "save": selected_save,
            }

    def _launch_game_with_unit_data_patch(
        self,
        paths: GamePaths,
        saved: dict[str, Any],
        selected_save: dict[str, Any] | None,
        settings: Mapping[str, Any],
        path_map: Any,
    ) -> dict[str, Any]:
        """Launch a game that supports only the unit-data runtime patch."""
        try:
            unit_data_patch = ensure_unit_data_patch(
                output_dir=self.data_dir / "runtime",
                data_path=paths.data_path,
                assets=self._assets,
                active_ids=saved["plan"]["ordered_mod_ids"],
                playset_id=self.state_repository.get_current_playset_id(paths.game_id),
                settings=settings,
                game_id=paths.game_id,
            )
        except Exception:
            logger.exception("Unit data patch status=generation_failed")
            raise
        data_root = Path(paths.data_path).resolve(strict=False)
        selected_ids = saved["plan"]["ordered_mod_ids"]
        selected_data_patch = any(
            Path(self._assets[mod_id].path).resolve(strict=False) == data_root / UNIT_DATA_PATCH_NAME
            for mod_id in selected_ids
        )
        managed_data_patch = any(
            asset.is_launcher_runtime_pack
            and Path(asset.path).resolve(strict=False) == data_root / UNIT_DATA_PATCH_NAME
            for asset in self._assets.values()
        )
        source_value = str(unit_data_patch.get("path") or "")
        # A visible patch may be enabled manually. Preserve that file when
        # there are no new edits, and load a regenerated patch only once.
        unit_data_path = None
        if source_value or (managed_data_patch and not selected_data_patch):
            unit_data_path = self._stage_runtime_pack_in_data(source_value, data_root, UNIT_DATA_PATCH_NAME)
        launch_plan = saved["plan"]
        launch_path = str(saved["plan"]["target_path"])
        if unit_data_path is not None:
            unit_data_id = "runtime:unit-data-patch"
            runtime_assets = {
                **self._assets,
                unit_data_id: ModAsset(
                    id=unit_data_id,
                    pack_name=UNIT_DATA_PATCH_NAME,
                    display_name="Wyccc 单位数据补丁",
                    path=str(unit_data_path),
                    directory=str(data_root),
                    source=SOURCE_DATA,
                    sources=[SOURCE_DATA],
                ),
            }
            self._apply_internal_asset_metadata({unit_data_id: runtime_assets[unit_data_id]})
            runtime_plan = self.load_order.build_plan(
                paths.game_path,
                paths.data_path,
                runtime_assets,
                [unit_data_id, *(
                    mod_id for mod_id in selected_ids
                    if self._assets[mod_id].pack_name.casefold() != UNIT_DATA_PATCH_NAME.casefold()
                )],
                target_name="wyccc_launch_mods.txt",
                path_mapper=path_map.map_path,
            )
            self.load_order._atomic_write(Path(runtime_plan.target_path), runtime_plan.content)
            launch_plan = runtime_plan.to_dict()
            launch_path = runtime_plan.target_path
        process = launch_game(
            path_map.map_path(paths.game_path),
            launch_path,
            str(selected_save["name"]) if selected_save else "",
            executable_name=paths.game_definition.executable_name,
            process_name=paths.game_definition.process_name,
            app_id=paths.game_definition.app_id,
        )
        self.set_game_running(True, force=True)
        return {
            **saved,
            "process": process,
            "unit_data_patch": unit_data_patch,
            "game_data_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "changed_inputs": [],
                "entry_count": 0,
                "options": [],
                "game_data": {},
            },
            "dynamic_ror_compatibility_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "entry_count": 0,
                "stats": {},
            },
            "variant_selector_compatibility_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "entry_count": 0,
                "stats": {},
            },
            "runtime_options": {"path": "", "entry_count": 0, "options": []},
            "launch_plan": launch_plan,
            "save": selected_save,
        }

    def _launch_game_without_runtime_packs(
        self,
        paths: GamePaths,
        saved: dict[str, Any],
        selected_save: dict[str, Any] | None,
    ) -> dict[str, Any]:
        launch_plan = saved["plan"]
        path_map = self.launch_path_aliases.prepare(paths.game_path, paths.workshop_path)
        mapped_game_path = (
            path_map.map_path(paths.game_path)
            if paths.game_definition.uses_mod_list
            else paths.game_path
        )
        process = launch_game(
            mapped_game_path,
            str(launch_plan["target_path"]),
            str(selected_save["name"]) if selected_save else "",
            executable_name=paths.game_definition.executable_name,
            process_name=paths.game_definition.process_name,
            app_id=paths.game_definition.app_id,
            launch_executable_name=paths.game_definition.launch_executable_name,
            uses_mod_list=paths.game_definition.uses_mod_list,
            enable_audio_pool_expansion=(
                paths.game_id == "warhammer3"
                and bool(self.settings_service.get().get("enable_audio_pool_expansion"))
            ),
        )
        external_mod_manager = not paths.game_definition.uses_mod_list
        running = self.detect_game_running() if external_mod_manager else True
        self.set_game_running(running, force=True)
        return {
            **saved,
            "process": process,
            "unit_data_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "entry_count": 0,
                "stats": {},
            },
            "game_data_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "changed_inputs": [],
                "entry_count": 0,
                "options": [],
                "game_data": {},
            },
            "dynamic_ror_compatibility_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "entry_count": 0,
                "stats": {},
            },
            "variant_selector_compatibility_patch": {
                "status": "unsupported",
                "path": "",
                "fingerprint": "",
                "entry_count": 0,
                "stats": {},
            },
            "runtime_options": {
                "path": "",
                "entry_count": 0,
                "options": [],
                "game_data": {},
            },
            "launch_plan": launch_plan,
            "save": selected_save,
            "external_mod_manager": external_mod_manager,
            "runtime": self._runtime_payload(running),
        }

    def _continue_game(
        self,
        ordered_mod_ids: list[str],
        expected_token: str = "",
    ) -> dict[str, Any]:
        if not self._active_game().supports_save_games:
            raise ValueError("当前游戏不支持从管理器直接继续存档")
        latest = self.save_games.latest()
        return self._launch_game(
            ordered_mod_ids,
            expected_token,
            str(latest["name"]),
        )

    def _terminate_game(self) -> dict[str, Any]:
        paths = self.settings_service.resolve_game_paths()
        terminated = terminate_game(
            paths.executable_path,
            process_name=paths.game_definition.process_name,
        )
        running = self.detect_game_running()
        self.set_game_running(running, force=True)
        if running:
            raise OSError(f"{Path(paths.executable_path).name} 未能结束")
        return {
            **terminated,
            "runtime": self._runtime_payload(False),
        }

    def _list_save_games(self) -> dict[str, Any]:
        if not self._active_game().supports_save_games:
            raise ValueError("当前游戏不支持管理器存档功能")
        return {
            "directory": str(self.save_games.save_directory.resolve(strict=False)),
            "items": self.save_games.list(),
        }

    def _vanilla_pack_names(self) -> set[str]:
        paths = self.settings_service.resolve_game_paths()
        warnings: list[str] = []
        data_path = Path(paths.data_path) if paths.data_path else Path()
        return self.scanner._read_vanilla_manifest(data_path, warnings)

    def _get_save_mods(self, save_name: str) -> dict[str, Any]:
        if not self._active_game().supports_save_games:
            raise ValueError("当前游戏不支持管理器存档功能")
        return self.save_games.pack_names(save_name, self._vanilla_pack_names())

    def _record_mod_change(self) -> None:
        with self._mod_revision_lock:
            self._mod_revision += 1

    def _mod_revision_value(self) -> int:
        with self._mod_revision_lock:
            return self._mod_revision

    def _sync_runtime_services(self, running: bool, *, force: bool = False) -> None:
        with self._runtime_lock:
            previous = self._last_runtime_running
            if not force and previous is running:
                return
            self._last_runtime_running = running
            if previous is None or previous is not running:
                logger.info(
                    "Warhammer III runtime state changed: running=%s executable=%s",
                    running,
                    self.game_executable_path(),
                )
            settings = self.settings_service.get()
            if running and self.low_consumption_enabled():
                self.mod_monitor.stop()
                return
            if not settings.get("live_mod_detection", True):
                self.mod_monitor.stop()
                return
            paths = self.settings_service.resolve_game_paths()
            self.mod_monitor.start(paths.data_path, paths.workshop_path)

    def set_game_running(self, running: bool, *, force: bool = False) -> None:
        self._sync_runtime_services(bool(running), force=force)

    def _invalidate_game_executable_cache(self) -> None:
        with self._game_executable_lock:
            self._game_executable_cache = None

    def game_executable_path(self) -> str:
        with self._game_executable_lock:
            cached = self._game_executable_cache
        if cached is not None:
            return cached
        paths = self.settings_service.resolve_game_paths()
        executable = paths.executable_path
        with self._game_executable_lock:
            self._game_executable_cache = executable
        return executable

    def detect_game_running(self) -> bool:
        return is_game_running(
            self.game_executable_path(),
            process_name=self._active_game().process_name,
        )

    def _current_runtime_running(self) -> bool:
        with self._runtime_lock:
            cached = self._last_runtime_running
        if cached is not None:
            return cached
        running = self.detect_game_running()
        self._sync_runtime_services(running, force=True)
        return running

    def _runtime_payload(self, running: bool) -> dict[str, Any]:
        return {
            "running": running,
            "diagnostics_running": self.diagnostics.running,
            "mod_revision": self._mod_revision_value(),
            "live_mod_detection_available": self.mod_monitor.available,
            "live_mod_detection_active": self.mod_monitor.active,
        }

    def _get_runtime_status(self) -> dict[str, Any]:
        running = self._current_runtime_running()
        return self._runtime_payload(running)

    def _list_playsets(self) -> list[dict[str, Any]]:
        return self.state_repository.list_playsets(self._active_game().id)

    def _mod_folders_payload(self, game_id: str, playset_id: str) -> list[dict[str, Any]]:
        folders = self.state_repository.list_mod_folders(playset_id, game_id)
        seen: set[str] = set()
        for folder in folders:
            ids = self._canonicalize_mod_ids(folder["mod_ids"])
            folder["mod_ids"] = [mod_id for mod_id in ids if mod_id not in seen]
            seen.update(folder["mod_ids"])
        return folders

    def _mod_folder_context(self, expected_game_id: str, expected_playset_id: str) -> tuple[str, str]:
        game_id = self._active_game().id
        playset_id = self.state_repository.get_current_playset_id(game_id)
        if ((expected_game_id and expected_game_id != game_id)
                or (expected_playset_id and expected_playset_id != playset_id)):
            raise ValueError("folders.contextChanged")
        return game_id, playset_id

    def _mod_folder_result(self, game_id: str, playset_id: str) -> dict[str, Any]:
        return {"game_id": game_id, "playset_id": playset_id,
                "mod_folders": self._mod_folders_payload(game_id, playset_id),
                "mod_folder_layouts": self.state_repository.get_mod_folder_layouts(game_id)}

    def _reorder_mod_folder_groups(
        self, list_name: str, group_keys: list[str],
        expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            self.state_repository.reorder_mod_folder_groups(playset_id, list_name, group_keys, game_id)
            return self._mod_folder_result(game_id, playset_id)

    def _folder_assignment_ids(self, mod_ids: list[str]) -> list[str]:
        ids = self._canonicalize_mod_ids(mod_ids)
        canonical = set(ids)
        aliases = [alias for alias, target in self._asset_aliases.items() if target in canonical]
        return list(dict.fromkeys([*ids, *aliases]))

    def _create_mod_folder(
        self, name: str, mod_ids: list[str], expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            self.state_repository.create_mod_folder(
                playset_id, name, self._folder_assignment_ids(mod_ids), game_id
            )
            return self._mod_folder_result(game_id, playset_id)

    def _assign_mod_folder(
        self, mod_ids: list[str], folder_id: str = "",
        expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            # Remove historical aliases as well, so a source change cannot restore old membership.
            ids = self._folder_assignment_ids(mod_ids)
            self.state_repository.assign_mod_folder(playset_id, ids, folder_id, game_id)
            return self._mod_folder_result(game_id, playset_id)

    def _rename_mod_folder(
        self, folder_id: str, name: str, expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            self.state_repository.rename_mod_folder(playset_id, folder_id, name, game_id)
            return self._mod_folder_result(game_id, playset_id)

    def _delete_mod_folder(
        self, folder_id: str, expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            self.state_repository.delete_mod_folder(playset_id, folder_id, game_id)
            return self._mod_folder_result(game_id, playset_id)

    def _set_mod_folder_collapsed(
        self, folder_id: str, list_name: str, collapsed: bool,
        expected_game_id: str = "", expected_playset_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id, playset_id = self._mod_folder_context(expected_game_id, expected_playset_id)
            self.state_repository.set_mod_folder_collapsed(
                playset_id, folder_id, list_name, collapsed, game_id
            )
            return self._mod_folder_result(game_id, playset_id)

    def _apply_playset_hidden_mods(self, playset_id: str, game_id: str) -> list[str]:
        hidden_mod_ids = self.state_repository.get_playset_hidden_mod_ids(playset_id, game_id)
        if not self._assets:
            return sorted(hidden_mod_ids)
        effective_hidden_ids: list[str] = []
        for asset in self._assets.values():
            asset.hidden = bool(
                is_internal_feature_mod(asset, game_id)
                or hidden_mod_ids.intersection([asset.id, *asset.alternate_ids])
            )
            if asset.hidden:
                effective_hidden_ids.append(asset.id)
        return sorted(effective_hidden_ids)

    def _current_playset_payload(self) -> dict[str, Any]:
        game_id = self._active_game().id
        current = self.state_repository.get_current_playset(game_id)
        canonical_ids = self._canonicalize_mod_ids(current["mod_ids"])
        if canonical_ids != current["mod_ids"]:
            current = self.state_repository.update_current_playset(canonical_ids, game_id)
        current["hidden_mod_ids"] = self._apply_playset_hidden_mods(
            current["id"], game_id
        )
        present = [mod_id for mod_id in canonical_ids if mod_id in self._assets]
        missing = [mod_id for mod_id in canonical_ids if mod_id not in self._assets]
        self._refresh_missing_dependency_warnings(present)
        return {
            "playsets": self.state_repository.list_playsets(game_id),
            "current_playset": current,
            "mod_folders": self._mod_folders_payload(game_id, current["id"]),
            "mod_folder_layouts": self.state_repository.get_mod_folder_layouts(game_id),
            "ordered_mod_ids": present,
            "missing_mod_ids": missing,
            "missing_dependency_warnings": self._missing_dependency_warnings_payload(),
        }

    def _create_playset(self, name: str, mod_ids: list[str]) -> dict[str, Any]:
        game_id = self._active_game().id
        current_playset = self.state_repository.get_current_playset(game_id)
        self.state_repository.create_playset(
            name,
            self._canonicalize_mod_ids(mod_ids),
            game_id,
            show_hidden_mods=bool(current_playset.get("show_hidden_mods")),
            hidden_mod_ids=sorted(
                self.state_repository.get_playset_hidden_mod_ids(current_playset["id"], game_id)
            ),
        )
        return self._current_playset_payload()

    def _rename_playset(self, playset_id: str, name: str) -> dict[str, Any]:
        game_id = self._active_game().id
        playset = self.state_repository.rename_playset(playset_id, name, game_id)
        return {
            "playset": playset,
            "playsets": self.state_repository.list_playsets(game_id),
            "current_playset": self.state_repository.get_current_playset(game_id),
        }

    def _update_playset(self, playset_id: str, mod_ids: list[str]) -> dict[str, Any]:
        game_id = self._active_game().id
        playset = self.state_repository.update_playset(
            playset_id,
            self._canonicalize_mod_ids(mod_ids),
            game_id,
        )
        self._refresh_missing_dependency_warnings(
            self.state_repository.get_current_playset(game_id)["mod_ids"]
        )
        return {
            "playset": playset,
            "playsets": self.state_repository.list_playsets(game_id),
            "current_playset": self.state_repository.get_current_playset(game_id),
            "missing_dependency_warnings": self._missing_dependency_warnings_payload(),
        }

    def _default_load_order_key(self, mod_id: str) -> tuple[str, str]:
        asset = self._assets.get(mod_id)
        if asset is None:
            return ("", "")
        return default_load_order_key(asset)

    def _insert_by_default_load_order(self, ordered_ids: list[str], mod_id: str) -> list[str]:
        return insert_by_default_load_order(ordered_ids, mod_id, self._assets)

    def _add_mods_to_playsets(
        self,
        mod_ids: list[str],
        playset_ids: list[str],
        expected_game_id: str = "",
    ) -> dict[str, Any]:
        with self._context_lock:
            game_id = self._active_game().id
            if expected_game_id and expected_game_id != game_id:
                raise ValueError("playsetBatch.contextChanged")
            target_playset_ids = list(
                dict.fromkeys(str(item or "").strip() for item in (playset_ids or []) if str(item or "").strip())
            )
            if not target_playset_ids:
                raise ValueError("playsetBatch.selectPlaysetsRequired")
            canonical_mod_ids = [
                mod_id
                for mod_id in self._canonicalize_mod_ids(mod_ids or [])
                if mod_id.strip() and (not self._assets or mod_id in self._assets)
            ]
            if not canonical_mod_ids:
                raise ValueError("playsetBatch.selectModsRequired")

            playsets_by_id = {
                playset["id"]: playset for playset in self.state_repository.list_playsets(game_id)
            }
            missing_playsets = [pid for pid in target_playset_ids if pid not in playsets_by_id]
            if missing_playsets:
                raise ValueError("playsetBatch.playsetNotFound")

            updates: dict[str, list[str]] = {}
            updated_playset_ids: list[str] = []
            unchanged_playset_ids: list[str] = []
            added_entries_count = 0

            for playset_id in target_playset_ids:
                stored_ids = list(playsets_by_id[playset_id]["mod_ids"])
                canonical_existing = self._canonicalize_mod_ids(stored_ids)
                next_ids = list(canonical_existing)
                added_for_playset = 0
                for mod_id in canonical_mod_ids:
                    if mod_id in next_ids:
                        continue
                    next_ids = self._insert_by_default_load_order(next_ids, mod_id)
                    added_for_playset += 1
                if added_for_playset > 0:
                    updates[playset_id] = next_ids
                    updated_playset_ids.append(playset_id)
                    added_entries_count += added_for_playset
                else:
                    unchanged_playset_ids.append(playset_id)

            if updates:
                self.state_repository.update_multiple_playsets(updates, game_id)

            current_playset_id = self.state_repository.get_current_playset_id(game_id)
            current_playset_changed = current_playset_id in updates
            payload = self._current_playset_payload()
            return {
                **payload,
                "game_id": game_id,
                "mod_count": len(canonical_mod_ids),
                "updated_playset_ids": updated_playset_ids,
                "unchanged_playset_ids": unchanged_playset_ids,
                "added_entries_count": added_entries_count,
                "current_playset_changed": current_playset_changed,
            }

    def _set_playset_show_hidden_mods(self, show_hidden_mods: bool) -> dict[str, Any]:
        game_id = self._active_game().id
        self.state_repository.set_playset_show_hidden_mods(
            self.state_repository.get_current_playset_id(game_id),
            bool(show_hidden_mods),
            game_id,
        )
        return self._current_playset_payload()

    def _delete_playset(self, playset_id: str) -> dict[str, Any]:
        self.state_repository.delete_playset(playset_id, self._active_game().id)
        return self._current_playset_payload()

    def _switch_playset(self, playset_id: str) -> dict[str, Any]:
        self.state_repository.switch_playset(playset_id, self._active_game().id)
        return self._current_playset_payload()

    def _list_backups(self) -> list[dict[str, Any]]:
        return self.state_repository.list_backups()

    def _export_share(self, ordered_mod_ids: list[str]) -> dict[str, str]:
        with self._context_lock:
            mods = [self._require_asset(mod_id) for mod_id in ordered_mod_ids]
            paths = self.settings_service.resolve_game_paths()
            return {"share_code": export_share(mods, self._active_game().id, paths.game_path)}

    def _preview_import_share(self, share_code: str) -> dict[str, Any]:
        with self._context_lock:
            game = self._active_game()
            references = parse_share(share_code, game.id)
            ordered_ids, missing = resolve_share(references, self._assets)
        references_by_workshop_id: dict[str, dict[str, Any]] = {}
        for reference in references:
            workshop_id = str(reference.get("workshop_id") or "").strip()
            if workshop_id.isdigit() and workshop_id not in references_by_workshop_id:
                references_by_workshop_id[workshop_id] = reference

        statuses: list[dict[str, Any]] = []
        if references_by_workshop_id:
            language = steam_language_for_interface(
                str(self.settings_service.get().get("language") or "")
            )
            try:
                statuses = query_workshop_subscription_status(
                    list(references_by_workshop_id),
                    language,
                    app_id=int(game.app_id),
                )
            except SteamworksBridgeError as exc:
                raise ValueError(f"无法检查分享码中的 Workshop 订阅状态：{exc}") from exc

        unsubscribed = []
        for item in statuses:
            if item.get("subscribed"):
                continue
            workshop_id = str(item.get("workshop_id") or "")
            reference = references_by_workshop_id.get(workshop_id, {})
            unsubscribed.append(
                {
                    "workshop_id": workshop_id,
                    "title": str(item.get("title") or "").strip(),
                    "pack_name": str(reference.get("pack_name") or "").strip(),
                }
            )
        return {
            "ordered_mod_ids": ordered_ids,
            "missing": missing,
            "unsubscribed": unsubscribed,
        }

    def _import_share(self, share_code: str) -> dict[str, Any]:
        with self._context_lock:
            game = self._active_game()
            revision = self._game_context_revision
            playset_id = self.state_repository.get_current_playset_id(game.id)
            references = parse_share(share_code, game.id)
            ordered_ids, missing = resolve_share_with_pending(references, self._assets)
        workshop_ids = list(dict.fromkeys(
            reference["workshop_id"] for reference in missing if reference.get("workshop_id")
        ))
        try:
            _, _, subscription_failures = self._subscribe_workshop_import_items(workshop_ids, int(game.app_id))
        except SteamworksBridgeError as exc:
            raise ValueError(f"share.subscriptionFailed: {' '.join(str(exc).splitlines())}") from exc

        with self._context_lock:
            if (
                revision != self._game_context_revision
                or playset_id != self.state_repository.get_current_playset_id(game.id)
            ):
                return {"discarded": True}
            if workshop_ids:
                ordered_ids, missing = resolve_share_with_pending(references, self._assets)
            if subscription_failures:
                failed_ids = {item["workshop_id"] for item in subscription_failures}
                ordered_ids = [
                    mod_id for mod_id in ordered_ids
                    if not (pending := parse_pending_workshop_mod_id(mod_id)) or pending[0] not in failed_ids
                ]
                if not ordered_ids:
                    raise ValueError("share.subscriptionFailed")
            self.state_repository.update_playset(playset_id, ordered_ids, game.id)
            payload = self._current_playset_payload()
            return {
                **payload,
                "missing": missing,
                "pending_workshop_ids": list(dict.fromkeys(
                    pending[0] for mod_id in payload["missing_mod_ids"]
                    if (pending := parse_pending_workshop_mod_id(mod_id))
                )),
                "subscription_failures": subscription_failures,
            }

    @staticmethod
    def _subscribe_workshop_import_items(
        workshop_ids: list[str], app_id: int,
    ) -> tuple[list[str], list[str], list[dict[str, str]]]:
        subscribed_ids: list[str] = []
        already_subscribed_ids: list[str] = []
        failures: list[dict[str, str]] = []
        for start in range(0, len(workshop_ids), 200):
            result = subscribe_workshop_items(workshop_ids[start : start + 200], app_id=app_id)
            subscribed_ids.extend(str(item) for item in result.get("subscribed", []))
            already_subscribed_ids.extend(str(item) for item in result.get("already_subscribed", []))
            failed = result.get("failed")
            if not isinstance(failed, list):
                continue
            for item in failed:
                if not isinstance(item, dict):
                    continue
                workshop_id = str(item.get("workshop_id") or "").strip()
                if workshop_id.isdigit():
                    failures.append({
                        "workshop_id": workshop_id,
                        "error": str(item.get("error") or "").strip(),
                    })
        return subscribed_ids, already_subscribed_ids, failures

    def _import_workshop_collection(self, collection_value: str) -> dict[str, Any]:
        collection = fetch_workshop_collection(
            collection_value,
            app_id=int(self._active_game().app_id),
        )
        references = collection["references"]
        workshop_ids = [str(reference["workshop_id"]) for reference in references]
        language = steam_language_for_interface(
            str(self.settings_service.get().get("language") or "")
        )
        try:
            statuses = query_workshop_subscription_status(
                workshop_ids,
                language,
                app_id=int(self._active_game().app_id),
            )
        except SteamworksBridgeError as exc:
            raise ValueError(f"无法检查合集中的 Workshop 订阅状态：{exc}") from exc

        subscription_by_workshop_id = {
            str(item.get("workshop_id") or ""): bool(item.get("subscribed"))
            for item in statuses
            if str(item.get("workshop_id") or "").isdigit()
        }
        unsubscribed_ids = [
            workshop_id
            for workshop_id in dict.fromkeys(workshop_ids)
            if not subscription_by_workshop_id.get(workshop_id, False)
        ]
        try:
            subscribed_ids, already_subscribed_ids, subscription_failures = self._subscribe_workshop_import_items(
                unsubscribed_ids, int(self._active_game().app_id),
            )
        except SteamworksBridgeError as exc:
            raise ValueError(f"自动订阅合集 MOD 失败：{exc}") from exc

        failed_workshop_ids = {
            item["workshop_id"]
            for item in subscription_failures
        }
        importable_references = [
            reference
            for reference in references
            if str(reference.get("workshop_id") or "") not in failed_workshop_ids
        ]
        ordered_ids, missing = resolve_share_with_pending(
            importable_references,
            self._assets,
        )
        self.state_repository.update_current_playset(
            ordered_ids, self._active_game().id
        )
        pending_workshop_ids = list(
            dict.fromkeys(
                str(reference.get("workshop_id") or "")
                for reference in missing
                if str(reference.get("workshop_id") or "").isdigit()
            )
        )
        return {
            **self._current_playset_payload(),
            "collection": {
                "collection_id": str(collection["collection_id"]),
                "title": str(collection.get("title") or ""),
                "item_count": len(references),
            },
            "missing": missing,
            "pending_workshop_ids": pending_workshop_ids,
            "subscribed_workshop_ids": list(dict.fromkeys(subscribed_ids)),
            "already_subscribed_workshop_ids": list(dict.fromkeys(already_subscribed_ids)),
            "subscription_failures": subscription_failures,
        }

    def _preview_mod_profile(self, profile_path: str) -> dict[str, Any]:
        self._require_game_capability(
            "supports_official_profile_import",
            "Official launcher profile import",
        )
        parsed = parse_mod_profile(profile_path)
        references = parsed["references"]
        ordered_ids, missing = resolve_share(references, self._assets)
        references_by_workshop_id = {
            str(reference["workshop_id"]): reference
            for reference in references
            if reference.get("workshop_id")
        }
        language = steam_language_for_interface(
            str(self.settings_service.get().get("language") or "")
        )
        try:
            statuses = query_workshop_subscription_status(
                list(references_by_workshop_id),
                language,
                app_id=int(self._active_game().app_id),
            ) if references_by_workshop_id else []
        except SteamworksBridgeError as exc:
            raise ValueError(f"无法检查官方配置中的 Workshop 订阅状态：{exc}") from exc
        unsubscribed = []
        for item in statuses:
            if item.get("subscribed"):
                continue
            workshop_id = str(item.get("workshop_id") or "")
            reference = references_by_workshop_id.get(workshop_id, {})
            unsubscribed.append(
                {
                    "workshop_id": workshop_id,
                    "title": str(item.get("title") or "").strip(),
                    "pack_name": str(reference.get("pack_name") or "").strip(),
                }
            )
        return {
            "profile": parsed["profile"],
            "references": references,
            "ordered_mod_ids": ordered_ids,
            "missing": missing,
            "unsubscribed": unsubscribed,
            "unrecognized_lines": parsed["unrecognized_lines"],
        }

    def _import_mod_profile(self, profile_path: str, mode: str = "new") -> dict[str, Any]:
        self._require_game_capability(
            "supports_official_profile_import",
            "Official launcher profile import",
        )
        game_id = self._active_game().id
        if mode not in {"new", "replace"}:
            raise ValueError("官方配置导入模式无效")
        parsed = parse_mod_profile(profile_path)
        references = parsed["references"]
        ordered_ids, missing = resolve_share_with_pending(references, self._assets)
        if mode == "new":
            existing_names = {
                str(item.get("name") or "").casefold()
                for item in self.state_repository.list_playsets(game_id)
            }
            base_name = str(parsed["profile"]["name"] or "官方启动器配置").strip()
            name = base_name
            suffix = 2
            while name.casefold() in existing_names:
                name = f"{base_name} ({suffix})"
                suffix += 1
            self.state_repository.create_playset(name, ordered_ids, game_id)
        else:
            self.state_repository.update_current_playset(ordered_ids, game_id)
        pending_workshop_ids = list(
            dict.fromkeys(
                str(reference.get("workshop_id") or "")
                for reference in missing
                if str(reference.get("workshop_id") or "").isdigit()
            )
        )
        return {
            **self._current_playset_payload(),
            "profile": parsed["profile"],
            "missing": missing,
            "pending_workshop_ids": pending_workshop_ids,
        }

    def _subscribe_workshop_items(self, workshop_ids: list[str]) -> dict[str, Any]:
        if not isinstance(workshop_ids, list):
            raise ValueError("Workshop ID 列表无效")
        normalized = list(
            dict.fromkeys(str(value).strip() for value in workshop_ids if str(value).strip())
        )
        if not normalized or any(not value.isdigit() for value in normalized):
            raise ValueError("Workshop ID 列表无效")
        if len(normalized) > 200:
            raise ValueError("一次最多自动订阅 200 个 Workshop 项目")
        try:
            return subscribe_workshop_items(
                normalized,
                app_id=int(self._active_game().app_id),
            )
        except SteamworksBridgeError as exc:
            raise ValueError(f"自动订阅 Workshop 项目失败：{exc}") from exc

    def _get_mod_preview(self, mod_id: str) -> dict[str, str]:
        asset = self._require_asset(mod_id)
        if asset.preview_path:
            preview = Path(asset.preview_path)
            if preview.is_file() and preview.stat().st_size <= 8 * 1024 * 1024:
                mime = mimetypes.guess_type(preview.name)[0] or "image/png"
                encoded = base64.b64encode(preview.read_bytes()).decode("ascii")
                return {"url": f"data:{mime};base64,{encoded}"}
        return {"url": asset.preview_url}

    def _get_mod_thumbnails(self, mod_ids: list[str]) -> dict[str, dict[str, str]]:
        if not isinstance(mod_ids, list):
            raise ValueError("mod_ids must be a list")
        if len(mod_ids) > 500:
            raise ValueError("Too many thumbnail requests")
        items: dict[str, str] = {}
        for requested_id in dict.fromkeys(str(item) for item in mod_ids):
            asset = self._require_asset(requested_id)
            items[asset.id] = self._thumbnail_for_asset(asset)
        return {"items": items}

    def _thumbnail_for_asset(self, asset: ModAsset) -> str:
        preview = Path(asset.preview_path) if asset.preview_path else Path()
        signature = f"url:{asset.preview_url}"
        if asset.preview_path and preview.is_file():
            try:
                stat = preview.stat()
                signature = f"file:{preview}:{stat.st_mtime_ns}:{stat.st_size}"
            except OSError:
                pass
        cached = self._thumbnail_cache.get(asset.id)
        if cached and cached[0] == signature:
            return cached[1]

        url = asset.preview_url
        if asset.preview_path and preview.is_file():
            try:
                with Image.open(preview) as source:
                    image = ImageOps.exif_transpose(source)
                    if image.mode == "P" and isinstance(
                        image.info.get("transparency"),
                        bytes,
                    ):
                        image = image.convert("RGBA")
                    image = image.convert("RGB")
                    image = ImageOps.fit(
                        image,
                        (72, 72),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=78, optimize=True)
                encoded = base64.b64encode(output.getvalue()).decode("ascii")
                url = f"data:image/jpeg;base64,{encoded}"
            except (OSError, ValueError):
                url = asset.preview_url
        self._thumbnail_cache[asset.id] = (signature, url)
        return url

    def _open_mod_folder(self, mod_id: str) -> dict[str, bool]:
        asset = self._require_asset(mod_id)
        self._reveal_file(Path(asset.path))
        return {"opened": True}

    def _open_workshop_folder(self, mod_id: str) -> dict[str, Any]:
        asset = self._require_workshop_asset(mod_id)
        candidates: list[Path] = []
        paths = self.settings_service.resolve_game_paths()
        if paths.workshop_path:
            candidates.append(
                Path(paths.workshop_path) / asset.workshop_id / asset.pack_name
            )
        for alternate_path in asset.alternate_paths:
            pack_path = Path(alternate_path)
            if asset.workshop_id in pack_path.parts:
                candidates.append(pack_path)
        if asset.source == "workshop":
            candidates.append(Path(asset.path))

        seen: set[str] = set()
        for candidate in candidates:
            normalized = str(candidate.resolve(strict=False)).casefold()
            if normalized in seen:
                continue
            seen.add(normalized)
            if candidate.is_file():
                self._reveal_file(candidate)
                return {"opened": True, "path": str(candidate.resolve(strict=False))}
        raise ValueError("未找到该 MOD 的 Workshop 本地目录")

    def _open_game_folder(self) -> dict[str, bool]:
        paths = self.settings_service.resolve_game_paths()
        if not paths.game_path:
            raise ValueError("尚未设置游戏目录")
        self._open_path(Path(paths.game_path))
        return {"opened": True}

    def _open_workshop_page(self, mod_id: str) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        if not asset.workshop_id:
            raise ValueError("该 MOD 不是 Workshop 项目")
        return self._open_workshop_page_by_id(asset.workshop_id, "browser")

    def _open_workshop_client(self, mod_id: str) -> dict[str, Any]:
        asset = self._require_asset(mod_id)
        if not asset.workshop_id:
            raise ValueError("该 MOD 不是 Workshop 项目")
        return self._open_workshop_page_by_id(asset.workshop_id, "client")

    def _open_workshop_page_by_id(
        self,
        workshop_id: str,
        target: str,
        *,
        record_preference: bool = True,
    ) -> dict[str, Any]:
        normalized_id = str(workshop_id or "").strip()
        if not normalized_id.isdigit():
            raise ValueError("无效的 Workshop ID")
        if target == "browser":
            webbrowser.open(
                f"https://steamcommunity.com/sharedfiles/filedetails/?id={normalized_id}"
            )
        elif target == "client":
            self._open_uri(f"steam://url/CommunityFilePage/{normalized_id}")
        else:
            raise ValueError("无效的 Workshop 页面打开方式")
        if record_preference:
            self._record_workshop_page_open_preference(target)
        return {"opened": True, "target": target}

    def _record_workshop_page_open_preference(self, target: str) -> None:
        settings = self.settings_service.get()
        raw_counts = settings.get("workshop_page_open_counts")
        counts = dict(raw_counts) if isinstance(raw_counts, dict) else {}
        counts[target] = int(counts.get(target) or 0) + 1
        self.settings_service.save({"workshop_page_open_counts": counts})

    def _preferred_workshop_page_target(self) -> str:
        raw_counts = self.settings_service.get().get("workshop_page_open_counts")
        counts = raw_counts if isinstance(raw_counts, dict) else {}
        try:
            browser_count = int(counts.get("browser") or 0)
        except (TypeError, ValueError):
            browser_count = 0
        try:
            client_count = int(counts.get("client") or 0)
        except (TypeError, ValueError):
            client_count = 0
        return "browser" if browser_count > client_count else "client"

    @staticmethod
    def _open_external_url(url: str) -> dict[str, Any]:
        normalized = str(url or "").strip()
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("只允许打开有效的 HTTP 或 HTTPS 链接")
        return {"opened": bool(webbrowser.open(normalized)), "url": normalized}

    def _preview_delete_mod_files(self, mod_ids: list[str]) -> dict[str, Any]:
        self._require_pack_mod_format("删除 MOD 文件")
        if self.detect_game_running():
            raise ValueError("游戏运行期间不能删除 MOD 文件")
        if not isinstance(mod_ids, list):
            raise ValueError("MOD ID 列表无效")
        assets = [self._require_asset(mod_id) for mod_id in dict.fromkeys(map(str, mod_ids))]
        preview = build_delete_preview(assets, self.settings_service.resolve_game_paths())
        token = uuid.uuid4().hex
        with self._delete_preview_lock:
            now = time.monotonic()
            self._delete_previews = {
                key: value
                for key, value in self._delete_previews.items()
                if now - value[0] <= 300
            }
            self._delete_previews[token] = (now, preview)
        return {**preview, "token": token}

    @_requires_idle_game
    def _delete_mod_files(self, preview_token: str) -> dict[str, Any]:
        self._require_pack_mod_format("删除 MOD 文件")
        if self.detect_game_running():
            raise ValueError("游戏运行期间不能删除 MOD 文件")
        token = str(preview_token or "").strip()
        with self._delete_preview_lock:
            stored = self._delete_previews.pop(token, None)
        if not stored or time.monotonic() - stored[0] > 300:
            raise ValueError("删除确认已失效，请重新预览")
        result = execute_delete_preview(
            stored[1],
            self.settings_service.resolve_game_paths(),
        )
        for item in result["deleted"]:
            if item.get("source") == SOURCE_DATA:
                self.state_repository.delete_data_sync_item(
                    str(item.get("pack_name") or ""),
                    game_id=self._active_game().id,
                    target_path=str(item["path"]),
                )
        result["scan"] = self._scan_mods(False)
        return result

    def _unsubscribe_workshop_mod(self, mod_id: str) -> dict[str, Any]:
        return self._unsubscribe_workshop_mods([mod_id])

    @_requires_idle_game
    def _unsubscribe_workshop_mods(self, mod_ids: list[str]) -> dict[str, Any]:
        if self.detect_game_running():
            raise ValueError("游戏运行期间不能取消订阅或删除工坊文件")
        if not isinstance(mod_ids, list):
            raise ValueError("MOD ID 列表无效")
        assets = [self._require_workshop_asset(mod_id) for mod_id in dict.fromkeys(map(str, mod_ids))]
        by_workshop_id = {
            asset.workshop_id: asset
            for asset in assets
            if asset.workshop_id
        }
        paths = self.settings_service.resolve_game_paths()
        if not paths.workshop_path:
            raise ValueError("Workshop 目录无效")
        completed: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        for workshop_id in by_workshop_id:
            try:
                steam_result = self._run_workshop_operation("unsubscribe", workshop_id)
                if not steam_result.get("accepted"):
                    raise ValueError("Steam 未接受取消订阅请求")
                item_directory = workshop_item_directory(paths.workshop_path, workshop_id)
                if item_directory.exists():
                    shutil.rmtree(item_directory)
                completed.append(
                    {
                        "workshop_id": workshop_id,
                        "directory": str(item_directory),
                        "steam": steam_result,
                    }
                )
            except (OSError, ValueError) as exc:
                failures.append({"workshop_id": workshop_id, "error": str(exc)})
        return {
            "completed": completed,
            "failures": failures,
            "completed_count": len(completed),
            "failed_count": len(failures),
            "scan": self._scan_mods(False),
        }

    @_requires_idle_game
    def _force_update_workshop_mod(self, mod_id: str) -> dict[str, Any]:
        asset = self._require_workshop_asset(mod_id)
        try:
            result = self._run_workshop_operation("force_update", asset.workshop_id)
        except ValueError as exc:
            if "did not start downloading" in str(exc):
                raise ValueError("Steam 未开始下载该 MOD 的新文件，请确认 Steam 在线且已订阅该 MOD 后重试") from exc
            if "stalled" in str(exc):
                raise ValueError("Steam 下载该 MOD 时停滞，已恢复原有文件，请稍后重试") from exc
            if "Refusing to wipe" in str(exc):
                raise ValueError("无法识别该 MOD 的工坊安装目录，已取消强制更新（未删除任何文件）") from exc
            raise
        if not result.get("accepted"):
            raise ValueError("Steam 未接受强制更新请求")
        if not result.get("completed"):
            raise ValueError("Steam Workshop MOD 下载未完成")
        return result

    def _get_workshop_update_eligibility(self, mod_ids: list[str]) -> dict[str, list[str]]:
        if not isinstance(mod_ids, list):
            return {"eligible_mod_ids": [], "checked_mod_ids": []}
        candidates: list[ModAsset] = []
        seen: set[str] = set()
        for mod_id in mod_ids[:500]:
            try:
                asset = self._require_asset(str(mod_id))
            except ValueError:
                continue
            if asset.id in seen:
                continue
            seen.add(asset.id)
            candidates.append(asset)
        if not candidates:
            return {"eligible_mod_ids": [], "checked_mod_ids": []}
        try:
            current_user = get_current_user(app_id=int(self._active_game().app_id))
        except SteamworksBridgeError:
            return {"eligible_mod_ids": [], "checked_mod_ids": []}
        steam_id = str(current_user.get("steam_id") or "").strip()
        if not steam_id.isdigit():
            return {"eligible_mod_ids": [], "checked_mod_ids": []}
        return {
            "checked_mod_ids": [asset.id for asset in candidates],
            "eligible_mod_ids": [
                asset.id
                for asset in candidates
                if asset.workshop_id.isdigit()
                and bool(str(asset.creator_id or "").strip())
                and str(asset.creator_id).strip() == steam_id
            ]
        }

    def _get_workshop_publish_copy(
        self,
        mod_id: str,
        language: str,
    ) -> dict[str, Any]:
        asset = self._require_workshop_asset(mod_id)
        interface_language = str(language or "").strip()
        if interface_language not in SUPPORTED_LANGUAGES:
            raise ValueError("不支持的 Workshop 语言")
        item = self.workshop_service.refresh_localized(
            [asset.workshop_id],
            interface_language,
            app_id=int(self._active_game().app_id),
        ).get(asset.workshop_id)
        if not isinstance(item, dict):
            raise ValueError("未能读取该 Workshop 项目的标题和描述")
        description_language = str(item.get("description_language") or "")
        effective_language = interface_language_for_steam(
            description_language or str(item.get("title_language") or "")
        )
        suggested_language = (
            "en-US"
            if interface_language != "en-US"
            and description_language == ENGLISH_STEAM_LANGUAGE
            else interface_language
        )
        return {
            "workshop_id": asset.workshop_id,
            "language": interface_language,
            "steam_language": steam_language_for_interface(interface_language),
            "effective_language": effective_language,
            "suggested_language": suggested_language,
            "title_language": str(item.get("title_language") or ""),
            "description_language": description_language,
            "title": str(item.get("title") or ""),
            "description": str(item.get("description") or ""),
            "warning": self.workshop_service.last_refresh_warning,
        }

    def _publish_workshop_item(
        self,
        mod_id: str,
        publish_data: dict[str, Any],
    ) -> dict[str, Any]:
        self._require_pack_mod_format("Workshop 发布")
        if not isinstance(publish_data, dict):
            raise ValueError("工坊发布参数无效")
        mode = str(publish_data.get("mode") or "").strip()
        if mode not in {"upload", "update"}:
            raise ValueError("工坊发布模式无效")
        asset = self._require_publishable_asset(mod_id, mode)
        if mode == "upload" and asset.workshop_id:
            raise ValueError("该 MOD 已关联 Workshop 项目，请使用更新功能")
        workshop_id = asset.workshop_id if mode == "update" else ""
        if mode == "update" and not workshop_id:
            raise ValueError("该 MOD 尚未关联 Workshop 项目")

        title = str(publish_data.get("title") or "").strip()
        description = str(publish_data.get("description") or "")
        change_note = str(publish_data.get("change_note") or "")
        interface_language = str(publish_data.get("language") or "").strip()
        if interface_language not in SUPPORTED_LANGUAGES:
            raise ValueError("不支持的 Workshop 发布语言")
        steam_language = steam_language_for_interface(interface_language)
        if not title:
            raise ValueError("Workshop 标题不能为空")
        if len(title) > 128:
            raise ValueError("Workshop 标题不能超过 128 个字符")
        if len(description) > 8_000 or len(change_note) > 8_000:
            raise ValueError("Workshop 描述或更新日志过长")

        category_value = str(publish_data.get("category") or "").strip().casefold()
        category = category_value
        if mode == "upload":
            category = category or workshop_category_for_mod_types(asset.mod_types or [asset.mod_type])
            if not category:
                raise ValueError("请选择 Workshop 分类标签")
        allowed_categories = {
            "graphical", "campaign", "units", "battle", "ui",
            "maps", "overhaul", "compilation", "cheat",
        }
        if category and category not in allowed_categories:
            raise ValueError("Workshop 分类标签无效")
        visibility = int(publish_data.get("visibility", 0))
        if visibility not in {0, 1, 2, 3}:
            raise ValueError("Workshop 可见性无效")

        source_pack = Path(asset.path)
        if not source_pack.is_file() or source_pack.suffix.casefold() != ".pack":
            raise ValueError("待发布的 Pack 文件不存在")
        cover_path = _require_workshop_cover(source_pack)
        upload_root = self.data_dir / "workshop_uploads"
        upload_root.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="wmm-", dir=upload_root) as temporary:
                content_path = Path(temporary) / "content"
                content_path.mkdir()
                staged_pack = content_path / asset.pack_name
                staged_cover = content_path / cover_path.name
                _stage_workshop_upload_file(source_pack, staged_pack)
                _stage_workshop_upload_file(cover_path, staged_cover)
                result = publish_workshop_item(
                    content_path=content_path,
                    preview_path=staged_cover,
                    title=title,
                    description=description,
                    change_note=change_note,
                    tags=["mod", category] if category else None,
                    visibility=visibility,
                    workshop_id=workshop_id,
                    language=steam_language,
                    app_id=int(self._active_game().app_id),
                    game_executable=self.settings_service.resolve_game_paths().executable_path,
                )
        except SteamworksBridgeError as exc:
            logger.warning("Workshop publish failed: %s", exc)
            raise ValueError(str(exc)) from exc

        published_id = str(result.get("workshop_id") or "")
        if not published_id.isdigit():
            raise ValueError("Steam 未返回有效的 Workshop ID")
        self.state_repository.set_published_workshop_id(asset.id, published_id)
        asset.workshop_id = published_id
        asset.workshop_url = (
            "https://steamcommunity.com/sharedfiles/filedetails/"
            f"?id={published_id}"
        )
        asset.creator_id = str(result.get("owner_id") or asset.creator_id)
        asset.author = str(result.get("owner_name") or asset.author)
        page_opened: dict[str, Any] | None = None
        try:
            page_opened = self._open_workshop_page_by_id(
                published_id,
                self._preferred_workshop_page_target(),
                record_preference=False,
            )
        except Exception as exc:
            logger.warning("Could not open published Workshop item %s: %s", published_id, exc)
        return {"result": result, "mod": asset.to_dict(), "page_opened": page_opened}

    def _run_workshop_operation(self, operation: str, workshop_id: str) -> dict[str, Any]:
        try:
            return perform_workshop_operation(
                operation,
                workshop_id,
                app_id=int(self._active_game().app_id),
            )
        except SteamworksBridgeError as exc:
            logger.warning("Workshop operation %s failed: %s", operation, exc)
            raise ValueError(str(exc)) from exc

    def _open_mod_in_rpfm(self, mod_id: str) -> dict[str, Any]:
        self._require_pack_mod_format("RPFM")
        asset = self._require_asset(mod_id)
        pack_path = Path(asset.path)
        if not pack_path.is_file():
            raise ValueError(f"Pack 文件不存在：{pack_path}")
        configured_path = str(self.settings_service.get().get("rpfm_path") or "").strip()
        if configured_path:
            rpfm_path = Path(configured_path)
            if not rpfm_path.is_file():
                raise ValueError(
                    f"设置的 RPFM 可执行文件不存在：{rpfm_path}。请在设置中重新选择 rpfm_ui.exe。"
                )
            try:
                subprocess.Popen(
                    [
                        str(rpfm_path.resolve(strict=False)),
                        str(pack_path.resolve(strict=False)),
                    ]
                )
            except OSError as exc:
                raise ValueError(f"无法启动 RPFM：{exc}") from exc
            return {
                "opened": True,
                "path": str(pack_path.resolve(strict=False)),
                "rpfm_path": str(rpfm_path.resolve(strict=False)),
            }
        self._open_path(pack_path)
        return {"opened": True, "path": str(pack_path.resolve(strict=False))}

    @_requires_idle_game
    def _update_mod_table_schemas(self, mod_ids: list[str], game_id: str = "") -> dict[str, Any]:
        self._require_pack_mod_format("更新表结构")
        active_game = self._active_game().id
        if game_id and game_id != active_game:
            raise ValueError("schemaUpdate.contextChanged")
        if not isinstance(mod_ids, list) or not mod_ids:
            raise ValueError("schemaUpdate.invalidSelection")
        candidates, results, names, seen = [], [], set(), set()
        for selection_index, mod_id in enumerate(dict.fromkeys(map(str, mod_ids))):
            row = {"mod_id": mod_id, "name": mod_id, "selection_index": selection_index}
            try:
                asset = self._require_asset(mod_id)
                path = Path(asset.path).resolve()
                if str(path).casefold() in seen:
                    continue
                seen.add(str(path).casefold())
                row.update(mod_id=asset.id, name=asset.effective_name, path=str(path))
                layout = read_pack_layout(path)
                if layout is None or layout.type_and_flags & 0xF < 3:
                    raise ValueError("schemaUpdate.invalidPack")
                if active_game == "warhammer3" and path.name.casefold() in INTERNAL_RUNTIME_PACK_NAMES:
                    raise ValueError("schemaUpdate.internalPack")
                table_names = {db_table_name(entry.name) for entry in read_pack_index(path)} - {""}
                if table_names:
                    names.update(table_names)
                    candidates.append((path, row))
                else:
                    results.append({**row, "status": "unchanged", "tables": [], "skipped": []})
            except (ValueError, OSError) as exc:
                results.append({**row, "status": "failed", "error": str(exc)})
        schema_info = {"cached": False}
        if candidates:
            schemas, schema_info = load_latest_schema(
                active_game, self.data_dir / "schemas", prefer_bundled=self.interface_language() == "zh-CN"
            )
            paths = self.settings_service.resolve_game_paths()
            if not paths.data_path:
                raise ValueError("schemaUpdate.gameDataMissing")
            try:
                targets = installed_definitions(Path(paths.data_path), names, schemas)
            except ValueError as exc:
                if schema_info.get("bundled") and str(exc) == "schemaUpdate.unknownGameVersion":
                    raise ValueError("schemaUpdate.bundledGameVersion") from exc
                raise
            for path, row in candidates:
                try:
                    outcome = update_mod_schema(path, schemas, targets, self.data_dir / "backups" / "table-schemas" / active_game)
                    results.append({**row, **outcome})
                except (ValueError, OSError) as exc:
                    results.append({**row, "status": "failed", "error": str(exc)})
        results.sort(key=lambda row: row["selection_index"])
        for row in results:
            row.pop("selection_index")
        return {
            "game_id": active_game, "results": results, "schema": schema_info,
            "updated_count": sum(row["status"] == "updated" for row in results),
            "unchanged_count": sum(row["status"] == "unchanged" for row in results),
            "failed_count": sum(row["status"] == "failed" for row in results),
            "partial_count": sum(row["status"] == "partial" for row in results),
            "scan": self._scan_mods(False),
        }

    def _sfo_source_dependencies(self, asset: ModAsset, vanilla_name: str) -> list[Path]:
        installed = list(self._assets.values())
        by_name = {mod.pack_name.casefold(): mod for mod in installed if Path(mod.path).is_file()}
        seen = {asset.id}
        pending = [asset]
        dependencies = []
        for mod in pending:
            if mod.pack_name.casefold() == SFO_PACK:
                raise ValueError("sfoPatch.requiresSfo")
            if mod.id != asset.id:
                dependencies.append(Path(mod.path))
            related = []
            ignore_missing = "missing_dependency" in mod.ignored_warning_codes
            for name in mod.dependency_packs:
                if name.casefold() == vanilla_name.casefold():
                    continue
                dependency = by_name.get(name.casefold())
                if dependency is None:
                    if ignore_missing:
                        continue
                    raise ValueError(f"sfoPatch.missingDependency|{name}")
                related.append(dependency)
            for item in mod.required_workshop_items:
                workshop_id = item.get("workshop_id")
                matches = [other for other in by_name.values() if other.workshop_id == workshop_id]
                if not matches and not ignore_missing:
                    raise ValueError(f"sfoPatch.missingDependency|{item.get('title') or workshop_id}")
                related.extend(matches)
            for dependency in related:
                if dependency.id not in seen:
                    seen.add(dependency.id)
                    pending.append(dependency)
        return dependencies

    @_requires_idle_game
    def _create_sfo_patch(self, mod_id: str) -> dict[str, Any]:
        paths = self.settings_service.resolve_game_paths()
        if paths.game_id != "warhammer3":
            raise ValueError("sfoPatch.unsupportedGame")
        asset = self._require_asset(mod_id)
        source = Path(asset.path)
        if (not source.is_file() or source.suffix.casefold() != ".pack"
                or source.name.casefold() == SFO_PACK or source.stem.casefold().endswith("_sfo")
                or is_internal_feature_mod(asset, paths.game_id)):
            raise ValueError("sfoPatch.invalidSource")
        if not paths.data_path or not (vanilla := Path(paths.data_path) / "db.pack").is_file():
            raise ValueError("sfoPatch.gameDataMissing")
        target = vanilla.with_name(f"!{source.stem}_sfo.pack")
        if target.exists() or any(mod.pack_name.casefold() == target.name.casefold() for mod in self._assets.values()):
            raise ValueError(f"sfoPatch.exists|{target.name}")
        sfo = next((Path(mod.path) for mod in self._assets.values()
                    if mod.pack_name.casefold() == SFO_PACK and Path(mod.path).is_file()), None)
        if sfo is None:
            raise ValueError("sfoPatch.sfoMissing")
        dependencies = self._sfo_source_dependencies(asset, vanilla.name)
        inputs = (source, vanilla, sfo, *dependencies)

        def fingerprint():
            return [(stat.st_size, stat.st_mtime_ns) for path in inputs for stat in (path.stat(),)]

        snapshot = fingerprint()
        entries, reports, skills = build_sfo_patch(source, vanilla, sfo, dependencies)
        if snapshot != fingerprint():
            raise ValueError("sfoPatch.sourceChanged")
        if not entries:
            return {"path": "", "units": reports, "skills": skills}
        title = asset.display_name.strip() or source.stem
        if asset.workshop_id:
            metadata = self.workshop_service.get_many(
                [asset.workshop_id], self.interface_language(), app_id=paths.game_definition.app_id,
            )
            title = str(metadata.get(asset.workshop_id, {}).get("title") or title)
        # The alias is user data, independent of the original MOD's own alias.
        alias = f"{title} SFO补丁"
        patch_id = _asset_id(SOURCE_DATA, target)
        try:
            write_pfh5_pack(target, entries, dependencies=(source.name, sfo.name), overwrite=False)
        except FileExistsError as exc:
            raise ValueError(f"sfoPatch.exists|{target.name}") from exc
        try:
            self.state_repository.save_user_mod_data(patch_id, alias, "")
        except Exception:
            target.unlink()
            raise
        return {
            "path": str(target), "alias": alias, "mod_id": patch_id,
            "units": reports, "skills": skills, "scan": self._scan_mods(False),
        }

    @_requires_idle_game
    def _copy_mod_to_data(self, mod_id: str) -> dict[str, Any]:
        self._require_pack_mod_format("复制到 Data")
        asset = self._require_asset(mod_id)
        source = Path(asset.path)
        if not source.is_file():
            raise ValueError(f"Pack 文件不存在：{source}")
        paths = self.settings_service.resolve_game_paths()
        data_path = Path(paths.data_path) if paths.data_path else Path()
        if not paths.data_path or not data_path.is_dir():
            raise ValueError("Warhammer III Data 目录无效")
        target = data_path / asset.pack_name
        if source.resolve(strict=False) == target.resolve(strict=False):
            return {"copied": False, "already_in_data": True, "target_path": str(target)}
        if target.exists():
            raise ValueError(f"Data 目录中已存在同名 Pack，未覆盖：{target.name}")
        self._atomic_copy(source, target)
        if asset.source == SOURCE_WORKSHOP:
            self._record_data_sync(asset, source, target)
        return {"copied": True, "already_in_data": False, "target_path": str(target)}

    @_requires_idle_game
    def _sync_workshop_to_data(self) -> dict[str, Any]:
        self._require_pack_mod_format("同步到 Data")
        paths = self.settings_service.resolve_game_paths()
        data_path = Path(paths.data_path) if paths.data_path else Path()
        workshop_root = Path(paths.workshop_path) if paths.workshop_path else Path()
        if not paths.data_path or not data_path.is_dir():
            raise ValueError("Warhammer III Data 目录无效")
        if not paths.workshop_path or not workshop_root.is_dir():
            raise ValueError("Steam Workshop 目录无效")
        if not self._assets:
            raise ValueError("请先扫描 MOD，再同步到 Data")

        candidates: dict[str, list[tuple[ModAsset, Path]]] = {}
        for asset in self._assets.values():
            source = self._workshop_source_path(asset, workshop_root)
            if source is None:
                continue
            candidates.setdefault(asset.pack_name.casefold(), []).append((asset, source))

        counts = {
            "total_workshop_files": sum(len(items) for items in candidates.values()),
            "copied": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped_existing": 0,
            "skipped_modified": 0,
            "skipped_conflict": 0,
        }
        details: list[dict[str, str]] = []
        for items in sorted(candidates.values(), key=lambda group: group[0][0].pack_name.casefold()):
            if len(items) != 1:
                counts["skipped_conflict"] += len(items)
                details.append({"pack_name": items[0][0].pack_name, "status": "conflict"})
                continue
            asset, source = items[0]
            target = data_path / asset.pack_name
            record = self.state_repository.get_data_sync_item(
                asset.pack_name, game_id=paths.game_id, target_path=str(target),
            )
            if record and (
                str(record.get("workshop_id") or "") != asset.workshop_id
                or os.path.normcase(str(record.get("source_path") or ""))
                != os.path.normcase(str(source.resolve(strict=False)))
            ):
                record = None
            source_stat = source.stat()
            if target.exists() and record is None:
                counts["skipped_existing"] += 1
                details.append({"pack_name": asset.pack_name, "status": "existing_local"})
                continue
            if target.exists() and record is not None:
                target_stat = target.stat()
                target_matches_record = (
                    int(record.get("target_size") or -1) == target_stat.st_size
                    and int(record.get("target_mtime_ns") or -1) == target_stat.st_mtime_ns
                )
                if not target_matches_record:
                    counts["skipped_modified"] += 1
                    details.append({"pack_name": asset.pack_name, "status": "modified_local"})
                    continue
                source_unchanged = (
                    int(record.get("source_size") or -1) == source_stat.st_size
                    and int(record.get("source_mtime_ns") or -1) == source_stat.st_mtime_ns
                    and os.path.normcase(str(record.get("source_path") or ""))
                    == os.path.normcase(str(source.resolve(strict=False)))
                )
                if source_unchanged:
                    counts["unchanged"] += 1
                    details.append({"pack_name": asset.pack_name, "status": "unchanged"})
                    continue
                action = "updated"
            else:
                action = "copied"

            self._atomic_copy(source, target)
            self._record_data_sync(asset, source, target)
            counts[action] += 1
            details.append({"pack_name": asset.pack_name, "status": action})

        counts["skipped"] = (
            counts["skipped_existing"]
            + counts["skipped_modified"]
            + counts["skipped_conflict"]
        )
        return {**counts, "details": details}

    def _stage_runtime_pack_in_data(
        self,
        source_value: str,
        data_root: Path,
        pack_name: str,
    ) -> Path | None:
        resolved_data_root = data_root.resolve(strict=False)
        if Path(pack_name).name != pack_name or pack_name in {".", ".."}:
            raise ValueError("运行时 Pack 文件名无效")
        target = resolved_data_root / pack_name
        if target.parent.resolve(strict=False) != resolved_data_root:
            raise ValueError("运行时 Pack 目标超出游戏 Data 目录")
        if not source_value:
            target.unlink(missing_ok=True)
            return None

        source = Path(source_value)
        if not source.is_file():
            raise FileNotFoundError(f"运行时 Pack 不存在：{source}")
        if target.is_symlink() or source.resolve(strict=False) != target.resolve(strict=False):
            self._atomic_copy(source, target)
        return target

    @staticmethod
    def _atomic_copy(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
        )
        os.close(handle)
        temporary = Path(temporary_name)
        try:
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _workshop_source_path(asset: ModAsset, workshop_root: Path) -> Path | None:
        root = workshop_root.resolve(strict=False)
        for raw_path in (asset.path, *asset.alternate_paths):
            candidate = Path(raw_path)
            if not candidate.is_file():
                continue
            try:
                candidate.resolve(strict=False).relative_to(root)
            except ValueError:
                continue
            return candidate.resolve(strict=False)
        return None

    def _record_data_sync(self, asset: ModAsset, source: Path, target: Path) -> None:
        source_stat = source.stat()
        target_stat = target.stat()
        self.state_repository.save_data_sync_item(
            asset.pack_name,
            asset.workshop_id,
            str(source.resolve(strict=False)),
            source_stat.st_size,
            source_stat.st_mtime_ns,
            str(target.resolve(strict=False)),
            target_stat.st_size,
            target_stat.st_mtime_ns,
            game_id=self._active_game().id,
        )

    def _require_workshop_asset(self, mod_id: str) -> ModAsset:
        asset = self._require_asset(mod_id)
        if not asset.workshop_id:
            raise ValueError("该 MOD 不是 Workshop 项目")
        return asset

    def _require_publishable_asset(self, mod_id: str, mode: str) -> ModAsset:
        asset = self._require_asset(mod_id)
        sources = set(asset.sources or [asset.source])
        if mode == "upload" and SOURCE_DATA not in sources:
            raise ValueError("只能上传 Data 目录中的自有 MOD")
        if mode == "update" and not asset.workshop_id:
            raise ValueError("Workshop update requires an associated item")
        return asset

    def _require_asset(self, mod_id: str) -> ModAsset:
        canonical_id = self._asset_aliases.get(str(mod_id), str(mod_id))
        asset = self._assets.get(canonical_id)
        if not asset:
            raise ValueError("MOD 不存在或尚未扫描")
        return asset

    def _canonicalize_mod_ids(self, mod_ids: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw_id in mod_ids:
            normalized = str(raw_id)
            if self._is_internal_feature_mod_id(normalized):
                continue
            pending = parse_pending_workshop_mod_id(normalized)
            if pending:
                workshop_id, pack_name = pending
                candidates = sorted(
                    (
                        asset
                        for asset in self._assets.values()
                        if asset.workshop_id == workshop_id
                        and (not pack_name or asset.pack_name.casefold() == pack_name)
                    ),
                    key=lambda asset: (asset.pack_name.casefold(), asset.id),
                )
                canonical_ids = [asset.id for asset in candidates] or [normalized]
            else:
                canonical_ids = [self._asset_aliases.get(normalized, normalized)]
            for canonical in canonical_ids:
                if canonical in seen:
                    continue
                seen.add(canonical)
                result.append(canonical)
        return result

    def _is_internal_feature_mod_id(self, mod_id: str) -> bool:
        game_id = self._active_game().id
        if game_id != "warhammer3":
            return False
        normalized = str(mod_id)
        if any(
            normalized.casefold().endswith(f":{name}")
            for name in INTERNAL_FEATURE_PACK_NAMES
        ):
            return True
        if normalized in self._internal_feature_mod_ids:
            return True
        asset_id = self._asset_aliases.get(normalized, normalized)
        asset = self._assets.get(asset_id)
        if asset is not None and is_internal_feature_mod(asset, game_id):
            return True
        pending = parse_pending_workshop_mod_id(normalized)
        if pending and pending[0] in INTERNAL_FEATURE_WORKSHOP_IDS:
            return True
        return any(
            normalized.startswith(f"steam:{workshop_id}:")
            for workshop_id in INTERNAL_FEATURE_WORKSHOP_IDS
        )

    def _refresh_missing_dependency_warnings(self, enabled_mod_ids: list[str]) -> None:
        self.scanner.refresh_missing_dependency_warnings(
            self._assets.values(),
            self._canonicalize_mod_ids(enabled_mod_ids),
        )

    def _missing_dependency_warnings_payload(self) -> dict[str, list[dict[str, Any]]]:
        return {
            asset.id: [
                warning
                for warning in asset.to_dict()["warnings"]
                if str(warning.get("code") or "") == "missing_dependency"
            ]
            for asset in self._assets.values()
            if any(
                str(warning.get("code") or "") == "missing_dependency"
                for warning in asset.to_dict()["warnings"]
            )
        }

    def _active_order_path(self, game_path: str) -> Path:
        return current_order_path(
            game_path,
            self.state_repository.get_active_order_filename(),
        )

    def _path_health(self, paths: GamePaths) -> dict[str, Any]:
        game_path = paths.game_path
        data_path = paths.data_path
        workshop_path = paths.workshop_path
        game = Path(game_path) if game_path else Path()
        data = Path(data_path) if data_path else Path()
        workshop = Path(workshop_path) if workshop_path else Path()
        executable = Path(paths.executable_path) if paths.executable_path else Path()
        launch_executable = (
            game / Path(paths.game_definition.launch_executable_name)
            if game_path and paths.game_definition.launch_executable_name
            else executable
        )
        game_ready = (
            bool(game_path)
            and executable.is_file()
            and launch_executable.is_file()
            and data.is_dir()
        )
        return {
            "game_ready": game_ready,
            "game_path_exists": bool(game_path) and game.is_dir(),
            "executable_exists": bool(game_path) and executable.is_file(),
            "launcher_exists": bool(game_path) and launch_executable.is_file(),
            "data_path_exists": bool(data_path) and data.is_dir(),
            "workshop_path_exists": bool(workshop_path) and workshop.is_dir(),
        }

    @staticmethod
    def _open_path(path: Path) -> None:
        if not path.exists():
            raise ValueError(f"路径不存在：{path}")
        if os.name == "nt":
            os.startfile(str(path))
        elif os.name == "posix":
            command = ["open", str(path)] if os.uname().sysname == "Darwin" else ["xdg-open", str(path)]
            subprocess.Popen(command)
        else:
            raise ValueError("当前系统不支持打开路径")

    @staticmethod
    def _open_uri(uri: str) -> None:
        normalized = str(uri or "").strip()
        parsed = urlparse(normalized)
        if parsed.scheme.casefold() != "steam" or not parsed.netloc:
            raise ValueError("只允许打开有效的 Steam 链接")
        if os.name == "nt":
            os.startfile(normalized)
        elif os.name == "posix":
            command = ["open", normalized] if os.uname().sysname == "Darwin" else ["xdg-open", normalized]
            subprocess.Popen(command)
        else:
            raise ValueError("当前系统不支持打开 Steam 链接")

    @staticmethod
    def _reveal_file(path: Path) -> None:
        if not path.is_file():
            raise ValueError(f"文件不存在：{path}")
        resolved = path.resolve(strict=False)
        if os.name == "nt":
            # Explorer parses /select from the raw command line rather than via
            # the normal argv rules. Keeping the quotes after the comma avoids
            # falling back to the user's Documents folder for paths with spaces.
            subprocess.Popen(f'explorer.exe /select,"{resolved}"')
            return
        API._open_path(resolved.parent)
