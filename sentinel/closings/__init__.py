"""School-closings watcher (#535), shadow only: reads news closings feeds,
records what it sees, works out what a closure would do, and raises info
alerts. It never changes the schedule."""

from .store import ClosingsStore
from .watcher import ClosingsWatcher

__all__ = ["ClosingsStore", "ClosingsWatcher"]
