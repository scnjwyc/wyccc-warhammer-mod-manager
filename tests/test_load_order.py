from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.constants import SOURCE_DATA, SOURCE_WORKSHOP
from backend.load_order import (
    LoadOrderService,
    current_order_path,
    file_token,
    insert_by_default_load_order,
)
from tests.helpers import make_asset, write_pack


class LoadOrderTests(unittest.TestCase):
    def test_build_plan_renders_ascii_aliases_for_unicode_game_and_workshop_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "中文 Steam 库"
            game = root / "Total War WARHAMMER III"
            data = game / "data"
            workshop_root = root / "steamapps" / "workshop" / "content" / "1142710"
            workshop_item = workshop_root / "123"
            pack = write_pack(workshop_item / "workshop.pack")
            asset = make_asset(pack, "workshop", SOURCE_WORKSHOP, "123")
            game.mkdir(parents=True)

            game_root = game.resolve()
            resolved_workshop_root = workshop_root.resolve()

            def map_path(path: str | Path) -> str:
                candidate = Path(path).resolve(strict=False)
                if candidate.is_relative_to(game_root):
                    return str(Path("Z:\\") / candidate.relative_to(game_root))
                if candidate.is_relative_to(resolved_workshop_root):
                    return str(Path("Y:\\") / candidate.relative_to(resolved_workshop_root))
                return str(candidate)

            plan = LoadOrderService(root / "backups").build_plan(
                str(game),
                str(data),
                {asset.id: asset},
                [asset.id],
                path_mapper=map_path,
            )

        self.assertEqual(plan.target_path, r"Z:\used_mods.txt")
        self.assertEqual(plan.working_directories, [r"Y:\123"])
        self.assertIn('add_working_directory "Y:\\123";', plan.content)
        self.assertFalse(any(ord(character) > 127 for character in plan.content))

    def test_build_write_and_import_used_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "game"
            data = game / "data"
            workshop_item = root / "workshop" / "123"
            backup_dir = root / "backups"
            game.mkdir()

            data_pack = write_pack(data / "local.pack")
            first_pack = write_pack(workshop_item / "first.pack")
            second_pack = write_pack(workshop_item / "second.pack")
            assets = {
                "workshop-first": make_asset(
                    first_pack, "workshop-first", SOURCE_WORKSHOP, "123"
                ),
                "local": make_asset(data_pack, "local", SOURCE_DATA),
                "workshop-second": make_asset(
                    second_pack, "workshop-second", SOURCE_WORKSHOP, "123"
                ),
            }

            old_order = game / "used_mods.txt"
            old_order.write_text('mod "old.pack";\r\n', encoding="utf-8", newline="")
            old_token = file_token(old_order)
            service = LoadOrderService(backup_dir)
            plan = service.build_plan(
                str(game),
                str(data),
                assets,
                ["workshop-first", "local", "workshop-second", "workshop-first"],
            )

            expected = (
                f'add_working_directory "{workshop_item.resolve()}";\r\n'
                'mod "first.pack";\r\n'
                'mod "local.pack";\r\n'
                'mod "second.pack";\r\n'
            )
            self.assertEqual(plan.content, expected)
            self.assertEqual(plan.working_directories, [str(workshop_item.resolve())])
            self.assertEqual(
                plan.ordered_mod_ids,
                ["workshop-first", "local", "workshop-second"],
            )

            written_plan, backup_path, new_token = service.write_plan(plan, old_token)
            self.assertEqual(Path(written_plan.target_path), old_order.resolve())
            self.assertEqual(old_order.read_bytes(), expected.encode("utf-8"))
            self.assertTrue(Path(backup_path).is_file())
            self.assertNotEqual(new_token, old_token)
            self.assertEqual(
                service.import_disk_order(str(game), list(assets.values())),
                ["workshop-first", "local", "workshop-second"],
            )

    def test_write_rejects_a_stale_order_token(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "game"
            data = game / "data"
            pack = write_pack(data / "local.pack")
            game.mkdir(exist_ok=True)
            order_file = game / "used_mods.txt"
            order_file.write_text('mod "before.pack";\n', encoding="utf-8")
            stale_token = file_token(order_file)

            service = LoadOrderService(root / "backups")
            asset = make_asset(pack, "local", SOURCE_DATA)
            plan = service.build_plan(str(game), str(data), {"local": asset}, ["local"])
            order_file.write_text('mod "changed.pack";\n', encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "其他程序修改"):
                service.write_plan(plan, stale_token)

    def test_fallback_file_remains_the_active_import_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "game"
            data = game / "data"
            pack = write_pack(data / "local.pack")
            game.mkdir(exist_ok=True)
            old_primary = game / "used_mods.txt"
            old_primary.write_text('mod "old.pack";\r\n', encoding="utf-8", newline="")

            service = LoadOrderService(root / "backups")
            asset = make_asset(pack, "local", SOURCE_DATA)
            plan = service.build_plan(str(game), str(data), {"local": asset}, ["local"])
            original_write = LoadOrderService._atomic_write

            def fail_primary(path: Path, content: str, *, encoding: str = "utf-8") -> Path:
                if path.name == "used_mods.txt":
                    raise OSError("simulated primary failure")
                return original_write(path, content, encoding=encoding)

            with patch.object(LoadOrderService, "_atomic_write", side_effect=fail_primary):
                written, _, token = service.write_plan(plan, file_token(old_primary))

            self.assertEqual(Path(written.target_path).name, "my_mods.txt")
            self.assertEqual(
                current_order_path(str(game), "my_mods.txt").name,
                "my_mods.txt",
            )
            self.assertEqual(
                service.import_disk_order(str(game), [asset], "my_mods.txt"),
                ["local"],
            )
            self.assertEqual(token, file_token(game / "my_mods.txt"))

    def test_shogun_order_uses_utf16le_and_can_be_imported_again(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = root / "Total War SHOGUN 2"
            data = game / "data"
            pack = write_pack(data / "samurai.pack", magic=b"PFH3")
            game.mkdir(exist_ok=True)
            asset = make_asset(pack, "samurai", SOURCE_DATA)
            service = LoadOrderService(root / "backups")
            plan = service.build_plan(str(game), str(data), {asset.id: asset}, [asset.id])

            written, _, _ = service.write_plan(plan, encoding="utf-16le")

            self.assertEqual(
                Path(written.target_path).read_bytes(),
                plan.content.encode("utf-16le"),
            )
            self.assertEqual(
                service.import_disk_order(str(game), [asset]),
                [asset.id],
            )

    def test_insert_by_default_load_order_ignores_manually_top_or_bottom_relocated_mods(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            specs = {
                "unique": "!!!!!!!!!!!!!!!!!Unique_Faction_UI_III.pack",
                "landmark": "!!!!!!!!!!landmark_comp_cn.pack",
                "settlement": "!!!!!!!!!Settlement_Capture_Pics.pack",
                "combine": "!!!!!!!COMBINE_ALL_CN.pack",
                "ttcn": "TTCN-ZAXIANG.pack",
                "tbf": "tbf_shared_defeat_traits.pack",
                "wyccc": "wyccc_mod_manager.pack",
                "alpha": "alpha_units.pack",
                "mid_bang": "!!!!!!!!!!!!super_patch.pack",
                "ultra_bang": "!!!!!!!!!!!!!!!!!!!!ultra_top.pack",
                "bottom_bang": "!bottom_override.pack",
            }
            assets = {
                mod_id: make_asset(root / pack_name, mod_id, SOURCE_WORKSHOP, str(index))
                for index, (mod_id, pack_name) in enumerate(specs.items(), start=1)
            }

            order = ["ttcn", "unique", "landmark", "settlement", "combine"]
            order = insert_by_default_load_order(order, "tbf", assets)
            self.assertEqual(order, ["ttcn", "unique", "landmark", "settlement", "combine", "tbf"])

            order = insert_by_default_load_order(order, "wyccc", assets)
            self.assertEqual(
                order,
                ["ttcn", "unique", "landmark", "settlement", "combine", "tbf", "wyccc"],
            )

            order = insert_by_default_load_order(order, "alpha", assets)
            self.assertEqual(
                order,
                ["ttcn", "unique", "landmark", "settlement", "combine", "alpha", "tbf", "wyccc"],
            )

            order = insert_by_default_load_order(order, "mid_bang", assets)
            self.assertEqual(
                order,
                [
                    "ttcn",
                    "unique",
                    "mid_bang",
                    "landmark",
                    "settlement",
                    "combine",
                    "alpha",
                    "tbf",
                    "wyccc",
                ],
            )

            order = insert_by_default_load_order(order, "ultra_bang", assets)
            self.assertEqual(
                order,
                [
                    "ttcn",
                    "ultra_bang",
                    "unique",
                    "mid_bang",
                    "landmark",
                    "settlement",
                    "combine",
                    "alpha",
                    "tbf",
                    "wyccc",
                ],
            )

            # Bottom-pinned early-alphabet pack stays at the bottom
            bottom_order = ["alpha", "tbf", "bottom_bang"]
            self.assertEqual(
                insert_by_default_load_order(bottom_order, "wyccc", assets),
                ["alpha", "tbf", "wyccc", "bottom_bang"],
            )


if __name__ == "__main__":
    unittest.main()
