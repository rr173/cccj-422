"""Durable request-id ledger (exactly-once replay semantics).

Every mutating backend entry in the exchange subsystem and in the
exchange-aware return path accepts a client-chosen ``request_id``.  The first
call executes the operation and its JSON-serializable result is persisted;
a retry carrying the *same* request id and the *same* canonical request
content returns that stored original result instead of executing again.

A request id reused with different content (or a different operation) raises
:class:`RequestConflict`, which the backend entries translate into a
``REQUEST_ID_CONFLICT`` rejection.  This is the simulation-level analogue of
an idempotency-key table behind an HTTP API; the JSON file survives process
restarts, so a lost response followed by a resend cannot settle a deal or
accept a return twice.
"""

from __future__ import annotations

import copy
import hashlib
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from .codec import canonical
from .storage import atomic_write_json, read_json


class RequestConflict(RuntimeError):
    """A request id was reused with different operation/content."""


class IdempotencyStore:
    def __init__(self, state_path: str | Path, clock: Any = None):
        self.path = Path(state_path)
        self.clock = clock
        self._lock = threading.RLock()
        self._data: dict[str, Any] = read_json(
            self.path, default={"requests": {}}
        )
        self._data.setdefault("requests", {})

    # ------------------------------------------------------------------ utils
    @staticmethod
    def content_hash(op: str, content: Any) -> str:
        return hashlib.sha256(
            canonical({"op": str(op), "content": content})
        ).hexdigest()

    def has_request(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._data["requests"]

    def stored_response(self, request_id: str) -> Optional[Any]:
        with self._lock:
            rec = self._data["requests"].get(request_id)
            return copy.deepcopy(rec["response"]) if rec else None

    # ------------------------------------------------------------------- call
    def call(self, request_id: Optional[str], op: str, content: Any,
             fn: Callable[[], Any]) -> tuple[Any, bool]:
        """Run ``fn`` once per (request_id, content).

        Returns ``(result, replayed)``.  When ``request_id`` is falsy the
        call is executed directly without any dedupe record (legacy path).
        """
        if not request_id:
            return fn(), False

        digest = self.content_hash(op, content)
        with self._lock:
            rec = self._data["requests"].get(request_id)
            if rec is not None:
                if rec.get("op") != op or rec.get("hash") != digest:
                    raise RequestConflict(
                        f"request_id {request_id!r} reused with different content"
                    )
                return copy.deepcopy(rec["response"]), True

            result = fn()
            self._data["requests"][request_id] = {
                "request_id": request_id,
                "op": op,
                "hash": digest,
                "at": self.clock.now() if self.clock is not None else None,
                "response": result,
            }
            atomic_write_json(self.path, self._data)
            return copy.deepcopy(result), False
