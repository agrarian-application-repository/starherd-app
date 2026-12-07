"""STAR-HERD Farmer Application package."""

from .main import create_app
from .version import VERSION

__all__ = ["VERSION", "create_app"]
