"""PlugTracker Analyzer: compute total kWh, electricity cost, and equipment comparisons."""

from __future__ import annotations

import argparse
import csv
import glob
import logging
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

LOGGER = logging.getLogger("plugtracker.analyze")


@dataclass(frozen=True)
class TelemetryPoint:
    """Normalized row parsed from a PlugTracker CSV file."""

    timestamp: datetime
    equipment: str
    switch_state: str
    power_w: float
    source_file: Path


@dataclass(frozen=True)
class EquipmentSummary:
    """Aggregated power, energy, and cost metrics for a device or session."""

    label: str
    file_count: int
    samples: int
    gap_count: int
    monitored_hours: float
    on_percent: float | None
    min_power_w: float
    avg_power_w: float
    peak_power_w: float
    total_wh: float
    total_kwh: float
    actual_cost: float
    cost_per_hour: float
    window_hours: float
    window_kwh: float
    window_cost: float
    projected_30d_cost: float


def expand_input_paths(inputs: Iterable[str]) -> list[Path]:
    """Expand file paths, directories, and shell-style globs into unique CSV paths."""
    found: list[Path] = []
    seen: set[Path] = set()

    for item in inputs:
        matches: list[Path] = []
        if any(ch in item for ch in ("*", "?", "[")):
            matches = [Path(p) for p in sorted(glob.glob(item))]
        else:
            candidate = Path(item)
            if candidate.is_dir():
                matches = sorted(candidate.glob("*.csv"))
            elif candidate.exists():
                matches = [candidate]

        for path in matches:
            if path.is_file() and path.suffix.lower() == ".csv":
                resolved = path.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(path)

    return found


def _parse_iso_bound(raw: str | None) -> datetime | None:
    """Parse an optional ISO date/datetime filter bound."""
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    return dt


def _matches_time_bounds(
    ts: datetime, start_bound: datetime | None, end_bound: datetime | None
) -> bool:
    """Check whether timestamp falls within optional naive-or-aware bounds."""
    if start_bound is not None:
        cmp_start = (
            start_bound.replace(tzinfo=ts.tzinfo)
            if start_bound.tzinfo is None and ts.tzinfo is not None
            else start_bound
        )
        if ts < cmp_start:
            return False
    if end_bound is not None:
        cmp_end = (
            end_bound.replace(tzinfo=ts.tzinfo)
            if end_bound.tzinfo is None and ts.tzinfo is not None
            else end_bound
        )
        if ts > cmp_end:
            return False
    return True


def read_telemetry_csv(
    csv_path: Path,
    start_bound: datetime | None = None,
    end_bound: datetime | None = None,
) -> list[TelemetryPoint]:
    """Read valid telemetry rows from a PlugTracker CSV file."""
    points: list[TelemetryPoint] = []
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = set(reader.fieldnames or [])
        if not {"Timestamp", "Power_W"}.issubset(fieldnames):
            LOGGER.info("Skipping non-telemetry CSV '%s' (missing Timestamp/Power_W).", csv_path)
            return []

        for row in reader:
            raw_ts = (row.get("Timestamp") or "").strip()
            raw_power = (row.get("Power_W") or "").strip()
            if not raw_ts or not raw_power:
                continue

            try:
                ts = datetime.fromisoformat(raw_ts)
                power_w = float(raw_power)
            except ValueError:
                continue

            if not _matches_time_bounds(ts, start_bound, end_bound):
                continue

            equipment = (row.get("Equipment") or "").strip() or csv_path.stem
            raw_switch = (row.get("Switch_State") or "").strip().upper()
            switch_state = {
                "TRUE": "ON",
                "1": "ON",
                "FALSE": "OFF",
                "0": "OFF",
            }.get(raw_switch, raw_switch)
            points.append(
                TelemetryPoint(
                    timestamp=ts,
                    equipment=equipment,
                    switch_state=switch_state,
                    power_w=power_w,
                    source_file=csv_path,
                )
            )

    return points


