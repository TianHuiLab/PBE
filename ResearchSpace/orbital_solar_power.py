#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Configuration-driven orbital geometry and solar-array power provider.

The model propagates a user-supplied two-body Keplerian orbit in an
Earth-centred inertial frame, evaluates a low-precision solar ephemeris,
estimates conical umbra/penumbra illumination, applies a configurable
attitude model and computes solar-array electrical power at an ideal MPP.

This is a planning model. It is not a flight-dynamics product and does not
model Earth oblateness, third-body perturbations, atmospheric refraction,
spatially resolved cell shadowing, converter dynamics or thermal transients.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from unit_power_model import (UnitPowerModelError, _parse_time, _require,
                              sha256_file)


SCHEMA_VERSION = "1.0"
AU_M = 149_597_870_700.0
MU_EARTH_M3_S2 = 3.986_004_418e14
EARTH_EQUATORIAL_RADIUS_M = 6_378_137.0
SUN_RADIUS_M = 695_700_000.0
SOLAR_CONSTANT_W_M2 = 1361.1
SUPPORTED_FRAMES = {"ECI_J2000_APPROX"}
SUPPORTED_ATTITUDES = {"sun_tracking", "fixed_eci", "lvlh_fixed"}
SUPPORTED_SHADOW_MODELS = {"angular_disc_overlap_conical"}


def _number(
    value: Any,
    label: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    upper: float | None = None,
) -> float:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(float(value)),
        f"{label} 必须为有限数值",
    )
    result = float(value)
    if positive:
        _require(result > 0, f"{label} 必须大于 0")
    if nonnegative:
        _require(result >= 0, f"{label} 必须不小于 0")
    if upper is not None:
        _require(result <= upper, f"{label} 必须不大于 {upper}")
    return result


def _unit_vector(value: Any, label: str) -> np.ndarray:
    _require(
        isinstance(value, (list, tuple)) and len(value) == 3,
        f"{label} 必须为三维向量",
    )
    vector = np.asarray(value, dtype=float)
    _require(np.all(np.isfinite(vector)), f"{label} 含非有限分量")
    norm = float(np.linalg.norm(vector))
    _require(norm > 0, f"{label} 不能为零向量")
    return vector / norm


