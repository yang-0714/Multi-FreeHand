"""Expose the host's platform helpers to bundled and installed plugin scripts."""
from pathlib import Path
import sys

# Bundled scripts can also run directly, before the package is installed.
_root = Path(__file__).resolve().parents[2]
if (_root / "multi_freehand").is_dir():
    sys.path.insert(0, str(_root))

from multi_freehand.runtime.platform_compat import (  # noqa: E402,F401
    WINDOWS, LOCK_EX, LOCK_NB, LOCK_UN, flock, command_argv, process_options,
    pid_alive, terminate_tree, find_executable, configure_stdio,
)
