"""Consultation intake, routing, claim and publication backend."""

from .server import OfficeHandler, OfficeHTTPServer, create_server
from .service import OfficeError, OfficeService

OfficeServer = OfficeHTTPServer
OfficeBackend = OfficeService

__all__ = [
    "OfficeBackend",
    "OfficeError",
    "OfficeHandler",
    "OfficeHTTPServer",
    "OfficeServer",
    "OfficeService",
    "create_server",
]
