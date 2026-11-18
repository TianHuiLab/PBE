#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build deterministic chronological train/test splits for power models."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd


TIMEZONE = "Asia/Shanghai"
SCHEMA_VERSION = "1.0"
DEFAULT_TRAIN_FRACTION = 0.8
DEFAULT_MAX_GAP_SECONDS = 90


class ChronologicalSplitError(ValueError):
    """Raised when a chronological split violates its data contract."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def _source_path(profile_root: Path, satellite_id: str) -> Path:
    if satellite_id == "SCS-01-01":
        return profile_root / "out" / "energy_v2_components.csv"
    if satellite_id == "YJ-3D":
        return (
            profile_root
            / "power_model"
            / "physical_unit_power_minute.csv"
        )
    raise ChronologicalSplitError(f"不支持的卫星: {satellite_id}")


def _read_timestamps(path: Path) -> pd.Series:
    if not path.is_file():
        raise ChronologicalSplitError(f"切分数据不存在: {path}")
    frame = pd.read_csv(path, usecols=["t"])
    stamps = pd.to_datetime(frame["t"], errors="coerce")
    if stamps.isna().any():
        raise ChronologicalSplitError(f"切分数据含无效时间: {path}")
    stamps = stamps.sort_values().reset_index(drop=True)
    if stamps.duplicated().any():
        raise ChronologicalSplitError(f"切分数据含重复时间: {path}")
    if len(stamps) < 2:
        raise ChronologicalSplitError("切分数据少于两个观测时间")
    return stamps


def chronological_cutoff(
    stamps: pd.Series | list,
    train_fraction: float = DEFAULT_TRAIN_FRACTION,
) -> pd.Timestamp:
    """Return the first whole Beijing day belonging to the future test set."""
    if not 0 < float(train_fraction) < 1:
        raise ChronologicalSplitError("train_fraction 必须在 (0,1) 内")
    ordered = pd.to_datetime(pd.Series(stamps), errors="coerce")
    if ordered.isna().any() or ordered.empty:
        raise ChronologicalSplitError("时间序列为空或含无效值")
    ordered = ordered.sort_values().reset_index(drop=True)
    if ordered.duplicated().any():
        raise ChronologicalSplitError("时间序列含重复值")
    start = ordered.iloc[0]
    end = ordered.iloc[-1]
    raw = start + (end - start) * float(train_fraction)
    cutoff = raw.normalize()
    if cutoff < raw:
        cutoff += pd.Timedelta(days=1)
    if not (start < cutoff <= end):
        raise ChronologicalSplitError("时间跨度不足以形成非空训练集和测试集")
    return cutoff


def build_chronological_split(
    profile_root: str | Path,
    *,
    train_fraction: float = DEFAULT_TRAIN_FRACTION,
    source_path: str | Path | None = None,
) -> dict:
    root = Path(profile_root).resolve()
    satellite_id = root.name
    source = (
        Path(source_path).resolve()
        if source_path is not None
        else _source_path(root, satellite_id)
    )
    stamps = _read_timestamps(source)
    cutoff = chronological_cutoff(stamps, train_fraction)
    train_mask = stamps < cutoff
    test_mask = stamps >= cutoff
    if not train_mask.any() or not test_mask.any():
        raise ChronologicalSplitError("训练集或测试集为空")

    dates = sorted(
        stamps.loc[test_mask].dt.strftime("%Y-%m-%d").unique().tolist()
    )
    if not dates:
        raise ChronologicalSplitError("测试日期为空")

    span_minutes = (stamps.iloc[-1] - stamps.iloc[0]).total_seconds() / 60
    test_span_minutes = (stamps.iloc[-1] - cutoff).total_seconds() / 60
    train_stamps = stamps.loc[train_mask]
    test_stamps = stamps.loc[test_mask]
    document = {
        "schema_version": SCHEMA_VERSION,
        "satellite_id": satellite_id,
        "generated_at": datetime.now(
            ZoneInfo(TIMEZONE)
        ).isoformat(timespec="seconds"),
        "split_unit": "date",
        "split_protocol": "chronological_holdout",
        "train_fraction_target": float(train_fraction),
        "calendar_boundary_policy": (
            "ceil the target fractional timestamp to the next whole "
            "Beijing day; train < cutoff <= test"
        ),
        "cutoff": cutoff.isoformat(),
        "train_start": train_stamps.iloc[0].isoformat(),
        "train_end_inclusive": train_stamps.iloc[-1].isoformat(),
        "test_start": test_stamps.iloc[0].isoformat(),
        "test_end_inclusive": test_stamps.iloc[-1].isoformat(),
        "source_rows": int(len(stamps)),
        "train_rows": int(train_mask.sum()),
        "test_rows": int(test_mask.sum()),
        "train_dates": int(
            train_stamps.dt.strftime("%Y-%m-%d").nunique()
        ),
        "test_dates": int(len(dates)),
        "calendar_span_minutes": round(float(span_minutes), 6),
        "test_calendar_span_minutes": round(float(test_span_minutes), 6),
        "test_fraction_calendar": round(
            float(test_span_minutes / span_minutes)
            if span_minutes > 0 else math.nan,
            9,
        ),
        "test_fraction_observed": round(
            float(test_mask.sum() / len(stamps)), 9
        ),
        "dates": dates,
        "source": str(source),
        "source_sha256": _sha256(source),
        "date_overlap_count": 0,
        "random_sampling": False,
        "missing_policy": (
            "observed rows are retained by chronology; missing minutes are "
            "not filled, interpolated, or randomly resampled"
        ),
    }
    split_path = root / "power_model" / "validation_split.json"
    _atomic_json(split_path, document)
    _atomic_json(
        root / "power_model" / "chronological_split_summary.json",
        {
            **document,
            "validation_split_path": "power_model/validation_split.json",
        },
    )
    return document


def _phase_text(value: object) -> str:
    text = str(value or "").strip()
    if text in {"日照", "阳光", "阳照", "阳照区", "sun", "sunlight"}:
        return "sun"
    if text in {"地影", "阴影", "阴影区", "eclipse"}:
        return "eclipse"
    return "unknown"


def _season(timestamp: pd.Timestamp) -> str:
    if timestamp.month in (12, 1, 2):
        return "DJF"
    if timestamp.month in (3, 4, 5):
        return "MAM"
    if timestamp.month in (6, 7, 8):
        return "JJA"
    return "SON"


def _duration_band(minutes: float) -> str:
    if minutes <= 10:
        return "short"
    if minutes <= 20:
        return "medium"
    return "long"


def _load_band(load_W: float) -> str:
    if load_W < 100:
        return "low"
    if load_W <= 200:
        return "medium"
    return "high"


def build_yj_chronological_windows(
    profile_root: str | Path,
    *,
    count: int = 6,
    window_minutes: int = 45,
    max_gap_seconds: int = DEFAULT_MAX_GAP_SECONDS,
) -> pd.DataFrame:
    """Create deterministic future-only YJ task validation windows."""
    root = Path(profile_root).resolve()
    split = json.loads(
        (root / "power_model" / "validation_split.json").read_text(
            encoding="utf-8"
        )
    )
    if split.get("split_protocol") != "chronological_holdout":
        raise ChronologicalSplitError("请先生成 chronological_holdout 切分")
    if count < 1 or window_minutes < 5:
        raise ChronologicalSplitError("count 必须为正且窗口不短于 5 分钟")
    cutoff = pd.Timestamp(split["cutoff"])
    path = root / "data_power_minute.csv"
    frame = pd.read_csv(
        path,
        usecols=["t", "phase", "bus_measure_W_mean"],
    )
    frame["t"] = pd.to_datetime(frame["t"], errors="coerce")
    if frame["t"].isna().any():
        raise ChronologicalSplitError("云尖分钟数据含无效时间")
    frame = frame.loc[frame["t"] >= cutoff].copy()
    if frame.empty:
        raise ChronologicalSplitError("截止时间后没有云尖测试数据")
    frame = frame.sort_values("t").reset_index(drop=True)
    frame["phase_norm"] = frame["phase"].map(_phase_text)

    gap = frame["t"].diff().dt.total_seconds()
    segment = (
        frame["phase_norm"].ne(frame["phase_norm"].shift())
        | gap.gt(float(max_gap_seconds))
    ).cumsum()
    frame["segment_id"] = segment

    start = frame["t"].min()
    end = frame["t"].max()
    anchors = [
        start + (end - start) * ((index + 1) / (count + 1))
        for index in range(count)
    ]
    rows = []
    used_starts = set()
    for anchor in anchors:
        position = int(frame["t"].searchsorted(anchor, side="left"))
        while position < len(frame):
            candidate = frame.iloc[position]
            segment_id = int(candidate["segment_id"])
            segment_rows = frame.loc[frame["segment_id"].eq(segment_id)]
            segment_end = segment_rows["t"].max()
            window_start = pd.Timestamp(candidate["t"])
            window_end = min(
                window_start + pd.Timedelta(minutes=window_minutes),
                segment_end,
            )
            duration = (window_end - window_start).total_seconds() / 60
            if duration >= 5 and window_start not in used_starts:
                actual = segment_rows.loc[
                    segment_rows["t"].between(
                        window_start, window_end, inclusive="both"
                    )
                ]
                load = pd.to_numeric(
                    actual["bus_measure_W_mean"], errors="coerce"
                ).mean()
                if math.isfinite(float(load)):
                    rows.append({
                        "season": _season(window_start),
                        "duration_band": _duration_band(duration),
                        "load_band": _load_band(float(load)),
                        "start": window_start.isoformat(),
                        "end": window_end.isoformat(),
                        "minutes": int(round(duration)),
                        "task_count": 0,
                    })
                    used_starts.add(window_start)
                    break
            position += 1
    if len(rows) != count:
        raise ChronologicalSplitError(
            f"应生成 {count} 个测试窗口，实际 {len(rows)}"
        )
    windows = pd.DataFrame(rows).sort_values("start").reset_index(drop=True)
    output = root / "power_model" / "load_aware_comparison_windows.csv"
    temporary = output.with_name(output.name + ".tmp")
    windows.to_csv(temporary, index=False, encoding="utf-8-sig")
    temporary.replace(output)
    return windows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build-split")
    build.add_argument("--profile-dir", type=Path, required=True)
    build.add_argument(
        "--train-fraction", type=float, default=DEFAULT_TRAIN_FRACTION
    )
    build.add_argument("--source-csv", type=Path)
    yj = sub.add_parser("build-yj-windows")
    yj.add_argument("--profile-dir", type=Path, required=True)
    yj.add_argument("--count", type=int, default=6)
    yj.add_argument("--window-minutes", type=int, default=45)
    args = parser.parse_args(argv)
    if args.command == "build-split":
        document = build_chronological_split(
            args.profile_dir,
            train_fraction=args.train_fraction,
            source_path=args.source_csv,
        )
        print(json.dumps({
            "satellite_id": document["satellite_id"],
            "cutoff": document["cutoff"],
            "train_rows": document["train_rows"],
            "test_rows": document["test_rows"],
            "test_dates": document["test_dates"],
        }, ensure_ascii=False))
    else:
        windows = build_yj_chronological_windows(
            args.profile_dir,
            count=args.count,
            window_minutes=args.window_minutes,
        )
        print(json.dumps({
            "windows": len(windows),
            "start": windows["start"].min(),
            "end": windows["end"].max(),
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
