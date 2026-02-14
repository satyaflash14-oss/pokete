"""Tests for autosave functionality

Run with: python src/tests/pokete/classes/test_autosave.py
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch, call


def _setup_mocks():
    class FakeRelease:
        SAVEPATH = Path(tempfile.gettempdir())
        VERSION = "1.0.0"

    if "pokete.release" not in sys.modules or not hasattr(
        sys.modules.get("pokete.release", None), "SAVEPATH"
    ):
        sys.modules["pokete.release"] = FakeRelease()


_setup_mocks()

from pokete.classes.autosave import (
    AutoSaveManager,
    BattleOutcome,
    CorruptedSaveError,
    CorruptedSaveInfo,
    InvalidFigureError,
    SaveError,
    SaveResult,
    autosave_after_battle,
    autosave_manager,
)


class FakeFigure:
    """Test double for Figure object"""

    def __init__(
        self,
        name="TestPlayer",
        char="a",
        x=5,
        y=10,
        pokes=None,
        inv=None,
        money=100,
        caught_pokes=None,
        visited_maps=None,
        used_npcs=None,
    ):
        self.name = name
        self.char = char
        self.x = x
        self.y = y
        self.pokes = pokes if pokes is not None else [FakePoke()]
        self.caught_pokes = caught_pokes or ["steini"]
        self.visited_maps = visited_maps or ["playmap_1"]
        self.used_npcs = used_npcs or []
        self._inv = inv or {"poketeball": 5}
        self._money = money

        self.map = MagicMock()
        self.map.name = "playmap_1"
        self.oldmap = MagicMock()
        self.oldmap.name = "playmap_1"
        self.last_center_map = MagicMock()
        self.last_center_map.name = "playmap_1"

    def get_inv(self):
        return self._inv

    def get_money(self):
        return self._money


class FakePoke:
    """Test double for Poke object"""

    def __init__(self, name="steini", identifier="steini"):
        self.name = name
        self.identifier = identifier

    def dict(self):
        return {"name": self.name, "xp": 50, "hp": 20, "ap": [10, 10]}


# =============================================================================
# SaveResult Tests
# =============================================================================

class TestSaveResult(unittest.TestCase):
    def test_ok_result(self):
        path = Path("/tmp/test.json")
        result = SaveResult.ok(path)
        
        self.assertTrue(result.success)
        self.assertEqual(result.save_path, path)
        self.assertIsNone(result.error_message)
        self.assertFalse(result.used_recovery_path)

    def test_ok_result_with_recovery(self):
        path = Path("/tmp/recovery.json")
        result = SaveResult.ok(path, used_recovery=True)
        
        self.assertTrue(result.success)
        self.assertEqual(result.save_path, path)
        self.assertTrue(result.used_recovery_path)

    def test_failed_result(self):
        result = SaveResult.failed("Something went wrong")
        
        self.assertFalse(result.success)
        self.assertIsNone(result.save_path)
        self.assertEqual(result.error_message, "Something went wrong")
        self.assertFalse(result.used_recovery_path)


# =============================================================================
# BattleOutcome Tests
# =============================================================================

class TestBattleOutcome(unittest.TestCase):
    def test_all_outcomes_exist(self):
        self.assertIsNotNone(BattleOutcome.PLAYER_WIN_DEFEAT)
        self.assertIsNotNone(BattleOutcome.PLAYER_WIN_CAPTURE)
        self.assertIsNotNone(BattleOutcome.PLAYER_LOSS)
        self.assertIsNotNone(BattleOutcome.PLAYER_FLED)
        self.assertIsNotNone(BattleOutcome.BATTLE_INTERRUPTED)

    def test_outcomes_are_distinct(self):
        outcomes = [
            BattleOutcome.PLAYER_WIN_DEFEAT,
            BattleOutcome.PLAYER_WIN_CAPTURE,
            BattleOutcome.PLAYER_LOSS,
            BattleOutcome.PLAYER_FLED,
            BattleOutcome.BATTLE_INTERRUPTED,
        ]
        self.assertEqual(len(outcomes), len(set(outcomes)))


# =============================================================================
# Autosave Trigger Tests - CRITICAL BEHAVIOR
# =============================================================================

class TestAutosaveTriggerBehavior(unittest.TestCase):
    """Tests that verify EXACTLY which outcomes trigger autosave"""

    def setUp(self):
        self.manager = AutoSaveManager()

    def test_player_win_defeat_triggers_autosave(self):
        """Defeating enemy in combat MUST trigger autosave"""
        self.assertTrue(
            self.manager.should_autosave_for_outcome(BattleOutcome.PLAYER_WIN_DEFEAT)
        )

    def test_player_win_capture_triggers_autosave(self):
        """Capturing enemy pokemon MUST trigger autosave"""
        self.assertTrue(
            self.manager.should_autosave_for_outcome(BattleOutcome.PLAYER_WIN_CAPTURE)
        )

    def test_player_loss_does_not_trigger_autosave(self):
        """Player losing MUST NOT trigger autosave"""
        self.assertFalse(
            self.manager.should_autosave_for_outcome(BattleOutcome.PLAYER_LOSS)
        )

    def test_player_fled_does_not_trigger_autosave(self):
        """Player running away MUST NOT trigger autosave"""
        self.assertFalse(
            self.manager.should_autosave_for_outcome(BattleOutcome.PLAYER_FLED)
        )

    def test_battle_interrupted_does_not_trigger_autosave(self):
        """Interrupted battle MUST NOT trigger autosave"""
        self.assertFalse(
            self.manager.should_autosave_for_outcome(BattleOutcome.BATTLE_INTERRUPTED)
        )

    def test_only_two_outcomes_trigger_autosave(self):
        """Verify exactly 2 outcomes trigger autosave"""
        triggering = [
            o for o in BattleOutcome
            if self.manager.should_autosave_for_outcome(o)
        ]
        self.assertEqual(len(triggering), 2)
        self.assertIn(BattleOutcome.PLAYER_WIN_DEFEAT, triggering)
        self.assertIn(BattleOutcome.PLAYER_WIN_CAPTURE, triggering)


class TestAutosaveAfterBattleFunction(unittest.TestCase):
    """Tests for the autosave_after_battle function"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.original_provider = autosave_manager._save_path_provider
        autosave_manager._save_path_provider = lambda: Path(self.temp_dir)
        autosave_manager._pending_corrupted_save = None

    def tearDown(self):
        autosave_manager._save_path_provider = self.original_provider
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_rejects_non_battleoutcome_type(self):
        """Must reject non-BattleOutcome values"""
        figure = FakeFigure()
        
        with self.assertRaises(TypeError) as ctx:
            autosave_after_battle(figure, outcome="win")
        self.assertIn("must be BattleOutcome", str(ctx.exception))

    def test_rejects_boolean_for_outcome(self):
        """Must reject boolean (old API) for outcome"""
        figure = FakeFigure()
        
        with self.assertRaises(TypeError) as ctx:
            autosave_after_battle(figure, outcome=True)
        self.assertIn("must be BattleOutcome", str(ctx.exception))

    @patch("pokete.classes.autosave.autosave_manager.save")
    def test_saves_on_player_win_defeat(self, mock_save):
        """Must save when player defeats enemy"""
        mock_save.return_value = SaveResult.ok(Path("/tmp/test.json"))
        figure = FakeFigure()

        result = autosave_after_battle(figure, BattleOutcome.PLAYER_WIN_DEFEAT)

        self.assertTrue(result.success)
        mock_save.assert_called_once_with(figure)

    @patch("pokete.classes.autosave.autosave_manager.save")
    def test_saves_on_player_win_capture(self, mock_save):
        """Must save when player captures pokemon"""
        mock_save.return_value = SaveResult.ok(Path("/tmp/test.json"))
        figure = FakeFigure()

        result = autosave_after_battle(figure, BattleOutcome.PLAYER_WIN_CAPTURE)

        self.assertTrue(result.success)
        mock_save.assert_called_once_with(figure)

    @patch("pokete.classes.autosave.autosave_manager.save")
    def test_does_not_save_on_player_loss(self, mock_save):
        """Must NOT save when player loses"""
        figure = FakeFigure()

        result = autosave_after_battle(figure, BattleOutcome.PLAYER_LOSS)

        self.assertFalse(result.success)
        self.assertIn("does not trigger", result.error_message)
        mock_save.assert_not_called()

    @patch("pokete.classes.autosave.autosave_manager.save")
    def test_does_not_save_on_player_fled(self, mock_save):
        """Must NOT save when player flees"""
        figure = FakeFigure()

        result = autosave_after_battle(figure, BattleOutcome.PLAYER_FLED)

        self.assertFalse(result.success)
        mock_save.assert_not_called()

    @patch("pokete.classes.autosave.autosave_manager.save")
    def test_does_not_save_on_battle_interrupted(self, mock_save):
        """Must NOT save on interrupted battle"""
        figure = FakeFigure()

        result = autosave_after_battle(figure, BattleOutcome.BATTLE_INTERRUPTED)

        self.assertFalse(result.success)
        mock_save.assert_not_called()


