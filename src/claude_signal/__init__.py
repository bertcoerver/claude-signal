"""Talk with Claude in a Signal group.

rssignal posts every message written in the group here (its ``listen``
option); this asks Claude and sends the answer back through rssignal's
``/api/send``. See README.md for how the pieces fit.
"""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("claude-signal")
except PackageNotFoundError:  # running from a checkout that was never installed
    __version__ = "0.0.0"
