"""Autosave functionality with safe file handling"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pokete import release


class SaveError(Exception):
    """Raised when save operation fails"""
    pass


class CorruptedSaveError(SaveError):
    """Raised when existing save file is corrupted"""
    pass


class InvalidFigureError(SaveError):
    """Raised when figure object is invalid or missing required attributes"""
    pass


class BattleOutcome(Enum):
    """Explicit battle outcomes for autosave decisions"""
    PLAYER_WIN_DEFEAT = auto()      # Player defeated enemy in combat
    PLAYER_WIN_CAPTURE = auto()     # Player captured enemy pokemon
    PLAYER_LOSS = auto()            # Player lost the battle
    PLAYER_FLED = auto()            # Player ran away
    BATTLE_INTERRUPTED = auto()     # Battle ended abnormally


@dataclass(frozen=True)
class SaveResult:
    """Result of a save operation with explicit status"""
    success: bool
    save_path: Optional[Path]
    error_message: Optional[str]
    used_recovery_path: bool = False

    @classmethod
    def ok(cls, path: Path, used_recovery: bool = False) -> "SaveResult":
        return cls(
            success=True,
            save_path=path,
            error_message=None,
            used_recovery_path=used_recovery
        )

    @classmethod
    def failed(cls, error: str) -> "SaveResult":
        return cls(
            success=False,
            save_path=None,
            error_message=error,
            used_recovery_path=False
        )


@dataclass(frozen=True)
class CorruptedSaveInfo:
    """Information about a corrupted save file"""
    file_path: Path
    corruption_reason: str
    recovery_path: Path


class AutoSaveManager:
    """Manages autosave operations with safe file handling.
    
    Key behaviors:
    - Never overwrites a corrupted save file
    - Always creates backups before writing
    - Uses atomic writes to prevent corruption
    - Provides explicit error information
    """

    REQUIRED_SAVE_FIELDS = frozenset(["user", "ver", "map", "x", "y", "pokes"])
    REQUIRED_FIGURE_ATTRS = frozenset([
        "name", "char", "x", "y", "map", "oldmap", "last_center_map",
        "pokes", "caught_pokes", "visited_maps", "used_npcs"
    ])
    
    # Outcomes that trigger autosave
    SAVE_TRIGGERING_OUTCOMES = frozenset([
        BattleOutcome.PLAYER_WIN_DEFEAT,
        BattleOutcome.PLAYER_WIN_CAPTURE,
    ])

    def __init__(
        self,
        save_path_provider: Callable[[], Path] = lambda: release.SAVEPATH,
        save_filename: str = "pokete.json",
    ):
        if not callable(save_path_provider):
            raise TypeError("save_path_provider must be callable")
        if not save_filename or not isinstance(save_filename, str):
            raise ValueError("save_filename must be a non-empty string")
        if not save_filename.endswith(".json"):
            raise ValueError("save_filename must end with .json")

        self._save_path_provider = save_path_provider
        self._save_filename = save_filename
        self._enabled = True
        self._on_error_callback: Optional[Callable[[Exception], None]] = None
        self._on_corrupted_save_callback: Optional[Callable[[CorruptedSaveInfo], None]] = None
        self._pending_corrupted_save: Optional[CorruptedSaveInfo] = None

    @property
    def save_file_path(self) -> Path:
        path = self._save_path_provider()
        if not isinstance(path, Path):
            raise TypeError(
                f"save_path_provider must return Path, got {type(path).__name__}"
            )
        return path / self._save_filename

    @property
    def backup_file_path(self) -> Path:
        return self._save_path_provider() / f"{self._save_filename}.backup"

    @property
    def temp_file_path(self) -> Path:
        return self._save_path_provider() / f"{self._save_filename}.tmp"

    @property
    def recovery_file_path(self) -> Path:
        """Path for new saves when main save is corrupted"""
        base = self._save_filename.rsplit(".", 1)[0]
        return self._save_path_provider() / f"{base}_recovery.json"

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool):
        if not isinstance(value, bool):
            raise TypeError(f"enabled must be bool, got {type(value).__name__}")
        self._enabled = value

    @property
    def has_pending_corrupted_save(self) -> bool:
        """Returns True if there's a corrupted save that needs user attention"""
        return self._pending_corrupted_save is not None

    @property
    def pending_corrupted_save(self) -> Optional[CorruptedSaveInfo]:
        """Returns info about corrupted save, if any"""
        return self._pending_corrupted_save

    def clear_corrupted_save_warning(self) -> None:
        """Clear the pending corrupted save warning after user acknowledges"""
        self._pending_corrupted_save = None

    def set_error_callback(
        self, callback: Optional[Callable[[Exception], None]]
    ) -> None:
        """Set callback for error handling (e.g., UI notification)"""
        if callback is not None and not callable(callback):
            raise TypeError("callback must be callable or None")
        self._on_error_callback = callback

    def set_corrupted_save_callback(
        self, callback: Optional[Callable[[CorruptedSaveInfo], None]]
    ) -> None:
        """Set callback for corrupted save warnings (e.g., in-game dialog)"""
        if callback is not None and not callable(callback):
            raise TypeError("callback must be callable or None")
        self._on_corrupted_save_callback = callback

    def validate_save_data(self, data: Any) -> Tuple[bool, Optional[str]]:
        """
        Validates that save data has required fields with correct types.
        Returns (is_valid, error_message).
        """
        if not isinstance(data, dict):
            return False, f"Save data must be dict, got {type(data).__name__}"

        missing = self.REQUIRED_SAVE_FIELDS - set(data.keys())
        if missing:
            return False, f"Missing required fields: {', '.join(sorted(missing))}"

        if not isinstance(data.get("user"), str):
            return False, "Field 'user' must be a string"
        if not isinstance(data.get("ver"), str):
            return False, "Field 'ver' must be a string"
        if not isinstance(data.get("map"), str):
            return False, "Field 'map' must be a string"
        if not isinstance(data.get("x"), (int, float)):
            return False, "Field 'x' must be a number"
        if not isinstance(data.get("y"), (int, float)):
            return False, "Field 'y' must be a number"
        if not isinstance(data.get("pokes"), dict):
            return False, "Field 'pokes' must be a dict"

        return True, None

    def validate_figure(self, figure: Any) -> Tuple[bool, Optional[str]]:
        """
        Validates that figure has all required attributes.
        Returns (is_valid, error_message).
        """
        if figure is None:
            return False, "Figure is None"

        missing_attrs = []
        for attr in self.REQUIRED_FIGURE_ATTRS:
            if not hasattr(figure, attr):
                missing_attrs.append(attr)

        if missing_attrs:
            return False, f"Figure missing attributes: {', '.join(sorted(missing_attrs))}"

        if figure.map is None:
            return False, "Figure.map is None"
        if not hasattr(figure.map, "name"):
            return False, "Figure.map missing 'name' attribute"

        if figure.oldmap is None:
            return False, "Figure.oldmap is None"
        if not hasattr(figure.oldmap, "name"):
            return False, "Figure.oldmap missing 'name' attribute"

        if figure.last_center_map is None:
            return False, "Figure.last_center_map is None"
        if not hasattr(figure.last_center_map, "name"):
            return False, "Figure.last_center_map missing 'name' attribute"

        if not hasattr(figure.pokes, "__iter__"):
            return False, "Figure.pokes must be iterable"

        if not callable(getattr(figure, "get_inv", None)):
            return False, "Figure missing get_inv() method"
        if not callable(getattr(figure, "get_money", None)):
            return False, "Figure missing get_money() method"

        return True, None

    def check_save_corruption(self) -> Tuple[bool, Optional[str]]:
        """
        Checks if the existing save file is corrupted.
        Returns (is_corrupted, corruption_reason).
        """
        save_file = self.save_file_path
        
        try:
            if not save_file.exists():
                return False, None
        except PermissionError:
            return True, "Permission denied accessing save file"
        except OSError as e:
            return True, f"Cannot access save file: {e}"

        try:
            with open(save_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            return True, f"Invalid JSON: {e}"
        except PermissionError:
            return True, "Permission denied reading save file"
        except OSError as e:
            return True, f"Cannot read save file: {e}"

        is_valid, error = self.validate_save_data(data)
        if not is_valid:
            return True, error

        return False, None

    def _create_backup(self, source: Path, dest: Path) -> Tuple[bool, Optional[str]]:
        """
        Creates a backup of source file to dest.
        Returns (success, error_message).
        """
        try:
            if not source.exists():
                return True, None
        except PermissionError as e:
            return False, f"Permission denied checking file: {e}"
        except OSError as e:
            return False, f"Cannot access file: {e}"

        try:
            with open(source, "r", encoding="utf-8") as src:
                content = src.read()
            with open(dest, "w", encoding="utf-8") as dst:
                dst.write(content)
                dst.flush()
                os.fsync(dst.fileno())
            logging.info("[AutoSave] Created backup: %s -> %s", source, dest)
            return True, None
        except PermissionError as e:
            return False, f"Permission denied: {e}"
        except OSError as e:
            return False, f"Failed to create backup: {e}"

    def _atomic_write(self, data: dict, target_path: Path) -> None:
        """
        Writes data to target_path atomically using temp file + rename.
        """
        save_path = target_path.parent
        try:
            save_path.mkdir(parents=True, exist_ok=True)
        except PermissionError as e:
            raise SaveError(f"Cannot create save directory: {e}") from e
        except OSError as e:
            raise SaveError(f"Failed to create save directory: {e}") from e

        temp_file = save_path / f"{target_path.name}.tmp"

        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())

            # Validate before replacing
            with open(temp_file, "r", encoding="utf-8") as f:
                written_data = json.load(f)

            is_valid, error_msg = self.validate_save_data(written_data)
            if not is_valid:
                raise SaveError(f"Written data failed validation: {error_msg}")

            os.replace(temp_file, target_path)
            logging.info("[AutoSave] Successfully saved to %s", target_path)

        except (json.JSONDecodeError, TypeError) as e:
            self._cleanup_temp_file(temp_file)
            raise SaveError(f"Failed to serialize save data: {e}") from e
        except PermissionError as e:
            self._cleanup_temp_file(temp_file)
            raise SaveError(f"Permission denied writing save file: {e}") from e
        except OSError as e:
            self._cleanup_temp_file(temp_file)
            raise SaveError(f"Failed to write save file: {e}") from e

    def _cleanup_temp_file(self, temp_file: Path) -> None:
        """Safely remove temp file, ignoring errors."""
        try:
            if temp_file.exists():
                temp_file.unlink()
        except OSError:
            pass

    def _validate_pokes_for_save(self, pokes: Any) -> Tuple[Dict[int, dict], List[str]]:
        """
        Validates pokes and extracts save data.
        Returns (pokes_dict, identifiers_list).
        """
        pokes_dict: Dict[int, dict] = {}
        identifiers: List[str] = []

        for i, poke in enumerate(pokes):
            if not hasattr(poke, "dict") or not callable(poke.dict):
                raise SaveError(f"Poke at index {i} missing dict() method")

            if not hasattr(poke, "identifier"):
                raise SaveError(f"Poke at index {i} missing 'identifier' attribute")

            try:
                pokes_dict[i] = poke.dict()
            except Exception as e:
                raise SaveError(f"Failed to serialize poke at index {i}: {e}") from e

            identifiers.append(poke.identifier)

        return pokes_dict, identifiers

    def save(self, figure: Any, force: bool = False) -> SaveResult:
        """
        Performs a save operation.

        IMPORTANT BEHAVIORS:
        - If existing save is corrupted, it is NEVER overwritten
        - Instead, new save goes to recovery file and warning is raised
        - Always creates backup before writing to valid save file

        Args:
            figure: The figure object containing game state
            force: If True, save even if autosave is disabled

        Returns:
            SaveResult with success status and details
        """
        if not isinstance(force, bool):
            raise TypeError(f"force must be bool, got {type(force).__name__}")

        if not self._enabled and not force:
            logging.debug("[AutoSave] Skipped - autosave disabled")
            return SaveResult.failed("Autosave is disabled")

        # Validate figure
        is_valid_figure, figure_error = self.validate_figure(figure)
        if not is_valid_figure:
            raise InvalidFigureError(f"Invalid figure: {figure_error}")

        # Check for corruption BEFORE any writes
        is_corrupted, corruption_reason = self.check_save_corruption()

        if is_corrupted:
            return self._handle_corrupted_save(figure, corruption_reason)

        return self._save_to_main_file(figure)

    def _handle_corrupted_save(
        self, figure: Any, corruption_reason: str
    ) -> SaveResult:
        """
        Handles saving when main save file is corrupted.
        NEVER overwrites the corrupted file - uses recovery path instead.
        """
        corrupted_info = CorruptedSaveInfo(
            file_path=self.save_file_path,
            corruption_reason=corruption_reason,
            recovery_path=self.recovery_file_path,
        )

        # Store for later UI display
        self._pending_corrupted_save = corrupted_info

        # Notify via callback if set
        if self._on_corrupted_save_callback:
            try:
                self._on_corrupted_save_callback(corrupted_info)
            except Exception as e:
                logging.error("[AutoSave] Corrupted save callback failed: %s", e)

        logging.warning(
            "[AutoSave] CORRUPTED SAVE DETECTED at %s: %s. "
            "Writing new save to recovery file: %s",
            self.save_file_path,
            corruption_reason,
            self.recovery_file_path,
        )

        # Save to recovery file instead
        try:
            save_data = self._build_save_data(figure)

            is_valid, error = self.validate_save_data(save_data)
            if not is_valid:
                raise SaveError(f"Generated save data is invalid: {error}")

            self._atomic_write(save_data, self.recovery_file_path)

            return SaveResult.ok(self.recovery_file_path, used_recovery=True)

        except SaveError as e:
            logging.error("[AutoSave] Failed to write recovery save: %s", e)
            if self._on_error_callback:
                self._on_error_callback(e)
            return SaveResult.failed(f"Failed to write recovery save: {e}")

    def _save_to_main_file(self, figure: Any) -> SaveResult:
        """Saves to main file with backup."""
        try:
            save_data = self._build_save_data(figure)

            is_valid, error = self.validate_save_data(save_data)
            if not is_valid:
                raise SaveError(f"Generated save data is invalid: {error}")

            # Create backup before writing
            backup_ok, backup_error = self._create_backup(
                self.save_file_path, self.backup_file_path
            )
            if not backup_ok:
                logging.warning(
                    "[AutoSave] Could not create backup (%s), proceeding anyway",
                    backup_error
                )

            self._atomic_write(save_data, self.save_file_path)
            return SaveResult.ok(self.save_file_path)

        except SaveError as e:
            logging.error("[AutoSave] Save failed: %s", e)
            if self._on_error_callback:
                self._on_error_callback(e)
            return SaveResult.failed(str(e))
        except Exception as e:
            logging.error("[AutoSave] Unexpected error during save: %s", e)
            if self._on_error_callback:
                self._on_error_callback(e)
            return SaveResult.failed(f"Unexpected error: {e}")

    def _build_save_data(self, figure: Any) -> dict:
        """Builds save data dictionary from figure state."""
        from pokete import release
        from pokete.base.input import hotkeys_save
        from pokete.classes import timer
        from pokete.classes.achievements import achievements
        from pokete.classes.multiplayer.connector import com_service
        from pokete.classes.multiplayer.modeprovider import Mode, modeProvider
        from pokete.classes.pokete_care import pokete_care
        from pokete.classes.settings import settings

        _map = figure.map.name
        old_map = figure.oldmap.name
        x = figure.x
        y = figure.y
        last_center_map = figure.last_center_map.name

        if modeProvider.mode == Mode.MULTI:
            _map, old_map, last_center_map, x, y = com_service.saved_pos

        pokes_dict, poke_identifiers = self._validate_pokes_for_save(figure.pokes)

        try:
            inv = figure.get_inv()
        except Exception as e:
            raise SaveError(f"Failed to get inventory: {e}") from e

        try:
            money = figure.get_money()
        except Exception as e:
            raise SaveError(f"Failed to get money: {e}") from e

        return {
            "user": figure.name,
            "represent_char": figure.char,
            "ver": release.VERSION,
            "map": _map,
            "oldmap": old_map,
            "last_center_map": last_center_map,
            "x": x,
            "y": y,
            "achievements": achievements.achieved,
            "pokes": pokes_dict,
            "inv": inv,
            "money": money,
            "settings": settings.to_dict(),
            "caught_poketes": list(
                dict.fromkeys(figure.caught_pokes + poke_identifiers)
            ),
            "visited_maps": list(figure.visited_maps),
            "hotkeys": hotkeys_save(),
            "used_npcs": list(dict.fromkeys(figure.used_npcs)),
            "pokete_care": pokete_care.dict(),
            "time": timer.time.time,
        }

    def should_autosave_for_outcome(self, outcome: BattleOutcome) -> bool:
        """
        Determines if autosave should trigger for given battle outcome.
        Only specific winning outcomes trigger autosave.
        """
        return outcome in self.SAVE_TRIGGERING_OUTCOMES