# =============================================================================
# Corrupted Save Handling Tests - CRITICAL BEHAVIOR
# =============================================================================

class TestCorruptedSaveNeverOverwritten(unittest.TestCase):
    """Tests that verify corrupted saves are NEVER overwritten"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = AutoSaveManager(
            save_path_provider=lambda: Path(self.temp_dir)
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_corrupted_save(self, content="{ invalid json"):
        """Helper to create a corrupted save file"""
        save_file = Path(self.temp_dir) / "pokete.json"
        with open(save_file, "w") as f:
            f.write(content)
        return save_file

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_corrupted_save_not_overwritten(self, mock_build):
        """Corrupted save file must NEVER be overwritten"""
        corrupted_file = self._create_corrupted_save()
        original_content = corrupted_file.read_text()

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        result = self.manager.save(figure)

        # Original corrupted file must be unchanged
        self.assertEqual(corrupted_file.read_text(), original_content)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_corrupted_save_triggers_recovery_file(self, mock_build):
        """When save is corrupted, new save goes to recovery file"""
        self._create_corrupted_save()

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        result = self.manager.save(figure)

        self.assertTrue(result.success)
        self.assertTrue(result.used_recovery_path)
        self.assertEqual(result.save_path, self.manager.recovery_file_path)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_recovery_file_contains_new_data(self, mock_build):
        """Recovery file must contain the new save data"""
        self._create_corrupted_save()

        mock_build.return_value = {
            "user": "NewPlayer", "ver": "1.0", "map": "new_map",
            "x": 99, "y": 88, "pokes": {}
        }

        figure = FakeFigure()
        self.manager.save(figure)

        recovery_file = self.manager.recovery_file_path
        self.assertTrue(recovery_file.exists())
        
        with open(recovery_file) as f:
            data = json.load(f)
        self.assertEqual(data["user"], "NewPlayer")
        self.assertEqual(data["map"], "new_map")

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_corrupted_save_sets_pending_warning(self, mock_build):
        """Corrupted save must set pending warning for UI"""
        self._create_corrupted_save()

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        self.manager.save(figure)

        self.assertTrue(self.manager.has_pending_corrupted_save)
        self.assertIsNotNone(self.manager.pending_corrupted_save)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_corrupted_save_warning_contains_details(self, mock_build):
        """Corrupted save warning must contain useful details"""
        self._create_corrupted_save()

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        self.manager.save(figure)

        info = self.manager.pending_corrupted_save
        self.assertIsInstance(info, CorruptedSaveInfo)
        self.assertEqual(info.file_path, self.manager.save_file_path)
        self.assertIn("JSON", info.corruption_reason)
        self.assertEqual(info.recovery_path, self.manager.recovery_file_path)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_corrupted_save_callback_is_called(self, mock_build):
        """Corrupted save callback must be invoked"""
        self._create_corrupted_save()

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        callback = MagicMock()
        self.manager.set_corrupted_save_callback(callback)

        figure = FakeFigure()
        self.manager.save(figure)

        callback.assert_called_once()
        call_arg = callback.call_args[0][0]
        self.assertIsInstance(call_arg, CorruptedSaveInfo)

    def test_clear_corrupted_save_warning(self):
        """Must be able to clear warning after user acknowledges"""
        self.manager._pending_corrupted_save = CorruptedSaveInfo(
            file_path=Path("/tmp/test"),
            corruption_reason="test",
            recovery_path=Path("/tmp/recovery"),
        )

        self.assertTrue(self.manager.has_pending_corrupted_save)
        self.manager.clear_corrupted_save_warning()
        self.assertFalse(self.manager.has_pending_corrupted_save)


class TestCorruptedSaveDetection(unittest.TestCase):
    """Tests for detecting various types of corruption"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = AutoSaveManager(
            save_path_provider=lambda: Path(self.temp_dir)
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_detects_invalid_json(self):
        """Must detect invalid JSON as corruption"""
        save_file = Path(self.temp_dir) / "pokete.json"
        with open(save_file, "w") as f:
            f.write("{ not valid json }")

        is_corrupted, reason = self.manager.check_save_corruption()
        self.assertTrue(is_corrupted)
        self.assertIn("JSON", reason)

    def test_detects_missing_required_fields(self):
        """Must detect missing fields as corruption"""
        save_file = Path(self.temp_dir) / "pokete.json"
        with open(save_file, "w") as f:
            json.dump({"user": "Test"}, f)

        is_corrupted, reason = self.manager.check_save_corruption()
        self.assertTrue(is_corrupted)
        self.assertIn("Missing", reason)

    def test_detects_wrong_field_types(self):
        """Must detect wrong field types as corruption"""
        save_file = Path(self.temp_dir) / "pokete.json"
        with open(save_file, "w") as f:
            json.dump({
                "user": 123,  # Should be string
                "ver": "1.0",
                "map": "m",
                "x": 1,
                "y": 1,
                "pokes": {}
            }, f)

        is_corrupted, reason = self.manager.check_save_corruption()
        self.assertTrue(is_corrupted)
        self.assertIn("string", reason)

    def test_valid_save_not_detected_as_corrupted(self):
        """Valid save must NOT be detected as corrupted"""
        save_file = Path(self.temp_dir) / "pokete.json"
        with open(save_file, "w") as f:
            json.dump({
                "user": "Test",
                "ver": "1.0",
                "map": "m",
                "x": 1,
                "y": 1,
                "pokes": {}
            }, f)

        is_corrupted, reason = self.manager.check_save_corruption()
        self.assertFalse(is_corrupted)
        self.assertIsNone(reason)

    def test_no_save_file_not_corrupted(self):
        """Missing save file is NOT corruption"""
        is_corrupted, reason = self.manager.check_save_corruption()
        self.assertFalse(is_corrupted)


