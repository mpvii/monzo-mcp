"""HTTP client for the Monzo Developer API.

The client has a small, closed set of verbs:

- ``get`` — every read tool.
- ``post_form``, ``put_form``, ``patch_form``, ``put_json``, ``delete`` — used
  only by the gated write tools in ``writes.py`` (pot deposit/withdraw,
  transaction annotation, feed item, webhook register/delete, receipt
  create/delete, attachment register/deregister). There is no generic public
  ``request`` method: a verb is added here only when a specific gate calls it.

Every request carries ``Authorization: Bearer <access_token>``. Errors carry
Monzo's own message where one is present; the access token is never logged.
"""

from __future__ import annotations

from typing import Any

import httpx

API_BASE = "https://api.monzo.com"
_MUTATING_VERBS = ("post_form", "put_form", "patch_form", "put_json", "delete")

PUBLIC_METHODS = frozenset({"get", *_MUTATING_VERBS, "close"})


class MonzoError(RuntimeError):
    """A Monzo API call failed. ``status`` is the HTTP status when we got one."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class NotAuthorized(MonzoError):
    """The access token was rejected (expired or revoked)."""

    def __init__(self, message: str = "Monzo rejected the access token"):
        super().__init__(message, status=401)


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300] or response.reason_phrase
    if isinstance(body, dict):
        for key in ("message", "error_description", "error"):
            value = body.get(key)
            if value:
                return str(value)
    return str(body)[:300]


class MonzoClient:
    """Thin wrapper around httpx with one named method per API verb. Use as a context manager."""

    def __init__(
        self,
        token: str,
        *,
        transport: httpx.BaseTransport | None = None,
        base_url: str = API_BASE,
        timeout: float = 20.0,
    ):
        if not token:
            raise ValueError("a Monzo access token is required")
        self._http = httpx.Client(
            base_url=base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    # -- the one core call -------------------------------------------------- #

    def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise MonzoError(f"Monzo API request failed: {exc}") from exc
        if response.status_code == 401:
            raise NotAuthorized("Monzo rejected the access token (expired or revoked)") from None
        if response.status_code >= 400:
            raise MonzoError(
                f"Monzo API {response.status_code}: {_error_detail(response)}",
                status=response.status_code,
            )
        if not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as exc:
            raise MonzoError(
                "Monzo API returned a non-JSON response", status=response.status_code
            ) from exc
        if not isinstance(body, dict):
            raise MonzoError("Monzo API returned an unexpected payload")
        return body

    # -- read ---------------------------------------------------------------- #

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET one API path and return the decoded JSON object."""
        return self._send("GET", path, params=params)

    # -- writes (each called only from a gated write plan in writes.py) ----- #

    def post_form(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, data=data)

    def put_form(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._send("PUT", path, data=data)

    def patch_form(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._send("PATCH", path, data=data)

    def put_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._send("PUT", path, json=payload)

    def delete(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._send("DELETE", path, params=params)

    # -- lifecycle ----------------------------------------------------------- #

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> MonzoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
