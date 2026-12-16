"""Typed NexusTrade JSON API client.

The client is transport-generic: normal callers pass an API key/base URL, while
run_compute receives short-lived values through NEXUSTRADE_API_* environment
variables. It has no yielding behavior; a configured runner can receive
advisory operation-state progress through its activity file.
"""

from __future__ import annotations

import datetime
import http.client
import json
import math
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Mapping, Protocol, TypedDict, Union, cast, runtime_checkable

# sandbox-prune:begin congress-surface
from nexustrade.congress import (
    CongressActionFilter,
    CongressChamber,
    CongressChamberFilter,
    CongressInstrumentFilter,
    CongressSort,
    CongressionalCoverageResponse,
    CongressionalFilerResponse,
    CongressionalFilersResponse,
    CongressionalFilingLatencyResponse,
    CongressionalFilingResponse,
    CongressionalLeaderboard,
    CongressionalTradeResponse,
    CongressionalTradeSummaryResponse,
    CongressionalTradeVolumeResponse,
    CongressionalTradesResponse,
    PoliticianBot,
    PoliticianResponse,
    congressional_query_params,
)
# sandbox-prune:end congress-surface
from nexustrade.env import LazyDotenv, live_environment_value
from nexustrade._activity import touch_activity

# sandbox-prune:begin agent-surface
if TYPE_CHECKING:  # pragma: no cover - typing only
    from nexustrade.agent import AgentRun
# sandbox-prune:end agent-surface
if TYPE_CHECKING:  # pragma: no cover - typing only
    from nexustrade.portfolio_handle import Portfolio, PortfolioList
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_ERROR_BYTES = 64 * 1024
# Keep in lockstep with MAX_REDIRECTS in the TypeScript SDK's client.
_MAX_REDIRECTS = 5
# `status` for errors no HTTP status describes: the request never reached the
# API, or it returned 2xx with an envelope the client could not use. Reporting
# a literal 200 there would misattribute a 201 response.
_NO_HTTP_STATUS = 0
DEFAULT_API_BASE_URL = "https://nexustrade.io/api/v1"
WORKSPACE_SESSION_HEADER = "X-NexusTrade-Session"
_MAX_UPLOAD_PUT_ATTEMPTS = 5
_UPLOAD_PUT_INITIAL_BACKOFF_SECONDS = 0.5
_UPLOAD_PUT_MAX_BACKOFF_SECONDS = 8.0
_UPLOAD_PUT_JITTER_SECONDS = 0.25

# Polling defaults. Every NexusTrade job — backtest, optimization,
# walk-forward, and any future operation kind — reports through the same
# envelope, so one poller serves all of them. Kept in lockstep with the
# TypeScript SDK; the backoff is deterministic (no
# jitter) so both languages issue the identical request sequence.
_DEFAULT_POLL_TIMEOUT_SECONDS = 900
_DEFAULT_POLL_INTERVAL_SECONDS = 2
_MAX_POLL_INTERVAL_SECONDS = 15
_POLL_BACKOFF_FACTOR = 1.5
_TERMINAL_STATUSES = ("cancelled", "completed", "failed")

# Connecting a brokerage is a human opening a browser. Long enough for that,
# short enough that a forgotten terminal does not hang all afternoon.
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 300
_CONNECT_POLL_INTERVAL_SECONDS = 3

# Point batches larger than this are uploaded rather than sent inline.
_MAX_INLINE_POINT_BYTES = 512 * 1024
_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
_POINT_FIELDS = {
    "timestamp": "timestamp",
    "value": "value",
    "ticker": "ticker",
    "assetType": "assetType",
    "asset_type": "assetType",
    "availableAt": "availableAt",
    "available_at": "availableAt",
}


