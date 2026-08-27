"""Low-noise SQLAlchemy pool-pressure transition logging."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import threading
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine


_DEFAULT_LOGGER = logging.getLogger("inator.database.pool")


@dataclass(frozen=True, slots=True, kw_only=True)
class PoolPressureConfig:
    """Thresholds for optional queue-pool pressure observability."""

    warning_ratio: float = 0.8
    recovery_ratio: float = 0.5

    def __post_init__(self) -> None:
        if not 0 < self.warning_ratio <= 1:
            raise ValueError("warning_ratio must be greater than zero and at most one")
        if not 0 <= self.recovery_ratio < self.warning_ratio:
            raise ValueError(
                "recovery_ratio must be non-negative and below warning_ratio"
            )


class PoolPressureMonitor:
    """Log only high/exhausted/recovered pool-pressure transitions."""

    def __init__(
        self,
        *,
        pool_size: int,
        max_overflow: int,
        config: PoolPressureConfig | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        capacity = pool_size + max_overflow
        if pool_size <= 0 or max_overflow < 0 or capacity <= 0:
            raise ValueError("database pool capacity must be positive")

        resolved = config or PoolPressureConfig()
        self._pool_size = pool_size
        self._capacity = capacity
        self._warning_at = max(1, math.ceil(capacity * resolved.warning_ratio))
        self._recovered_at = max(
            0,
            math.floor(capacity * resolved.recovery_ratio),
        )
        self._logger = logger or _DEFAULT_LOGGER
        self._pressure_level = 0
        self._lock = threading.Lock()

    def checkout(self, pool: Any) -> None:
        self._observe(int(pool.checkedout()))

    def checkin(self, pool: Any) -> None:
        # SQLAlchemy emits checkin immediately before returning the connection
        # to the queue, so checkedout() still includes that connection.
        self._observe(max(0, int(pool.checkedout()) - 1))

    def _observe(self, checked_out: int) -> None:
        pressure_level = 0
        if checked_out >= self._capacity:
            pressure_level = 2
        elif checked_out >= self._warning_at:
            pressure_level = 1

        transition: str | None = None
        with self._lock:
            if pressure_level > self._pressure_level:
                self._pressure_level = pressure_level
                transition = "exhausted" if pressure_level == 2 else "high"
            elif self._pressure_level > 0 and checked_out <= self._recovered_at:
                self._pressure_level = 0
                transition = "recovered"

        if transition == "recovered":
            self._logger.info(
                "Database pool pressure recovered checked_out=%d capacity=%d",
                checked_out,
                self._capacity,
            )
        elif transition is not None:
            self._logger.warning(
                "Database pool pressure level=%s checked_out=%d capacity=%d "
                "base_size=%d overflow_in_use=%d utilization_pct=%d",
                transition,
                checked_out,
                self._capacity,
                self._pool_size,
                max(0, checked_out - self._pool_size),
                round(checked_out * 100 / self._capacity),
            )


def install_pool_pressure_logging(
    engine: AsyncEngine,
    *,
    pool_size: int,
    max_overflow: int,
    config: PoolPressureConfig | None = None,
    logger: logging.Logger | None = None,
) -> PoolPressureMonitor | None:
    """Attach transition logging to a queue-backed async engine when possible."""

    pool = engine.sync_engine.pool
    if not callable(getattr(pool, "checkedout", None)):
        return None

    monitor = PoolPressureMonitor(
        pool_size=pool_size,
        max_overflow=max_overflow,
        config=config,
        logger=logger,
    )

    def on_checkout(
        _dbapi_connection: object,
        _connection_record: object,
        _connection_proxy: object,
    ) -> None:
        monitor.checkout(pool)

    def on_checkin(
        _dbapi_connection: object,
        _connection_record: object,
    ) -> None:
        monitor.checkin(pool)

    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    return monitor


__all__ = [
    "PoolPressureConfig",
    "PoolPressureMonitor",
    "install_pool_pressure_logging",
]