# =============================================================================
# Normal Save Behavior Tests
# =============================================================================

class TestNormalSaveBehavior(unittest.TestCase):
    """Tests for normal (non-corrupted) save operations"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = AutoSaveManager(
            save_path_provider=lambda: Path(self.temp_dir)
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_save_creates_backup_first(self, mock_build):
        """Must create backup before writing"""
        # Create existing valid save
        save_file = Path(self.temp_dir) / "pokete.json"
        original_data = {
            "user": "Original", "ver": "1.0", "map": "m",
            "x": 1, "y": 1, "pokes": {}
        }
        with open(save_file, "w") as f:
            json.dump(original_data, f)

        mock_build.return_value = {
            "user": "New", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        self.manager.save(figure)

        # Backup must exist with original data
        backup_file = Path(self.temp_dir) / "pokete.json.backup"
        self.assertTrue(backup_file.exists())
        with open(backup_file) as f:
            backup_data = json.load(f)
        self.assertEqual(backup_data["user"], "Original")

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_save_writes_to_main_file(self, mock_build):
        """Must write to main save file when not corrupted"""
        mock_build.return_value = {
            "user": "Test", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        result = self.manager.save(figure)

        self.assertTrue(result.success)
        self.assertFalse(result.used_recovery_path)
        self.assertEqual(result.save_path, self.manager.save_file_path)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_save_is_atomic(self, mock_build):
        """Save must be atomic - no partial writes"""
        mock_build.return_value = {
            "user": "Test", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        figure = FakeFigure()
        self.manager.save(figure)

        # No temp file should remain
        temp_file = Path(self.temp_dir) / "pokete.json.tmp"
        self.assertFalse(temp_file.exists())

    def test_save_disabled_returns_failure(self):
        """Save when disabled must return failure result"""
        self.manager.enabled = False
        figure = FakeFigure()

        result = self.manager.save(figure)

        self.assertFalse(result.success)
        self.assertIn("disabled", result.error_message)


# =============================================================================
# Figure Validation Tests
# =============================================================================

class TestFigureValidation(unittest.TestCase):
    def setUp(self):
        self.manager = AutoSaveManager()

    def test_none_figure_raises(self):
        """None figure must raise InvalidFigureError"""
        with self.assertRaises(InvalidFigureError):
            self.manager.save(None)

    def test_figure_missing_map_raises(self):
        """Figure with None map must raise"""
        figure = FakeFigure()
        figure.map = None

        with self.assertRaises(InvalidFigureError) as ctx:
            self.manager.save(figure)
        self.assertIn("map is None", str(ctx.exception))

    def test_valid_figure_passes(self):
        """Valid figure must pass validation"""
        figure = FakeFigure()
        is_valid, error = self.manager.validate_figure(figure)
        self.assertTrue(is_valid)


# =============================================================================
# Poke Validation Tests
# =============================================================================

class TestPokeValidation(unittest.TestCase):
    def setUp(self):
        self.manager = AutoSaveManager()

    def test_poke_without_dict_method(self):
        """Poke without dict() must raise SaveError"""
        class BadPoke:
            identifier = "bad"

        with self.assertRaises(SaveError) as ctx:
            self.manager._validate_pokes_for_save([BadPoke()])
        self.assertIn("dict() method", str(ctx.exception))

    def test_poke_without_identifier(self):
        """Poke without identifier must raise SaveError"""
        class BadPoke:
            def dict(self):
                return {}

        with self.assertRaises(SaveError) as ctx:
            self.manager._validate_pokes_for_save([BadPoke()])
        self.assertIn("identifier", str(ctx.exception))

    def test_poke_dict_raises_exception(self):
        """Exception in poke.dict() must be wrapped"""
        class BadPoke:
            identifier = "bad"
            def dict(self):
                raise RuntimeError("boom")

        with self.assertRaises(SaveError) as ctx:
            self.manager._validate_pokes_for_save([BadPoke()])
        self.assertIn("serialize", str(ctx.exception))


# =============================================================================
# Constructor and Property Tests
# =============================================================================

class TestConstructorValidation(unittest.TestCase):
    def test_rejects_non_callable_provider(self):
        with self.assertRaises(TypeError):
            AutoSaveManager(save_path_provider="not_callable")

    def test_rejects_empty_filename(self):
        with self.assertRaises(ValueError):
            AutoSaveManager(save_filename="")

    def test_rejects_non_json_filename(self):
        with self.assertRaises(ValueError):
            AutoSaveManager(save_filename="save.txt")


class TestPropertyValidation(unittest.TestCase):
    def setUp(self):
        self.manager = AutoSaveManager()

    def test_enabled_rejects_non_bool(self):
        with self.assertRaises(TypeError):
            self.manager.enabled = "yes"

    def test_callback_rejects_non_callable(self):
        with self.assertRaises(TypeError):
            self.manager.set_error_callback("not_callable")

    def test_corrupted_callback_rejects_non_callable(self):
        with self.assertRaises(TypeError):
            self.manager.set_corrupted_save_callback("not_callable")


# =============================================================================
# Recovery File Path Tests
# =============================================================================

class TestRecoveryFilePath(unittest.TestCase):
    def test_recovery_path_is_separate_from_main(self):
        """Recovery path must be different from main save path"""
        manager = AutoSaveManager()
        self.assertNotEqual(manager.save_file_path, manager.recovery_file_path)

    def test_recovery_path_contains_recovery(self):
        """Recovery path must indicate it's a recovery file"""
        manager = AutoSaveManager()
        self.assertIn("recovery", str(manager.recovery_file_path))

    def test_recovery_path_is_json(self):
        """Recovery path must be a JSON file"""
        manager = AutoSaveManager()
        self.assertTrue(str(manager.recovery_file_path).endswith(".json"))


