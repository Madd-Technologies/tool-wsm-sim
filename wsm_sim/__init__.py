"""Drive the iOS Simulator inside WSM's macOS VM from Windows (or any SSH host)."""

__version__ = "0.6.1"

from .core import Config, SimError, Simulator  # noqa: E402

__all__ = ["Config", "SimError", "Simulator", "__version__"]
