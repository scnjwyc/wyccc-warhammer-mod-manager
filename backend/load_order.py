from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .constants import SOURCE_DATA
from .models import LaunchPlan, ModAsset

_MOD_LINE_RE = re.compile(r'^\s*mod\s+"([^"]+)"\s*;', re.IGNORECASE | re.MULTILINE)


def file_token(path: Path) -> str:
    if not path.is_file():
        return "missing"
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}:{digest.hexdigest()}"


def current_order_path(game_path: str, preferred_name: str = "") -> Path:
    primary = Path(game_path) / "used_mods.txt"
    fallback = Path(game_path) / "my_mods.txt"
    if preferred_name in {primary.name, fallback.name}:
        preferred = Path(game_path) / preferred_name
        if preferred.is_file():
            return preferred
    return primary if primary.is_file() or not fallback.is_file() else fallback


def default_load_order_key(asset: ModAsset) -> tuple[str, str]:
    return (asset.pack_name.lower(), asset.id.lower())


def insert_by_default_load_order(
    ordered_ids: list[str],
    mod_id: str,
    assets: dict[str, ModAsset],
) -> list[str]:
    if not mod_id or mod_id in ordered_ids:
        return list(ordered_ids)
    candidate = assets.get(mod_id)
    if candidate is None:
        return [*ordered_ids, mod_id]

    known: list[tuple[int, tuple[str, str]]] = [
        (index, default_load_order_key(asset))
        for index, existing_id in enumerate(ordered_ids)
        if (asset := assets.get(existing_id)) is not None
    ]
    if not known:
        return [*ordered_ids, mod_id]

    tail_known_indices: list[int] = []
    prev_known_index = [-1] * len(known)
    for i, (_, key) in enumerate(known):
        low = 0
        high = len(tail_known_indices)
        while low < high:
            mid = (low + high) // 2
            if known[tail_known_indices[mid]][1] < key:
                low = mid + 1
            else:
                high = mid
        if low > 0:
            prev_known_index[i] = tail_known_indices[low - 1]
        if low == len(tail_known_indices):
            tail_known_indices.append(i)
        else:
            tail_known_indices[low] = i

    backbone: list[tuple[int, tuple[str, str]]] = []
    cursor = tail_known_indices[-1]
    while cursor >= 0:
        backbone.append(known[cursor])
        cursor = prev_known_index[cursor]
    backbone.reverse()

    candidate_key = default_load_order_key(candidate)
    slot = next(
        (index for index, (_, key) in enumerate(backbone) if candidate_key < key),
        -1,
    )
    if slot < 0:
        insert_at = backbone[-1][0] + 1
    elif slot == 0:
        insert_at = backbone[0][0]
    else:
        left_index = backbone[slot - 1][0]
        right_index, right_key = backbone[slot]
        insert_at = right_index
        for index in range(left_index + 1, right_index):
            displaced = assets.get(ordered_ids[index])
            if displaced is not None and default_load_order_key(displaced) > right_key:
                insert_at = index
                break

    next_ids = list(ordered_ids)
    next_ids.insert(insert_at, mod_id)
    return next_ids