class NexusTradeApiError(RuntimeError):
    """Stable error raised for non-2xx NexusTrade SDK responses."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        operation_id: str | None = None,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        # The server's verdict that the same work may succeed if resubmitted
        # (a transient storage or network failure), as opposed to a defect in
        # the request itself.
        self.retryable = retryable
        # Set for operation errors (timeout / failure). A timed-out job is
        # still running, so the caller needs the id to resume waiting without
        # resubmitting — reading it out of the message is not an interface.
        self.operation_id = operation_id


class NexusTradeWorkspaceSessionExpiredError(NexusTradeApiError):
    """An explicitly supplied anonymous workspace can no longer be resumed."""

    def __init__(
        self,
        status: int,
        message: str,
        operation_id: str | None = None,
    ) -> None:
        super().__init__(
            status,
            "workspace_session_expired",
            message,
            operation_id,
        )


class UnsupportedBacktestOptionError(ValueError):
    """Raised when a backtest option is unsupported by the SDK backtest endpoint."""

    def __init__(
        self,
        unsupported_options: Sequence[str],
        message: str | None = None,
    ) -> None:
        self.unsupported_options = tuple(unsupported_options)
        super().__init__(
            message
            or (
                "Backtest option(s) not supported by the NexusTrade SDK backtest "
                f"endpoint: {', '.join(self.unsupported_options)}."
            )
        )


def _encode_path_segment(value: str) -> str:
    if not isinstance(value, str) or not value or value in (".", ".."):
        raise ValueError(
            f"Invalid path segment {value!r}: must be a non-empty string other "
            "than '.' or '..'."
        )
    return urllib.parse.quote(value, safe="")


_PERCENT_ENCODED_DOT_SEGMENT = re.compile(r"^(?:\.|%2e){1,2}$", re.IGNORECASE)


def _assert_no_traversal_segments(path: str) -> None:
    path_only = path.split("?", 1)[0].split("#", 1)[0]
    for segment in path_only.split("/"):
        decoded = urllib.parse.unquote(segment)
        if (
            segment in (".", "..")
            or decoded in (".", "..")
            or _PERCENT_ENCODED_DOT_SEGMENT.match(segment) is not None
        ):
            raise ValueError(
                f"Path must not contain '.' or '..' traversal segments: {path!r}"
            )


def _is_retryable_upload_http_status(status: int) -> bool:
    return status in (408, 429) or status >= 500


def _is_retryable_upload_error(error: NexusTradeApiError) -> bool:
    if error.code == "transport_error":
        return True
    if error.code == "upload_failed" and error.status != _NO_HTTP_STATUS:
        return _is_retryable_upload_http_status(error.status)
    return False


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlsplit(url)
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    return (
        parsed.scheme.lower(),
        (parsed.hostname or "").lower(),
        parsed.port or default_port,
    )


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow API redirects only when the bearer credential stays same-origin.

    Mutations are never replayed. urllib's default would downgrade a redirected
    POST to a bodyless GET; the TypeScript SDK's manual loop would re-POST the
    body. Both are wrong for an API where a POST launches a paid job, and they
    are wrong in *different* ways — so neither SDK follows a redirect on a
    non-GET request.
    """

    max_redirections = _MAX_REDIRECTS

    def redirect_request(
        self,
        request: urllib.request.Request,
        file_pointer: Any,
        code: int,
        message: str,
        headers: http.client.HTTPMessage,
        new_url: str,
    ) -> urllib.request.Request | None:
        if _origin(request.full_url) != _origin(new_url):
            raise NexusTradeApiError(
                code,
                "unsafe_redirect",
                "NexusTrade refused a cross-origin API redirect.",
            )
        if request.get_method() != "GET":
            raise NexusTradeApiError(
                code,
                "unsafe_redirect",
                "NexusTrade refused to follow a redirect on a "
                f"{request.get_method()} request.",
            )
        return super().redirect_request(
            request,
            file_pointer,
            code,
            message,
            headers,
            new_url,
        )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect (matching `redirect: "manual"` on presigned PUTs)."""

    def redirect_request(
        self,
        request: urllib.request.Request,
        file_pointer: Any,
        code: int,
        message: str,
        headers: http.client.HTTPMessage,
        new_url: str,
    ) -> urllib.request.Request | None:
        raise NexusTradeApiError(
            code,
            "unsafe_redirect",
            "NexusTrade refused to follow a redirect on a presigned upload.",
        )


_DEFAULT_URLOPEN = urllib.request.urlopen


def _urlopen(
    request: urllib.request.Request,
    *,
    timeout: float,
) -> Any:
    return urllib.request.build_opener(_SameOriginRedirectHandler()).open(
        request,
        timeout=timeout,
    )


def _urlopen_no_redirect(
    request: urllib.request.Request,
    *,
    timeout: float,
) -> Any:
    if urllib.request.urlopen is not _DEFAULT_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return urllib.request.build_opener(_NoRedirectHandler()).open(
        request,
        timeout=timeout,
    )


@runtime_checkable
class Transport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class UploadTransport(Protocol):
    """A transport that can PUT bytes to a presigned storage URL.

    The URL is absolute and the call carries no credential.
    """

    def put_bytes(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str,
    ) -> None: ...


@runtime_checkable
class PublicApiTransport(Protocol):
    """A transport that can read NexusTrade's public REST API.

    Those routes are served at ``/api/<path>`` on the API origin, beside the
    versioned SDK routes rather than under them. ``path`` is relative to
    ``/api/``. An API key is sent when the transport holds one; an anonymous
    workspace session is never sent, because these routes do not read it.
    """

    def get_public_api(self, path: str) -> dict[str, Any]: ...


@dataclass
class HttpTransport:
    api_key: str | None = field(repr=False)
    base_url: str
    workspace_session: str | None = field(default=None, repr=False)
    timeout_seconds: float = 30.0
    _use_default_archive_timeout: bool = field(default=False, repr=False)
    _workspace_session_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        if self.api_key is not None:
            self._validate_credential(self.api_key, "api_key")
        if self.workspace_session is not None:
            self._validate_credential(self.workspace_session, "workspace_session")
        parsed = urllib.parse.urlsplit(self.base_url)
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("NexusTrade base_url must be an absolute URL.")
        is_loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and not (
            parsed.scheme == "http" and is_loopback
        ):
            raise ValueError(
                "NexusTrade base_url must use HTTPS (HTTP is allowed only "
                "for loopback development)."
            )
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("NexusTrade base_url must not contain credentials.")
        if parsed.query or parsed.fragment:
            raise ValueError(
                "NexusTrade base_url must not contain a query or fragment."
            )
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive.")

    @staticmethod
    def _validate_credential(value: str, field_name: str) -> None:
        if (
            not isinstance(value, str)
            or not value
            or any(character.isspace() or ord(character) < 32 for character in value)
        ):
            raise ValueError(
                f"NexusTrade {field_name} must be a non-empty opaque token."
            )

    def export_workspace_session(self) -> str | None:
        """Return the anonymous workspace token after lazy bootstrap."""
        return self.workspace_session

    def import_workspace_session(self, workspace_session: str) -> None:
        """Resume an anonymous workspace without creating a replacement."""
        self._validate_credential(workspace_session, "workspace_session")
        self.workspace_session = workspace_session

    def _credential_headers(self) -> dict[str, str]:
        if self.api_key is not None:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {WORKSPACE_SESSION_HEADER: self._ensure_workspace_session()}

    def _ensure_workspace_session(self) -> str:
        if self.workspace_session is not None:
            return self.workspace_session
        with self._workspace_session_lock:
            if self.workspace_session is not None:
                return self.workspace_session
            self.workspace_session = self._bootstrap_workspace_session()
            return self.workspace_session

    def _bootstrap_workspace_session(self) -> str:
        parsed = urllib.parse.urlsplit(self.base_url)
        url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, "/api/workspace/session", "", "")
        )
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json"},
            method="POST",
        )
        try:
            with _urlopen(request, timeout=self.timeout_seconds) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise NexusTradeApiError(
                        response.status,
                        "response_too_large",
                        "NexusTrade workspace response exceeded the SDK size limit.",
                    )
                try:
                    decoded = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise NexusTradeApiError(
                        response.status,
                        "invalid_response",
                        "NexusTrade returned invalid JSON.",
                    ) from error
                workspace_session = (
                    decoded.get("workspaceSession")
                    if isinstance(decoded, dict)
                    else None
                )
                if not isinstance(workspace_session, str):
                    raise NexusTradeApiError(
                        response.status,
                        "invalid_response",
                        "Workspace response is missing workspaceSession.",
                    )
                self._validate_credential(workspace_session, "workspace_session")
                return workspace_session
        except urllib.error.HTTPError as error:
            raise self._api_error_from_http_error(error) from error
        except urllib.error.URLError as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error.reason),
            ) from error
        except (TimeoutError, OSError) as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error),
            ) from error

    @staticmethod
    def _api_error_from_http_error(
        error: urllib.error.HTTPError,
    ) -> NexusTradeApiError:
        raw = error.read(_MAX_ERROR_BYTES)
        try:
            decoded = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = {}
        error_body = decoded.get("error") if isinstance(decoded, dict) else None
        fallback = str(error.reason or "") or f"HTTP {error.code}"
        if isinstance(error_body, dict):
            code = str(error_body.get("code") or "api_error")
            message = str(error_body.get("message") or fallback)
        else:
            code = "api_error"
            # Public REST routes answer `{ message }` with no error envelope.
            plain = decoded.get("message") if isinstance(decoded, dict) else None
            message = plain if isinstance(plain, str) and plain else fallback
        if code.lower() == "workspace_session_expired":
            return NexusTradeWorkspaceSessionExpiredError(error.code, message)
        return NexusTradeApiError(error.code, code, message)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        _assert_no_traversal_segments(path)
        url = f"{self.base_url.rstrip('/')}/nexustrade/{path.lstrip('/')}"
        payload = (
            json.dumps(dict(body), separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        headers = {**self._credential_headers(), "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(
            url,
            data=payload,
            headers=headers,
            method=method,
        )
        # The lake allows 90 seconds including queue wait. Respect explicit user timeouts.
        archive = path == "hyperliquid/research" and body is not None and body.get("dataset") == "research"
        if archive and self._use_default_archive_timeout:
            return self._send(request, timeout=100.0)
        return self._send(request)

    def get_public_api(self, path: str) -> dict[str, Any]:
        _assert_no_traversal_segments(path)
        parsed = urllib.parse.urlsplit(self.base_url)
        url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, f"/api/{path.lstrip('/')}", "", "")
        )
        headers = {"Accept": "application/json"}
        if self.api_key is not None:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return self._send(urllib.request.Request(url, headers=headers, method="GET"))

    def _send(
        self, request: urllib.request.Request, *, timeout: float | None = None
    ) -> dict[str, Any]:
        try:
            with _urlopen(
                request,
                timeout=self.timeout_seconds if timeout is None else timeout,
            ) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise NexusTradeApiError(
                        response.status,
                        "response_too_large",
                        "NexusTrade response exceeded the SDK size limit.",
                    )
                try:
                    decoded = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise NexusTradeApiError(
                        response.status,
                        "invalid_response",
                        "NexusTrade returned invalid JSON.",
                    ) from error
                if not isinstance(decoded, dict):
                    raise NexusTradeApiError(
                        response.status,
                        "invalid_response",
                        "NexusTrade returned a non-object JSON response.",
                    )
                return decoded
        except urllib.error.HTTPError as error:
            raise self._api_error_from_http_error(error) from error
        except urllib.error.URLError as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error.reason),
            ) from error
        except (TimeoutError, OSError) as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error),
            ) from error

    def put_bytes(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str,
    ) -> None:
        """PUT a payload to a presigned storage URL. Sends no credential."""
        delay = _UPLOAD_PUT_INITIAL_BACKOFF_SECONDS
        for attempt in range(_MAX_UPLOAD_PUT_ATTEMPTS):
            try:
                self._put_bytes_once(url, data, content_type=content_type)
                return
            except NexusTradeApiError as error:
                if (
                    attempt >= _MAX_UPLOAD_PUT_ATTEMPTS - 1
                    or not _is_retryable_upload_error(error)
                ):
                    raise
            delay = min(delay * 2, _UPLOAD_PUT_MAX_BACKOFF_SECONDS)
            time.sleep(delay + random.uniform(0, _UPLOAD_PUT_JITTER_SECONDS))

    def _put_bytes_once(
        self,
        url: str,
        data: bytes,
        *,
        content_type: str,
    ) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "unsafe_upload_url",
                "NexusTrade refused a non-HTTPS upload URL.",
            )
        request = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": content_type},
            method="PUT",
        )
        try:
            with _urlopen_no_redirect(
                request,
                timeout=self.timeout_seconds,
            ) as response:
                if response.status not in (200, 201, 204):
                    raise NexusTradeApiError(
                        response.status,
                        "upload_failed",
                        f"Storage rejected the upload with HTTP {response.status}.",
                    )
        except urllib.error.HTTPError as error:
            raise NexusTradeApiError(
                error.code,
                "upload_failed",
                f"Storage rejected the upload: {error.reason}.",
            ) from error
        except urllib.error.URLError as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error.reason),
            ) from error
        except (TimeoutError, OSError) as error:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "transport_error",
                str(error),
            ) from error

def _stdout_is_interactive() -> bool:
    """Whether a human is plausibly watching. Never raises on odd streams."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _point_timestamp(value: Any) -> Any:
    """Render date/datetime objects as ISO-8601; pass strings through."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else value


def _custom_indicator_point(point: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one point to its wire shape.

    Accepts snake_case or camelCase field names and date/datetime objects.
    Raises on an unrecognized field rather than dropping it silently.
    """
    normalized: dict[str, Any] = {}
    for key, value in point.items():
        target = _POINT_FIELDS.get(key)
        if target is None:
            raise ValueError(
                f"Unknown custom indicator point field {key!r}. Points accept "
                "timestamp, value, ticker, asset_type, and available_at."
            )
        if value is None:
            continue
        normalized[target] = (
            _point_timestamp(value)
            if target in ("timestamp", "availableAt")
            else value
        )
    if "timestamp" not in normalized:
        raise ValueError("Every custom indicator point needs a timestamp.")
    if "value" not in normalized:
        raise ValueError("Every custom indicator point needs a value.")
    return normalized


def _custom_indicator_points(points: Any) -> list[dict[str, Any]]:
    if isinstance(points, Mapping) or not isinstance(points, Sequence):
        raise ValueError("points must be a sequence of point mappings.")
    return [_custom_indicator_point(point) for point in points]


_POINT_KINDS = {"observation", "period_aggregate", "disclosed"}
_AGGREGATE_PERIODS = {"1min", "1d", "1w", "1mo", "1q"}


def _date_only(value: Any) -> datetime.date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = datetime.date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _utc_datetime(value: Any) -> datetime.datetime | None:
    day = _date_only(value)
    if day:
        return datetime.datetime.combine(
            day, datetime.time(), datetime.timezone.utc
        )
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(datetime.timezone.utc)


def _utc_midnight(day: datetime.date) -> str:
    return f"{day.isoformat()}T00:00:00.000Z"


def _normalize_date_only_availability(value: str) -> str:
    day = _date_only(value)
    return _utc_midnight(day + datetime.timedelta(days=1)) if day else value


