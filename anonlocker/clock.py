"""Simulated clock so the "current week" rule and cross-week tests are
deterministic."""

from __future__ import annotations

from datetime import datetime, timezone


class Clock:
    def __init__(self, week: int = 1, base_timestamp: int | None = None):
        self.week = int(week)
        if base_timestamp is None:
            base_timestamp = int(
                datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc).timestamp()
            )
        self.timestamp = int(base_timestamp)

    def now(self) -> int:
        return self.timestamp

    def advance_week(self) -> int:
        """Move exactly seven days forward; returns the new week number."""
        self.week += 1
        self.timestamp += 7 * 24 * 3600
        return self.week

    def label(self) -> str:
        return f"模拟第{self.week}周"
