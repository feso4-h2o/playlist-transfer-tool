"""Playlist Porter package."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("playlist-transfer-tool")
except PackageNotFoundError:
    __version__ = "0.2.0"

__all__ = ["__version__"]
