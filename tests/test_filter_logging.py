# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2025-2026 arboeh

# tests/test_filter_logging.py

"""Tests for logging behavior of TotalIncreasingFilter."""

import logging

from bridge.total_increasing_filter import TotalIncreasingFilter, get_filter

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _setup_filter_with_baseline(key, value):
    """Returns a fresh filter instance with one baseline value already set."""
    instance = get_filter()
    instance.filter({key: value})
    return instance


# ---------------------------------------------------------------------------
# TestFilterLogging
# ---------------------------------------------------------------------------


class TestFilterLogging:
    """Logging-Verhalten des TotalIncreasingFilter."""

    def test_filtered_value_logs_shield_icon_or_filtered_keyword(self, caplog):
        """Bei gefiltertem Wert erscheint 🛡️ oder 'FILTERED' im Log."""
        caplog.set_level(logging.WARNING)
        instance = _setup_filter_with_baseline("energy_grid_exported", 1000.0)

        caplog.clear()
        instance.filter({"energy_grid_exported": 0})

        assert "🛡️" in caplog.text or "FILTERED" in caplog.text
        assert "energy_grid_exported" in caplog.text

    def test_filtered_value_logs_drop_details(self, caplog):
        """Log enthält alten und neuen Wert beim Filtern."""
        caplog.set_level(logging.WARNING)
        instance = _setup_filter_with_baseline("energy_grid_exported", 5432.1)

        caplog.clear()
        instance.filter({"energy_grid_exported": 0})

        assert "5432.1" in caplog.text
        assert "0" in caplog.text or "drop" in caplog.text.lower()

    def test_valid_increasing_value_produces_no_warning(self, caplog):
        """Gültige aufsteigende Werte erzeugen keine Filter-Warnung."""
        caplog.set_level(logging.WARNING)
        instance = _setup_filter_with_baseline("energy_grid_exported", 1000.0)

        caplog.clear()
        instance.filter({"energy_grid_exported": 1001.0})

        assert "FILTERED" not in caplog.text
        assert "🛡️" not in caplog.text

    def test_multiple_filtered_keys_each_logged(self, caplog):
        """Jeder gefilterte Key wird separat geloggt."""
        caplog.set_level(logging.WARNING)
        instance = get_filter()
        instance.filter(
            {
                "energy_grid_exported": 1000.0,
                "energy_yield_accumulated": 5000.0,
            }
        )

        caplog.clear()
        instance.filter(
            {
                "energy_grid_exported": 0,
                "energy_yield_accumulated": 0,
            }
        )

        assert caplog.text.count("🛡️") >= 2 or caplog.text.count("FILTERED") >= 2

    def test_surge_logs_reason_and_both_values(self, caplog):
        """Sprung nach oben (Issue #52): Grund, abgelehnter Wert und Baseline stehen im Log."""
        caplog.set_level(logging.WARNING)
        instance = _setup_filter_with_baseline("energy_grid_accumulated", 8149.85)

        caplog.clear()
        instance.filter({"energy_grid_accumulated": 20336.14})

        assert "FILTERED (surge)" in caplog.text
        assert "20336.14" in caplog.text
        assert "8149.85" in caplog.text

    def test_value_without_baseline_logs_removal(self, caplog):
        """Erster Wert über der absoluten Grenze wird entfernt und geloggt."""
        caplog.set_level(logging.WARNING)
        instance = get_filter()

        instance.filter({"energy_yield_accumulated": 17978407.48 * 10})

        assert "FILTERED (absolute)" in caplog.text
        assert "removed" in caplog.text

    def test_recovered_baseline_is_logged(self, caplog):
        """Die Übernahme einer neuen Baseline fällt im Log auf."""
        caplog.set_level(logging.WARNING)
        now = [1000.0]
        instance = TotalIncreasingFilter(clock=lambda: now[0])
        instance.filter({"energy_grid_accumulated": 20336.14})

        for i in range(70):
            now[0] += 30.0
            instance.filter({"energy_grid_accumulated": 8149.85 + 0.01 * i})

        assert "RECOVERED" in caplog.text

    def test_reset_keep_baseline_logs_info(self, caplog):
        caplog.set_level(logging.INFO)
        instance = get_filter()

        instance.reset(keep_baseline=True)

        assert "baseline kept" in caplog.text
