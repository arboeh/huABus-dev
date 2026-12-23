# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2025-2026 arboeh

# huawei_solar_modbus_mqtt/bridge/total_increasing_filter.py

"""
Filter für total_increasing Sensoren.

Schützt Energy Counter vor falschen Werten durch:
- Negative oder nicht endliche Werte → Filtern
- Drops auf 0 → Filtern
- Rückgänge → Filtern
- Sprünge nach oben, die physikalisch nicht möglich sind → Filtern (Issue #52)
- Fehlende Keys → Mit letztem Wert füllen

Plausibilitätsgrenze (Issue #52):
    Ein Zähler darf je Zyklus höchstens um ``Leistung x Zeit seit letzter
    Annahme x Reserve`` steigen. Die Leistung stammt aus ``rated_power`` des
    Wechselrichters (Fallback: größte SUN2000-Klasse). Netzzähler und
    Batteriezähler bekommen einen Faktor, weil Netzanschluss und Batterie
    größer als der Wechselrichter sein können. Die Zeit wächst mit jedem
    abgelehnten Zyklus, die Grenze blockiert daher nie dauerhaft.
    Tageszähler dürfen zurückfallen (Mitternacht), bekommen aber eine
    Obergrenze für den Tageswert.

Baseline:
    Die letzten Werte bleiben über Verbindungsfehler hinweg erhalten
    (``reset(keep_baseline=True)``), sonst würde der erste Wert nach dem
    Aufwachen des Wechselrichters ungeprüft zur neuen Baseline. Ein falscher
    Erstwert nach einem Neustart blockiert nicht dauerhaft: bleibt ein
    abgelehnter Wert über ``RECOVERY_SECONDS`` gleichmäßig ansteigend, wird er
    als neue Baseline übernommen.
"""

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("huawei.filter")

# --- Plausibilitätsgrenzen -------------------------------------------------

RATED_POWER_KEY = "rated_power"  # MQTT-Key des Registers rated_power (Watt)
MIN_RATED_POWER_W = 1_000.0  # darunter ist rated_power kein glaubwürdiger Wert
MAX_RATED_POWER_W = 1_000_000.0  # darüber ebenfalls nicht
FALLBACK_RATED_POWER_W = 330_000.0  # größte SUN2000-Klasse, wenn rated_power fehlt
RESERVE_FACTOR = 2.0  # Reserve auf die physikalische Obergrenze
GRID_POWER_FACTOR = 5.0  # Netzanschluss darf größer als der Wechselrichter sein
GRID_MIN_POWER_W = 50_000.0  # Mindestleistung für Netzzähler
BATTERY_POWER_FACTOR = 2.0  # Batterie darf mehr als die Nennleistung liefern
MIN_WINDOW_S = 300.0  # kürzere Zeitabstände zählen wie dieser Wert
ABSOLUTE_MAX_KWH = 10_000_000.0  # 10 GWh, darüber ist jeder Zähler Fehllesung
DAILY_WINDOW_H = 24.0
SECONDS_PER_HOUR = 3600.0
WATTS_PER_KILOWATT = 1000.0

# --- Erholung nach falscher Baseline ---------------------------------------

RECOVERY_SECONDS = 1800.0  # so lange muss ein abgelehnter Wert stabil bleiben
RECOVERY_MIN_CYCLES = 5  # und so oft in Folge ankommen

# Ablehnungsgründe, bei denen die Baseline selbst falsch sein kann
_RECOVERABLE_REASONS = frozenset({"decline", "surge", "absolute"})


@dataclass
class _PendingValue:
    """Abgelehnter, aber gleichmäßig wiederkehrender Wert (Kandidat für neue Baseline)."""

    value: float
    first_seen: float
    last_seen: float
    count: int = 1