def _point_kind_points(
    points: list[dict[str, Any]],
    point_kind: Any,
    aggregate_period: Any = None,
) -> list[dict[str, Any]]:
    if point_kind is None:
        if aggregate_period is not None:
            raise ValueError("aggregate_period requires point_kind='period_aggregate'.")
        return points
    if point_kind not in _POINT_KINDS:
        raise ValueError(
            "point_kind must be observation, period_aggregate, or disclosed."
        )
    if point_kind == "period_aggregate":
        if aggregate_period not in _AGGREGATE_PERIODS:
            raise ValueError(
                "period_aggregate requires aggregate_period: 1min, 1d, 1w, 1mo, or 1q."
            )
    elif aggregate_period is not None:
        raise ValueError("aggregate_period is only valid for period_aggregate.")

    normalized: list[dict[str, Any]] = []
    for index, point in enumerate(points):
        row = dict(point)
        timestamp = row["timestamp"]
        available_at = row.get("availableAt")
        event_day = _date_only(timestamp)
        available_day = _date_only(available_at)
        event_time = _utc_datetime(timestamp)
        available_time = _utc_datetime(available_at)
        if point_kind == "observation":
            if available_at is None:
                row["availableAt"] = (
                    _utc_midnight(event_day) if event_day else timestamp
                )
            elif event_day and available_day == event_day:
                row["availableAt"] = _utc_midnight(event_day)
            elif available_day:
                row["availableAt"] = _normalize_date_only_availability(available_at)
            if event_time and available_time and available_time.date() > event_time.date():
                raise ValueError(
                    f"Point {index + 1}: observation available_at is after the event date."
                )
        elif point_kind == "disclosed":
            if available_at is None:
                raise ValueError(
                    f"Point {index + 1}: disclosed point_kind requires available_at."
                )
            if available_day:
                row["availableAt"] = _normalize_date_only_availability(available_at)
        elif aggregate_period == "1min":
            # One completed bar: timestamp is the bar open, available at bar close.
            if event_day or not event_time or event_time.second or event_time.microsecond:
                raise ValueError(
                    f"Point {index + 1}: 1min timestamp must be the bar-open instant "
                    "with an explicit UTC offset and no seconds."
                )
            bar_close = event_time + datetime.timedelta(minutes=1)
            if available_at is None:
                row["availableAt"] = bar_close.isoformat().replace("+00:00", "Z")
            else:
                explicit = (
                    _utc_datetime(_normalize_date_only_availability(available_at))
                    if available_day
                    else available_time
                )
                if not explicit or explicit < bar_close:
                    raise ValueError(
                        f"Point {index + 1}: available_at precedes the 1min bar close."
                    )
                if available_day:
                    row["availableAt"] = _normalize_date_only_availability(available_at)
        else:
            if not event_time:
                raise ValueError(
                    f"Point {index + 1}: aggregate timestamp must be date-only or include an explicit UTC offset."
                )
            if any(
                (
                    event_time.hour,
                    event_time.minute,
                    event_time.second,
                    event_time.microsecond,
                )
            ):
                raise ValueError(
                    f"Point {index + 1}: aggregate timestamp must be UTC midnight."
                )
            event_day = event_time.date()
            if aggregate_period == "1d":
                period_end = event_day + datetime.timedelta(days=1)
            elif aggregate_period == "1w":
                if event_day.weekday() != 0:
                    raise ValueError(
                        f"Point {index + 1}: 1w timestamp must be a Monday."
                    )
                period_end = event_day + datetime.timedelta(days=7)
            elif aggregate_period == "1mo":
                if event_day.day != 1:
                    raise ValueError(
                        f"Point {index + 1}: 1mo timestamp must be month start."
                    )
                period_end = datetime.date(
                    event_day.year + (1 if event_day.month == 12 else 0),
                    1 if event_day.month == 12 else event_day.month + 1,
                    1,
                )
            else:
                if event_day.day != 1 or event_day.month not in (1, 4, 7, 10):
                    raise ValueError(
                        f"Point {index + 1}: 1q timestamp must be quarter start."
                    )
                next_month = event_day.month + 3
                period_end = datetime.date(
                    event_day.year + (1 if next_month > 12 else 0),
                    next_month - 12 if next_month > 12 else next_month,
                    1,
                )
            derived = _utc_midnight(period_end)
            if available_at is None:
                row["availableAt"] = derived
            elif available_day:
                explicit_available = _normalize_date_only_availability(available_at)
                if explicit_available < derived:
                    raise ValueError(
                        f"Point {index + 1}: available_at precedes the aggregate close."
                    )
                row["availableAt"] = explicit_available
            elif available_time and available_time < datetime.datetime.combine(
                period_end, datetime.time(), datetime.timezone.utc
            ):
                raise ValueError(
                    f"Point {index + 1}: available_at precedes the aggregate close."
                )
        normalized.append(row)
    return normalized


def _points_jsonl(points: Sequence[Mapping[str, Any]]) -> bytes:
    return "".join(
        f"{json.dumps(dict(point), separators=(',', ':'))}\n" for point in points
    ).encode("utf-8")


def _inline_point_bytes(points: Sequence[Mapping[str, Any]]) -> int:
    return len(json.dumps(list(points), separators=(",", ":")).encode("utf-8"))


class AuthoredPortfolioPatch(TypedDict, total=False):
    """Finished authored fields; omitted values retain the saved state."""

    name: str
    initialValue: float
    strategies: Sequence[Mapping[str, Any]]
    deployment: Mapping[str, Any]
    policy: Mapping[str, Any]
    dividendPolicy: Literal["cash", "reinvest"]
    cashSettlement: Literal["T1"] | None
    alertsEnabled: bool
    supportsFractionalShares: bool
    supportsCrypto: bool


class UpdatePortfolioOperation(TypedDict):
    """Save all authored changes together, without a model call."""

    type: Literal["updatePortfolio"]
    portfolio: AuthoredPortfolioPatch


class PortfolioRenameOperation(TypedDict):
    """Rename the book."""

    type: Literal["rename"]
    name: str


class AddStrategiesOperation(TypedDict):
    """Append strategies, leaving existing ones and their open orders alone."""

    type: Literal["addStrategies"]
    strategyObjects: Sequence[Mapping[str, Any]]


class RemoveStrategiesOperation(TypedDict):
    """Remove by strategy id from a fetched portfolio. Names are not accepted."""

    type: Literal["removeStrategies"]
    strategyIds: Sequence[str]


class ReplaceStrategyByIdOperation(TypedDict):
    """Swap one strategy, addressed by its id."""

    type: Literal["replaceStrategy"]
    targetStrategyId: str
    strategyObject: Mapping[str, Any]


class ReplaceStrategyByNameOperation(TypedDict):
    """Swap one strategy, addressed by its name."""

    type: Literal["replaceStrategy"]
    targetStrategyName: str
    strategyObject: Mapping[str, Any]


class ReplaceStrategiesOperation(TypedDict):
    """Replace the whole strategy set.

    The array REPLACES the book, so a strategy left out is deleted. Carry
    unchanged strategies through verbatim, including the ``orderExecution``
    each already has.
    """

    type: Literal["replaceStrategies"]
    strategyObjects: Sequence[Mapping[str, Any]]


#: The edits :meth:`NexusTradeClient.update_portfolio` accepts. The book is
#: addressed by the method argument, so an operation never carries a portfolio
#: id of its own. Strategy payloads are FINISHED objects in the shape
#: ``nexustrade.strategy()`` emits, ``orderExecution`` included; the server
#: ingests them with no LLM in the path and rejects natural-language strings.
#: Authored changes in one call commit together. Deploy, undeploy and delete
#: remain separate account operations.
PortfolioEditOperation = Union[
    UpdatePortfolioOperation,
    PortfolioRenameOperation,
    AddStrategiesOperation,
    RemoveStrategiesOperation,
    ReplaceStrategyByIdOperation,
    ReplaceStrategyByNameOperation,
    ReplaceStrategiesOperation,
]


class BacktestCollateralStatistics(TypedDict, total=False):
    """How much capital a backtest actually had on the line.

    Read it off a terminal operation's ``result["statistics"]``, alongside the
    return the run earned.

    Both keys are optional and nullable, and absence is meaningful: a backtest
    run before the engine reported collateral carries no value at all. That is
    NOT zero — these books lock a few thousand dollars against a portfolio worth
    orders of magnitude more, so substituting 0, or the portfolio's value, turns
    an unanswered question into a wrong answer. Show "not recorded" instead.

    Never reconstruct either number from ``cash - buyingPower``: buying power is
    clamped at both ends and carries an open credit-spread premium term, so the
    inversion breaks precisely on the heavily collateralised books this
    measures.

    ``peakReservedCollateral``
        Largest collateral locked at any tick of the run, in account currency.
    ``medianReservedCollateral``
        Median collateral across the ticks that HELD at least one position.
        Flat ticks are excluded on purpose — a 0DTE book is empty overnight and
        at weekends, and counting those ticks would drive the median to zero.
    """

    peakReservedCollateral: float | None
    medianReservedCollateral: float | None


def wait_for_operation(
    fetch: Callable[[str], Mapping[str, Any]],
    operation_id: str,
    *,
    timeout_seconds: float = _DEFAULT_POLL_TIMEOUT_SECONDS,
    poll_interval_seconds: float = _DEFAULT_POLL_INTERVAL_SECONDS,
    max_poll_interval_seconds: float = _MAX_POLL_INTERVAL_SECONDS,
    raise_on_failure: bool = True,
) -> dict[str, Any]:
    """Poll ``fetch(operation_id)`` until the operation reaches a terminal state.

    Works for any operation kind because every NexusTrade job reports the same
    ``{id, kind, status, result?, error?}`` envelope. Pass any getter with that
    shape — ``client.get_backtest``, ``get_optimization``, ``get_walk_forward``.

    Returns the terminal operation. Raises ``NexusTradeApiError`` on timeout,
    and on a failed/cancelled operation unless ``raise_on_failure`` is False.
    Transient read failures retry the same operation, with backoff, at most
    twice consecutively. Persistent outages retain their cause and operation id.
    """
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be positive.")
    if (
        isinstance(poll_interval_seconds, bool)
        or not isinstance(poll_interval_seconds, (int, float))
        or not math.isfinite(poll_interval_seconds)
        or poll_interval_seconds < 0
        or isinstance(max_poll_interval_seconds, bool)
        or not isinstance(max_poll_interval_seconds, (int, float))
        or not math.isfinite(max_poll_interval_seconds)
        or max_poll_interval_seconds < 0
    ):
        raise ValueError("poll intervals must not be negative.")

    deadline = time.monotonic() + timeout_seconds
    interval = min(poll_interval_seconds, max_poll_interval_seconds)
    last_state: tuple[str, str] | None = None
    consecutive_errors = 0
    while True:
        try:
            operation = dict(fetch(operation_id))
        except NexusTradeApiError as error:
            consecutive_errors += 1
            transient = (error.code == "transport_error" or error.retryable
                         or error.status in (408, 429) or error.status >= 500)
            remaining = deadline - time.monotonic()
            if not transient or consecutive_errors >= 3 or remaining <= 0:
                if isinstance(error, NexusTradeWorkspaceSessionExpiredError):
                    raise NexusTradeWorkspaceSessionExpiredError(
                        error.status,
                        error.message,
                        operation_id,
                    ) from error
                raise NexusTradeApiError(
                    error.status, error.code, error.message, operation_id,
                    retryable=error.retryable or transient,
                ) from error
            time.sleep(min(max(1.0, interval), remaining))
            interval = min(max(1.0, interval) * _POLL_BACKOFF_FACTOR,
                           max(1.0, max_poll_interval_seconds))
            continue
        consecutive_errors = 0
        status = str(operation.get("status") or "")
        state = (str(operation.get("id") or operation_id), status)
        # Remote waiting is not child CPU/disk I/O. Status transitions are
        # evidence; a successful poll of the same frozen state is not.
        if state != last_state:
            touch_activity()
            last_state = state
        if status in _TERMINAL_STATUSES:
            if raise_on_failure and status != "completed":
                raise _operation_failure(operation, operation_id, status)
            return operation

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "operation_timeout",
                f"Operation {operation_id} was still '{status or 'unknown'}' "
                f"after {timeout_seconds:g}s. It is still running — poll "
                "again with the same id (error.operation_id) rather than "
                "resubmitting.",
                operation_id,
            )
        if interval > 0:
            time.sleep(min(interval, remaining))
        interval = min(interval * _POLL_BACKOFF_FACTOR, max_poll_interval_seconds)


