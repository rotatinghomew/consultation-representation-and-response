"""Compatibility facade for imports such as ``from backend import OfficeService``."""

from office.partner_client import PartnerGateway
from office.server import OfficeHandler, OfficeHTTPServer, create_server
from office.service import OfficeError, OfficeService

Backend = OfficeService
OfficeBackend = OfficeService
ConsultationService = OfficeService
Store = OfficeService
OfficeServer = OfficeHTTPServer

__all__ = [
    "Backend",
    "ConsultationService",
    "OfficeBackend",
    "OfficeError",
    "OfficeHandler",
    "OfficeHTTPServer",
    "OfficeService",
    "OfficeServer",
    "PartnerGateway",
    "Store",
    "create_server",
]
