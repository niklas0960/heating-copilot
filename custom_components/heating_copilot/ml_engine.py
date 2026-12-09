"""Local online machine learning, comfort guardrails, rollback & scheduler advisor."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .const import TIME_BLOCKS


def _time_block_for_hour(hour: int) -> str:
    for label, start, end in TIME_BLOCKS:
        if start < end and start <= hour < end:
            return label
        if start > end and (hour >= start or hour < end):
            return label
    return "Tag (10-17)"


def detect_room_profile(name: str) -> str:
    low = name.lower()
    if any(k in low for k in ("bad", "dusch", "wc", "toilette")):
        return "bathroom"
    if any(k in low for k in ("schlaf", "bett", "bed")):
        return "bedroom"
    if any(k in low for k in ("flur", "diele", "gang", "eingang")):
        return "hallway"
    return "living"


def default_max_watts(name: str) -> int:
    low = name.lower()
    if "unten" in low and "bad" in low:
        return 700
    if "oben" in low and "bad" in low:
        return 750
    if "flur" in low:
        return 1350
    if "ess" in low:
        return 1450
    if "schlaf" in low:
        return 1950
    return 1200


def comfort_floor_for_hour(profile: str, hour: int, is_active_slot: bool = True) -> float:
    if profile == "bathroom":
        if 5 <= hour < 10 and is_active_slot:
            return 21.0
        if 5 <= hour < 22 and is_active_slot:
            return 20.0
        return 17.5
    if profile == "bedroom":
        if 9 <= hour < 20 and is_active_slot:
            return 17.5
        return 16.0
    if profile == "hallway":
        if 5 <= hour < 8:
            return 18.5
        if 8 <= hour < 22 and is_active_slot:
            return 17.5
        return 16.0
    if 7 <= hour < 22 and is_active_slot:
        return 19.5
    return 17.0


def comfort_ceiling(profile: str) -> float:
    if profile == "bathroom":
        return 23.5
    if profile in ("bedroom", "hallway"):
        return 21.0
    return 22.5


def profile_label_de(profile: str) -> str:
    return {
        "bathroom": "Bad (17,5–23,5 °C)",
        "bedroom": "Schlafraum (16,0–21,0 °C)",
        "hallway": "Flur (16,0–21,0 °C)",
        "living": "Wohn-/Essraum (17,0–22,5 °C)",
    }.get(profile, "Wohnraum")


@dataclass
class ManualFeedback:
    timestamp: str
    block: str
    old_temp: float
    new_temp: float
    outdoor_temp: float


@dataclass
class RoomMLState:
    """Learned physical, behavioral & air-quality model for one room."""

    room_id: str
    name: str
    climate_entity: str
    powercalc_entity: str = ""
    window_entity: str = ""
    window_entities: list[str] = field(default_factory=list)
    co2_entity: str = ""
    humidity_entity: str = ""

    # Techem meters
    baseline_reading: float = 0.0
    last_booked_reading: float = 0.0
    pending_reading: float = 0.0
    last_booking_date: str | None = None

    # Tracked active runtime & Powercalc energy
    heating_seconds_since_booking: float = 0.0
    heating_seconds_total: float = 0.0
    powercalc_kwh_since_booking: float = 0.0
    underheat_minutes_week: float = 0.0
    boiler_off_minutes_week: float = 0.0
    boiler_off_hours: dict[str, int] = field(default_factory=dict)
    ventilation_seconds_week: float = 0.0
    ventilation_temp_drop_week: float = 0.0
    delta_t_sum: float = 0.0
    delta_t_samples: int = 0

    # Learned Techem / Powercalc physics
    units_per_heating_hour: float = 0.0
    calibrated_watts: float = 0.0
    powercalc_correction_factor: float = 1.0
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

    # Behavioral comfort bounds & rolling rollback buffer
    learned_min_temp: float | None = None
    learned_max_temp: float | None = None
    feedback_history: list[dict[str, Any]] = field(default_factory=list)
    ml_snapshots: list[dict[str, Any]] = field(default_factory=list)

    # Ephemeral state
    last_temp: float | None = None
    last_temp_ts: str | None = None
    window_open_start_temp: float | None = None
    window_open_minutes: float = 0.0

    @property
    def profile(self) -> str:
        return detect_room_profile(self.name)

    @property
    def nominal_max_watts(self) -> int:
        return default_max_watts(self.name)

    def update_outdoor_span(self, outdoor_temp: float | None) -> None:
        if outdoor_temp is None:
            return
        if self.min_outdoor_seen is None or outdoor_temp < self.min_outdoor_seen:
            self.min_outdoor_seen = outdoor_temp
        if self.max_outdoor_seen is None or outdoor_temp > self.max_outdoor_seen:
            self.max_outdoor_seen = outdoor_temp

    def take_ml_snapshot(self, now: datetime) -> None:
        """Save rolling ML weights every 15 minutes (up to 24h) for safe rollback."""
        if self.ml_snapshots:
            last_ts = datetime.fromisoformat(self.ml_snapshots[-1]["ts"])
            if (now - last_ts).total_seconds() < 900:
                return
        self.ml_snapshots.append(
            {
                "ts": now.isoformat(),
                "w_heat_base": self.w_heat_base,
                "w_heat_loss": self.w_heat_loss,
                "heat_samples": self.heat_samples,
                "w_cool_loss": self.w_cool_loss,
                "w_cool_offset": self.w_cool_offset,
                "cool_samples": self.cool_samples,
                "underheat_minutes_week": self.underheat_minutes_week,
                "boiler_off_minutes_week": self.boiler_off_minutes_week,
                "min_outdoor_seen": self.min_outdoor_seen,
                "max_outdoor_seen": self.max_outdoor_seen,
            }
        )
        if len(self.ml_snapshots) > 96:
            self.ml_snapshots = self.ml_snapshots[-96:]

    def rollback_hours(self, hours: float, now: datetime) -> None:
        """Discard ML training & manual feedback from the last X hours."""
        cutoff = now - timedelta(hours=hours)
        self.feedback_history = [
            fb for fb in self.feedback_history
            if datetime.fromisoformat(fb["timestamp"]) <= cutoff
        ]
        if self.feedback_history:
            temps = [float(fb["new_temp"]) for fb in self.feedback_history]
            self.learned_min_temp = min(temps)
            self.learned_max_temp = max(temps)
        else:
            self.learned_min_temp = None
            self.learned_max_temp = None

        target_snap = None
        for snap in self.ml_snapshots:
            if datetime.fromisoformat(snap["ts"]) <= cutoff:
                target_snap = snap
        if target_snap is None and self.ml_snapshots:
            target_snap = self.ml_snapshots[0]

        if target_snap is not None:
            self.w_heat_base = float(target_snap["w_heat_base"])
            self.w_heat_loss = float(target_snap["w_heat_loss"])
            self.heat_samples = int(target_snap["heat_samples"])
            self.w_cool_loss = float(target_snap["w_cool_loss"])
            self.w_cool_offset = float(target_snap["w_cool_offset"])
            self.cool_samples = int(target_snap["cool_samples"])
            self.underheat_minutes_week = float(target_snap["underheat_minutes_week"])
            self.boiler_off_minutes_week = float(target_snap["boiler_off_minutes_week"])
            self.min_outdoor_seen = target_snap.get("min_outdoor_seen")
            self.max_outdoor_seen = target_snap.get("max_outdoor_seen")
            self.ml_snapshots = [
                s for s in self.ml_snapshots if datetime.fromisoformat(s["ts"]) <= cutoff
            ]
        else:
            self.reset_ml_learning()

    def reset_ml_learning(self) -> None:
        """Reset all ML training & feedback to fresh defaults (keeps Techem meters)."""
        self.w_heat_base = 1.4
        self.w_heat_loss = 0.015
        self.heat_samples = 0
        self.w_cool_loss = 0.012
        self.w_cool_offset = 0.02
        self.cool_samples = 0
        self.min_outdoor_seen = None
        self.max_outdoor_seen = None
        self.learned_min_temp = None
        self.learned_max_temp = None
        self.feedback_history = []
        self.underheat_minutes_week = 0.0
        self.boiler_off_minutes_week = 0.0
        self.boiler_off_hours = {}
        self.ventilation_seconds_week = 0.0
        self.ventilation_temp_drop_week = 0.0
        self.delta_t_sum = 0.0
        self.delta_t_samples = 0
        self.ml_snapshots = []

    def train_physics_step(
        self,
        indoor_temp: float,
        outdoor_temp: float,
        is_heating_up: bool,
        is_cooling_off: bool,
        window_open: bool,
        dt_minutes: float,
        observed_slope: float | None,
    ) -> None:
        if window_open or dt_minutes <= 0 or observed_slope is None:
            return
        if abs(observed_slope) > 6.0:
            return

        self.update_outdoor_span(outdoor_temp)
        delta_t = max(1.0, indoor_temp - outdoor_temp)
        self.delta_t_sum += delta_t
        self.delta_t_samples += 1
        lr = 0.02

        if is_heating_up:
            pred = self.w_heat_base - self.w_heat_loss * delta_t
            err = max(-2.0, min(2.0, observed_slope - pred))
            self.w_heat_base = max(0.3, min(4.0, self.w_heat_base + lr * err))
            self.w_heat_loss = max(0.002, min(0.15, self.w_heat_loss - lr * 0.02 * err * delta_t))
            self.heat_samples += 1
        elif is_cooling_off:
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
        is_sunny_forecast: bool = False,
    ) -> int:
        if target_temp <= indoor_temp:
            return 0
        rate = self.predicted_heat_rate(indoor_temp, outdoor_temp)
        if is_sunny_forecast and self.profile in ("living", "hallway"):
            rate *= 1.15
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

    def book_reading(
        self,
        new_reading: float,
        now: datetime,
        kwh_per_unit: float,
        allow_learning_increment: bool = True,
    ) -> dict[str, Any]:
        if new_reading < self.last_booked_reading:
            delta_units = new_reading
        else:
            delta_units = new_reading - self.last_booked_reading

        hours = self.heating_seconds_since_booking / 3600.0
        pc_kwh = self.powercalc_kwh_since_booking
        self.anomaly_warning = ""

        days_elapsed = 1.0
        if self.last_booking_date:
            prev_dt = datetime.fromisoformat(self.last_booking_date)
            days_elapsed = max(0.25, (now - prev_dt).total_seconds() / 86400.0)

        avg_delta_t = (self.delta_t_sum / self.delta_t_samples) if self.delta_t_samples > 0 else 15.0
        if delta_units > 0:
            self.last_period_efficiency = round(delta_units / max(1.0, avg_delta_t * days_elapsed), 3)

        if delta_units > 5.0 and hours < 0.5 and pc_kwh < 0.5:
            self.anomaly_warning = (
                f"{self.name}: +{delta_units:.0f} Einheiten trotz {hours:.1f}h Heizzeit "
                "(Ventilstift oder Montage pruefen!)"
            )
        elif allow_learning_increment and delta_units >= 0:
            real_kwh = delta_units * kwh_per_unit
            if pc_kwh >= 0.5 and real_kwh > 0:
                ratio = max(0.3, min(2.5, real_kwh / pc_kwh))
                if self.booking_count == 0:
                    self.powercalc_correction_factor = ratio
                else:
                    self.powercalc_correction_factor = 0.6 * self.powercalc_correction_factor + 0.4 * ratio
                self.calibrated_watts = round(self.nominal_max_watts * self.powercalc_correction_factor)
            if hours >= 0.5:
                measured_rate = delta_units / hours
                if self.units_per_heating_hour <= 0:
                    self.units_per_heating_hour = measured_rate
                else:
                    self.units_per_heating_hour = 0.6 * self.units_per_heating_hour + 0.4 * measured_rate
                if self.calibrated_watts <= 0:
                    self.calibrated_watts = round(self.units_per_heating_hour * kwh_per_unit * 1000.0)

        if allow_learning_increment:
            self.last_booked_reading = new_reading
            self.pending_reading = new_reading
            self.last_booking_date = now.isoformat()
            self.heating_seconds_since_booking = 0.0
            self.powercalc_kwh_since_booking = 0.0
            self.underheat_minutes_week = 0.0
            self.boiler_off_minutes_week = 0.0
            self.boiler_off_hours = {}
            self.ventilation_seconds_week = 0.0
            self.ventilation_temp_drop_week = 0.0
            self.delta_t_sum = 0.0
            self.delta_t_samples = 0
            self.booking_count += 1

        return {"delta_units": delta_units, "hours": hours, "calibrated_watts": self.calibrated_watts}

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
            f"**{self.name}** · Schutzprofil: `{profile_label_de(self.profile)}` · `{bd['total']} %` trainiert\n"
            f"- Training: Heizen `{self.heat_samples}/80` ({bd['heat_pct']}%) · "
            f"Auskühlen `{self.cool_samples}/120` ({bd['cool_pct']}%) · "
            f"Wetter `{bd['weather_pct']}%` · Techem `{self.booking_count}/3` ({bd['techem_pct']}%)\n"
            f"- Physik heute: Aufheizen `+{h_rate:.2f} °C/h` · Abkühlen `{c_rate:.2f} °C/h` · "
            f"Vorlauf (+2°C): `{preheat} Min.` · Dämmung `{self.insulation_score()}/100`\n"
            f"- Powercalc bisher: `{self.powercalc_kwh_since_booking:.1f} kWh` · Eingriffe: `{fb_count}×` · "
            f"Lüften: `{vent_min} Min.` (`-{self.ventilation_temp_drop_week:.1f} °C`, ~`{vent_eur:.2f} €`) · Wetter: `{span_txt}`"
        )

    def analyze_schedules(
        self,
        schedules: list[dict[str, Any]],
        indoor_temp: float,
        outdoor_temp: float,
        is_sunny: bool = False,
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        tips: list[str] = []
        summary_lines: list[str] = []
        actionable: list[dict[str, Any]] = []
        prof = self.profile
        ceil_t = comfort_ceiling(prof)

        for sched in schedules:
            s_eid = sched["entity_id"]
            days_txt = ", ".join(sched.get("weekdays") or ["täglich"])
            slots = sched.get("slots", [])
            if not slots:
                continue

            slot_strs = [f"`{s['start']}–{s['stop']}` **{s['temp']}°C**" for s in slots if s.get("temp") is not None]
            nxt = sched.get("next_trigger_str", "–")
            summary_lines.append(
                f"**{self.name}** ({days_txt}, nächster Schaltpunkt: {nxt}):\n" + " → ".join(slot_strs)
            )

            for idx in range(1, len(slots)):
                prev_s = slots[idx - 1]
                cur_s = slots[idx]
                p_t = prev_s.get("temp")
                c_t = cur_s.get("temp")
                if p_t is not None and c_t is not None and (c_t - p_t) >= 1.5 and self.heat_samples >= 15:
                    needed_min = self.predicted_preheat_minutes(p_t, c_t, outdoor_temp, is_sunny)
                    sh, sm = map(int, cur_s["start"].split(":"))
                    start_total = sh * 60 + sm
                    if needed_min >= 30 and self.underheat_minutes_week > 30:
                        suggest_total = max(0, start_total - min(25, needed_min - 20))
                        new_start = f"{suggest_total // 60:02d}:{suggest_total % 60:02d}:00"
                        txt = (
                            f"⏱️ **{self.name} ({days_txt} `{cur_s['start']}` → {c_t}°C)**: "
                            f"Start auf **`{new_start[:5]} Uhr`** vorziehen (braucht {needed_min} Min.)."
                        )
                        tips.append(txt)
                        actionable.append({
                            "description": txt, "schedule_entity_id": s_eid,
                            "slot_index": idx, "new_start": new_start, "new_temp": None,
                        })
                    elif needed_min <= 12 and (start_total % 60) in (30, 40) and self.underheat_minutes_week < 15:
                        suggest_total = start_total + 10
                        new_start = f"{suggest_total // 60:02d}:{suggest_total % 60:02d}:00"
                        txt = (
                            f"💰 **{self.name} ({days_txt} `{cur_s['start']}` → {c_t}°C)**: "
                            f"Heizt sehr schnell ({needed_min} Min.) → Start auf **`{new_start[:5]} Uhr`** schieben."
                        )
                        tips.append(txt)
                        actionable.append({
                            "description": txt, "schedule_entity_id": s_eid,
                            "slot_index": idx, "new_start": new_start, "new_temp": None,
                        })

            for idx, cur_s in enumerate(slots):
                c_t = cur_s.get("temp")
                if c_t is None:
                    continue
                sh = int(cur_s["start"].split(":")[0])
                eh = int(cur_s["stop"].split(":")[0])
                eh = 24 if eh == 0 else eh

                slot_deltas: list[float] = []
                for fb in self.feedback_history[-60:]:
                    fb_h = datetime.fromisoformat(fb["timestamp"]).hour
                    if (sh <= fb_h < eh) or (sh > eh and (fb_h >= sh or fb_h < eh)):
                        slot_deltas.append(float(fb["new_temp"]) - float(fb["old_temp"]))

                if len(slot_deltas) >= 2:
                    avg_d = sum(slot_deltas) / len(slot_deltas)
                    floor_t = comfort_floor_for_hour(prof, sh, is_active_slot=(c_t >= 18.5))
                    if avg_d <= -0.4:
                        new_sug = round(max(floor_t, c_t - 0.5) * 2) / 2
                        if new_sug < c_t:
                            txt = (
                                f"💡 **{self.name} (`{cur_s['start']}–{cur_s['stop']}`, {days_txt})**: "
                                f"{len(slot_deltas)}× runtergeregelt → auf **`{new_sug}°C`** senken (Min: {floor_t}°C)."
                            )
                            tips.append(txt)
                            actionable.append({
                                "description": txt, "schedule_entity_id": s_eid,
                                "slot_index": idx, "new_start": None, "new_temp": new_sug,
                            })
                    elif avg_d >= 0.4:
                        new_sug = round(min(ceil_t, c_t + 0.5) * 2) / 2
                        if new_sug > c_t:
                            txt = (
                                f"🔥 **{self.name} (`{cur_s['start']}–{cur_s['stop']}`, {days_txt})**: "
                                f"{len(slot_deltas)}× hochgedreht → auf **`{new_sug}°C`** erhöhen."
                            )
                            tips.append(txt)
                            actionable.append({
                                "description": txt, "schedule_entity_id": s_eid,
                                "slot_index": idx, "new_start": None, "new_temp": new_sug,
                            })

                dead_mins = sum(self.boiler_off_hours.get(f"{h:02d}", 0) for h in range(sh, min(24, eh)))
                safe_low = comfort_floor_for_hour(prof, sh, is_active_slot=False)
                if dead_mins >= 45 and c_t > safe_low + 0.5:
                    txt = (
                        f"⏳ **{self.name} (`{cur_s['start']}–{cur_s['stop']}`)**: "
                        f"{dead_mins} Min. Therme aus erkannt → auf **`{safe_low}°C`** absenken."
                    )
                    tips.append(txt)
                    actionable.append({
                        "description": txt, "schedule_entity_id": s_eid,
                        "slot_index": idx, "new_start": None, "new_temp": safe_low,
                    })

        return tips, summary_lines, actionable

    def generate_tips(
        self,
        indoor_temp: float,
        outdoor_temp: float,
        schedules: list[dict[str, Any]] | None = None,
        is_sunny: bool = False,
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        tips: list[str] = []
        sched_lines: list[str] = []
        actionable: list[dict[str, Any]] = []

        if self.anomaly_warning:
            tips.append(f"🚨 {self.anomaly_warning}")

        if schedules:
            s_tips, sched_lines, actionable = self.analyze_schedules(
                schedules, indoor_temp, outdoor_temp, is_sunny
            )
            tips.extend(s_tips)

        if self.ventilation_temp_drop_week >= 3.0:
            tips.append(
                f"🪟 **{self.name}**: Beim Lueften gingen {self.ventilation_temp_drop_week:.1f} °C verloren "
                "(kuerzer stosslueften spart Einheiten)."
            )

        return tips, sched_lines, actionable

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoomMLState:
        valid = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid}
        filtered.setdefault("boiler_off_hours", {})
        filtered.setdefault("boiler_off_minutes_week", 0.0)
        filtered.setdefault("window_entities", [])
        filtered.setdefault("ml_snapshots", [])
        return cls(**filtered)