def _operation_failure(
    operation: Mapping[str, Any],
    operation_id: str,
    status: str,
) -> NexusTradeApiError:
    error = operation.get("error")
    code = "operation_cancelled" if status == "cancelled" else "operation_failed"
    message = f"Operation {operation_id} {status}."
    retryable = False
    if isinstance(error, Mapping):
        code = str(error.get("code") or code)
        message = str(error.get("message") or message)
        retryable = error.get("retryable") is True
    return NexusTradeApiError(
        _NO_HTTP_STATUS, code, message, operation_id, retryable=retryable
    )


class NexusTradeClient:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        workspace_session: str | None = None,
        transport: Transport | None = None,
        request_timeout_seconds: float | None = None,
    ) -> None:
        if transport is not None:
            if request_timeout_seconds is not None:
                raise ValueError(
                    "request_timeout_seconds applies only to the built-in "
                    "HTTP transport; configure a custom transport directly."
                )
            self._transport = transport
            return
        # Lazy and memoized: the tree is walked at most once, and not at all
        # when the environment already answers — which is always true inside
        # run_compute, where the platform injects both variables.
        # Never let a parent `.env` redirect an API key that came from
        # os.environ or constructor arguments: `.env` NEXUSTRADE_API_BASE_URL
        # is consulted only when NEXUSTRADE_API_KEY was loaded from that same
        # `.env` file.
        dotenv = LazyDotenv()
        live_key = live_environment_value("NEXUSTRADE_API_KEY")
        live_url = live_environment_value("NEXUSTRADE_API_BASE_URL")
        resolved_key: str | None = None
        api_key_from_dotenv = False
        if api_key is not None:
            resolved_key = api_key
        elif live_key is not None:
            resolved_key = live_key
        else:
            dotenv_key = dotenv.get("NEXUSTRADE_API_KEY")
            if dotenv_key and dotenv_key.strip():
                resolved_key = dotenv_key
                api_key_from_dotenv = True
        resolved_url: str | None = None
        if base_url is not None:
            resolved_url = base_url
        elif live_url is not None:
            resolved_url = live_url
        elif api_key_from_dotenv:
            dotenv_url = dotenv.get("NEXUSTRADE_API_BASE_URL")
            if dotenv_url and dotenv_url.strip():
                resolved_url = dotenv_url
        self._transport = HttpTransport(
            resolved_key,
            resolved_url or DEFAULT_API_BASE_URL,
            workspace_session=workspace_session,
            _use_default_archive_timeout=request_timeout_seconds is None,
            **(
                {"timeout_seconds": request_timeout_seconds}
                if request_timeout_seconds is not None
                else {}
            ),
        )

    @classmethod
    def from_environment(
        cls, *, request_timeout_seconds: float | None = None
    ) -> "NexusTradeClient":
        return cls(request_timeout_seconds=request_timeout_seconds)

    def export_workspace_session(self) -> str | None:
        """Return the anonymous workspace token after the first API call."""
        exporter = getattr(self._transport, "export_workspace_session", None)
        return exporter() if callable(exporter) else None

    def import_workspace_session(self, workspace_session: str) -> None:
        """Resume an existing anonymous workspace without replacing it."""
        importer = getattr(self._transport, "import_workspace_session", None)
        if not callable(importer):
            raise ValueError(
                "The configured transport does not support workspace sessions."
            )
        importer(workspace_session)

    def create_portfolio(
        self,
        portfolio: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        response = self._transport.request(
            "POST",
            "portfolios",
            body=portfolio,
            idempotency_key=idempotency_key,
        )
        result = response.get("portfolio")
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Portfolio response is missing portfolio.",
            )
        return result

    def list_portfolios(
        self,
        *,
        portfolio_ids: Sequence[str] | None = None,
        include_inactive: bool | None = None,
        include_paper: bool | None = None,
        include_live: bool | None = None,
        include_chat_portfolios: bool | None = None,
        include_positions: bool | None = None,
        search: str | None = None,
        limit: int | None = None,
        page: int | None = None,
    ) -> "PortfolioList":
        """List portfolios with optional filters and pagination.

        ``include_positions`` defaults off when ``search`` is set.
        """
        from nexustrade.portfolio_handle import Portfolio, PortfolioList

        params: list[tuple[str, str]] = []
        if portfolio_ids:
            params.append(("portfolioIds", ",".join(portfolio_ids)))
        for key, value in (
            ("includeInactive", include_inactive),
            ("includePaper", include_paper),
            ("includeLive", include_live),
            ("includeChatPortfolios", include_chat_portfolios),
            ("includePositions", include_positions),
            ("search", search),
            ("limit", limit),
            ("page", page),
        ):
            if value is not None:
                params.append(
                    (key, str(value).lower() if isinstance(value, bool) else str(value))
                )
        query = urllib.parse.urlencode(params)
        path = f"portfolios?{query}" if query else "portfolios"
        response = self._transport.request("GET", path)
        rows = response.get("portfolios")
        if not isinstance(rows, list):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Portfolio list response is missing portfolios.",
            )
        handles = [
            Portfolio(row, client=self) if isinstance(row, Mapping) else Portfolio(client=self)
            for row in rows
        ]
        return PortfolioList(
            {
                "portfolios": handles,
                "page": response.get("page", 1),
                "limit": response.get("limit", 20),
                "total": response.get("total", len(handles)),
                "totalPages": response.get("totalPages", 1),
                "scopes": response.get("scopes") or {},
            }
        )

    def get_portfolio(self, portfolio_id: str) -> "Portfolio":
        from nexustrade.portfolio_handle import Portfolio

        response = self._transport.request(
            "GET",
            f"portfolios/{_encode_path_segment(portfolio_id)}",
        )
        result = response.get("portfolio")
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Portfolio response is missing portfolio.",
            )
        return Portfolio(result, client=self)

    def update_portfolio(
        self,
        portfolio_id: str,
        operations: Sequence[PortfolioEditOperation],
        *,
        idempotency_key: str,
    ) -> "Portfolio":
        """Apply deterministic no-code edits without invoking Aurora.

        A finished authored patch can combine strategies, cadence, eligibility,
        dividends and name in one atomic save. Account activation remains gated.
        """
        from nexustrade.portfolio_handle import Portfolio

        if not operations:
            raise ValueError("update_portfolio needs at least one operation.")
        response = self._transport.request(
            "POST",
            f"portfolios/{_encode_path_segment(portfolio_id)}/operations",
            body={"operations": [dict(operation) for operation in operations]},
            idempotency_key=idempotency_key,
        )
        result = response.get("portfolio")
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Portfolio update response is missing portfolio.",
            )
        return Portfolio(result, client=self)

    def fork_public_portfolio(
        self,
        shared_portfolio_id: str,
        *,
        idempotency_key: str,
        target_portfolio_id: str | None = None,
        name: str | None = None,
        mode: Literal["replace", "append"] = "replace",
    ) -> "Portfolio":
        """Fork a public/shared portfolio into this workspace."""
        from nexustrade.portfolio_handle import Portfolio

        body: dict[str, Any] = {
            "target": "existing" if target_portfolio_id else "new",
            "mode": mode,
        }
        if target_portfolio_id:
            body["targetPortfolioId"] = target_portfolio_id
        if name:
            body["name"] = name
        response = self._transport.request(
            "POST",
            "shared-portfolios/"
            f"{_encode_path_segment(shared_portfolio_id)}/fork",
            body=body,
            idempotency_key=idempotency_key,
        )
        result = response.get("portfolio")
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Portfolio fork response is missing portfolio.",
            )
        return Portfolio(result, client=self)

    def deploy(
        self,
        portfolio_id: str,
        *,
        frequency: str | None = None,
    ) -> dict[str, Any]:
        """Mint/activate a paper portfolio from a chat draft (or re-activate)."""
        body: dict[str, Any] = {}
        if frequency is not None:
            body["frequency"] = frequency
        response = self._transport.request(
            "POST",
            f"portfolios/{_encode_path_segment(portfolio_id)}/deploy",
            body=body,
        )
        result = response.get("deployment")
        if not isinstance(result, dict):
            result = response if isinstance(response, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("portfolioId"), str):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Deploy response is missing portfolioId.",
            )
        return result

    def undeploy(self, portfolio_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "POST",
            f"portfolios/{_encode_path_segment(portfolio_id)}/undeploy",
            body={},
        )
        result = response.get("undeployment")
        if not isinstance(result, dict):
            result = response if isinstance(response, dict) else None
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Undeploy response is missing body.",
            )
        return result

    def create_custom_indicator(
        self,
        indicator: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create a custom data source and return it, including its id.

        Pass ``{"name": ..., "scope": ..., "description": ...,
        "point_kind": ..., "aggregate_period": ..., "points": [...]}``.
        ``scope`` is ``"global"`` (one series) or ``"asset"`` (one series per
        ticker, so every point needs a ``ticker``); it defaults to ``"global"``
        and cannot be changed later. ``points`` is optional and unlimited in
        size — small batches are sent with the request, larger ones are
        uploaded, and the returned indicator reflects what landed either way.
        ``point_kind`` applies one public availability contract before either
        path. Use ``observation`` for point-in-time samples,
        ``period_aggregate`` plus ``aggregate_period`` for closed periods, and
        ``disclosed`` when every row supplies its publication time.

        The id it returns is what a ``CustomIndicator`` node binds to::

            series = client.create_custom_indicator(
                {
                    "name": "WSB NVDA Mentions",
                    "scope": "asset",
                    "points": [
                        {"timestamp": "2024-04-01", "value": 152, "ticker": "NVDA"},
                    ],
                },
                idempotency_key="wsb-mentions-v1",
            )
            nt.CustomIndicator(
                nt.stock_asset("NVDA"), series["customIndicatorId"]
            )

        Retrying with the same ``idempotency_key`` returns the original series
        rather than creating a second one.
        """
        spec = dict(indicator)
        name = spec.pop("name", None)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("create_custom_indicator requires a name.")
        raw_points = spec.pop("points", None)
        point_kind = spec.pop("point_kind", None)
        aggregate_period = spec.pop("aggregate_period", None)
        points = _point_kind_points(
            _custom_indicator_points(raw_points) if raw_points else [],
            point_kind,
            aggregate_period,
        )
        body: dict[str, Any] = {"name": name.strip()}
        if point_kind is not None:
            body["pointKind"] = point_kind
        if aggregate_period is not None:
            body["aggregatePeriod"] = aggregate_period
        for key in ("description", "scope"):
            value = spec.pop(key, None)
            if value is not None:
                body[key] = value
        if spec:
            raise ValueError(
                "Unknown custom indicator field(s): "
                f"{', '.join(sorted(spec))}. Expected name, description, "
                "scope, point_kind, aggregate_period, and points."
            )
        inline = points and _inline_point_bytes(points) <= _MAX_INLINE_POINT_BYTES
        if inline:
            body["points"] = points
        created = self._custom_indicator(
            self._transport.request(
                "POST",
                "custom-indicators",
                body=body,
                idempotency_key=idempotency_key,
            )
        )
        if inline or not points:
            return created
        custom_indicator_id = str(created["customIndicatorId"])
        # The same key is safe here: the server namespaces an idempotency
        # claim by operation, and deriving a suffixed key could overrun its
        # 160-character limit.
        upload = self._upload_custom_indicator_points(
            custom_indicator_id,
            points,
            idempotency_key=idempotency_key,
        )
        return {
            **self.get_custom_indicator(custom_indicator_id),
            "upload": upload,
        }

    def research_hyperliquid(
        self,
        *,
        dataset: Literal["tracked", "research"],
        coin: str,
        view: Literal["wallets", "fills", "behavior", "consensus"] | None = None,
        wallet: str | None = None,
        days: int | None = None,
        limit: int | None = None,
        through: int | None = None,
        as_of: int | None = None,
        manifest_sha256: str | None = None,
        offset: int | None = None,
        ranking: Literal["grossClosedPnl", "netClosedPnl", "fills", "activeDays", "volume"] | None = None,
        min_fills: int | None = None,
        min_active_days: int | None = None,
    ) -> dict[str, Any]:
        """Query tracked observations or a retrospective snapshot. Times are UTC epoch ms."""
        if any(value is not None for value in (ranking, min_fills, min_active_days)):
            if dataset != "research" or view not in (None, "wallets") or wallet is not None:
                raise ValueError("Ranking filters apply only to research wallet rankings")
        fields = {
            "ranking": ranking, "minFills": min_fills, "minActiveDays": min_active_days,
            "dataset": dataset, "coin": coin, "view": view, "wallet": wallet,
            "days": days, "limit": limit, "through": through, "asOf": as_of,
            "manifestSha256": manifest_sha256, "offset": offset,
        }
        return self._transport.request(
            "POST", "hyperliquid/research",
            body={key: value for key, value in fields.items() if value is not None},
        )

    def create_hyperliquid_indicator(
        self,
        *,
        name: str,
        coin: str,
        wallets: Sequence[str],
        metric: Literal["longConsensus", "shortConsensus", "netFlow", "trades", "position", "realizedPnl"],
        window_minutes: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create managed Custom Data for wallets with continuous live coverage."""
        if isinstance(wallets, str):
            raise ValueError("Provide a sequence of wallet addresses.")
        return self._custom_indicator(
            self._transport.request(
                "POST", "custom-indicators/hyperliquid",
                body={
                    "name": name, "coin": coin, "wallets": list(wallets),
                    "metric": metric, "windowMinutes": window_minutes,
                },
                idempotency_key=idempotency_key,
            )
        )

    def list_custom_indicators(
        self,
        *,
        include_archived: bool | None = None,
    ) -> list[dict[str, Any]]:
        """List the custom data sources this account owns."""
        path = "custom-indicators"
        if include_archived is not None:
            path = f"{path}?includeArchived={str(include_archived).lower()}"
        response = self._transport.request("GET", path)
        indicators = response.get("indicators")
        if not isinstance(indicators, list):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Custom indicator list response is missing indicators.",
            )
        return [dict(row) for row in indicators if isinstance(row, Mapping)]

    def get_custom_indicator(self, custom_indicator_id: str) -> dict[str, Any]:
        """Read one custom data source, including its current point count."""
        return self._custom_indicator(
            self._transport.request(
                "GET",
                f"custom-indicators/{_encode_path_segment(custom_indicator_id)}",
            )
        )

    def append_custom_indicator_points(
        self,
        custom_indicator_id: str,
        points: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: str,
        point_kind: str | None = None,
        aggregate_period: str | None = None,
    ) -> dict[str, Any]:
        """Add points to an existing series and return the updated indicator.

        Recurring collection must append to the same ``custom_indicator_id``
        every run; creating a fresh series per run splits the history into
        fragments a strategy cannot read. Re-sending an identical batch is
        safe — the duplicate is not written twice.

        The batch is unlimited in size and, as with creation, is sent inline or
        uploaded depending on how large it is.
        """
        normalized = _point_kind_points(
            _custom_indicator_points(points), point_kind, aggregate_period
        )
        if not normalized:
            raise ValueError("append_custom_indicator_points needs at least one point.")
        quoted = _encode_path_segment(custom_indicator_id)
        if _inline_point_bytes(normalized) <= _MAX_INLINE_POINT_BYTES:
            response = self._transport.request(
                "POST",
                f"custom-indicators/{quoted}/points",
                body={
                    "points": normalized,
                    **({"pointKind": point_kind} if point_kind else {}),
                    **(
                        {"aggregatePeriod": aggregate_period}
                        if aggregate_period
                        else {}
                    ),
                },
                idempotency_key=idempotency_key,
            )
            indicator = response.get("indicator")
            if not isinstance(indicator, dict):
                raise NexusTradeApiError(
                    _NO_HTTP_STATUS,
                    "invalid_response",
                    "Custom indicator response is missing indicator.",
                )
            return indicator
        upload = self._upload_custom_indicator_points(
            custom_indicator_id,
            normalized,
            idempotency_key=idempotency_key,
        )
        return {
            **self.get_custom_indicator(custom_indicator_id),
            "upload": upload,
        }

    def replace_custom_indicator_points(
        self,
        custom_indicator_id: str,
        points: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: str,
        allow_shrink: bool = False,
        point_kind: str | None = None,
        aggregate_period: str | None = None,
    ) -> dict[str, Any]:
        """Replace the complete series while retaining the same indicator id."""
        normalized = _point_kind_points(
            _custom_indicator_points(points), point_kind, aggregate_period
        )
        if not normalized:
            raise ValueError("replace_custom_indicator_points needs at least one point.")
        quoted = _encode_path_segment(custom_indicator_id)
        if _inline_point_bytes(normalized) <= _MAX_INLINE_POINT_BYTES:
            return self._custom_indicator(
                self._transport.request(
                "PUT",
                f"custom-indicators/{quoted}/points",
                body={
                    "points": normalized,
                    "allowShrink": allow_shrink,
                    **({"pointKind": point_kind} if point_kind else {}),
                    **(
                        {"aggregatePeriod": aggregate_period}
                        if aggregate_period
                        else {}
                    ),
                },
                idempotency_key=idempotency_key,
                )
            )
        upload = self._upload_custom_indicator_points(
            custom_indicator_id,
            normalized,
            idempotency_key=idempotency_key,
            mode="replace",
            allow_shrink=allow_shrink,
        )
        return {**self.get_custom_indicator(custom_indicator_id), "upload": upload}

    def archive_custom_indicator(
        self,
        custom_indicator_id: str,
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Soft-archive an indicator; confirm when active portfolios use it."""
        quoted = _encode_path_segment(custom_indicator_id)
        response = self._transport.request(
            "DELETE",
            f"custom-indicators/{quoted}",
            body={"confirm": confirm},
        )
        archive = response.get("archive")
        if not isinstance(archive, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Custom indicator archive response is missing archive details.",
            )
        return archive

    def restore_custom_indicator(
        self,
        custom_indicator_id: str,
    ) -> dict[str, Any]:
        """Restore a soft-archived indicator."""
        quoted = _encode_path_segment(custom_indicator_id)
        return self._custom_indicator(
            self._transport.request(
                "POST",
                f"custom-indicators/{quoted}/restore",
                body={},
            )
        )

    def create_custom_indicator_upload(
        self,
        custom_indicator_id: str,
        *,
        file_name: str,
        idempotency_key: str,
        format: str = "jsonl",
        content_type: str | None = None,
        size_bytes: int | None = None,
        mode: str | None = None,
        allow_shrink: bool | None = None,
    ) -> dict[str, Any]:
        """Open an upload slot and return a presigned ``uploadUrl`` to PUT to.

        Accepts ``csv``, ``json``, or ``jsonl`` up to 100 MB. PUT the bytes to
        the returned URL, then call ``complete_custom_indicator_upload``. Most
        callers can pass ``points`` to ``create_custom_indicator`` or
        ``append_custom_indicator_points`` instead and skip all three steps.

        Retrying with the same ``idempotency_key`` re-signs the same job, since
        the first URL expires in 15 minutes. Once its bytes have arrived the
        reply carries no ``uploadUrl`` — there is nothing left to send, so skip
        the PUT and wait on ``jobId``.
        """
        body: dict[str, Any] = {"fileName": file_name, "format": format}
        if content_type is not None:
            body["contentType"] = content_type
        if size_bytes is not None:
            body["sizeBytes"] = size_bytes
        if mode is not None:
            body["mode"] = mode
        if allow_shrink is not None:
            body["allowShrink"] = allow_shrink
        response = self._transport.request(
            "POST",
            f"custom-indicators/{_encode_path_segment(custom_indicator_id)}/uploads",
            body=body,
            idempotency_key=idempotency_key,
        )
        ticket = response.get("ticket")
        if not isinstance(ticket, dict) or not ticket.get("jobId"):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Upload response is missing ticket.",
            )
        return ticket

    def complete_custom_indicator_upload(
        self,
        custom_indicator_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Start validation of uploaded bytes and return the operation."""
        return self._operation(
            self._transport.request(
                "POST",
                f"custom-indicators/{_encode_path_segment(custom_indicator_id)}"
                f"/uploads/{_encode_path_segment(job_id)}/complete",
                body={},
            )
        )

    def get_custom_indicator_upload(
        self,
        custom_indicator_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Read an upload operation. ``phase`` distinguishes the live states."""
        return self._operation(
            self._transport.request(
                "GET",
                f"custom-indicators/{_encode_path_segment(custom_indicator_id)}"
                f"/uploads/{_encode_path_segment(job_id)}",
            )
        )

    def wait_for_custom_indicator_upload(
        self,
        custom_indicator_id: str,
        job_id: str,
        **options: Any,
    ) -> dict[str, Any]:
        """Block until an upload is validated. See ``wait_for_operation``."""
        return wait_for_operation(
            lambda pending_id: self.get_custom_indicator_upload(
                custom_indicator_id,
                pending_id,
            ),
            job_id,
            **options,
        )

    def _upload_custom_indicator_points(
        self,
        custom_indicator_id: str,
        points: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: str,
        mode: str | None = None,
        allow_shrink: bool | None = None,
    ) -> dict[str, Any]:
        payload = _points_jsonl(points)
        if len(payload) > _MAX_UPLOAD_BYTES:
            raise ValueError(
                f"{len(points)} points serialize to "
                f"{len(payload) // (1024 * 1024)} MB, over the 100 MB upload "
                "limit. Send them in several batches."
            )
        transport = self._transport
        if not isinstance(transport, UploadTransport):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "unsupported_transport",
                "Uploading a large point batch requires HttpTransport.put_bytes.",
            )
        ticket = self.create_custom_indicator_upload(
            custom_indicator_id,
            file_name=f"{custom_indicator_id}-points.jsonl",
            format="jsonl",
            size_bytes=len(payload),
            idempotency_key=idempotency_key,
            mode=mode,
            allow_shrink=allow_shrink,
        )
        job_id = str(ticket["jobId"])
        # No upload URL means this batch already reached the server on an
        # earlier attempt, so resume at polling instead of re-sending it.
        if ticket.get("uploadUrl"):
            headers = ticket.get("headers")
            content_type = "application/x-ndjson"
            if isinstance(headers, Mapping):
                content_type = str(headers.get("Content-Type") or content_type)
            transport.put_bytes(
                str(ticket["uploadUrl"]),
                payload,
                content_type=content_type,
            )
            self.complete_custom_indicator_upload(custom_indicator_id, job_id)
        return self.wait_for_custom_indicator_upload(custom_indicator_id, job_id)

    @staticmethod
    def _custom_indicator(response: Mapping[str, Any]) -> dict[str, Any]:
        indicator = response.get("indicator")
        if not isinstance(indicator, dict) or not indicator.get("customIndicatorId"):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Custom indicator response is missing indicator.",
            )
        return indicator

    # sandbox-prune:begin trading-surface
    def list_brokerages(self) -> list[dict[str, Any]]:
        """Every connectable brokerage and whether this account has linked it.

        Reports all of them, connected or not, each with a ``connectUrl`` — an
        empty result would say nothing about what to do next.
        """
        response = self._transport.request("GET", "brokerages")
        brokerages = response.get("brokerages")
        if not isinstance(brokerages, list):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Brokerage response is missing brokerages.",
            )
        return [dict(row) for row in brokerages if isinstance(row, Mapping)]

    def get_brokerage(self, brokerage: str) -> dict[str, Any]:
        """Whether one named brokerage is connected."""
        response = self._transport.request(
            "GET",
            f"brokerages/{_encode_path_segment(brokerage)}",
        )
        result = response.get("brokerage")
        if not isinstance(result, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Brokerage response is missing brokerage.",
            )
        return result

    def connect_brokerage(
        self,
        brokerage: str,
        *,
        wait: bool | None = None,
        timeout_seconds: float = _DEFAULT_CONNECT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = _CONNECT_POLL_INTERVAL_SECONDS,
    ) -> dict[str, Any]:
        """Return the brokerage once connected, printing where to connect it.

        Linking a brokerage is an OAuth redirect, so an API key cannot complete
        it — a human has to open the URL. What this does is make that
        unmissable and then wait for it.

        ``wait`` defaults to whether stdout is a terminal. Interactively it
        prints the URL and polls until the link appears. Non-interactively — CI,
        cron, a piped script — it raises ``brokerage_not_connected`` at once
        rather than stalling for the timeout in front of nobody. Pass ``wait``
        explicitly to override either way.
        """
        current = self.get_brokerage(brokerage)
        if current.get("connected"):
            return current

        connect_url = str(current.get("connectUrl") or "")
        message = (
            f"{brokerage} is not connected. Connect it at {connect_url} — "
            "linking a brokerage is a browser flow an API key cannot complete."
        )
        should_wait = _stdout_is_interactive() if wait is None else bool(wait)
        if not should_wait:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "brokerage_not_connected",
                message,
            )

        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive.")
        if (
            isinstance(poll_interval_seconds, bool)
            or not isinstance(poll_interval_seconds, (int, float))
            or not math.isfinite(poll_interval_seconds)
            or poll_interval_seconds < 0
        ):
            raise ValueError("poll_interval_seconds must not be negative.")

        print(message, flush=True)
        print(f"Waiting for {brokerage} to be connected…", flush=True)
        deadline = time.monotonic() + timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NexusTradeApiError(
                    _NO_HTTP_STATUS,
                    "brokerage_not_connected",
                    f"{brokerage} was still not connected after "
                    f"{timeout_seconds:g}s. {message}",
                )
            time.sleep(min(poll_interval_seconds, remaining))
            current = self.get_brokerage(brokerage)
            if current.get("connected"):
                print(f"{brokerage} connected.", flush=True)
                return current

    def create_orders(
        self,
        portfolio_id: str,
        orders: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Stage orders against a portfolio.

        **Paper orders are accepted immediately. Live orders are staged for
        approval and are never sent to a broker by this call.** A live response
        carries ``requiresApproval: True`` and an ``approvalUrl``; nothing has
        traded until a human approves it there. No argument changes that.

        ```python
        result = client.create_orders(
            portfolio_id,
            [{"asset": {"name": "SPY", "type": "STOCK", "symbol": "SPY"},
              "side": "BUY", "quantity": 10, "orderType": "MARKET"}],
            idempotency_key="rebalance-2024-04-01",
        )
        if result["requiresApproval"]:
            print("approve at", result["approvalUrl"])
        ```
        """
        if not isinstance(orders, Sequence) or isinstance(orders, Mapping):
            raise ValueError("orders must be a sequence of order mappings.")
        if not orders:
            raise ValueError("create_orders needs at least one order.")
        return self._transport.request(
            "POST",
            "orders",
            body={
                "portfolioId": portfolio_id,
                "orders": [dict(order) for order in orders],
            },
            idempotency_key=idempotency_key,
        )

    def list_orders(
        self,
        *,
        portfolio_id: str | None = None,
        statuses: Sequence[str] | None = None,
        page: int | None = None,
        limit: int | None = None,
        include_rebalance_orders: bool | None = None,
    ) -> dict[str, Any]:
        """List owned orders; default statuses are Accepted and Pending User Approval.

        Pages are 1-based. Inspect total, totalPages and truncated for pagination.
        """
        if statuses is not None and (isinstance(statuses, str) or not statuses):
            raise ValueError("statuses must be a non-empty sequence of strings.")
        query: dict[str, str] = {}
        if portfolio_id is not None:
            query["portfolioId"] = portfolio_id
        if statuses is not None:
            query["statuses"] = ",".join(statuses)
        if page is not None:
            query["page"] = str(page)
        if limit is not None:
            query["limit"] = str(limit)
        if include_rebalance_orders is not None:
            query["includeRebalanceOrders"] = (
                "true" if include_rebalance_orders else "false"
            )
        suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
        return self._transport.request("GET", f"orders{suffix}")

    def cancel_orders(
        self,
        order_ids: Sequence[str],
        *,
        idempotency_key: str,
        portfolio_id: str | None = None,
    ) -> dict[str, Any]:
        """Cancel explicit IDs; inspect canceled and rejected. Live cancellation reaches the broker."""
        if (
            isinstance(order_ids, (str, bytes))
            or not isinstance(order_ids, Sequence)
            or not order_ids
            or any(not isinstance(i, str) or not i.strip() for i in order_ids)
        ):
            raise ValueError(
                "order_ids must be a non-empty sequence of non-empty strings."
            )
        if len(order_ids) > 50:
            raise ValueError("at most 50 orders may be canceled per request.")
        body: dict[str, Any] = {"orderIds": list(order_ids)}
        if portfolio_id is not None:
            body["portfolioId"] = portfolio_id
        return self._transport.request(
            "POST", "orders/cancel", body=body, idempotency_key=idempotency_key
        )

    # sandbox-prune:end trading-surface

    def create_backtests(
        self,
        backtests: list[Mapping[str, Any]],
        *,
        idempotency_key: str,
    ) -> list[dict[str, Any]]:
        inputs = [self._backtest_input(item) for item in backtests]
        response = self._transport.request(
            "POST",
            "backtests/batch",
            body={"backtests": inputs},
            idempotency_key=idempotency_key,
        )
        operations = response.get("operations")
        if not isinstance(operations, list) or not all(
            isinstance(operation, dict) for operation in operations
        ):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Backtest response is missing operations.",
            )
        return operations

    def create_backtest(
        self,
        backtest: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit one generated ``backtest(...)`` handle or raw API input."""
        operations = self.create_backtests(
            [backtest],
            idempotency_key=idempotency_key,
        )
        if len(operations) != 1:
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Single backtest response returned the wrong operation count.",
            )
        return operations[0]

    # sandbox-prune:begin agent-surface
    def create_agent(
        self,
        prompt: str,
        *,
        idempotency_key: str,
        max_iterations: int | None = None,
    ) -> "AgentRun":
        """Start an agent run and return an iterable handle.

        Unlike the other job kinds this is not fire-and-poll: iterate the run to
        receive its events, and answer it when it asks. See ``AgentRun``.
        """
        from nexustrade.agent import AgentRun  # local: breaks an import cycle

        body: dict[str, Any] = {"prompt": prompt}
        if max_iterations is not None:
            body["maxIterations"] = max_iterations
        response = self._transport.request(
            "POST",
            "agents",
            body=body,
            idempotency_key=idempotency_key,
        )
        agent = response.get("agent")
        if not isinstance(agent, dict) or not agent.get("id"):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Agent response is missing agent.",
            )
        return AgentRun(
            id=str(agent["id"]),
            _client=self,
            status=str(agent.get("status") or "initializing"),
        )

    def attach_agent(self, agent_id: str, *, cursor: str | None = None) -> "AgentRun":
        """Reattach to a run already in flight.

        The run lives server-side and bills whether or not anyone is listening,
        so a dropped connection must not orphan it. Omit ``cursor`` to replay
        from the beginning; events are durable, so replay is exact.
        """
        from nexustrade.agent import AgentRun  # local: breaks an import cycle

        agent = self.get_agent(agent_id)
        run = AgentRun(
            id=str(agent.get("id") or agent_id),
            _client=self,
            status=str(agent.get("status") or "initializing"),
            terminal=bool(agent.get("terminal")),
        )
        run._cursor = cursor
        return run

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "GET",
            f"agents/{_encode_path_segment(agent_id)}",
        )
        agent = response.get("agent")
        if not isinstance(agent, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Agent response is missing agent.",
            )
        return agent

    # sandbox-prune:end agent-surface
    def get_backtest(self, backtest_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "GET",
            f"backtests/{_encode_path_segment(backtest_id)}",
        )
        return self._operation(response)

    def get_backtest_history(
        self,
        backtest_id: str,
        *,
        page: int | None = None,
        page_size: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """One page of a completed backtest's equity curve.

        Each point has time, value, cash, positionValue, comparisonValue and
        reservedCollateral. Follow ``nextPage`` until it is None; page_size
        is at most 5000. Per-tick history is retained for 30 days.
        """
        query: dict[str, str] = {}
        if page is not None:
            query["page"] = str(page)
        if page_size is not None:
            query["page_size"] = str(page_size)
        if start_date is not None:
            query["start_date"] = start_date
        if end_date is not None:
            query["end_date"] = end_date
        suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
        return self._transport.request(
            "GET",
            f"backtests/{_encode_path_segment(backtest_id)}/history{suffix}",
        )

    def list_backtest_events(
        self,
        backtest_id: str,
        *,
        event_types: Sequence[str] | None = None,
        order_statuses: Sequence[str] | None = None,
        ticker: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """One page of a backtest's event tape: orders with fills, signals, audits.

        The run must be submitted with ``generate_events=True``; traces are
        retained for 3 days. ``event_types=["Order"], order_statuses=["Filled"]``
        returns the executed fills. Follow ``hasMore`` with ``page``.
        """
        for name, values in (("event_types", event_types), ("order_statuses", order_statuses)):
            if values is not None and (isinstance(values, str) or not values):
                raise ValueError(f"{name} must be a non-empty sequence of strings.")
        query: dict[str, str] = {}
        if event_types is not None:
            query["event_types"] = ",".join(event_types)
        if order_statuses is not None:
            query["order_statuses"] = ",".join(order_statuses)
        if ticker is not None:
            query["ticker"] = ticker
        if start_date is not None:
            query["start_date"] = start_date
        if end_date is not None:
            query["end_date"] = end_date
        if page is not None:
            query["page"] = str(page)
        if page_size is not None:
            query["page_size"] = str(page_size)
        suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
        return self._transport.request(
            "GET",
            f"backtests/{_encode_path_segment(backtest_id)}/events{suffix}",
        )

    def create_optimization(
        self,
        handle: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit an optimization. Requires a registered API key."""
        return self._create_portfolio_job(
            "optimizations",
            handle,
            idempotency_key,
        )

    def get_optimization(self, optimization_id: str) -> dict[str, Any]:
        """Read optimization results. Requires a registered API key."""
        response = self._transport.request(
            "GET",
            f"optimizations/{_encode_path_segment(optimization_id)}",
        )
        return self._operation(response)

    def create_systematic_sweep(
        self,
        handle: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit a systematic sweep. Requires a registered API key."""
        return self._create_portfolio_job(
            "sweeps",
            handle,
            idempotency_key,
        )

    def get_systematic_sweep(self, optimization_id: str) -> dict[str, Any]:
        """Read sweep results. Requires a registered API key."""
        response = self._transport.request(
            "GET",
            f"sweeps/{_encode_path_segment(optimization_id)}",
        )
        return self._operation(response)

    def create_walk_forward(
        self,
        handle: Mapping[str, Any],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Submit a walk-forward study. Requires a registered API key."""
        return self._create_portfolio_job(
            "walk-forward-studies",
            handle,
            idempotency_key,
        )

    def get_walk_forward(self, study_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "GET",
            f"walk-forward-studies/{_encode_path_segment(study_id)}",
        )
        return self._operation(response)

    def create_nl_screen(self, question: str) -> dict[str, Any]:
        """Submit a natural-language stock screen. Returns immediately; poll it."""
        response = self._transport.request(
            "POST",
            "nl/screens",
            body={"question": question},
        )
        return self._operation(response)

    def get_nl_screen(self, screen_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "GET",
            f"nl/screens/{_encode_path_segment(screen_id)}",
        )
        return self._operation(response)

    def cancel_nl_screen(self, screen_id: str) -> dict[str, Any]:
        response = self._transport.request(
            "POST",
            f"nl/screens/{_encode_path_segment(screen_id)}/cancel",
        )
        return self._operation(response)

    def wait_for_nl_screen(self, screen_id: str, **options: Any) -> dict[str, Any]:
        """Block until a screen is terminal. See ``wait_for_operation``."""
        return wait_for_operation(self.get_nl_screen, screen_id, **options)

    # sandbox-prune:begin congress-surface
    def _read_public_api(self, path: str, query: Mapping[str, str] | None = None) -> Any:
        if not isinstance(self._transport, PublicApiTransport):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "unsupported_transport",
                "Congressional trade reads require HttpTransport.get_public_api.",
            )
        suffix = f"?{urllib.parse.urlencode(query)}" if query else ""
        return self._transport.get_public_api(f"{path}{suffix}")

    def list_congressional_trades(
        self,
        *,
        q: str | None = None,
        filer_key: str | None = None,
        ticker: str | None = None,
        chamber: CongressChamberFilter | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        sort: CongressSort | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> CongressionalTradesResponse:
        """Congressional trade disclosures, newest first. No API key required.

        Defaults to equities first made public in the 30 days ending on the
        dataset's last update day. ``from_date`` and ``to_date`` filter on
        ``firstAvailableAt``. Trade from ``availableAt``, when the disclosure
        became public, never ``transactionDate``.
        """
        return cast(
            CongressionalTradesResponse,
            self._read_public_api(
                "political-disclosures/trades",
                congressional_query_params(
                    q=q, filer_key=filer_key, ticker=ticker, chamber=chamber,
                    action=action, instrument=instrument, sort=sort,
                    from_date=from_date, to_date=to_date, as_of=as_of,
                    cursor=cursor, limit=limit,
                ),
            ),
        )

    def get_congressional_trade_summary(
        self,
        *,
        q: str | None = None,
        filer_key: str | None = None,
        ticker: str | None = None,
        chamber: CongressChamberFilter | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
    ) -> CongressionalTradeSummaryResponse:
        """Purchase and sale totals over the same filters as the feed. No API key required."""
        return cast(
            CongressionalTradeSummaryResponse,
            self._read_public_api(
                "political-disclosures/summary",
                congressional_query_params(
                    q=q, filer_key=filer_key, ticker=ticker, chamber=chamber,
                    action=action, instrument=instrument,
                    from_date=from_date, to_date=to_date, as_of=as_of,
                ),
            ),
        )

    def get_congressional_leaderboard(
        self, *, limit: int | None = None
    ) -> CongressionalLeaderboard:
        """Members ranked by their copy bot's cached backtest against SPY. No API key required."""
        return cast(
            CongressionalLeaderboard,
            self._read_public_api(
                "political-disclosures/leaderboard",
                congressional_query_params(limit=limit),
            ),
        )

    def list_congressional_filing_latency(
        self,
        *,
        q: str | None = None,
        filer_key: str | None = None,
        ticker: str | None = None,
        chamber: CongressChamberFilter | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        limit: int | None = None,
    ) -> CongressionalFilingLatencyResponse:
        """Days from trade to public disclosure per member, slowest first. No API key required."""
        return cast(
            CongressionalFilingLatencyResponse,
            self._read_public_api(
                "political-disclosures/filer-latency",
                congressional_query_params(
                    q=q, filer_key=filer_key, ticker=ticker, chamber=chamber,
                    action=action, instrument=instrument,
                    from_date=from_date, to_date=to_date, as_of=as_of, limit=limit,
                ),
            ),
        )

    def list_congressional_trade_volume(
        self,
        *,
        q: str | None = None,
        filer_key: str | None = None,
        ticker: str | None = None,
        chamber: CongressChamberFilter | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        limit: int | None = None,
    ) -> CongressionalTradeVolumeResponse:
        """Disclosed dollar volume per member, largest first. No API key required."""
        return cast(
            CongressionalTradeVolumeResponse,
            self._read_public_api(
                "political-disclosures/filer-volume",
                congressional_query_params(
                    q=q, filer_key=filer_key, ticker=ticker, chamber=chamber,
                    action=action, instrument=instrument,
                    from_date=from_date, to_date=to_date, as_of=as_of, limit=limit,
                ),
            ),
        )

    def get_politician(
        self,
        politician_id: str,
        *,
        ticker: str | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        sort: CongressSort | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> PoliticianResponse:
        """One member's profile and whole trading record. No API key required.

        ``politician_id`` is a Bioguide ID ("P000197") or a page slug
        ("nancy-pelosi"). With neither date the record runs from 2012-01-01
        to today, and ``instrument`` defaults to ``"all"``.
        """
        return cast(
            PoliticianResponse,
            self._read_public_api(
                "political-disclosures/politicians/"
                f"{_encode_path_segment(politician_id)}",
                congressional_query_params(
                    ticker=ticker, action=action, instrument=instrument, sort=sort,
                    from_date=from_date, to_date=to_date, as_of=as_of,
                    cursor=cursor, limit=limit,
                ),
            ),
        )

    def get_politician_bot(self, politician_id: str) -> PoliticianBot:
        """A member's copy bot and its cached backtest. No API key required."""
        return cast(
            PoliticianBot,
            self._read_public_api(
                "political-disclosures/politicians/"
                f"{_encode_path_segment(politician_id)}/bot"
            ),
        )

    def list_congressional_filers(
        self,
        *,
        q: str | None = None,
        filer_key: str | None = None,
        ticker: str | None = None,
        chamber: CongressChamberFilter | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        limit: int | None = None,
    ) -> CongressionalFilersResponse:
        """Members with disclosures matching the filters. Requires an API key."""
        return cast(
            CongressionalFilersResponse,
            self._read_public_api(
                "political-disclosures/filers",
                congressional_query_params(
                    q=q, filer_key=filer_key, ticker=ticker, chamber=chamber,
                    action=action, instrument=instrument,
                    from_date=from_date, to_date=to_date, as_of=as_of, limit=limit,
                ),
            ),
        )

    def get_congressional_filer(
        self,
        filer_key: str,
        *,
        ticker: str | None = None,
        action: CongressActionFilter | None = None,
        instrument: CongressInstrumentFilter | None = None,
        sort: CongressSort | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        as_of: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> CongressionalFilerResponse:
        """One member's summary, activity and trades by Bioguide ID. Requires an API key.

        With neither date the record runs from 2012-01-01 to today, and
        ``instrument`` defaults to ``"all"``.
        """
        return cast(
            CongressionalFilerResponse,
            self._read_public_api(
                f"political-disclosures/filers/{_encode_path_segment(filer_key)}",
                congressional_query_params(
                    ticker=ticker, action=action, instrument=instrument, sort=sort,
                    from_date=from_date, to_date=to_date, as_of=as_of,
                    cursor=cursor, limit=limit,
                ),
            ),
        )

    def get_congressional_trade(
        self, event_id: str, *, as_of: str | None = None
    ) -> CongressionalTradeResponse:
        """One disclosure with its amendment history. Requires an API key."""
        return cast(
            CongressionalTradeResponse,
            self._read_public_api(
                f"political-disclosures/trades/{_encode_path_segment(event_id)}",
                congressional_query_params(as_of=as_of),
            ),
        )

    def get_congressional_filing(
        self, chamber: CongressChamber, doc_id: str
    ) -> CongressionalFilingResponse:
        """One source filing and every trade it disclosed. Requires an API key."""
        return cast(
            CongressionalFilingResponse,
            self._read_public_api(
                f"political-disclosures/filings/{_encode_path_segment(chamber)}"
                f"/{_encode_path_segment(doc_id)}"
            ),
        )

    def get_congressional_coverage(self) -> CongressionalCoverageResponse:
        """How much of the public record the dataset holds. Requires an API key."""
        return cast(
            CongressionalCoverageResponse,
            self._read_public_api("political-disclosures/coverage"),
        )
    # sandbox-prune:end congress-surface

    def wait_for_backtest(self, backtest_id: str, **options: Any) -> dict[str, Any]:
        """Block until a backtest is terminal. See ``wait_for_operation``."""
        return wait_for_operation(self.get_backtest, backtest_id, **options)

    def wait_for_optimization(
        self,
        optimization_id: str,
        **options: Any,
    ) -> dict[str, Any]:
        """Block until an optimization is terminal. See ``wait_for_operation``."""
        return wait_for_operation(self.get_optimization, optimization_id, **options)

    def wait_for_systematic_sweep(
        self,
        optimization_id: str,
        **options: Any,
    ) -> dict[str, Any]:
        """Block until a systematic sweep is terminal."""
        return wait_for_operation(
            self.get_systematic_sweep,
            optimization_id,
            **options,
        )

    def wait_for_walk_forward(
        self,
        study_id: str,
        **options: Any,
    ) -> dict[str, Any]:
        """Block until a walk-forward study is terminal. See ``wait_for_operation``."""
        return wait_for_operation(self.get_walk_forward, study_id, **options)

    def wait_for_backtests(
        self,
        operations: Sequence[Mapping[str, Any]],
        **options: Any,
    ) -> list[dict[str, Any]]:
        """Wait on a whole ``create_backtests`` batch, in submission order."""
        return [
            self.wait_for_backtest(str(operation["id"]), **options)
            for operation in operations
        ]

    def _create_portfolio_job(
        self,
        path: str,
        handle: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        response = self._transport.request(
            "POST",
            path,
            body={
                "portfolio": handle.get("portfolio"),
                "args": handle.get("args") or {},
            },
            idempotency_key=idempotency_key,
        )
        return self._operation(response)

    @staticmethod
    def _backtest_input(item: Mapping[str, Any]) -> dict[str, Any]:
        tool = item.get("tool")
        if tool is None:
            unsupported_raw = [
                key
                for key in (
                    "previewOnly",
                    "preview_only",
                    "forceNewRun",
                    "force_new_run",
                )
                if item.get(key) is not None
            ]
            if unsupported_raw:
                raise UnsupportedBacktestOptionError(
                    unsupported_raw,
                    f"Backtest option(s) {', '.join(unsupported_raw)} are not "
                    "supported by the NexusTrade SDK backtest endpoint; refusing "
                    "to launch a backtest with those options dropped.",
                )
            # Prefer portfolioId over an inline body when both are present.
            portfolio_id = item.get("portfolioId") or item.get("portfolio_id")
            if isinstance(portfolio_id, str) and portfolio_id:
                normalized = {
                    key: value
                    for key, value in dict(item).items()
                    if key not in ("portfolio", "portfolio_id")
                }
                normalized["portfolioId"] = portfolio_id
                return normalized
            return dict(item)
        if tool != "backtest_portfolio":
            raise ValueError(
                "create_backtests accepts backtest(...) handles or raw API inputs."
            )
        portfolio = item.get("portfolio")
        args = item.get("args")
        if not isinstance(portfolio, Mapping) or not isinstance(args, Mapping):
            raise ValueError("backtest(...) handle is missing portfolio or args.")
        mapping = {
            "start_date": "startDate",
            "end_date": "endDate",
            "baseline_symbol": "baseline",
            "baseline_asset": "baselineAsset",
            "interval": "interval",
            "initial_value": "initialValue",
            "generate_events": "generateEvents",
            "fee_config": "feeConfig",
            "dividend_policy": "dividendPolicy",
        }
        unsupported_args = sorted(
            key
            for key, value in args.items()
            if value is not None and key not in mapping
        )
        if unsupported_args:
            raise UnsupportedBacktestOptionError(
                unsupported_args,
                f"Backtest option(s) {', '.join(unsupported_args)} are not "
                "supported by the NexusTrade SDK backtest endpoint; refusing "
                "to launch a backtest with unforwarded options.",
            )
        normalized_handle: dict[str, Any] = {"portfolio": dict(portfolio)}
        for source, target in mapping.items():
            value = args.get(source)
            if value is not None:
                normalized_handle[target] = value
        return normalized_handle

    @staticmethod
    def _operation(response: Mapping[str, Any]) -> dict[str, Any]:
        operation = response.get("operation")
        if not isinstance(operation, dict):
            raise NexusTradeApiError(
                _NO_HTTP_STATUS,
                "invalid_response",
                "Response is missing operation.",
            )
        return operation


def create_portfolio(
    portfolio: Mapping[str, Any],
    *,
    idempotency_key: str,
    client: NexusTradeClient | None = None,
) -> dict[str, Any]:
    """Convenience wrapper for scripts that do not need a persistent client."""
    return (client or NexusTradeClient.from_environment()).create_portfolio(
        portfolio,
        idempotency_key=idempotency_key,
    )


def create_custom_indicator(
    indicator: Mapping[str, Any],
    *,
    idempotency_key: str,
    client: NexusTradeClient | None = None,
) -> dict[str, Any]:
    """Convenience wrapper for scripts that do not need a persistent client."""
    return (client or NexusTradeClient.from_environment()).create_custom_indicator(
        indicator,
        idempotency_key=idempotency_key,
    )


__all__ = [
    "HttpTransport",
    "NexusTradeApiError",
    "NexusTradeClient",
    "NexusTradeWorkspaceSessionExpiredError",
    "PublicApiTransport",
    "Transport",
    "UnsupportedBacktestOptionError",
    "UploadTransport",
    "create_custom_indicator",
    "create_portfolio",
    "wait_for_operation",
]
