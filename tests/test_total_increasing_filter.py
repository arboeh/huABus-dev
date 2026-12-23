# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2025-2026 arboeh

# tests/test_filter.py

"""Tests für TotalIncreasingFilter."""

import pytest
from bridge.total_increasing_filter import (
    ABSOLUTE_MAX_KWH,
    RECOVERY_MIN_CYCLES,
    RECOVERY_SECONDS,
    TotalIncreasingFilter,
    get_filter,
    reset_filter,
)

RATED_10_KW = 10_000  # Nennleistung in Watt

# Grenzen bei rated_power = 10 kW und dem Mindestfenster von 300 s (siehe Modul-Konstanten):
#   Ertrag:   10 kW x 300 s x Reserve 2 =  1.67 kWh
#   Batterie: 20 kW x 300 s x Reserve 2 =  3.33 kWh
#   Netz:     50 kW x 300 s x Reserve 2 =  8.33 kWh
#   Tageswert Ertrag: 10 kW x 24 h x Reserve 2 = 480 kWh


class FakeClock:
    """Steuerbare monotone Zeitquelle für den Filter."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def learn_rated_power(instance: TotalIncreasingFilter, watts: int = RATED_10_KW) -> None:
    """Die Nennleistung gilt erst, wenn zwei Zyklen denselben Wert liefern."""
    instance.filter({"rated_power": watts})
    instance.filter({"rated_power": watts})


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def timed_filter(clock: FakeClock) -> TotalIncreasingFilter:
    """Filter mit steuerbarer Zeit."""
    return TotalIncreasingFilter(clock=clock)


@pytest.fixture(autouse=True)
def fresh_filter(request):
    """Stellt sicher, dass jede Testmethode eine frische Instanz bekommt."""
    # Instanz wird per self._filter nicht geteilt – jede Klasse erstellt lokal.
    pass


# ---------------------------------------------------------------------------
# TestBasicFiltering
# ---------------------------------------------------------------------------


class TestBasicFiltering:
    """Grundlegendes Akzeptanz- und Durchlass-Verhalten."""

    def test_first_value_always_accepted(self):
        """Erster Wert wird immer akzeptiert, auch wenn er 0 ist."""
        instance = TotalIncreasingFilter()
        assert instance._should_filter("energy_grid_exported", 0) is False
        assert instance._should_filter("energy_yield_accumulated", 0.03) is False
        assert instance._should_filter("battery_charge_total", 100.5) is False

    def test_increasing_values_accepted(self):
        """Monoton steigende Werte werden durchgelassen."""
        instance = TotalIncreasingFilter()
        instance._should_filter("energy_grid_exported", 0)
        assert instance._should_filter("energy_grid_exported", 0.03) is False
        assert instance._should_filter("energy_grid_exported", 0.15) is False

    def test_equal_values_accepted(self):
        """Gleicher Wert wie zuvor wird akzeptiert."""
        instance = TotalIncreasingFilter()
        instance._should_filter("energy_grid_exported", 100.0)
        assert instance._should_filter("energy_grid_exported", 100.0) is False

    def test_non_energy_sensors_always_pass(self):
        """Sensoren außerhalb von TOTAL_INCREASING_KEYS werden nie gefiltert."""
        instance = TotalIncreasingFilter()
        instance._should_filter("power_active", 5000)
        assert instance._should_filter("power_active", 0) is False


# ---------------------------------------------------------------------------
# TestDropsAndResets
# ---------------------------------------------------------------------------


class TestDropsAndResets:
    """Drops und Counter-Resets (kein Filter außer für Negative)."""

    def test_drop_to_zero_passes_through(self):
        """Drop auf 0 wird nicht gefiltert (nur negative Werte werden blockiert)."""
        instance = TotalIncreasingFilter()
        assert instance.filter({"energy_day": 10.5})["energy_day"] == 10.5
        assert instance.filter({"energy_day": 0.0})["energy_day"] == 0.0

    def test_counter_drop_passes_through(self):
        """Rückgang auf positiven Wert wird ebenfalls durchgelassen."""
        instance = TotalIncreasingFilter()
        assert instance.filter({"energy_day": 100})["energy_day"] == 100
        assert instance.filter({"energy_day": 50})["energy_day"] == 50


# ---------------------------------------------------------------------------
# TestNegativeValues
# ---------------------------------------------------------------------------


class TestNegativeValues:
    """Negative Werte in total_increasing-Sensoren."""

    def test_negative_values_filtered_via_should_filter(self):
        """_should_filter() erkennt negative Werte als ungültig."""
        instance = TotalIncreasingFilter()
        instance._should_filter("energy_grid_exported", 5432.1)
        assert instance._should_filter("energy_grid_exported", -10) is True
        assert instance._should_filter("energy_grid_exported", -0.5) is True

    def test_first_negative_value_removed_from_result(self):
        """Erster Wert negativ → Key wird aus dem Result entfernt und gezählt."""
        instance = TotalIncreasingFilter()
        instance.reset()

        result = instance.filter(
            {
                "energy_yield_accumulated": -5,
                "energy_grid_exported": 100,
            }
        )

        assert "energy_yield_accumulated" not in result
        assert result["energy_grid_exported"] == 100
        assert instance.get_stats().get("energy_yield_accumulated") == 1


# ---------------------------------------------------------------------------
# TestFilterStatistics
# ---------------------------------------------------------------------------


class TestFilterStatistics:
    """Korrektheit der Filter-Statistiken."""

    def test_filter_counts_each_filtered_call(self):
        """Jede Filterung erhöht den Zähler des betroffenen Keys."""
        instance = TotalIncreasingFilter()
        instance.filter({"energy_grid_exported": 5432.1})
        instance.filter({"battery_charge_total": 4804.5})

        instance.filter({"energy_grid_exported": 0})  # gefiltert
        instance.filter({"battery_charge_total": 0})  # gefiltert
        instance.filter({"energy_grid_exported": 0})  # nochmal

        stats = instance.get_stats()
        assert stats["energy_grid_exported"] == 2
        assert stats["battery_charge_total"] == 1


# ---------------------------------------------------------------------------
# TestResetFunctionality
# ---------------------------------------------------------------------------


class TestResetFunctionality:
    """reset() löscht den kompletten internen Zustand."""

    def test_reset_clears_last_values(self):
        """Nach reset() wird der nächste Wert wieder als Baseline akzeptiert."""
        instance = TotalIncreasingFilter()
        instance.filter({"energy_day": 10.0})
        instance.reset()

        result = instance.filter({"energy_day": 5.0})
        assert result["energy_day"] == 5.0


# ---------------------------------------------------------------------------
# TestNonNumericValues
# ---------------------------------------------------------------------------


class TestNonNumericValues:
    """Nicht-numerische Werte werden vom Filter ignoriert."""

    def test_strings_and_none_pass_through_unmodified(self):
        """String- und None-Werte bleiben im Result, erzeugen keine Stats."""
        instance = TotalIncreasingFilter()
        instance.reset()

        data = {
            "energy_day": 10.5,
            "device_status": "online",
            "model": "SUN2000",
            "energy_total": None,
        }

        result = instance.filter(data)

        assert result == data
        stats = instance.get_stats()
        assert "device_status" not in stats
        assert "model" not in stats
        assert "energy_total" not in stats


# ---------------------------------------------------------------------------
# TestResetStats
# ---------------------------------------------------------------------------


class TestResetStats:
    """reset_stats() löscht nur die Statistiken, nicht die last_values."""

    def test_reset_stats_clears_counts_but_keeps_last_values(self):
        """Nach reset_stats() sind Stats leer, _last_values bleiben erhalten."""
        instance = TotalIncreasingFilter()
        instance.filter({"energy_yield_accumulated": 100.0})
        instance.filter({"energy_yield_accumulated": 150.0})
        instance.filter({"energy_yield_accumulated": 120.0})  # Drop → gefiltert

        assert instance.get_stats().get("energy_yield_accumulated", 0) >= 1
        assert instance._last_values["energy_yield_accumulated"] == 150.0

        instance.reset_stats()

        assert instance.get_stats() == {}
        assert instance._last_values["energy_yield_accumulated"] == 150.0


# ---------------------------------------------------------------------------
# TestIssue52Regression
# ---------------------------------------------------------------------------


class TestIssue52Regression:
    """Verschobene Werte nach dem Aufwachen des Wechselrichters (Issue #52)."""

    SHIFTED = {
        "rated_power": RATED_10_KW,
        "energy_grid_accumulated": 20336.14,  # Wert des Export-Zählers
        "energy_yield_accumulated": 17978407.48,  # Rohwert der Startzeit als Energie gelesen
        "energy_yield_day": 29415.14,  # alter Gesamtertrag
    }

    @staticmethod
    def _baseline(instance: TotalIncreasingFilter) -> None:
        instance.filter(
            {
                "rated_power": RATED_10_KW,
                "energy_grid_accumulated": 8149.85,
                "energy_yield_accumulated": 29415.14,
                "energy_yield_day": 12.3,
            }
        )

    def test_shifted_values_are_replaced_by_baseline(self, timed_filter, clock):
        self._baseline(timed_filter)
        clock.advance(30)

        result = timed_filter.filter(self.SHIFTED)

        assert result["energy_grid_accumulated"] == 8149.85
        assert result["energy_yield_accumulated"] == 29415.14
        assert result["energy_yield_day"] == 12.3

    def test_every_shifted_counter_is_counted(self, timed_filter, clock):
        self._baseline(timed_filter)
        clock.advance(30)

        timed_filter.filter(self.SHIFTED)

        assert timed_filter.get_stats() == {
            "energy_grid_accumulated": 1,
            "energy_yield_accumulated": 1,
            "energy_yield_day": 1,
        }

    def test_real_values_pass_after_shifted_cycle(self, timed_filter, clock):
        """Die verworfene Fehllesung wird nicht zur Baseline, echte Werte laufen weiter."""
        self._baseline(timed_filter)
        clock.advance(30)
        timed_filter.filter(self.SHIFTED)
        clock.advance(30)

        result = timed_filter.filter(
            {
                "energy_grid_accumulated": 8149.95,
                "energy_yield_accumulated": 29415.24,
                "energy_yield_day": 12.4,
            }
        )

        assert result["energy_grid_accumulated"] == 8149.95
        assert result["energy_yield_accumulated"] == 29415.24
        assert result["energy_yield_day"] == 12.4

    def test_shifted_values_after_error_reset_are_filtered(self, timed_filter, clock):
        """Fehler-Reset behält die Baseline, der erste Wert danach wird geprüft."""
        self._baseline(timed_filter)
        timed_filter.reset(keep_baseline=True)
        clock.advance(40)

        result = timed_filter.filter(self.SHIFTED)

        assert result["energy_grid_accumulated"] == 8149.85
        assert result["energy_yield_accumulated"] == 29415.14


# ---------------------------------------------------------------------------
# TestSurgeLimit
# ---------------------------------------------------------------------------


class TestSurgeLimit:
    """Plausibilitätsgrenze: Anstieg je Zyklus höchstens Leistung x Zeit x Reserve."""

    LIMITS_KWH = [
        ("energy_yield_accumulated", 1.67),
        ("battery_charge_total", 3.33),
        ("energy_grid_accumulated", 8.33),
    ]

    @pytest.mark.parametrize(("key", "limit_kwh"), LIMITS_KWH)
    def test_increase_below_limit_passes(self, timed_filter, clock, key, limit_kwh):
        timed_filter.filter({"rated_power": RATED_10_KW, key: 1000.0})
        clock.advance(30)
        value = 1000.0 + limit_kwh - 0.05

        result = timed_filter.filter({"rated_power": RATED_10_KW, key: value})

        assert result[key] == value
        assert timed_filter.get_stats() == {}

    @pytest.mark.parametrize(("key", "limit_kwh"), LIMITS_KWH)
    def test_increase_above_limit_is_filtered(self, timed_filter, clock, key, limit_kwh):
        timed_filter.filter({"rated_power": RATED_10_KW, key: 1000.0})
        clock.advance(30)

        result = timed_filter.filter({"rated_power": RATED_10_KW, key: 1000.0 + limit_kwh + 0.5})

        assert result[key] == 1000.0
        assert timed_filter.get_stats() == {key: 1}

    def test_limit_grows_with_time_since_last_accepted_value(self, timed_filter, clock):
        """Nach langer Pause (Nacht) darf der Zähler weiter steigen, nichts blockiert dauerhaft."""
        key = "energy_yield_accumulated"
        timed_filter.filter({"rated_power": RATED_10_KW, key: 100.0})

        clock.advance(30)
        assert timed_filter.filter({"rated_power": RATED_10_KW, key: 130.0})[key] == 100.0

        # 2 h seit der letzten Annahme: 10 kW x 2 h x Reserve 2 = 40 kWh
        clock.advance(7170)
        assert timed_filter.filter({"rated_power": RATED_10_KW, key: 130.0})[key] == 130.0

    @pytest.mark.parametrize(("delta_kwh", "passes"), [(50.0, True), (60.0, False)])
    def test_missing_rated_power_uses_fallback(self, timed_filter, clock, delta_kwh, passes):
        """Ohne rated_power gilt die größte SUN2000-Klasse: 330 kW x 300 s x 2 = 55 kWh."""
        key = "energy_yield_accumulated"
        timed_filter.filter({key: 1000.0})
        clock.advance(30)

        result = timed_filter.filter({key: 1000.0 + delta_kwh})

        assert (result[key] == 1000.0 + delta_kwh) is passes

    def test_implausible_rated_power_is_ignored(self, timed_filter, clock):
        """Ein Wert wie 5 W ist keine Nennleistung, es gilt der Fallback."""
        key = "energy_yield_accumulated"
        timed_filter.filter({"rated_power": 5, key: 1000.0})
        clock.advance(30)

        assert timed_filter.filter({"rated_power": 5, key: 1050.0})[key] == 1050.0

    def test_learned_rated_power_is_kept(self, timed_filter, clock):
        """rated_power ändert sich nie: ein späterer, anderer Wert ist eine Fehllesung."""
        key = "energy_yield_accumulated"
        learn_rated_power(timed_filter)
        timed_filter.filter({key: 1000.0})
        clock.advance(30)

        result = timed_filter.filter({"rated_power": 330_000, key: 1050.0})

        assert result[key] == 1000.0

    def test_single_rated_power_value_is_not_trusted(self, timed_filter, clock):
        """Verschobener Wert im ersten Zyklus (Issue #52) wird nicht zur Grenze."""
        key = "energy_yield_accumulated"
        timed_filter.filter({"rated_power": 1_200, key: 1000.0})
        clock.advance(30)

        assert timed_filter.filter({"rated_power": RATED_10_KW, key: 1001.0})[key] == 1001.0
        assert timed_filter._rated_power_w is None

        clock.advance(30)
        timed_filter.filter({"rated_power": RATED_10_KW, key: 1001.5})

        assert timed_filter._rated_power_w == RATED_10_KW

    def test_equal_value_is_always_accepted(self, timed_filter, clock):
        key = "energy_grid_exported"
        timed_filter.filter({key: 500.0})
        clock.advance(30)

        assert timed_filter.filter({key: 500.0})[key] == 500.0
        assert timed_filter.get_stats() == {}

    def test_should_filter_applies_surge_limit(self, timed_filter):
        timed_filter.filter({"rated_power": RATED_10_KW, "energy_yield_accumulated": 1000.0})

        assert timed_filter._should_filter("energy_yield_accumulated", 1100.0) is True
        assert timed_filter._should_filter("energy_yield_accumulated", 1001.0) is False


# ---------------------------------------------------------------------------
# TestAbsoluteLimit
# ---------------------------------------------------------------------------


class TestAbsoluteLimit:
    """Feste Obergrenze, auch für den ersten Wert ohne Baseline."""

    @pytest.mark.parametrize("key", sorted(TotalIncreasingFilter.TOTAL_INCREASING_KEYS))
    def test_first_value_above_absolute_limit_is_removed(self, key):
        instance = TotalIncreasingFilter()

        result = instance.filter({key: ABSOLUTE_MAX_KWH + 1})

        assert key not in result
        assert instance.get_stats() == {key: 1}
        assert key not in instance._last_values

    def test_value_at_absolute_limit_is_accepted(self):
        instance = TotalIncreasingFilter()

        result = instance.filter({"energy_grid_exported": ABSOLUTE_MAX_KWH})

        assert result["energy_grid_exported"] == ABSOLUTE_MAX_KWH

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_first_value_is_removed(self, bad):
        instance = TotalIncreasingFilter()

        result = instance.filter({"energy_yield_accumulated": bad})

        assert "energy_yield_accumulated" not in result
        assert instance.get_stats() == {"energy_yield_accumulated": 1}


# ---------------------------------------------------------------------------
# TestDailyCounters
# ---------------------------------------------------------------------------


class TestDailyCounters:
    """Tageszähler: Rückfall erlaubt (Mitternacht), Obergrenze für den Tageswert."""

    def test_daily_value_may_fall_back(self, timed_filter):
        timed_filter.filter({"rated_power": RATED_10_KW, "energy_yield_day": 25.5})

        result = timed_filter.filter({"energy_yield_day": 0.0})

        assert result["energy_yield_day"] == 0.0
        assert timed_filter.get_stats() == {}

    def test_daily_value_above_cap_without_baseline_is_removed(self, timed_filter):
        """Cap bei 10 kW: 10 kW x 24 h x Reserve 2 = 480 kWh."""
        learn_rated_power(timed_filter)
        result = timed_filter.filter({"rated_power": RATED_10_KW, "energy_yield_day": 500.0})

        assert "energy_yield_day" not in result
        assert timed_filter.get_stats() == {"energy_yield_day": 1}

    def test_daily_value_above_cap_is_replaced_by_last(self, timed_filter):
        timed_filter.filter({"rated_power": RATED_10_KW, "energy_yield_day": 12.3})

        result = timed_filter.filter({"energy_yield_day": 29415.14})

        assert result["energy_yield_day"] == 12.3

    @pytest.mark.parametrize(("value", "passes"), [(900.0, True), (1000.0, False)])
    def test_battery_daily_cap_uses_battery_factor(self, timed_filter, value, passes):
        """Batterie bei 10 kW: 20 kW x 24 h x Reserve 2 = 960 kWh."""
        learn_rated_power(timed_filter)
        result = timed_filter.filter({"rated_power": RATED_10_KW, "battery_charge_day": value})

        assert ("battery_charge_day" in result) is passes

    def test_missing_daily_key_is_not_filled(self, timed_filter):
        timed_filter.filter({"energy_yield_day": 5.0})

        result = timed_filter.filter({})

        assert "energy_yield_day" not in result


# ---------------------------------------------------------------------------
# TestBaselineHandling
# ---------------------------------------------------------------------------


class TestBaselineHandling:
    """reset(keep_baseline=True) für Verbindungsfehler, reset() für alles."""

    def test_keep_baseline_keeps_last_values(self, timed_filter):
        learn_rated_power(timed_filter)
        timed_filter.filter({"rated_power": RATED_10_KW, "energy_grid_exported": 5000.0})

        timed_filter.reset(keep_baseline=True)

        assert timed_filter._last_values["energy_grid_exported"] == 5000.0
        assert timed_filter._rated_power_w == RATED_10_KW

    def test_keep_baseline_clears_stats(self, timed_filter):
        timed_filter.filter({"energy_grid_exported": 5000.0})
        timed_filter.filter({"energy_grid_exported": 0})
        assert timed_filter.get_stats() == {"energy_grid_exported": 1}

        timed_filter.reset(keep_baseline=True)

        assert timed_filter.get_stats() == {}

    def test_jump_after_error_reset_is_filtered(self, timed_filter, clock):
        timed_filter.filter({"energy_grid_exported": 5000.0})
        timed_filter.reset(keep_baseline=True)
        clock.advance(10)

        assert timed_filter.filter({"energy_grid_exported": 90000.0})["energy_grid_exported"] == 5000.0

    def test_full_reset_accepts_next_value_as_baseline(self, timed_filter):
        timed_filter.filter({"rated_power": RATED_10_KW, "energy_grid_exported": 5000.0})

        timed_filter.reset()

        assert timed_filter._rated_power_w is None
        assert timed_filter.filter({"energy_grid_exported": 90000.0})["energy_grid_exported"] == 90000.0

    def test_module_reset_filter_keep_baseline(self):
        instance = get_filter()
        instance.filter({"energy_grid_exported": 5000.0})

        reset_filter(keep_baseline=True)

        assert get_filter() is instance
        assert instance._last_values["energy_grid_exported"] == 5000.0

    def test_module_reset_filter_default_clears_everything(self):
        instance = get_filter()
        instance.filter({"energy_grid_exported": 5000.0})

        reset_filter()

        assert instance._last_values == {}


# ---------------------------------------------------------------------------
# TestRecovery
# ---------------------------------------------------------------------------


class TestRecovery:
    """Eine falsche Baseline blockiert nicht dauerhaft, kurze Fehllesungen werden nie übernommen."""

    STEP_S = 30.0
    KEY = "energy_grid_accumulated"

    def _feed(self, instance, clock, values):
        """Füttert den Filter im 30-s-Takt und gibt die veröffentlichten Werte zurück."""
        published = []
        for value in values:
            clock.advance(self.STEP_S)
            published.append(instance.filter({"rated_power": RATED_10_KW, self.KEY: value})[self.KEY])
        return published

    def test_wrong_high_baseline_is_replaced_after_stable_period(self, timed_filter, clock):
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 20336.14})  # falscher Erstwert
        cycles = int(RECOVERY_SECONDS / self.STEP_S) + 1
        values = [8149.85 + 0.01 * i for i in range(cycles)]

        published = self._feed(timed_filter, clock, values)

        assert published[:-1] == [20336.14] * (cycles - 1)
        assert published[-1] == values[-1]
        assert self._feed(timed_filter, clock, [values[-1] + 0.01]) == [values[-1] + 0.01]

    def test_wrong_low_baseline_is_replaced_after_stable_period(self, timed_filter, clock):
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 0.0})
        cycles = int(RECOVERY_SECONDS / self.STEP_S) + 1
        values = [4800.0 + 0.01 * i for i in range(cycles)]

        published = self._feed(timed_filter, clock, values)

        assert published[:-1] == [0.0] * (cycles - 1)
        assert published[-1] == values[-1]

    def test_counter_above_absolute_limit_is_adopted_after_stable_period(self, timed_filter, clock):
        """Echte Großanlage über der festen Grenze blockiert nicht dauerhaft."""
        start = ABSOLUTE_MAX_KWH + 500.0
        cycles = int(RECOVERY_SECONDS / self.STEP_S) + 1
        values = [start + 0.01 * i for i in range(cycles)]
        published = []
        for value in values:
            clock.advance(self.STEP_S)
            published.append(timed_filter.filter({self.KEY: value}).get(self.KEY))

        assert published[:-1] == [None] * (cycles - 1)
        assert published[-1] == values[-1]
        clock.advance(self.STEP_S)
        assert timed_filter.filter({self.KEY: values[-1] + 0.01})[self.KEY] == values[-1] + 0.01

    def test_short_glitch_above_absolute_limit_is_never_adopted(self, timed_filter, clock):
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 8149.85})

        published = self._feed(timed_filter, clock, [ABSOLUTE_MAX_KWH + 1] * (RECOVERY_MIN_CYCLES + 3))

        assert published == [8149.85] * (RECOVERY_MIN_CYCLES + 3)

    def test_short_glitch_is_never_adopted(self, timed_filter, clock):
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 8149.85})

        published = self._feed(timed_filter, clock, [20336.14] * (RECOVERY_MIN_CYCLES + 3))

        assert published == [8149.85] * (RECOVERY_MIN_CYCLES + 3)
        assert self._feed(timed_filter, clock, [8149.9]) == [8149.9]
        assert self.KEY not in timed_filter._pending

    def test_alternating_values_never_recover(self, timed_filter, clock):
        """Fallende oder springende Kandidaten zählen nicht als stabil."""
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 1000.0})
        cycles = int(RECOVERY_SECONDS / self.STEP_S) * 2

        published = self._feed(timed_filter, clock, [500.0, 400.0] * (cycles // 2))

        assert published == [1000.0] * cycles

    def test_zero_drop_is_never_adopted(self, timed_filter, clock):
        timed_filter.filter({"rated_power": RATED_10_KW, self.KEY: 1000.0})
        cycles = int(RECOVERY_SECONDS / self.STEP_S) * 2

        published = self._feed(timed_filter, clock, [0.0] * cycles)

        assert published == [1000.0] * cycles
