"""HTTP client for the existing local public-notice partner service.

The partner uses caller-supplied ``operation_id`` values.  A network failure can
be ambiguous because the demo partner may accept and persist a request and then
drop the connection.  This client therefore recovers by querying the operation
and re-posting the *same* payload, which the partner accepts idempotently.
"""

from __future__ import annotations

import http.client
import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class PartnerError(RuntimeError):
    """Base class for partner integration failures."""


class PartnerUnavailable(PartnerError):
    """The partner could not be reached or the operation state is unknown."""


class PartnerHTTPError(PartnerError):
    def __init__(self, status: int, body: Any):
        super().__init__(f"partner returned HTTP {status}")
        self.status = status
        self.body = body


class PartnerGateway:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8087",
        route: str = "/public-notices",
        timeout: float = 2.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.route = route if route.startswith("/") else "/" + route
        self.timeout = timeout

    def _url(self, operation_id: str | None = None) -> str:
        url = self.base_url + self.route
        if operation_id:
            url += "/" + operation_id
        return url

    def query_operation(self, operation_id: str) -> dict[str, Any] | None:
        request = Request(self._url(operation_id), method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 404:
                return None
            body = self._error_body(exc)
            raise PartnerHTTPError(exc.code, body) from exc
        except (URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
            raise PartnerUnavailable(str(exc)) from exc

    def submit_operation(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST one operation, recovering from the demo's accepted-then-disconnect case."""
        operation_id = payload["operation_id"]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        request = Request(self._url(), data=body, headers=headers, method="POST")

        try:
            with urlopen(request, timeout=self.timeout) as response:
                return {
                    "http_status": response.status,
                    "body": json.loads(response.read().decode("utf-8")),
                    "recovered": False,
                }
        except HTTPError as exc:
            raise PartnerHTTPError(exc.code, self._error_body(exc)) from exc
        except (URLError, OSError, TimeoutError, http.client.HTTPException) as first_error:
            # The operation may already have been accepted before the socket died.
            known = self.query_operation(operation_id)
            if known is None:
                raise PartnerUnavailable(str(first_error)) from first_error

            # Re-posting the identical request is safe under the partner contract.
            retry_request = Request(self._url(), data=body, headers=headers, method="POST")
            try:
                with urlopen(retry_request, timeout=self.timeout) as response:
                    return {
                        "http_status": response.status,
                        "body": json.loads(response.read().decode("utf-8")),
                        "recovered": True,
                        "initial_state": known,
                    }
            except HTTPError as exc:
                raise PartnerHTTPError(exc.code, self._error_body(exc)) from exc
            except (URLError, OSError, TimeoutError, http.client.HTTPException) as retry_error:
                latest = self.query_operation(operation_id)
                if latest is not None:
                    return {
                        "http_status": 202,
                        "body": latest,
                        "recovered": True,
                        "recovery_without_repost_response": True,
                    }
                raise PartnerUnavailable(str(retry_error)) from retry_error

    @staticmethod
    def _error_body(error: HTTPError) -> Any:
        try:
            return json.loads(error.read().decode("utf-8"))
        except Exception:
            return {"error": "合作方返回了无法解析的错误"}