class LoadOrderService:
    def __init__(self, backup_dir: Path):
        self.backup_dir = Path(backup_dir)

    @contextmanager
    def rollback_on_error(self, game_path: str):
        """Restore both possible order files, including their tokens, if saving fails."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="order-rollback-", dir=self.backup_dir) as directory:
            snapshots = {}
            for name in ("used_mods.txt", "my_mods.txt"):
                target = Path(game_path) / name
                snapshot = Path(directory) / name
                if target.is_file():
                    shutil.copy2(target, snapshot)
                snapshots[target] = snapshot
            try:
                yield
            except Exception:
                for target, snapshot in snapshots.items():
                    if snapshot.is_file():
                        if file_token(target) == file_token(snapshot):
                            continue
                        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.rollback")
                        try:
                            shutil.copy2(snapshot, temporary)
                            os.replace(temporary, target)
                        finally:
                            temporary.unlink(missing_ok=True)
                    else:
                        target.unlink(missing_ok=True)
                raise

    def import_disk_order(
        self,
        game_path: str,
        mods: list[ModAsset],
        preferred_name: str = "",
    ) -> list[str]:
        if not game_path:
            return []
        source_path = current_order_path(game_path, preferred_name)
        return self.import_order_file(source_path, mods)

    @staticmethod
    def import_order_file(source_path: Path, mods: list[ModAsset]) -> list[str]:
        if not source_path.is_file():
            return []
        try:
            raw_content = source_path.read_bytes()
        except OSError:
            return []
        if raw_content.startswith((b"\xff\xfe", b"\xfe\xff")):
            content = raw_content.decode("utf-16", errors="replace")
        elif raw_content and raw_content[1::2].count(0) * 4 >= len(raw_content):
            content = raw_content.decode("utf-16le", errors="replace")
        else:
            content = raw_content.decode("utf-8-sig", errors="replace")
        by_name: dict[str, list[ModAsset]] = {}
        for mod in mods:
            by_name.setdefault(mod.pack_name.casefold(), []).append(mod)
        result: list[str] = []
        for pack_name in _MOD_LINE_RE.findall(content):
            candidates = by_name.get(Path(pack_name).name.casefold(), [])
            if not candidates:
                continue
            selected = sorted(candidates, key=lambda item: (item.source != SOURCE_DATA, item.id))[0]
            if selected.id not in result:
                result.append(selected.id)
        return result

    def build_plan(
        self,
        game_path: str,
        data_path: str,
        assets: dict[str, ModAsset],
        ordered_mod_ids: list[str],
        target_name: str = "used_mods.txt",
        *,
        path_mapper: Callable[[str | Path], str] | None = None,
    ) -> LaunchPlan:
        if not game_path:
            raise ValueError("尚未设置游戏目录")
        normalized_ids = list(dict.fromkeys(ordered_mod_ids))
        selected: list[ModAsset] = []
        missing_ids: list[str] = []
        for mod_id in normalized_ids:
            asset = assets.get(mod_id)
            if not asset or not Path(asset.path).is_file():
                missing_ids.append(mod_id)
                continue
            if '"' in asset.pack_name or '"' in asset.directory:
                raise ValueError(f"Pack 路径包含不支持的引号：{asset.path}")
            selected.append(asset)
        if missing_ids:
            raise ValueError(f"以下启用项已不存在：{', '.join(missing_ids[:5])}")

        selected_names: set[str] = set()
        for asset in selected:
            key = asset.pack_name.casefold()
            if key in selected_names:
                raise ValueError(f"不能同时启用多个同名 Pack：{asset.pack_name}")
            selected_names.add(key)

        data_root = Path(data_path).resolve(strict=False) if data_path else Path()
        working_directories: list[str] = []
        seen_directories: set[str] = set()
        for asset in selected:
            directory = Path(asset.directory).resolve(strict=False)
            is_data_root = bool(data_path) and (
                os.path.normcase(str(directory)) == os.path.normcase(str(data_root))
            )
            if asset.source == SOURCE_DATA and is_data_root:
                continue
            key = os.path.normcase(str(directory))
            if key not in seen_directories:
                seen_directories.add(key)
                working_directories.append(
                    path_mapper(directory) if path_mapper else str(directory)
                )

        lines = [f'add_working_directory "{directory}";' for directory in working_directories]
        lines.extend(f'mod "{asset.pack_name}";' for asset in selected)
        content = "\r\n".join(lines)
        if content:
            content += "\r\n"
        target_root = path_mapper(game_path) if path_mapper else str(
            Path(game_path).resolve(strict=False)
        )
        target_path = str(Path(target_root) / target_name)
        return LaunchPlan(
            ordered_mod_ids=[asset.id for asset in selected],
            working_directories=working_directories,
            pack_names=[asset.pack_name for asset in selected],
            content=content,
            target_path=target_path,
        )

    def write_plan(
        self,
        plan: LaunchPlan,
        expected_token: str = "",
        comparison_path: Path | None = None,
        encoding: str = "utf-8",
    ) -> tuple[LaunchPlan, str, str]:
        primary = Path(plan.target_path)
        comparison_path = comparison_path or current_order_path(str(primary.parent))
        if expected_token and file_token(comparison_path) != expected_token:
            raise ValueError("加载清单已被其他程序修改，请重新扫描后再保存")
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = ""
        if comparison_path.is_file():
            seconds = time.strftime("%Y%m%d-%H%M%S")
            stamp = f"{seconds}-{time.time_ns() % 1_000_000_000:09d}"
            backup = self.backup_dir / f"{comparison_path.stem}-{stamp}.txt"
            shutil.copy2(comparison_path, backup)
            backup_path = str(backup)

        try:
            written_path = self._atomic_write(primary, plan.content, encoding=encoding)
        except OSError:
            fallback = primary.with_name("my_mods.txt")
            written_path = self._atomic_write(fallback, plan.content, encoding=encoding)
            plan = LaunchPlan(
                ordered_mod_ids=plan.ordered_mod_ids,
                working_directories=plan.working_directories,
                pack_names=plan.pack_names,
                content=plan.content,
                target_path=str(fallback),
            )
        return plan, backup_path, file_token(written_path)

    @staticmethod
    def _atomic_write(path: Path, content: str, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        unique = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}"
        temp = path.with_name(f".{path.name}.{unique}.tmp")
        data = content.encode(encoding)
        try:
            with temp.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
            if path.read_bytes() != data:
                raise OSError(f"写入后校验失败：{path}")
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        return path
