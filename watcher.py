from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable, Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


class _SaveEventHandler(FileSystemEventHandler):
    def __init__(
        self,
        target_path: Path,
        on_change: Callable[[], None],
        debounce_seconds: float,
    ) -> None:
        super().__init__()
        self._target_name = (
            target_path.name.lower() if os.name == "nt" else target_path.name
        )
        self._on_change = on_change
        self._debounce = debounce_seconds
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None

    def _matches(self, path_val: Optional[str | bytes]) -> bool:
        if not path_val:
            return False
        name = Path(os.fsdecode(path_val)).name
        if os.name == "nt":
            name = name.lower()
        return name == self._target_name

    def _schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self._debounce, self._on_change)
            self._timer.daemon = True
            self._timer.start()

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._schedule()

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory and self._matches(event.src_path):
            self._schedule()

    def on_moved(self, event: FileSystemEvent) -> None:
        dest = getattr(event, "dest_path", None)
        if not event.is_directory and (
            self._matches(dest) or self._matches(event.src_path)
        ):
            self._schedule()


class SaveWatcher:
    def __init__(
        self,
        save_path: Path,
        on_change: Callable[[], None],
        debounce_seconds: float = 0.6,
    ) -> None:
        self._save_path = save_path
        self._handler = _SaveEventHandler(save_path, on_change, debounce_seconds)
        self._observer = Observer()

    def start(self) -> None:
        self._observer.schedule(
            self._handler, str(self._save_path.parent), recursive=False
        )
        self._observer.start()

    def stop(self) -> None:
        self._handler.cancel()
        if self._observer.is_alive():
            self._observer.stop()
            self._observer.join(timeout=2.0)