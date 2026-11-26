"""Convenience entry point: ``python3 app.py --port 8090``."""

from office.server import OfficeHandler, OfficeHTTPServer, create_server, main
from office.service import OfficeError, OfficeService

app = create_server
application = create_server

__all__ = [
    "OfficeError",
    "OfficeService",
    "OfficeHandler",
    "OfficeHTTPServer",
    "app",
    "application",
    "create_server",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