# Global instance
autosave_manager = AutoSaveManager()


def init_autosave_manager() -> None:
    """Initialize the autosave manager with settings integration."""
    from pokete.classes.settings import settings

    try:
        autosave_manager.enabled = settings("autosave").val
    except (KeyError, IndexError, AttributeError):
        logging.warning(
            "[AutoSave] Could not read autosave setting, using default (enabled)"
        )


def autosave_after_battle(figure: Any, outcome: BattleOutcome) -> SaveResult:
    """
    Trigger autosave after a battle ends.
    
    ONLY saves for confirmed player wins:
    - PLAYER_WIN_DEFEAT: Player defeated enemy in combat
    - PLAYER_WIN_CAPTURE: Player captured enemy pokemon
    
    Does NOT save for:
    - PLAYER_LOSS: Player lost
    - PLAYER_FLED: Player ran away  
    - BATTLE_INTERRUPTED: Abnormal end

    Args:
        figure: The figure object (must not be None)
        outcome: The explicit battle outcome

    Returns:
        SaveResult with success status and details
    """
    if not isinstance(outcome, BattleOutcome):
        raise TypeError(
            f"outcome must be BattleOutcome, got {type(outcome).__name__}"
        )

    if not autosave_manager.should_autosave_for_outcome(outcome):
        logging.debug(
            "[AutoSave] Skipped - outcome %s does not trigger autosave",
            outcome.name
        )
        return SaveResult.failed(f"Outcome {outcome.name} does not trigger autosave")

    logging.info(
        "[AutoSave] Triggering post-battle autosave for outcome: %s",
        outcome.name
    )
    return autosave_manager.save(figure)
