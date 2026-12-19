"""Headless Undo/Redo command stack with time-windowed merging for continuous controls."""
import time
from typing import Callable, Optional


class EditCommand:
    """Single reversible edit operation with optional coalescing for continuous drags."""

    def __init__(
        self,
        description: str,
        apply_fn: Callable[[], None],
        undo_fn: Callable[[], None],
        merge_key: Optional[str] = None,
        merge_window_sec: float = 0.65,
    ):
        self.description = str(description)
        self._apply_fn = apply_fn
        self._undo_fn = undo_fn
        self.merge_key = merge_key
        self.merge_window_sec = float(merge_window_sec)
        self.timestamp = time.monotonic()

    def redo(self):
        self._apply_fn()

    def undo(self):
        self._undo_fn()

    def can_merge(self, other: "EditCommand") -> bool:
        if not self.merge_key or self.merge_key != other.merge_key:
            return False
        return (other.timestamp - self.timestamp) <= self.merge_window_sec

    def merge_with(self, other: "EditCommand") -> bool:
        if not self.can_merge(other):
            return False
        # Preserve original undo_fn (before drag started) and advance redo_fn to latest value
        self._apply_fn = other._apply_fn
        self.description = other.description
        self.timestamp = other.timestamp
        return True


class UndoManager:
    """QUndoStack-style pure-Python undo/redo history with clean-state tracking."""

    def __init__(self, max_depth: int = 200, on_change: Optional[Callable[[], None]] = None):
        self._max_depth = max(1, int(max_depth))
        self._on_change = on_change
        self._stack = []
        self._index = 0  # Number of applied commands; next undo is _stack[_index - 1]
        self._clean_index = 0
        self._replaying = False

    @property
    def is_replaying(self) -> bool:
        return self._replaying

    def set_on_change(self, callback: Optional[Callable[[], None]]):
        self._on_change = callback

    def _notify(self):
        if self._on_change is not None:
            self._on_change()

    @property
    def can_undo(self) -> bool:
        return self._index > 0

    @property
    def can_redo(self) -> bool:
        return self._index < len(self._stack)

    @property
    def undo_text(self) -> str:
        if not self.can_undo:
            return ""
        return self._stack[self._index - 1].description

    @property
    def redo_text(self) -> str:
        if not self.can_redo:
            return ""
        return self._stack[self._index].description

    @property
    def is_clean(self) -> bool:
        return self._index == self._clean_index

    def set_clean(self):
        self._clean_index = self._index
        self._notify()

    def mark_dirty(self):
        """Force dirty state (e.g., after an un-undoable external change like relinking files)."""
        self._clean_index = -1
        self._notify()

    def clear(self):
        self._stack.clear()
        self._index = 0
        self._clean_index = 0
        self._notify()

    def push(self, command: EditCommand, execute: bool = False):
        """Record *command* (optionally executing redo() first), merging continuous edits."""
        if self._replaying:
            return
        if execute:
            self._replaying = True
            try:
                command.redo()
            finally:
                self._replaying = False

        # Drop any redo branch beyond current index
        if self._index < len(self._stack):
            del self._stack[self._index :]
            if self._clean_index > self._index:
                self._clean_index = -1

        if self._index > 0 and self._stack[self._index - 1].merge_with(command):
            # If the clean point was at _index, modifying the top command makes state dirty
            if self._clean_index == self._index:
                self._clean_index = -1
            self._notify()
            return

        self._stack.append(command)
        self._index += 1

        if len(self._stack) > self._max_depth:
            overflow = len(self._stack) - self._max_depth
            del self._stack[:overflow]
            self._index -= overflow
            if self._clean_index >= 0:
                self._clean_index -= overflow
                if self._clean_index < 0:
                    self._clean_index = -1

        self._notify()

    def undo(self) -> Optional[str]:
        if not self.can_undo:
            return None
        cmd = self._stack[self._index - 1]
        self._replaying = True
        try:
            cmd.undo()
        finally:
            self._replaying = False
        self._index -= 1
        self._notify()
        return cmd.description

    def redo(self) -> Optional[str]:
        if not self.can_redo:
            return None
        cmd = self._stack[self._index]
        self._replaying = True
        try:
            cmd.redo()
        finally:
            self._replaying = False
        self._index += 1
        self._notify()
        return cmd.description
