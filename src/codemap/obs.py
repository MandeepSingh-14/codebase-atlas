"""Observability: JSON logs, request ids and a Prometheus-style /api/metrics.

Counters are per-process, which matches the single-process deployment; swap
`render_metrics` for prometheus_client when running several workers.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from threading import Lock
from uuid import uuid4

from fastapi import Request

_REQUEST_ID = re.compile(r"^[\w.-]{1,64}$")
_lock = Lock()
_requests: Counter[tuple[str, str, int]] = Counter()
_analysis = {"count": 0, "seconds": 0.0, "failed": 0}
_request_seconds = {"count": 0, "sum": 0.0}


class JsonFormatter(logging.Formatter):
    _RESERVED = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update(
            {k: v for k, v in record.__dict__.items() if k not in self._RESERVED}
        )
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging() -> None:
    root = logging.getLogger("codemap")
    if root.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    root.propagate = False


async def observe(request: Request, call_next):
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if _REQUEST_ID.match(incoming) else uuid4().hex[:16]
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        elapsed = time.perf_counter() - started
        route = getattr(request.scope.get("route"), "path", "unmatched")
        with _lock:
            _requests[(request.method, route, status)] += 1
            _request_seconds["count"] += 1
            _request_seconds["sum"] += elapsed
        if route != "/api/health":
            logging.getLogger("codemap.http").info(
                "request",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "route": route,
                    "status": status,
                    "ms": round(elapsed * 1000, 1),
                    "client": request.client.host if request.client else None,
                },
            )


def record_analysis(seconds: float, ok: bool) -> None:
    with _lock:
        _analysis["count"] += 1
        _analysis["seconds"] += seconds
        _analysis["failed"] += not ok


def render_metrics(queue_depth: int) -> str:
    with _lock:
        lines = ["# TYPE codemap_http_requests_total counter"]
        lines += [
            f'codemap_http_requests_total{{method="{m}",route="{r}",status="{s}"}} {n}'
            for (m, r, s), n in sorted(_requests.items())
        ]
        lines += [
            "# TYPE codemap_http_request_seconds summary",
            f"codemap_http_request_seconds_count {_request_seconds['count']}",
            f"codemap_http_request_seconds_sum {_request_seconds['sum']:.4f}",
            "# TYPE codemap_analyses_total counter",
            f"codemap_analyses_total {_analysis['count']}",
            f"codemap_analyses_failed_total {_analysis['failed']}",
            f"codemap_analysis_seconds_sum {_analysis['seconds']:.4f}",
            "# TYPE codemap_jobs_pending gauge",
            f"codemap_jobs_pending {queue_depth}",
        ]
    return "\n".join(lines) + "\n"