def summarize_points(
    label: str,
    points: list[TelemetryPoint],
    rate: float,
    window_hours: float = 9.0,
    max_gap_seconds: float = 300.0,
) -> EquipmentSummary:
    """Compute energy, power statistics, and cost projections from sorted telemetry rows."""
    if not points:
        raise ValueError(f"Cannot summarize empty point list for '{label}'.")

    ordered = sorted(points, key=lambda p: p.timestamp)
    files = {p.source_file.resolve() for p in ordered}

    total_wh = 0.0
    monitored_seconds = 0.0
    gap_count = 0

    for idx in range(1, len(ordered)):
        prev_pt = ordered[idx - 1]
        curr_pt = ordered[idx]
        dt_seconds = (curr_pt.timestamp - prev_pt.timestamp).total_seconds()
        if dt_seconds <= 0:
            continue
        if dt_seconds > max_gap_seconds:
            gap_count += 1
            continue

        avg_power = (prev_pt.power_w + curr_pt.power_w) / 2.0
        total_wh += avg_power * (dt_seconds / 3600.0)
        monitored_seconds += dt_seconds

    powers = [p.power_w for p in ordered]
    min_power = min(powers)
    peak_power = max(powers)

    monitored_hours = monitored_seconds / 3600.0
    if monitored_hours > 0:
        avg_power_w = total_wh / monitored_hours
    else:
        avg_power_w = sum(powers) / len(powers)

    switch_known = [p.switch_state for p in ordered if p.switch_state in ("ON", "OFF")]
    on_percent: float | None = None
    if switch_known:
        on_count = sum(1 for state in switch_known if state == "ON")
        on_percent = (on_count / len(switch_known)) * 100.0

    total_kwh = total_wh / 1000.0
    actual_cost = total_kwh * rate
    cost_per_hour = (actual_cost / monitored_hours) if monitored_hours > 0 else 0.0
    window_kwh = ((total_kwh / monitored_hours) * window_hours) if monitored_hours > 0 else 0.0
    window_cost = window_kwh * rate
    projected_30d_cost = window_cost * 30.0

    return EquipmentSummary(
        label=label,
        file_count=len(files),
        samples=len(ordered),
        gap_count=gap_count,
        monitored_hours=monitored_hours,
        on_percent=on_percent,
        min_power_w=min_power,
        avg_power_w=avg_power_w,
        peak_power_w=peak_power,
        total_wh=total_wh,
        total_kwh=total_kwh,
        actual_cost=actual_cost,
        cost_per_hour=cost_per_hour,
        window_hours=window_hours,
        window_kwh=window_kwh,
        window_cost=window_cost,
        projected_30d_cost=projected_30d_cost,
    )


def analyze_files(
    csv_paths: list[Path],
    rate: float,
    window_hours: float = 9.0,
    group_by: str = "equipment",
    max_gap_seconds: float = 300.0,
    start_bound: datetime | None = None,
    end_bound: datetime | None = None,
) -> list[EquipmentSummary]:
    """Read telemetry CSVs, group by equipment or file, and return sorted summaries."""
    if group_by not in ("equipment", "file"):
        raise ValueError(f"Unsupported group_by: {group_by}")

    grouped: dict[str, list[TelemetryPoint]] = {}
    for path in csv_paths:
        rows = read_telemetry_csv(path, start_bound=start_bound, end_bound=end_bound)
        if not rows:
            continue
        if group_by == "file":
            grouped.setdefault(path.name, []).extend(rows)
        else:
            for row in rows:
                grouped.setdefault(row.equipment, []).extend([row])

    summaries = [
        summarize_points(
            label=label,
            points=pts,
            rate=rate,
            window_hours=window_hours,
            max_gap_seconds=max_gap_seconds,
        )
        for label, pts in grouped.items()
    ]
    summaries.sort(key=lambda s: s.total_kwh, reverse=True)
    return summaries


def format_summary_table(
    summaries: list[EquipmentSummary], rate: float, currency: str
) -> str:
    """Format equipment summaries as an aligned ASCII comparison table."""
    if not summaries:
        return "No valid telemetry rows found."

    win_label = f"{summaries[0].window_hours:g}h"
    headers = [
        "Equipment",
        "Hours",
        "Samples",
        "ON%",
        "Min_W",
        "Avg_W",
        "Peak_W",
        "Total_kWh",
        f"Cost({currency})",
        f"{win_label}_kWh",
        f"{win_label}_Cost",
        f"30d({win_label})",
    ]

    rows: list[list[str]] = []
    for s in summaries:
        rows.append(
            [
                s.label,
                f"{s.monitored_hours:.2f}",
                str(s.samples),
                f"{s.on_percent:.0f}%" if s.on_percent is not None else "N/A",
                f"{s.min_power_w:.1f}",
                f"{s.avg_power_w:.1f}",
                f"{s.peak_power_w:.1f}",
                f"{s.total_kwh:.4f}",
                f"{s.actual_cost:.2f}",
                f"{s.window_kwh:.4f}",
                f"{s.window_cost:.2f}",
                f"{s.projected_30d_cost:.2f}",
            ]
        )

    widths = [
        max(len(headers[col]), max(len(r[col]) for r in rows))
        for col in range(len(headers))
    ]

    def fmt_row(vals: list[str]) -> str:
        parts = [vals[0].ljust(widths[0])]
        parts.extend(vals[i].rjust(widths[i]) for i in range(1, len(vals)))
        return " | ".join(parts)

    separator = "-+-".join("-" * w for w in widths)
    lines = [fmt_row(headers), separator]
    lines.extend(fmt_row(r) for r in rows)

    total_kwh = sum(s.total_kwh for s in summaries)
    total_cost = sum(s.actual_cost for s in summaries)
    total_gaps = sum(s.gap_count for s in summaries)
    lines.append(separator)
    lines.append(
        f"Tariff: {currency} {rate:.2f}/kWh | Combined Energy: {total_kwh:.4f} kWh | "
        f"Combined Cost: {currency} {total_cost:.2f}"
        + (f" | Skipped gaps: {total_gaps}" if total_gaps else "")
    )
    return "\n".join(lines)


