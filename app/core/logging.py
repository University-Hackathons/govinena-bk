"""JSON logs with an explicit allowlist of context fields and correlation IDs.

Only allowlisted context fields are serialized. Messages pass through a redaction safety net
for tokens, keys, credentials-in-URLs, emails and phone numbers, so private farmer data and
API keys are not logged even if a future message string includes them by mistake.
"""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.config import dictConfig
from time import perf_counter
from uuid import uuid4

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import unexpected_error_handler

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
REDACTIONS = [
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), "[REDACTED_JWT]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:sb_(?:publishable|secret)_)[A-Za-z0-9_-]+"), "[REDACTED_KEY]"),
    (
        re.compile(r"(?i)\b(access_token|token|apikey|api_key|password|secret)=([^&\s]+)"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"(?<!\d)(?:\+94|0094|0)7\d{8}(?!\d)"), "[REDACTED_PHONE]"),
]


def redact(text: str) -> str:
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def new_request_id(prefix: str = "") -> str:
    return f"{prefix}{uuid4().hex}"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:  # Malformed %-format arguments must not break logging.
            message = str(record.msg)
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(message),
        }
        if not hasattr(record, "request_id") and request_id_var.get():
            payload["request_id"] = request_id_var.get()
        for key in (
            "request_id",
            "method",
            "route",
            "status_code",
            "duration_ms",
            "error_type",
            "import_id",
            "row_number",
            "error_code",
            "accepted",
            "duplicates",
            "rejected",
            "requested_by",
            "job_id",
            "outcome",
            "check",
        ):
            if hasattr(record, key):
                value = getattr(record, key)
                payload[key] = redact(value) if isinstance(value, str) else value
        # Do not serialize exception messages, tracebacks, arbitrary extras, or settings.
        return json.dumps(payload)


def configure_logging(level: str) -> None:
    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"json": {"()": JsonFormatter}},
            "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json"}},
            "root": {"handlers": ["console"], "level": level},
            "loggers": {
                "uvicorn": {"handlers": [], "propagate": True, "level": level},
                "uvicorn.error": {"handlers": [], "propagate": True, "level": level},
                "uvicorn.access": {"handlers": [], "propagate": False},
                "httpx": {"handlers": [], "propagate": True, "level": "WARNING"},
                "httpx2": {"handlers": [], "propagate": True, "level": "WARNING"},
                "httpcore": {"handlers": [], "propagate": True, "level": "WARNING"},
            },
        }
    )


class RequestLoggingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.logger = logging.getLogger("app.requests")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        # Accept a well-formed inbound correlation ID (from the frontend or a proxy); otherwise
        # generate one. Malformed values are ignored rather than echoed into logs.
        inbound = next(
            (
                value.decode("latin-1")
                for key, value in scope.get("headers", [])
                if key == b"x-request-id"
            ),
            "",
        )
        request_id = inbound if REQUEST_ID.fullmatch(inbound) else new_request_id()
        token = request_id_var.set(request_id)
        status_code = 500
        response_started = False

        async def send_response(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_started = True
                message.setdefault("headers", []).append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        except Exception as exc:
            # Handle before CORS sends the response; suppress unsafe server traceback logs.
            response = await unexpected_error_handler(Request(scope), exc)
            if not response_started:
                await response(scope, receive, send_response)
        finally:
            route = scope.get("route")
            self.logger.info(
                "Request completed",
                extra={
                    "request_id": request_id,
                    "method": scope["method"],
                    "route": getattr(route, "path", "[unmatched]"),
                    "status_code": status_code,
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                },
            )
            request_id_var.reset(token)
