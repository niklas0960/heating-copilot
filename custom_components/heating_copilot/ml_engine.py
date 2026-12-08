"""Local online machine learning and Techem calibration engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .const import TIME_BLOCKS


def _time_block_for_hour(hour: int) -> str:
    for label, start, end in TIME_BLOCKS:
        if start < end and start <= hour < end:
            return label
        if start > end and (hour >= start or hour < end):
            return label
    return "Tag (10-17)"


@dataclass
class ManualFeedback:
    """Stores one user adjustment event."""

    timestamp: str
    block: str
    old_temp: float
    new_temp: float
    outdoor_temp: float

    @property
    def delta(self) -> float:
        return self.new_temp - self.old_temp


@dataclass
class RoomMLState:
    """Learned physical & behavioral model for one room."""

    room_id: str
    name: str
    climate_entity: str
    powercalc_entity: str = ""
    window_entity: str = ""
    window_entities: list[str] = field(default_factory=list)

    # Techem meters
    baseline_reading: float = 0.0
    last_booked_reading: float = 0.0
    pending_reading: float = 0.0
    last_booking_date: str | None = None

    # Tracked active runtime & energy
    heating_seconds_since_booking: float = 0.0
    heating_seconds_total: float = 0.0
    underheat_minutes_week: float = 0.0
    boiler_off_minutes_week: float = 0.0
    ventilation_seconds_week: float = 0.0
    ventilation_temp_drop_week: float = 0.0
    delta_t_sum: float = 0.0
    delta_t_samples: int = 0

    # Learned Techem / Powercalc physics
    units_per_heating_hour: float = 0.0
    calibrated_watts: float = 0.0
    booking_count: int = 0
    last_period_efficiency: float = 0.0
    anomaly_warning: str = ""

    # Online Linear Regression (SGD)
    w_heat_base: float = 1.4
    w_heat_loss: float = 0.015
    heat_samples: int = 0

    w_cool_loss: float = 0.012
    w_cool_offset: float = 0.02
    cool_samples: int = 0

    min_outdoor_seen: float | None = None
    max_outdoor_seen: float | None = None

    # Behavioral comfort bounds
    learned_min_temp: float | None = None
    learned_max_temp: float | None = None
    feedback_history: list[dict[str, Any]] = field(default_factory=list)

    # Ephemeral
    last_temp: float | None = None
    last_temp_ts: str | None = None
    window_open_start_temp: float | None = None

    def update_outdoor_span(self, outdoor_temp: float | None) -> None:
        if outdoor_temp is None:
            return
        if self.min_outdoor_seen is None or outdoor_temp < self.min_outdoor_seen:
            self.min_outdoor_seen = outdoor_temp
        if self.max_outdoor_seen is None or outdoor_temp > self.max_outdoor_seen:
            self.max_outdoor_seen = outdoor_temp

    def train_physics_step(
        self,
        indoor_temp: float,
        outdoor_temp: float,
        is_heating: bool,
        window_open: bool,
        dt_minutes: float,
        observed_slope: float | None,
    ) -> None:
        """Online SGD update on temperature dynamics."""
        if window_open or dt_minutes <= 0 or observed_slope is None:
            return
        if abs(observed_slope) > 6.0:
            return

        self.update_outdoor_span(outdoor_temp)
        delta_t = max(1.0, indoor_temp - outdoor_temp)
        self.delta_t_sum += delta_t
        self.delta_t_samples += 1
        lr = 0.02

        if is_heating:
            pred = self.w_heat_base - self.w_heat_loss * delta_t
            err = max(-2.0, min(2.0, observed_slope - pred))
            self.w_heat_base = max(0.3, min(4.0, self.w_heat_base + lr * err))
            self.w_heat_loss = max(0.002, min(0.15, self.w_heat_loss - lr * 0.02 * err * delta_t))
            self.heat_samples += 1
        else:
            pred = -self.w_cool_loss * delta_t + self.w_cool_offset
            err = max(-1.5, min(1.5, observed_slope - pred))
            self.w_cool_loss = max(0.002, min(0.1, self.w_cool_loss - lr * 0.015 * err * delta_t))
            self.w_cool_offset = max(-0.2, min(0.3, self.w_cool_offset + lr * 0.5 * err))
            self.cool_samples += 1

    def record_manual_feedback(
        self,
        now: datetime,
        old_temp: float,
        new_temp: float,
        outdoor_temp: float,
    ) -> None:
        if abs(new_temp - old_temp) < 0.2:
            return
        entry = ManualFeedback(
            timestamp=now.isoformat(),
            block=_time_block_for_hour(now.hour),
            old_temp=old_temp,
            new_temp=new_temp,
            outdoor_temp=outdoor_temp,
        )
        self.feedback_history.append(asdict(entry))
        if len(self.feedback_history) > 120:
            self.feedback_history = self.feedback_history[-120:]

        if self.learned_min_temp is None or new_temp < self.learned_min_temp:
            self.learned_min_temp = new_temp
        if self.learned_max_temp is None or new_temp > self.learned_max_temp:
            self.learned_max_temp = new_temp

    def predicted_heat_rate(self, indoor_temp: float, outdoor_temp: float) -> float:
        delta_t = max(1.0, indoor_temp - outdoor_temp)
        return max(0.25, self.w_heat_base - self.w_heat_loss * delta_t)

    def predicted_cool_rate(self, indoor_temp: float, outdoor_temp: float) -> float:
        delta_t = max(1.0, indoor_temp - outdoor_temp)
        return -self.w_cool_loss * delta_t + self.w_cool_offset

    def predicted_preheat_minutes(
        self,
        indoor_temp: float,
        target_temp: float,
        outdoor_temp: float,
    ) -> int:
        if target_temp <= indoor_temp:
            return 0
        rate = self.predicted_heat_rate(indoor_temp, outdoor_temp)
        return max(5, min(120, round(((target_temp - indoor_temp) / rate) * 60)))

    def insulation_score(self) -> int:
        score = round(105 - (self.w_cool_loss * 1800))
        return max(10, min(100, score))

    def learning_breakdown(self) -> dict[str, Any]:
        heat_p = min(25.0, (self.heat_samples / 80.0) * 25.0)
        cool_p = min(25.0, (self.cool_samples / 120.0) * 25.0)
        span = 0.0
        if self.min_outdoor_seen is not None and self.max_outdoor_seen is not None:
            span = self.max_outdoor_seen - self.min_outdoor_seen
        weather_p = min(25.0, (span / 10.0) * 25.0)
        techem_p = min(25.0, (self.booking_count / 3.0) * 25.0)
        return {
            "total": round(heat_p + cool_p + weather_p + techem_p),
            "heat_pct": round(heat_p),
            "cool_pct": round(cool_p),
            "weather_pct": round(weather_p),
            "techem_pct": round(techem_p),
            "span": round(span, 1),
        }

    def learning_progress_pct(self) -> int:
        return int(self.learning_breakdown()["total"])

    def book_reading(self, new_reading: float, now: datetime, kwh_per_unit: float) -> dict[str, Any]:
        if new_reading < self.last_booked_reading:
            delta_units = new_reading
        else:
            delta_units = new_reading - self.last_booked_reading

        hours = self.heating_seconds_since_booking / 3600.0
        self.anomaly_warning = ""

        days_elapsed = 1.0
        if self.last_booking_date:
            prev_dt = datetime.fromisoformat(self.last_booking_date)
            days_elapsed = max(0.25, (now - prev_dt).total_seconds() / 86400.0)

        avg_delta_t = (self.delta_t_sum / self.delta_t_samples) if self.delta_t_samples > 0 else 15.0
        if delta_units >= 0:
            self.last_period_efficiency = round(delta_units / max(1.0, avg_delta_t * days_elapsed), 3)

        if delta_units > 5.0 and hours < 0.5:
            self.anomaly_warning = (
                f"{self.name}: +{delta_units:.0f} Einheiten trotz {hours:.1f}h Heizzeit "
                "(Ventilstift oder Montage pruefen!)"
            )
        elif hours >= 0.5 and delta_units >= 0:
            measured_rate = delta_units / hours
            if self.units_per_heating_hour <= 0:
                self.units_per_heating_hour = measured_rate
            else:
                self.units_per_heating_hour = 0.6 * self.units_per_heating_hour + 0.4 * measured_rate
            self.calibrated_watts = round(self.units_per_heating_hour * kwh_per_unit * 1000.0)

        self.last_booked_reading = new_reading
        self.pending_reading = new_reading
        self.last_booking_date = now.isoformat()
        self.heating_seconds_since_booking = 0.0
        self.underheat_minutes_week = 0.0
        self.boiler_off_minutes_week = 0.0
        self.ventilation_seconds_week = 0.0
        self.ventilation_temp_drop_week = 0.0
        self.delta_t_sum = 0.0
        self.delta_t_samples = 0
        self.booking_count += 1

        return {
            "delta_units": delta_units,
            "hours": hours,
            "calibrated_watts": self.calibrated_watts,
        }

    def detail_report(self, indoor_temp: float, outdoor_temp: float, unit_price: float) -> str:
        bd = self.learning_breakdown()
        h_rate = self.predicted_heat_rate(indoor_temp, outdoor_temp)
        c_rate = self.predicted_cool_rate(indoor_temp, outdoor_temp)
        preheat = self.predicted_preheat_minutes(indoor_temp, indoor_temp + 2.0, outdoor_temp)
        span_txt = (
            f"{self.min_outdoor_seen:.1f} bis {self.max_outdoor_seen:.1f} °C ({bd['span']} °C)"
            if self.min_outdoor_seen is not None and self.max_outdoor_seen is not None
            else "Noch keine Spanne"
        )
        fb_count = len(self.feedback_history)
        vent_min = round(self.ventilation_seconds_week / 60.0)
        vent_eur = (
            round((self.ventilation_temp_drop_week / max(0.5, h_rate)) * self.units_per_heating_hour * unit_price, 2)
            if self.units_per_heating_hour > 0
            else 0.0
        )

        return (
            f"**{self.name}** (`{bd['total']} %` trainiert)\n"
            f"- Training: Heizen `{self.heat_samples}/80` ({bd['heat_pct']}%) · "
            f"Auskühlen `{self.cool_samples}/120` ({bd['cool_pct']}%) · "
            f"Wetter `{bd['weather_pct']}%` · Techem `{self.booking_count}/3` ({bd['techem_pct']}%)\n"
            f"- Physik heute: Aufheizen `+{h_rate:.2f} °C/h` · Abkühlen `{c_rate:.2f} °C/h` · "
            f"Vorlauf (+2°C): `{preheat} Min.` · Dämmung `{self.insulation_score()}/100`\n"
            f"- Erlebtes Wetter: `{span_txt}` · Manuelle Eingriffe: `{fb_count}×` · "
            f"Lüften: `{vent_min} Min.` (`-{self.ventilation_temp_drop_week:.1f} °C`, ~`{vent_eur:.2f} €`)"
        )

    def generate_tips(self, indoor_temp: float, outdoor_temp: float) -> list[str]:
        tips: list[str] = []

        if self.anomaly_warning:
            tips.append(f"🚨 {self.anomaly_warning}")

        by_block: dict[str, list[float]] = {}
        for fb in self.feedback_history[-40:]:
            by_block.setdefault(fb["block"], []).append(float(fb["new_temp"]) - float(fb["old_temp"]))

        for block, deltas in by_block.items():
            if len(deltas) >= 2:
                avg_d = sum(deltas) / len(deltas)
                if avg_d <= -0.4:
                    tips.append(
                        f"💡 **{self.name} ({block})**: Du hast {len(deltas)}× im Schnitt "
                        f"**{avg_d:+.1f} °C** runtergedreht → Scheduler in diesem Block um **0,5 °C senken**."
                    )
                elif avg_d >= 0.4:
                    tips.append(
                        f"🔥 **{self.name} ({block})**: Du hast {len(deltas)}× im Schnitt "
                        f"**{avg_d:+.1f} °C** hochgedreht → Scheduler um **0,5 °C anheben**."
                    )

        if self.underheat_minutes_week > 60:
            lead = self.predicted_preheat_minutes(indoor_temp, indoor_temp + 2.0, outdoor_temp)
            tips.append(
                f"⏱️ **{self.name}**: Hing diese Woche {round(self.underheat_minutes_week)} Min. unter Ziel → "
                f"Scheduler-Start ca. **{lead} Min.** vorverlegen."
            )

        if self.boiler_off_minutes_week > 45:
            tips.append(
                f"⏳ **{self.name}**: Heizte {round(self.boiler_off_minutes_week)} Min. bei geschlossenem Fenster, "
                "während der Raum trotzdem abkühlte → Wahrscheinlich war die Haus-Therme aus (Nachtabsenkung)!"
            )

        if self.ventilation_temp_drop_week >= 3.0:
            tips.append(
                f"🪟 **{self.name}**: Beim Lueften gingen diese Woche {self.ventilation_temp_drop_week:.1f} °C verloren "
                "(kuerzer stosslueften spart Einheiten)."
            )

        return tips

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoomMLState:
        valid = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)