def _r3(angle_rad: float) -> np.ndarray:
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    return np.asarray([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def _r1(angle_rad: float) -> np.ndarray:
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    return np.asarray([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])


def _solve_kepler(mean_anomaly_rad: float, eccentricity: float) -> float:
    """Solve Kepler's equation with deterministic Newton iterations."""
    mean = (mean_anomaly_rad + math.pi) % (2.0 * math.pi) - math.pi
    eccentric = mean if eccentricity < 0.8 else math.copysign(math.pi, mean)
    for _ in range(30):
        residual = eccentric - eccentricity * math.sin(eccentric) - mean
        derivative = 1.0 - eccentricity * math.cos(eccentric)
        update = residual / derivative
        eccentric -= update
        if abs(update) <= 1e-14:
            return eccentric
    raise UnitPowerModelError("开普勒方程未在 30 次迭代内收敛")


def _circle_overlap_area(radius_a: float, radius_b: float,
                         separation: float) -> float:
    """Area shared by two circles on a unit-radius sphere approximation."""
    if radius_a <= 0 or radius_b <= 0:
        return 0.0
    if separation >= radius_a + radius_b:
        return 0.0
    if separation <= abs(radius_a - radius_b):
        return math.pi * min(radius_a, radius_b) ** 2
    part_a = radius_a ** 2 * math.acos(
        (separation ** 2 + radius_a ** 2 - radius_b ** 2)
        / (2.0 * separation * radius_a)
    )
    part_b = radius_b ** 2 * math.acos(
        (separation ** 2 + radius_b ** 2 - radius_a ** 2)
        / (2.0 * separation * radius_b)
    )
    triangle = 0.5 * math.sqrt(max(0.0, (
        -separation + radius_a + radius_b)
        * (separation + radius_a - radius_b)
        * (separation - radius_a + radius_b)
        * (separation + radius_a + radius_b)
    ))
    return max(0.0, part_a + part_b - triangle)


@dataclass(frozen=True)
class OrbitState:
    time: pd.Timestamp
    position_eci_m: np.ndarray
    velocity_eci_m_s: np.ndarray
    true_anomaly_rad: float


class OrbitalSolarPowerModel:
    """Validate orbit/attitude/array configuration and evaluate power."""

    def __init__(
        self,
        config: str | Path | dict,
        *,
        timezone_name: str | None = None,
        config_path: str | Path | None = None,
    ):
        self.config_reference = config
        if isinstance(config, (str, Path)):
            path = Path(config).resolve()
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise UnitPowerModelError(
                    f"无法读取轨道/太阳配置: {path}") from exc
            self.path = path
            self.config_sha256 = sha256_file(path)
        else:
            document = config
            self.path = Path(config_path).resolve() if config_path else None
            self.config_sha256 = hashlib.sha256(json.dumps(
                document, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        _require(isinstance(document, dict), "轨道/太阳配置根节点必须为对象")
        _require(document.get("schema_version") == SCHEMA_VERSION,
                 f"轨道/太阳配置 schema_version 必须为 {SCHEMA_VERSION}")
        satellite_id = document.get("satellite_id")
        _require(isinstance(satellite_id, str) and satellite_id,
                 "轨道/太阳配置缺少 satellite_id")
        self.satellite_id = satellite_id
        self.warnings: list[str] = []
        configured_timezone = document.get("timezone", "Asia/Shanghai")
        _require(isinstance(configured_timezone, str) and configured_timezone,
                 "轨道/太阳配置 timezone 必须为非空字符串")
        if timezone_name is not None and timezone_name != configured_timezone:
            raise UnitPowerModelError(
                "请求 timezone 与轨道/太阳配置不一致")
        self.timezone_name = configured_timezone
        frame = str(document.get("frame", "")).upper()
        _require(frame in SUPPORTED_FRAMES,
                 "frame 必须为 ECI_J2000_APPROX")
        self.frame = frame
        self.orbit = self._validate_orbit(document.get("orbit"))
        self.sun_config = self._validate_sun(document.get("sun"))
        self.attitude = self._validate_attitude(document.get("attitude"))
        self.arrays = self._validate_arrays(document.get("solar_arrays"))
        self.shadow = self._validate_shadow(document.get("shadow"))
        self.power = self._validate_power(document.get("power"))
        self.calibration = self._validate_calibration(
            document.get("calibration"), self.path.parent if self.path else None)
        self.warnings = list(dict.fromkeys(self.warnings))

    def _validate_orbit(self, raw: Any) -> dict:
        _require(isinstance(raw, dict), "orbit 必须为对象")
        orbit_type = str(raw.get("type", "")).lower()
        _require(orbit_type in {"keplerian", "circular"},
                 "orbit.type 必须为 keplerian 或 circular")
        epoch = _parse_time(raw.get("epoch"), self.timezone_name)
        semi_major_axis_m = _number(
            raw.get("semi_major_axis_m"), "orbit.semi_major_axis_m",
            positive=True)
        _require(semi_major_axis_m > EARTH_EQUATORIAL_RADIUS_M,
                 "orbit.semi_major_axis_m 必须大于地球赤道半径")
        eccentricity = _number(
            raw.get("eccentricity", 0.0 if orbit_type == "circular" else None),
            "orbit.eccentricity", nonnegative=True)
        _require(eccentricity < 1.0, "orbit.eccentricity 必须小于 1")
        if orbit_type == "circular":
            _require(eccentricity <= 1e-9,
                     "orbit.type=circular 时 eccentricity 必须为 0")
            argument_of_perigee_deg = 0.0
        else:
            argument_of_perigee_deg = _number(
                raw.get("argument_of_perigee_deg"),
                "orbit.argument_of_perigee_deg")
        inclination_deg = _number(
            raw.get("inclination_deg"), "orbit.inclination_deg")
        raan_deg = _number(raw.get("raan_deg"), "orbit.raan_deg")
        mean_anomaly_deg = _number(
            raw.get("mean_anomaly_at_epoch_deg", raw.get("mean_anomaly_deg")),
            "orbit.mean_anomaly_at_epoch_deg")
        _require(0.0 <= inclination_deg <= 180.0,
                 "orbit.inclination_deg 必须在 [0,180]")
        mean_motion_rad_s = math.sqrt(MU_EARTH_M3_S2 / semi_major_axis_m ** 3)
        period_s = 2.0 * math.pi / mean_motion_rad_s
        return {
            "type": orbit_type,
            "epoch": epoch,
            "semi_major_axis_m": semi_major_axis_m,
            "eccentricity": eccentricity,
            "inclination_rad": math.radians(inclination_deg),
            "raan_rad": math.radians(raan_deg),
            "argument_of_perigee_rad": math.radians(argument_of_perigee_deg),
            "mean_anomaly_at_epoch_rad": math.radians(mean_anomaly_deg),
            "mean_motion_rad_s": mean_motion_rad_s,
            "period_s": period_s,
        }

    def _validate_sun(self, raw: Any) -> dict:
        _require(isinstance(raw, dict), "sun 必须为对象")
        sun_type = str(raw.get("type", "")).lower()
        _require(sun_type in {"analytic_low_precision", "fixed_eci"},
                 "sun.type 必须为 analytic_low_precision 或 fixed_eci")
        result = {"type": sun_type}
        if sun_type == "fixed_eci":
            result["direction_eci"] = _unit_vector(
                raw.get("direction_eci"), "sun.direction_eci")
            result["distance_AU"] = _number(
                raw.get("distance_AU", 1.0), "sun.distance_AU",
                positive=True)
        return result

    def _validate_attitude(self, raw: Any) -> dict:
        _require(isinstance(raw, dict), "attitude 必须为对象")
        mode = str(raw.get("mode", "")).lower()
        _require(mode in SUPPORTED_ATTITUDES,
                 "attitude.mode 必须为 sun_tracking、fixed_eci 或 lvlh_fixed")
        return {"mode": mode}

    def _validate_arrays(self, raw: Any) -> list[dict]:
        _require(isinstance(raw, list) and raw,
                 "solar_arrays 必须为非空列表")
        arrays = []
        seen = set()
        required_efficiencies = {
            "cell_efficiency": "cell_efficiency",
            "packing_factor": "packing_factor",
            "mppt_efficiency": "mppt_efficiency",
            "wiring_efficiency": "wiring_efficiency",
            "bus_transfer_efficiency": "bus_transfer_efficiency",
        }
        optional_efficiencies = {
            "optical_transmission": "optical_transmission",
            "mismatch_factor": "mismatch_factor",
            "temperature_factor": "temperature_factor",
            "degradation_factor": "degradation_factor",
        }
        for index, item in enumerate(raw):
            _require(isinstance(item, dict), f"solar_arrays[{index}] 必须为对象")
            array_id = item.get("id")
            _require(isinstance(array_id, str) and array_id
                     and array_id not in seen,
                     f"solar_arrays[{index}].id 必须为非空且唯一")
            seen.add(array_id)
            area_m2 = _number(
                item.get("area_m2"), f"{array_id}.area_m2", positive=True)
            efficiencies = {}
            for key, label in required_efficiencies.items():
                efficiencies[key] = _number(
                    item.get(key), f"{array_id}.{label}",
                    positive=True, upper=1.0)
            for key, label in optional_efficiencies.items():
                if key not in item:
                    efficiencies[key] = 1.0
                    self.warnings.append(
                        f"{array_id}.{label} 未配置，按 1.0 处理；"
                        "该损失项尚未标定")
                else:
                    efficiencies[key] = _number(
                        item.get(key), f"{array_id}.{label}",
                        positive=True, upper=1.0)
            attitude_mode = self.attitude["mode"]
            if attitude_mode == "fixed_eci":
                normal = _unit_vector(
                    item.get("normal_eci"), f"{array_id}.normal_eci")
                normal_body = None
            elif attitude_mode == "lvlh_fixed":
                normal = None
                normal_body = _unit_vector(
                    item.get("normal_body"), f"{array_id}.normal_body")
            else:
                normal = None
                normal_body = None
            arrays.append({
                "id": array_id,
                "area_m2": area_m2,
                "normal_eci": normal,
                "normal_body": normal_body,
                **efficiencies,
            })
        return arrays

    def _validate_shadow(self, raw: Any) -> dict:
        _require(isinstance(raw, dict), "shadow 必须为对象")
        model = str(raw.get("model", "")).lower()
        _require(model in SUPPORTED_SHADOW_MODELS,
                 "shadow.model 必须为 angular_disc_overlap_conical")
        earth_radius = _number(
            raw.get("earth_radius_m", EARTH_EQUATORIAL_RADIUS_M),
            "shadow.earth_radius_m", positive=True)
        sun_radius = _number(
            raw.get("sun_radius_m", SUN_RADIUS_M),
            "shadow.sun_radius_m", positive=True)
        scan = _number(
            raw.get("transition_scan_seconds", 5.0),
            "shadow.transition_scan_seconds", positive=True)
        _require(scan <= 60.0,
                 "shadow.transition_scan_seconds 不得超过 60 秒")
        phase_epsilon = _number(
            raw.get("phase_epsilon", 1e-6),
            "shadow.phase_epsilon", positive=True, upper=0.1)
        return {
            "model": model,
            "earth_radius_m": earth_radius,
            "sun_radius_m": sun_radius,
            "transition_scan_seconds": scan,
            "phase_epsilon": phase_epsilon,
        }

    def _validate_power(self, raw: Any) -> dict:
        _require(isinstance(raw, dict), "power 必须为对象")
        solar_constant = _number(
            raw.get("solar_constant_W_m2", SOLAR_CONSTANT_W_M2),
            "power.solar_constant_W_m2", positive=True)
        if "solar_constant_W_m2" not in raw:
            self.warnings.append(
                "power.solar_constant_W_m2 未配置，按 1361.1 W/m² 处理")
        margin = raw.get("load_following_charge_margin_W")
        if margin is not None:
            margin = _number(
                margin, "power.load_following_charge_margin_W",
                nonnegative=True)
        return {
            "solar_constant_W_m2": solar_constant,
            "load_following_charge_margin_W": margin,
        }

    def _validate_calibration(
        self, raw: Any, base_dir: Path | None,
    ) -> dict:
        raw = {} if raw is None else raw
        _require(isinstance(raw, dict), "calibration 必须为对象")
        mode = str(raw.get("mode", "none")).lower()
        _require(mode in {"none", "scalar"},
                 "calibration.mode 必须为 none 或 scalar")
        factor = _number(
            raw.get("factor", 1.0), "calibration.factor", positive=True)
        source_file = raw.get("source_file")
        source_path = None
        source_sha256 = None
        if source_file is not None:
            _require(isinstance(source_file, str) and source_file,
                     "calibration.source_file 必须为非空路径")
            source_path = Path(source_file)
            if not source_path.is_absolute() and base_dir is not None:
                source_path = (base_dir / source_path).resolve()
            _require(source_path.is_file(),
                     f"calibration.source_file 不存在: {source_path}")
            source_sha256 = sha256_file(source_path)
        if mode == "none" and factor != 1.0:
            raise UnitPowerModelError(
                "calibration.mode=none 时 factor 必须为 1.0")
        return {
            "mode": mode,
            "factor": factor,
            "source_file": str(source_path) if source_path else None,
            "source_file_sha256": source_sha256,
        }

    @property
    def load_following_charge_margin_W(self) -> float | None:
        return self.power["load_following_charge_margin_W"]

    def sun_state(self, timestamp: pd.Timestamp) -> tuple[np.ndarray, float]:
        if self.sun_config["type"] == "fixed_eci":
            return (
                np.asarray(self.sun_config["direction_eci"], dtype=float),
                float(self.sun_config["distance_AU"]) * AU_M,
            )
        utc = timestamp.tz_convert("UTC")
        # NOAA low-precision solar position. Accuracy is sufficient for
        # planning-scale eclipse timing but not for precise flight products.
        jd = float(utc.to_julian_date())
        days = jd - 2451545.0
        mean_longitude = math.radians((280.460 + 0.9856474 * days) % 360.0)
        mean_anomaly = math.radians((357.528 + 0.9856003 * days) % 360.0)
        ecliptic_longitude = (
            mean_longitude
            + math.radians(1.915) * math.sin(mean_anomaly)
            + math.radians(0.020) * math.sin(2.0 * mean_anomaly)
        )
        obliquity = math.radians(23.439 - 0.0000004 * days)
        direction = np.asarray([
            math.cos(ecliptic_longitude),
            math.cos(obliquity) * math.sin(ecliptic_longitude),
            math.sin(obliquity) * math.sin(ecliptic_longitude),
        ])
        distance_au = (
            1.00014
            - 0.01671 * math.cos(mean_anomaly)
            - 0.00014 * math.cos(2.0 * mean_anomaly)
        )
        return direction, distance_au * AU_M

    def orbit_state(self, timestamp: pd.Timestamp) -> OrbitState:
        orbit = self.orbit
        elapsed_s = (timestamp - orbit["epoch"]).total_seconds()
        mean_anomaly = (
            orbit["mean_anomaly_at_epoch_rad"]
            + orbit["mean_motion_rad_s"] * elapsed_s
        )
        eccentric_anomaly = _solve_kepler(
            mean_anomaly, orbit["eccentricity"])
        a = orbit["semi_major_axis_m"]
        e = orbit["eccentricity"]
        cos_e = math.cos(eccentric_anomaly)
        sin_e = math.sin(eccentric_anomaly)
        perifocal_position = np.asarray([
            a * (cos_e - e),
            a * math.sqrt(1.0 - e * e) * sin_e,
            0.0,
        ])
        denominator = 1.0 - e * cos_e
        scale = math.sqrt(MU_EARTH_M3_S2 / a) / denominator
        perifocal_velocity = np.asarray([
            -scale * sin_e,
            scale * math.sqrt(1.0 - e * e) * cos_e,
            0.0,
        ])
        rotation = (
            _r3(orbit["raan_rad"])
            @ _r1(orbit["inclination_rad"])
            @ _r3(orbit["argument_of_perigee_rad"])
        )
        true_anomaly = 2.0 * math.atan2(
            math.sqrt(1.0 + e) * math.sin(eccentric_anomaly / 2.0),
            math.sqrt(1.0 - e) * math.cos(eccentric_anomaly / 2.0),
        )
        return OrbitState(
            time=timestamp,
            position_eci_m=rotation @ perifocal_position,
            velocity_eci_m_s=rotation @ perifocal_velocity,
            true_anomaly_rad=true_anomaly,
        )

    def illumination(
        self,
        position_eci_m: np.ndarray,
        sun_direction_eci: np.ndarray,
        sun_distance_m: float,
    ) -> dict:
        radius = float(np.linalg.norm(position_eci_m))
        _require(radius > self.shadow["earth_radius_m"],
                 "轨道位置位于地球内部，无法计算阴影")
        to_earth = -position_eci_m / radius
        to_sun = sun_direction_eci / np.linalg.norm(sun_direction_eci)
        separation = math.acos(float(np.clip(
            np.dot(to_earth, to_sun), -1.0, 1.0)))
        earth_radius_angle = math.asin(math.sin(
            self.shadow["earth_radius_m"] / radius))
        sun_radius_angle = math.asin(min(1.0, math.sin(
            self.shadow["sun_radius_m"] / sun_distance_m)))
        if float(np.dot(position_eci_m, to_sun)) > 0.0:
            fraction = 1.0
        elif separation >= earth_radius_angle + sun_radius_angle:
            fraction = 1.0
        elif separation <= abs(earth_radius_angle - sun_radius_angle):
            fraction = 0.0
        else:
            area = _circle_overlap_area(
                sun_radius_angle, earth_radius_angle, separation)
            fraction = area / (math.pi * sun_radius_angle ** 2)
            fraction = min(max(fraction, 0.0), 1.0)
        epsilon = float(self.shadow["phase_epsilon"])
        if fraction <= epsilon:
            phase = "umbra"
        elif fraction >= 1.0 - epsilon:
            phase = "sun"
        else:
            phase = "penumbra"
        return {
            "sun_illumination_fraction": fraction,
            "shadow_region": phase,
            "earth_angular_radius_rad": earth_radius_angle,
            "sun_angular_radius_rad": sun_radius_angle,
            "earth_sun_angular_separation_rad": separation,
        }

    def _array_normal(
        self,
        array: dict,
        orbit_state: OrbitState,
        sun_direction: np.ndarray,
    ) -> np.ndarray:
        mode = self.attitude["mode"]
        if mode == "fixed_eci":
            return np.asarray(array["normal_eci"], dtype=float)
        if mode == "sun_tracking":
            return sun_direction / np.linalg.norm(sun_direction)
        radius = float(np.linalg.norm(orbit_state.position_eci_m))
        nadir = -orbit_state.position_eci_m / radius
        velocity = orbit_state.velocity_eci_m_s
        ram = velocity - np.dot(velocity, nadir) * nadir
        ram_norm = float(np.linalg.norm(ram))
        _require(ram_norm > 0, "LVLH 坐标构建失败：速度与天底共线")
        ram /= ram_norm
        cross_track = np.cross(nadir, ram)
        normal_body = np.asarray(array["normal_body"], dtype=float)
        return (
            normal_body[0] * ram
            + normal_body[1] * cross_track
            + normal_body[2] * nadir
        )

    def state_at(self, timestamp: Any) -> dict:
        stamp = _parse_time(timestamp, self.timezone_name)
        orbit_state = self.orbit_state(stamp)
        sun_direction, sun_distance = self.sun_state(stamp)
        illumination = self.illumination(
            orbit_state.position_eci_m, sun_direction, sun_distance)
        irradiance = (
            self.power["solar_constant_W_m2"]
            * (AU_M / sun_distance) ** 2
            * illumination["sun_illumination_fraction"]
        )
        mpp_total = bus_total = 0.0
        array_states = []
        for array in self.arrays:
            normal = self._array_normal(array, orbit_state, sun_direction)
            cosine = max(0.0, float(np.dot(normal, sun_direction)))
            mpp = (
                irradiance
                * array["area_m2"]
                * array["cell_efficiency"]
                * array["packing_factor"]
                * array["optical_transmission"]
                * array["mismatch_factor"]
                * array["temperature_factor"]
                * array["degradation_factor"]
                * cosine
            )
            bus = (
                mpp
                * array["mppt_efficiency"]
                * array["wiring_efficiency"]
                * array["bus_transfer_efficiency"]
                * self.calibration["factor"]
            )
            mpp_total += mpp
            bus_total += bus
            array_states.append({
                "id": array["id"],
                "sun_cosine": cosine,
                "normal_eci": normal.tolist(),
                "dc_mpp_power_W": mpp,
                "bus_available_power_W": bus,
            })
        return {
            "time": stamp,
            "orbit": {
                "position_eci_m": orbit_state.position_eci_m.tolist(),
                "velocity_eci_m_s": orbit_state.velocity_eci_m_s.tolist(),
                "true_anomaly_rad": orbit_state.true_anomaly_rad,
            },
            "sun_direction_eci": sun_direction.tolist(),
            "sun_distance_m": sun_distance,
            **illumination,
            "solar_array_dc_mpp_power_W": mpp_total,
            "solar_array_bus_available_power_W": bus_total,
            "arrays": array_states,
        }

    def _profile_phase(
        self, start_fraction: float, end_fraction: float,
        average_fraction: float,
    ) -> str:
        epsilon = float(self.shadow["phase_epsilon"])
        if average_fraction >= 1.0 - epsilon:
            return "sun"
        if average_fraction <= epsilon:
            return "eclipse"
        if (epsilon < start_fraction < 1.0 - epsilon
                and epsilon < end_fraction < 1.0 - epsilon):
            return "penumbra"
        return "mixed"

    def profile(
        self,
        start: Any,
        end: Any,
        step_seconds: int,
        *,
        transition_scan_seconds: float | None = None,
    ) -> tuple[pd.DataFrame, list[dict], list[dict]]:
        start = _parse_time(start, self.timezone_name)
        end = _parse_time(end, self.timezone_name)
        _require(start < end, "太阳阵预测窗口必须有效")
        _require(isinstance(step_seconds, int)
                 and not isinstance(step_seconds, bool)
                 and 1 <= step_seconds <= 3600,
                 "太阳阵 step_seconds 必须在 1..3600")
        scan = float(
            transition_scan_seconds
            if transition_scan_seconds is not None
            else self.shadow["transition_scan_seconds"]
        )
        _require(math.isfinite(scan) and 0 < scan <= 60.0,
                 "transition_scan_seconds 必须在 (0,60]")
        rows = []
        cursor = start
        while cursor < end:
            step_end = min(cursor + pd.Timedelta(seconds=step_seconds), end)
            duration_s = (step_end - cursor).total_seconds()
            sample_count = max(1, int(math.ceil(duration_s / scan)))
            sample_dt = duration_s / sample_count
            states = [
                self.state_at(
                    cursor + pd.Timedelta(
                        seconds=(index + 0.5) * sample_dt))
                for index in range(sample_count)
            ]
            start_state = self.state_at(cursor)
            end_state = self.state_at(step_end)
            average_fraction = sum(
                item["sun_illumination_fraction"] for item in states
            ) / sample_count
            minimum_fraction = min(
                item["sun_illumination_fraction"] for item in states)
            maximum_fraction = max(
                item["sun_illumination_fraction"] for item in states)
            mpp = sum(
                item["solar_array_dc_mpp_power_W"] for item in states
            ) / sample_count
            bus = sum(
                item["solar_array_bus_available_power_W"] for item in states
            ) / sample_count
            row = {
                "start": cursor,
                "end": step_end,
                "phase": self._profile_phase(
                    start_state["sun_illumination_fraction"],
                    end_state["sun_illumination_fraction"],
                    average_fraction,
                ),
                "phase_start": start_state["shadow_region"],
                "phase_end": end_state["shadow_region"],
                "sun_illumination_fraction": average_fraction,
                "sun_illumination_fraction_start":
                    start_state["sun_illumination_fraction"],
                "sun_illumination_fraction_end":
                    end_state["sun_illumination_fraction"],
                "sun_illumination_fraction_min": minimum_fraction,
                "sun_illumination_fraction_max": maximum_fraction,
                "solar_array_dc_mpp_power_W": mpp,
                "solar_array_bus_available_power_W": bus,
                "power_W": bus,
                "array_sun_cosine": {
                    item["id"]: item["sun_cosine"]
                    for item in states[0]["arrays"]
                },
            }
            rows.append(row)
            cursor = step_end

        transition_states = []
        cursor = start
        while cursor <= end:
            state = self.state_at(cursor)
            transition_states.append({
                "time": cursor,
                "phase": state["shadow_region"],
                "illumination_fraction":
                    state["sun_illumination_fraction"],
            })
            if cursor == end:
                break
            cursor = min(cursor + pd.Timedelta(seconds=scan), end)
        transitions = []
        phase_segments = []
        segment_start = transition_states[0]["time"]
        segment_phase = transition_states[0]["phase"]
        for previous, current in zip(
                transition_states, transition_states[1:]):
            if current["phase"] != segment_phase:
                transition_time = previous["time"] + (
                    current["time"] - previous["time"]) / 2
                transitions.append({
                    "time": transition_time.isoformat(),
                    "from": segment_phase,
                    "to": current["phase"],
                    "resolution_seconds": scan,
                    "search_bracket_start": previous["time"].isoformat(),
                    "search_bracket_end": current["time"].isoformat(),
                })
                phase_segments.append({
                    "start": segment_start.isoformat(),
                    "end": transition_time.isoformat(),
                    "phase": segment_phase,
                })
                segment_start = transition_time
                segment_phase = current["phase"]
        phase_segments.append({
            "start": segment_start.isoformat(),
            "end": end.isoformat(),
            "phase": segment_phase,
        })
        return pd.DataFrame(rows), transitions, phase_segments


class OrbitalSolarPowerProvider:
    """Provider compatible with ``forecast_from_plan`` automatic phase mode."""

    source = "orbital_physical_auto_phase"
    auto_phase = True

    def __init__(
        self,
        config: str | Path | dict,
        *,
        timezone_name: str | None = None,
        config_path: str | Path | None = None,
    ):
        self.model = OrbitalSolarPowerModel(
            config, timezone_name=timezone_name, config_path=config_path)
        self.path = self.model.path
        self.config_sha256 = self.model.config_sha256
        self.bus_transfer_efficiency = None
        self.load_following_charge_margin_W = (
            self.model.load_following_charge_margin_W)
        self.warnings = list(self.model.warnings)
        self.last_profile = pd.DataFrame()
        self.last_transitions: list[dict] = []
        self.last_phase_segments: list[dict] = []

    def profile(
        self,
        *,
        start: pd.Timestamp,
        end: pd.Timestamp,
        step_seconds: int,
        snapshot: Any,
        phase_segments: list[dict] | None = None,
    ) -> list[dict]:
        # ``phase_segments`` is intentionally ignored. Automatic geometry is
        # the advanced entry's authority; accepting it here would allow a
        # caller-supplied phase list to silently override the ephemeris.
        frame, transitions, phase_segments = self.model.profile(
            start, end, step_seconds)
        self.last_profile = frame.copy()
        self.last_transitions = transitions
        self.last_phase_segments = phase_segments
        records = []
        for row in frame.to_dict(orient="records"):
            records.append({
                "start": row["start"],
                "end": row["end"],
                "power_W": float(row["power_W"]),
                "phase": row["phase"],
                "phase_start": row["phase_start"],
                "phase_end": row["phase_end"],
                "sun_illumination_fraction":
                    float(row["sun_illumination_fraction"]),
                "sun_illumination_fraction_start":
                    float(row["sun_illumination_fraction_start"]),
                "sun_illumination_fraction_end":
                    float(row["sun_illumination_fraction_end"]),
                "solar_array_dc_mpp_power_W":
                    float(row["solar_array_dc_mpp_power_W"]),
                "solar_array_bus_available_power_W":
                    float(row["solar_array_bus_available_power_W"]),
            })
        return records
