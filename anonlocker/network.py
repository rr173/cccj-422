"""Tiny simulated network link.

The only failure modelled explicitly is the one in the requirements: a locker
may be offline *between* completing a cabinet opening and delivering the
message to the issuance desk.  ``SimLink`` can be toggled down and records
calls for inspection.
"""

from __future__ import annotations

from typing import Any, Callable, List


class LinkDown(RuntimeError):
    pass


class SimLink:
    def __init__(self, name: str):
        self.name = name
        self.online = True
        self.calls: List[str] = []
        self.fail_next = 0

    def set_online(self, online: bool) -> None:
        self.online = bool(online)

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        self.calls.append(getattr(fn, "__name__", "call"))
        if self.fail_next > 0:
            self.fail_next -= 1
            raise LinkDown(f"{self.name}: injected failure")
        if not self.online:
            raise LinkDown(f"{self.name} is offline")
        return fn(*args, **kwargs)
