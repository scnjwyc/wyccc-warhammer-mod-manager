from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.api import API
from backend.models import ModAsset
from backend.storage import StateRepository
from tests.helpers import make_asset


class PlaysetBatchAddTests(unittest.TestCase):
    def _build_api(self, root: Path) -> API:
        api = API(data_dir=root / "app")
        assets = [
            make_asset(root / "a_core.pack", "steam:101:a_core.pack", "workshop", workshop_id="101"),
            make_asset(root / "m_mid.pack", "steam:102:m_mid.pack", "workshop", workshop_id="102"),
            make_asset(root / "z_last.pack", "steam:103:z_last.pack", "workshop", workshop_id="103"),
            make_asset(
                root / "!top_priority.pack",
                "steam:104:!top_priority.pack",
                "workshop",
                workshop_id="104",
            ),
        ]
        # Give m_mid an alternate_id to test canonical deduplication across playsets
        mid_asset = ModAsset(**{**assets[1].__dict__, "alternate_ids": ["legacy:m_mid.pack"]})
        assets[1] = mid_asset
        api._assets = {asset.id: asset for asset in assets}
        api._asset_aliases = {
            "legacy:m_mid.pack": mid_asset.id,
        }
        return api

    def test_update_multiple_playsets_is_atomic_and_syncs_current_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = StateRepository(Path(temporary) / "state.db")
            p1 = repo.create_playset("战役一", ["mod_a"])
            p2 = repo.create_playset("战役二", ["mod_b"])
            repo.switch_playset(p1["id"])

            updated = repo.update_multiple_playsets(
                {
                    p1["id"]: ["mod_a", "mod_c"],
                    p2["id"]: ["mod_b", "mod_c"],
                }
            )
            by_id = {item["id"]: item["mod_ids"] for item in updated}
            self.assertEqual(by_id[p1["id"]], ["mod_a", "mod_c"])
            self.assertEqual(by_id[p2["id"]], ["mod_b", "mod_c"])
            self.assertEqual(repo.get_enabled_order(), ["mod_a", "mod_c"])

            # Atomic rollback if any playset_id is invalid
            with self.assertRaises(ValueError):
                repo.update_multiple_playsets(
                    {
                        p1["id"]: ["mod_x"],
                        "non-existent-playset": ["mod_x"],
                    }
                )
            after_failed = {item["id"]: item["mod_ids"] for item in repo.list_playsets()}
            self.assertEqual(after_failed[p1["id"]], ["mod_a", "mod_c"])
            self.assertEqual(after_failed[p2["id"]], ["mod_b", "mod_c"])

    def test_add_single_and_multiple_mods_to_multiple_playsets_preserves_existing_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            api = self._build_api(root)
            asset_by_pack = {asset.pack_name: asset.id for asset in api._assets.values()}
            a_id = asset_by_pack["a_core.pack"]
            m_id = asset_by_pack["m_mid.pack"]
            z_id = asset_by_pack["z_last.pack"]
            top_id = asset_by_pack["!top_priority.pack"]

            # Create playsets:
            # default: [z_id, a_id] (custom hand-tuned order with z before a)
            # p_other: [z_id, "legacy:m_mid.pack", "pending:steam:999:pending.pack"]
            # p_empty: []
            api.state_repository.update_playset("default", [z_id, a_id])
            p_other = api.state_repository.create_playset(
                "联机档",
                [z_id, "legacy:m_mid.pack", "pending:steam:999:pending.pack"],
            )
            p_empty = api.state_repository.create_playset("空白档", [])
            api.state_repository.switch_playset("default")

            # Batch add [m_id, top_id] to p_other and p_empty (NOT current playset)
            res = api._add_mods_to_playsets([m_id, top_id], [p_other["id"], p_empty["id"]], "warhammer3")
            self.assertFalse(res["current_playset_changed"])
            self.assertEqual(res["mod_count"], 2)
            self.assertEqual(res["updated_playset_ids"], [p_other["id"], p_empty["id"]])
            self.assertEqual(res["unchanged_playset_ids"], [])
            # p_other already had legacy:m_mid.pack -> only top_id is added (1), p_empty gets both (2) => 3
            self.assertEqual(res["added_entries_count"], 3)

            by_id = {item["id"]: item["mod_ids"] for item in res["playsets"]}
            # Current playset remains untouched
            self.assertEqual(by_id["default"], [z_id, a_id])
            # p_other keeps z_id at top while inserting top_id before m_id in default order,
            # m_id is canonicalized without duplicating, and pending entries are preserved
            self.assertEqual(
                by_id[p_other["id"]],
                [z_id, top_id, m_id, "pending:steam:999:pending.pack"],
            )
            # p_empty receives both in default load order (!top before m_mid)
            self.assertEqual(by_id[p_empty["id"]], [top_id, m_id])

            # Adding same mods again is idempotent
            repeat = api._add_mods_to_playsets([m_id, top_id], [p_other["id"], p_empty["id"]], "warhammer3")
            self.assertEqual(repeat["updated_playset_ids"], [])
            self.assertEqual(repeat["unchanged_playset_ids"], [p_other["id"], p_empty["id"]])
            self.assertEqual(repeat["added_entries_count"], 0)
            self.assertFalse(repeat["current_playset_changed"])

    def test_add_mods_including_current_playset_reports_current_changed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            api = self._build_api(root)
            asset_by_pack = {asset.pack_name: asset.id for asset in api._assets.values()}
            a_id = asset_by_pack["a_core.pack"]
            z_id = asset_by_pack["z_last.pack"]
            top_id = asset_by_pack["!top_priority.pack"]

            api.state_repository.update_playset("default", [z_id])
            other = api.state_repository.create_playset("备选", [a_id])
            api.state_repository.switch_playset("default")

            res = api._add_mods_to_playsets([top_id], ["default", other["id"]], "warhammer3")
            self.assertTrue(res["current_playset_changed"])
            self.assertEqual(res["ordered_mod_ids"], [top_id, z_id])
            by_id = {item["id"]: item["mod_ids"] for item in res["playsets"]}
            self.assertEqual(by_id["default"], [top_id, z_id])
            self.assertEqual(by_id[other["id"]], [top_id, a_id])

    def test_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            api = self._build_api(root)
            mod_id = next(iter(api._assets))

            with self.assertRaisesRegex(ValueError, "playsetBatch.contextChanged"):
                api._add_mods_to_playsets([mod_id], ["default"], "three_kingdoms")

            with self.assertRaisesRegex(ValueError, "playsetBatch.selectPlaysetsRequired"):
                api._add_mods_to_playsets([mod_id], [], "warhammer3")

            with self.assertRaisesRegex(ValueError, "playsetBatch.selectModsRequired"):
                api._add_mods_to_playsets([], ["default"], "warhammer3")

            with self.assertRaisesRegex(ValueError, "playsetBatch.playsetNotFound"):
                api._add_mods_to_playsets([mod_id], ["missing-playset"], "warhammer3")


if __name__ == "__main__":
    unittest.main()
