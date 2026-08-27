from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool

from inator_backend_kit.database_observability import (
    PoolPressureConfig,
    install_pool_pressure_logging,
)


def test_pool_pressure_config_rejects_overlapping_thresholds() -> None:
    with pytest.raises(ValueError, match="below warning_ratio"):
        PoolPressureConfig(warning_ratio=0.5, recovery_ratio=0.5)
    with pytest.raises(ValueError, match="at most one"):
        PoolPressureConfig(warning_ratio=1.1)


def test_pool_pressure_logs_only_threshold_transitions(caplog) -> None:
    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=4,
        max_overflow=1,
    )
    logger = logging.getLogger("test.inator.database.pool")
    caplog.set_level(logging.INFO, logger=logger.name)
    install_pool_pressure_logging(
        SimpleNamespace(sync_engine=engine),
        pool_size=4,
        max_overflow=1,
        logger=logger,
    )

    connections = [engine.connect() for _ in range(5)]
    connections[0].close()
    full_again = engine.connect()
    connections[1].close()
    connections[2].close()
    connections[3].close()
    below_warning = engine.connect()
    warning_again = engine.connect()

    assert [record.getMessage() for record in caplog.records] == [
        "Database pool pressure level=high checked_out=4 capacity=5 "
        "base_size=4 overflow_in_use=0 utilization_pct=80",
        "Database pool pressure level=exhausted checked_out=5 capacity=5 "
        "base_size=4 overflow_in_use=1 utilization_pct=100",
        "Database pool pressure recovered checked_out=2 capacity=5",
        "Database pool pressure level=high checked_out=4 capacity=5 "
        "base_size=4 overflow_in_use=0 utilization_pct=80",
    ]

    connections[4].close()
    full_again.close()
    below_warning.close()
    warning_again.close()
    engine.dispose()


def test_pool_pressure_logs_do_not_include_connection_details(caplog) -> None:
    secret_database_name = "password-must-not-appear"
    engine = create_engine(
        f"sqlite:///file:{secret_database_name}?mode=memory&cache=shared&uri=true",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
    )
    logger = logging.getLogger("test.inator.database.pool.redaction")
    caplog.set_level(logging.INFO, logger=logger.name)
    install_pool_pressure_logging(
        SimpleNamespace(sync_engine=engine),
        pool_size=1,
        max_overflow=0,
        logger=logger,
    )

    connection = engine.connect()

    assert secret_database_name not in caplog.text
    assert "SELECT" not in caplog.text
    assert "sqlite" not in caplog.text

    connection.close()
    engine.dispose()
