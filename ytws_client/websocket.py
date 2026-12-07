"Compatibility imports for the package's RFC 6455 implementation."""

from .worker_ws import GUID, WebSocket, _mask
from .runtime import VERSION
__all__ = ["GUID", "WebSocket", "_mask", "VERSION"]
