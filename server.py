"""Root server module for ``python3 server.py`` and convenient test imports."""

from office.server import OfficeHandler, OfficeHTTPServer, create_server, main
from office.service import OfficeError, OfficeService

# Common class-name alias for tests/tools that expect an "OfficeServer".
OfficeServer = OfficeHTTPServer

__all__ = [
    "OfficeHandler",
    "OfficeHTTPServer",
    "OfficeServer",
    "OfficeError",
    "OfficeService",
    "create_server",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