class TotalIncreasingFilter:
    """Filter für Energiezähler mit Plausibilitätsgrenze je Zyklus."""

    TOTAL_INCREASING_KEYS: frozenset[str] = frozenset(
        {
            "energy_yield_accumulated",
            "energy_grid_exported",
            "energy_grid_accumulated",
            "battery_charge_total",
            "battery_discharge_total",
        }
    )

    # Tageszähler: Rückfall auf kleineren Wert ist legitim (Mitternacht),
    # nur die Obergrenze wird geprüft.
    DAILY_COUNTER_KEYS: frozenset[str] = frozenset(
        {
            "energy_yield_day",
            "battery_charge_day",
            "battery_discharge_day",
        }
    )

    GRID_KEYS: frozenset[str] = frozenset({"energy_grid_exported", "energy_grid_accumulated"})

    BATTERY_KEYS: frozenset[str] = frozenset(
        {
            "battery_charge_total",
            "battery_discharge_total",
            "battery_charge_day",
            "battery_discharge_day",
        }
    )

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """
        Initialisiert den Filter.

        Args:
            clock: Zeitquelle in Sekunden (monoton). Nur für Tests austauschbar.
        """
        self._clock = clock
        self._last_values: dict[str, float] = {}
        self._last_times: dict[str, float] = {}
        self._pending: dict[str, _PendingValue] = {}
        self._rated_power_w: float | None = None
        self._rated_power_candidate: float | None = None
        self._filter_stats: dict[str, int] = {}

    def filter(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Filtert Daten und füllt fehlende Keys.

        Args:
            data: Sensor-Daten aus transform.py

        Returns:
            Gefiltertes Dictionary
        """
        result = data.copy()
        now = self._clock()
        self._learn_rated_power(data)
        filtered_count = 0
        missing_count = 0

        # ALLE Zähler-Keys prüfen (auch fehlende!)
        for key in sorted(self.TOTAL_INCREASING_KEYS | self.DAILY_COUNTER_KEYS):
            if key not in data:
                missing_count += self._fill_missing(key, result)
                continue

            value = data[key]
            if not isinstance(value, (int, float)):
                continue

            if self._apply(key, value, now, result):
                filtered_count += 1

        if filtered_count > 0 or missing_count > 0:
            logger.info(f"✨ Filter: {filtered_count} filtered, {missing_count} missing")

        return result

    def _fill_missing(self, key: str, result: dict[str, Any]) -> int:
        """Füllt einen fehlenden Gesamtzähler mit dem letzten Wert. Gibt 1 zurück, wenn gefüllt."""
        if key not in self.TOTAL_INCREASING_KEYS:
            return 0
        last = self._last_values.get(key)
        if last is None:
            return 0
        result[key] = last
        logger.warning(f"⚠️ MISSING: {key} filled with {last:.2f}")
        return 1

    def _apply(self, key: str, value: float, now: float, result: dict[str, Any]) -> bool:
        """Prüft einen Wert und schreibt das Ergebnis. Gibt True zurück, wenn gefiltert wurde."""
        reason = self._rejection_reason(key, value, now)

        if reason is None:
            self._accept(key, value, now)
            return False

        if reason in _RECOVERABLE_REASONS and self._should_adopt(key, value, now):
            logger.warning(
                "♻️ RECOVERED: %s consistently at %.2f for %.0fs, adopting as new baseline (was %.2f)",
                key,
                value,
                RECOVERY_SECONDS,
                self._last_values.get(key, float("nan")),
            )
            self._accept(key, value, now)
            return False

        self._reject(key, value, reason, result)
        return True

    def _accept(self, key: str, value: float, now: float) -> None:
        """Übernimmt den Wert als neue Baseline."""
        self._last_values[key] = value
        self._last_times[key] = now
        self._pending.pop(key, None)

    def _reject(self, key: str, value: float, reason: str, result: dict[str, Any]) -> None:
        """Ersetzt den Wert durch die Baseline (oder entfernt ihn ohne Baseline) und zählt mit."""
        self._filter_stats[key] = self._filter_stats.get(key, 0) + 1
        last = self._last_values.get(key)
        if last is not None:
            result[key] = last
            logger.warning("⚠️ FILTERED (%s): %s %.2f → %.2f", reason, key, value, last)
        else:
            # Keine Baseline vorhanden (z.B. erster Wert ist negativ) → Key entfernen
            result.pop(key, None)
            logger.warning("⚠️ FILTERED (%s): %s %.2f → removed (no baseline)", reason, key, value)

    def _rejection_reason(self, key: str, value: float, now: float) -> str | None:
        """
        Gibt den Ablehnungsgrund zurück oder None, wenn der Wert plausibel ist.

        Gründe: invalid, negative, absolute, daily_cap, zero_drop, decline, surge.
        """
        if not math.isfinite(value):
            return "invalid"

        # Negativ? → IMMER filtern
        if value < 0:
            return "negative"

        last = self._last_values.get(key)

        # Absolute Obergrenze gilt auch für den ersten Wert (keine Baseline nötig).
        # Liegt die Baseline schon darüber (echte Großanlage, per Erholung übernommen),
        # gelten nur noch die übrigen Prüfungen.
        if value > ABSOLUTE_MAX_KWH and (last is None or last <= ABSOLUTE_MAX_KWH):
            return "absolute"

        if key in self.DAILY_COUNTER_KEYS:
            return "daily_cap" if value > self._daily_cap_kwh(key) else None

        # Erster Wert? → Akzeptieren (Speichern passiert in filter()!)
        if last is None:
            return None

        # Drop auf 0? → Filtern (außer letzter war auch 0)
        if value == 0 and last > 0:
            return "zero_drop"

        # Gefallen? → Filtern (Counter steigen nur!)
        if value < last:
            return "decline"

        # Zu schnell gestiegen? → Filtern (Issue #52)
        elapsed = now - self._last_times.get(key, now)
        if value - last > self._max_increase_kwh(key, elapsed):
            return "surge"

        return None

    def _should_filter(self, key: str, value: float) -> bool:
        """
        Prüft ob Wert gefiltert werden muss.

        Filtert wenn:
        - Negativ oder nicht endlich (unmöglich für Energy Counter)
        - Drop auf 0 von Wert > 0 (Modbus-Fehler)
        - Rückgang (Counter können nur steigen)
        - Anstieg über der Plausibilitätsgrenze (siehe Modul-Docstring)

        Args:
            key: Sensor-Key
            value: Aktueller Wert

        Returns:
            True = Filtern, False = OK
        """
        # Nicht unser Key?
        if key not in self.TOTAL_INCREASING_KEYS and key not in self.DAILY_COUNTER_KEYS:
            return False

        return self._rejection_reason(key, value, self._clock()) is not None

    def _learn_rated_power(self, data: dict[str, Any]) -> None:
        """
        Merkt sich die Nennleistung, sobald zwei Zyklen denselben glaubwürdigen Wert liefern.

        Ein einzelner Wert könnte aus einer verschobenen Antwort stammen (Issue #52).
        """
        if self._rated_power_w is not None:
            return
        value = data.get(RATED_POWER_KEY)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        if not MIN_RATED_POWER_W <= value <= MAX_RATED_POWER_W:
            return
        if value == self._rated_power_candidate:
            self._rated_power_w = float(value)
        else:
            self._rated_power_candidate = float(value)

    def _power_limit_w(self, key: str) -> float:
        """Höchste für den Zähler mögliche Leistung in Watt (ohne Reserve)."""
        rated = self._rated_power_w or FALLBACK_RATED_POWER_W
        if key in self.GRID_KEYS:
            return max(rated * GRID_POWER_FACTOR, GRID_MIN_POWER_W)
        if key in self.BATTERY_KEYS:
            return rated * BATTERY_POWER_FACTOR
        return rated

    def _max_increase_kwh(self, key: str, elapsed_s: float) -> float:
        """Größter plausibler Anstieg in kWh seit der letzten Annahme."""
        window_h = max(elapsed_s, MIN_WINDOW_S) / SECONDS_PER_HOUR
        return self._power_limit_w(key) / WATTS_PER_KILOWATT * window_h * RESERVE_FACTOR

    def _daily_cap_kwh(self, key: str) -> float:
        """Größter plausibler Tageswert in kWh."""
        return self._power_limit_w(key) / WATTS_PER_KILOWATT * DAILY_WINDOW_H * RESERVE_FACTOR

    def _should_adopt(self, key: str, value: float, now: float) -> bool:
        """
        Entscheidet, ob ein abgelehnter Wert als neue Baseline übernommen wird.

        Ein Kandidat zählt, solange die abgelehnten Werte nicht fallen und je
        Schritt plausibel steigen. Erst nach ``RECOVERY_MIN_CYCLES`` Zyklen
        über ``RECOVERY_SECONDS`` gilt er als echte Baseline (falscher
        Erstwert nach Neustart). Kurze Fehllesungen erreichen das nie.
        """
        pending = self._pending.get(key)
        if (
            pending is not None
            and value >= pending.value
            and value - pending.value <= self._max_increase_kwh(key, now - pending.last_seen)
        ):
            pending.value = value
            pending.last_seen = now
            pending.count += 1
        else:
            pending = _PendingValue(value=value, first_seen=now, last_seen=now)
            self._pending[key] = pending

        return pending.count >= RECOVERY_MIN_CYCLES and now - pending.first_seen >= RECOVERY_SECONDS

    def get_stats(self) -> dict[str, int]:
        """Gibt Filter-Statistik zurück."""
        return self._filter_stats.copy()

    def reset_stats(self):
        """Setzt Statistik zurück (behält last_values)."""
        self._filter_stats.clear()

    def reset(self, keep_baseline: bool = False) -> None:
        """
        Setzt den Filter zurück.

        Args:
            keep_baseline: True behält die letzten Werte (Verbindungsfehler:
                Zähler sinken nie, der erste Wert nach dem Fehler wird gegen
                die Baseline geprüft). False löscht alles (Neustart, Tests).
        """
        self._filter_stats.clear()
        self._pending.clear()
        if keep_baseline:
            logger.info("🔄 Filter reset (baseline kept)")
            return
        self._last_values.clear()
        self._last_times.clear()
        self._rated_power_w = None
        self._rated_power_candidate = None
        logger.info("🔄 Filter reset")


# Singleton-Instanz
_filter_instance: TotalIncreasingFilter | None = None


def get_filter() -> TotalIncreasingFilter:
    """Gibt Singleton-Instanz zurück."""
    global _filter_instance
    if _filter_instance is None:
        _filter_instance = TotalIncreasingFilter()
    return _filter_instance


def reset_filter(keep_baseline: bool = False) -> None:
    """Setzt den Singleton-Filter zurück und behält die Instanz."""
    global _filter_instance
    if _filter_instance is None:
        _filter_instance = TotalIncreasingFilter()
    else:
        _filter_instance.reset(keep_baseline=keep_baseline)