def export_summaries_csv(
    summaries: list[EquipmentSummary], export_path: Path, rate: float, currency: str
) -> None:
    """Write equipment energy & cost comparisons to a CSV file."""
    export_path.parent.mkdir(parents=True, exist_ok=True)
    win_label = f"{summaries[0].window_hours:g}h" if summaries else "9h"
    headers = [
        "Equipment",
        "Files",
        "Samples",
        "Skipped_Gaps",
        "Monitored_Hours",
        "ON_Percent",
        "Min_Power_W",
        "Avg_Power_W",
        "Peak_Power_W",
        "Total_Wh",
        "Total_kWh",
        "Tariff_Per_kWh",
        "Currency",
        "Actual_Cost",
        "Cost_Per_Hour",
        f"Normalized_{win_label}_kWh",
        f"Normalized_{win_label}_Cost",
        f"Projected_30d_{win_label}_Cost",
    ]
    with export_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for s in summaries:
            writer.writerow(
                [
                    s.label,
                    s.file_count,
                    s.samples,
                    s.gap_count,
                    f"{s.monitored_hours:.4f}",
                    f"{s.on_percent:.2f}" if s.on_percent is not None else "",
                    f"{s.min_power_w:.2f}",
                    f"{s.avg_power_w:.2f}",
                    f"{s.peak_power_w:.2f}",
                    f"{s.total_wh:.4f}",
                    f"{s.total_kwh:.6f}",
                    f"{rate:.4f}",
                    currency,
                    f"{s.actual_cost:.4f}",
                    f"{s.cost_per_hour:.4f}",
                    f"{s.window_kwh:.6f}",
                    f"{s.window_cost:.4f}",
                    f"{s.projected_30d_cost:.4f}",
                ]
            )


def build_arg_parser() -> argparse.ArgumentParser:
    """Define CLI arguments for PlugTracker Analyzer."""
    parser = argparse.ArgumentParser(
        description="Calculate total kWh, electricity cost, and equipment comparisons from PlugTracker CSVs."
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="CSV file(s), directory, or glob pattern (e.g. logs/*.csv).",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=0.0,
        help="Electricity tariff per kWh / unit (e.g. 8.5 for Rs 8.50/kWh).",
    )
    parser.add_argument(
        "--currency",
        type=str,
        default="Rs",
        help="Currency label for output (default: Rs).",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=9.0,
        help="Reference comparison duration in hours (default: 9.0).",
    )
    parser.add_argument(
        "--group-by",
        choices=["equipment", "file"],
        default="equipment",
        help="Group telemetry by Equipment label or per CSV file (default: equipment).",
    )
    parser.add_argument(
        "--max-gap",
        type=float,
        default=300.0,
        help="Maximum gap in seconds before skipping Wh integration across outages (default: 300).",
    )
    parser.add_argument(
        "--start",
        type=str,
        default=None,
        help="Optional ISO start date/timestamp filter (e.g. 2026-12-10T09:00:00).",
    )
    parser.add_argument(
        "--end",
        type=str,
        default=None,
        help="Optional ISO end date/timestamp filter (e.g. 2026-12-10T18:00:00).",
    )
    parser.add_argument(
        "--export",
        type=Path,
        default=None,
        help="Optional CSV path to save the comparison summary.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for PlugTracker Analyzer."""
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = build_arg_parser().parse_args(argv)

    if args.rate < 0:
        LOGGER.error("--rate cannot be negative.")
        return 2
    if args.hours <= 0:
        LOGGER.error("--hours must be positive.")
        return 2
    if args.max_gap <= 0:
        LOGGER.error("--max-gap must be positive.")
        return 2

    try:
        start_bound = _parse_iso_bound(args.start)
        end_bound = _parse_iso_bound(args.end)
    except ValueError as exc:
        LOGGER.error("Invalid --start/--end timestamp: %s", exc)
        return 2

    csv_paths = expand_input_paths(args.inputs)
    if not csv_paths:
        LOGGER.error("No CSV files matched: %s", ", ".join(args.inputs))
        return 1

    summaries = analyze_files(
        csv_paths=csv_paths,
        rate=args.rate,
        window_hours=args.hours,
        group_by=args.group_by,
        max_gap_seconds=args.max_gap,
        start_bound=start_bound,
        end_bound=end_bound,
    )
    if not summaries:
        LOGGER.error("No valid telemetry rows found in the selected CSV files.")
        return 1

    print(format_summary_table(summaries, rate=args.rate, currency=args.currency))

    if args.export is not None:
        export_summaries_csv(summaries, args.export, rate=args.rate, currency=args.currency)
        print(f"\nExported comparison CSV to: {args.export}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