# =============================================================================
# Edge Cases
# =============================================================================

class TestEdgeCases(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = AutoSaveManager(
            save_path_provider=lambda: Path(self.temp_dir)
        )

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_empty_pokes_list_valid(self):
        """Empty pokes list must be valid"""
        figure = FakeFigure(pokes=[])
        is_valid, error = self.manager.validate_figure(figure)
        self.assertTrue(is_valid)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_unicode_in_save_data(self, mock_build):
        """Unicode characters must be preserved"""
        mock_build.return_value = {
            "user": "日本語プレイヤー",
            "ver": "1.0",
            "map": "マップ",
            "x": 5,
            "y": 10,
            "pokes": {},
        }

        figure = FakeFigure()
        result = self.manager.save(figure)

        self.assertTrue(result.success)
        with open(self.manager.save_file_path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["user"], "日本語プレイヤー")

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_force_save_when_disabled(self, mock_build):
        """force=True must save even when disabled"""
        mock_build.return_value = {
            "user": "Test", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        self.manager.enabled = False
        figure = FakeFigure()

        result = self.manager.save(figure, force=True)

        self.assertTrue(result.success)


class TestPermissionErrors(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.manager = AutoSaveManager(
            save_path_provider=lambda: Path(self.temp_dir)
        )

    def tearDown(self):
        try:
            os.chmod(self.temp_dir, 0o755)
        except Exception:
            pass
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @patch("pokete.classes.autosave.AutoSaveManager._build_save_data")
    def test_permission_error_returns_failure(self, mock_build):
        """Permission errors must return failure result"""
        mock_build.return_value = {
            "user": "Test", "ver": "1.0", "map": "m",
            "x": 5, "y": 10, "pokes": {}
        }

        os.chmod(self.temp_dir, 0o444)
        figure = FakeFigure()

        result = self.manager.save(figure)

        self.assertFalse(result.success)
        self.assertIn("Permission", result.error_message)


if __name__ == "__main__":
    unittest.main()
