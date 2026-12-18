"""Recorder-backed regression tests for E-REDES external statistics."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components import recorder as recorder_component
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import State

from custom_components.eredes import provisional
from custom_components.eredes.historical import (
    _async_persist_statistics,
    _statistics_metadata,
    statistic_id,
)

CPE = "PT0002000012345678AB"


@pytest.fixture
def mock_recorder_before_hass(recorder_db_url: str) -> None:
    """Resolve the real Recorder database before the Home Assistant fixture."""
    del recorder_db_url


@pytest.mark.asyncio
async def test_existing_external_statistic_row_is_replaced(
    hass,
    recorder_mock,
) -> None:
    """Re-importing the same hour must replace the persisted provisional row."""
    del recorder_mock
    stat_id = statistic_id(CPE)
    start = datetime(2026, 8, 11, 23, 0, tzinfo=UTC)

    assert await _async_persist_statistics(
        hass,
        stat_id,
        _statistics_metadata(CPE),
        [StatisticData(start=start, state=0.171, sum=0.171)],
    )
    assert await _async_persist_statistics(
        hass,
        stat_id,
        _statistics_metadata(CPE),
        [StatisticData(start=start, state=0.290, sum=1315.905)],
    )

    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        start + timedelta(hours=1),
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    assert rows[stat_id][0]["state"] == pytest.approx(0.290)
    assert rows[stat_id][0]["sum"] == pytest.approx(1315.905)


@pytest.mark.asyncio
async def test_external_statistic_verification_waits_for_inflight_import(
    hass,
    recorder_mock,
    monkeypatch,
) -> None:
    """Verification must tolerate an import already dequeued by Recorder."""
    stat_id = statistic_id(CPE)
    start = datetime(2026, 8, 11, 23, 0, tzinfo=UTC)

    assert await _async_persist_statistics(
        hass,
        stat_id,
        _statistics_metadata(CPE),
        [StatisticData(start=start, state=0.171, sum=0.171)],
    )

    original_import_statistics = recorder_component.statistics.import_statistics

    def delayed_import_statistics(*args, **kwargs):
        time.sleep(0.2)
        return original_import_statistics(*args, **kwargs)

    monkeypatch.setattr(
        recorder_component.statistics,
        "import_statistics",
        delayed_import_statistics,
    )
    monkeypatch.setattr(recorder_mock, "async_get_commit_future", lambda: None)

    assert await _async_persist_statistics(
        hass,
        stat_id,
        _statistics_metadata(CPE),
        [StatisticData(start=start, state=0.290, sum=1315.905)],
    )


def _dip_history(hour: datetime):
    """Four cumulative counters roll back slightly within one hour."""

    counters = [
        [120.167, 120.292, 120.169],
        [40.034, 40.599, 40.381, 40.410],
        [103.241, 103.617, 103.242],
        [29.345, 29.348, 29.347],
        [0.0, 0.220],
    ]
    return {
        f"sensor.plug_{i}": [
            State(
                f"sensor.plug_{i}",
                str(value),
                {"unit_of_measurement": "kWh", "state_class": "total_increasing"},
                last_changed=hour + timedelta(minutes=j - 1),
            )
            for j, value in enumerate(values)
        ]
        for i, values in enumerate(counters)
    }


async def test_restart_ignores_dips_and_partial_recovery(
    hass, recorder_mock, monkeypatch
):
    """The four dips used to turn 1.289 kWh into 294.457 kWh."""

    hour = datetime(2026, 12, 12, 20, tzinfo=UTC)
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = hour + timedelta(hours=1)
    monkeypatch.setattr(provisional, "datetime", clock)
    history = _dip_history(hour)
    manager = MagicMock()
    manager.data = {"device_consumption": [{"stat_consumption": k} for k in history]}
    monkeypatch.setattr(
        provisional, "async_get_manager", AsyncMock(return_value=manager)
    )
    monkeypatch.setattr(provisional, "get_significant_states", lambda *_: history)
    stat_id = statistic_id(CPE)
    assert await _async_persist_statistics(
        hass,
        stat_id,
        _statistics_metadata(CPE),
        [StatisticData(start=hour - timedelta(days=1), state=1, sum=1000)],
    )
    tracker = provisional.ProvisionalEnergyTracker(hass, CPE, asyncio.Lock())
    try:
        assert await tracker.async_reconcile()
        rows = await recorder_mock.async_add_executor_job(
            statistics_during_period,
            hass,
            hour,
            hour + timedelta(hours=1),
            {stat_id},
            "hour",
            None,
            {"state", "sum"},
        )
        assert rows[stat_id][0]["state"] == pytest.approx(1.289)
        assert rows[stat_id][0]["sum"] == pytest.approx(1001.289)
    finally:
        tracker.shutdown()
