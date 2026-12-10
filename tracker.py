"""PlugTracker: local 2.4 GHz Tuya/Wipro smart plug telemetry logger."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

LOGGER = logging.getLogger("plugtracker")

DEFAULT_DP_MAP: dict[str, Any] = {
    "switch": "1",
    "current_ma": "18",
    "power_w": "19",
    "voltage_v": "20",
    "fault": "26",
    "power_scale": 10.0,
    "voltage_scale": 10.0,
}

FAULT_LABELS: tuple[str, ...] = (
    "ov_cr",
    "ov_vol",
    "ov_pwr",
    "ls_cr",
    "ls_vol",
    "ls_pow",
)


@dataclass(frozen=True)
class DeviceConfig:
    """Configuration for a single Tuya-compatible smart plug."""

    name: str
    device_id: str
    local_key: str
    ip: str
    version: float
    equipment: str
    dp_map: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_DP_MAP))


@dataclass(frozen=True)
class TelemetryReading:
    """Single parsed telemetry sample from a smart plug."""

    timestamp: datetime
    switch_state: str
    power_w: float | None
    current_ma: int | float | None
    voltage_v: float | None
    fault: str | None = None
    apparent_va: float | None = None
    power_factor: float | None = None


def slugify_equipment(label: str) -> str:
    """Convert an equipment name into a filesystem-safe lowercase slug."""
    slug = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
    return slug or "plug"


def decode_fault_bitmap(raw_value: Any) -> str | None:
    """Decode Tuya DP 26 fault bitmask into human-readable protection flags."""
    if raw_value is None or raw_value == "":
        return None
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return str(raw_value)
    if value == 0:
        return "OK"
    flags = [label for bit, label in enumerate(FAULT_LABELS) if value & (1 << bit)]
    unknown_bits = value >> len(FAULT_LABELS)
    if unknown_bits or not flags:
        flags.append(f"0x{value:x}")
    return "|".join(flags)


def compute_power_metrics(
    power_w: float | None,
    current_ma: int | float | None,
    voltage_v: float | None,
) -> tuple[float | None, float | None]:
    """Compute apparent power (VA) and power factor from V, mA, and W."""
    if voltage_v is None or current_ma is None:
        return None, None
    va = float(voltage_v) * (float(current_ma) / 1000.0)
    apparent_va = round(va, 2)
    if power_w is None or va <= 0:
        return apparent_va, None
    power_factor = round(max(0.0, float(power_w) / va), 3)
    return apparent_va, power_factor


def load_devices(
    config_path: Path,
    device_filter: str | None = None,
    equipment_override: str | None = None,
) -> list[DeviceConfig]:
    """Load device configurations from tinytuya wizard or custom devices.json."""
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file '{config_path}' not found. Run 'python -m tinytuya wizard' first."
        )

    raw_data = json.loads(config_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict):
        entries = raw_data.get("devices")
    elif isinstance(raw_data, list):
        entries = raw_data
    else:
        entries = None

    if not isinstance(entries, list) or not entries:
        raise ValueError(f"No valid device list found in '{config_path}'.")

    devices: list[DeviceConfig] = []
    needle = device_filter.strip().lower() if device_filter else None

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Device entry #{idx} in '{config_path}' must be a JSON object.")

        device_id = str(entry.get("id") or entry.get("device_id") or "").strip()
        local_key = str(entry.get("key") or entry.get("local_key") or "").strip()
        if not device_id or not local_key:
            raise ValueError(
                f"Device entry #{idx} in '{config_path}' is missing required 'id' or 'key'."
            )

        name = str(entry.get("name") or device_id).strip()
        ip = str(entry.get("ip") or "Auto").strip() or "Auto"
        raw_version = entry.get("version", entry.get("ver", 3.4))
        version = float(raw_version)

        dp_map = dict(DEFAULT_DP_MAP)
        if isinstance(entry.get("dp_map"), dict):
            dp_map.update(entry["dp_map"])

        if needle and needle not in (name.lower(), device_id.lower()):
            continue

        equipment = equipment_override.strip() if equipment_override else name
        devices.append(
            DeviceConfig(
                name=name,
                device_id=device_id,
                local_key=local_key,
                ip=ip,
                version=version,
                equipment=equipment,
                dp_map=dp_map,
            )
        )

    if not devices:
        raise ValueError(f"No devices matched filter '{device_filter}' in '{config_path}'.")
    return devices


def parse_dps(
    dps: dict[str, Any],
    dp_map: dict[str, Any],
    timestamp: datetime | None = None,
) -> TelemetryReading:
    """Parse raw Tuya DP payload into scaled electrical telemetry."""
    ts = timestamp or datetime.now().astimezone()

    switch_dp = str(dp_map.get("switch", "1"))
    current_dp = str(dp_map.get("current_ma", "18"))
    power_dp = str(dp_map.get("power_w", "19"))
    voltage_dp = str(dp_map.get("voltage_v", "20"))
    fault_dp = str(dp_map.get("fault", "26"))

    raw_switch = dps.get(switch_dp)
    if isinstance(raw_switch, bool):
        switch_state = "ON" if raw_switch else "OFF"
    elif raw_switch is None:
        switch_state = ""
    else:
        switch_state = str(raw_switch).strip().upper()

    raw_current = dps.get(current_dp)
    current_ma: int | float | None = None
    if raw_current is not None:
        current_ma = int(raw_current) if isinstance(raw_current, int) else float(raw_current)

    raw_power = dps.get(power_dp)
    power_w: float | None = None
    if raw_power is not None:
        power_scale = float(dp_map.get("power_scale", 10.0))
        power_w = round(float(raw_power) / power_scale, 2)

    raw_voltage = dps.get(voltage_dp)
    voltage_v: float | None = None
    if raw_voltage is not None:
        voltage_scale = float(dp_map.get("voltage_scale", 10.0))
        voltage_v = round(float(raw_voltage) / voltage_scale, 2)

    fault = decode_fault_bitmap(dps.get(fault_dp))
    apparent_va, power_factor = compute_power_metrics(power_w, current_ma, voltage_v)

    return TelemetryReading(
        timestamp=ts,
        switch_state=switch_state,
        power_w=power_w,
        current_ma=current_ma,
        voltage_v=voltage_v,
        fault=fault,
        apparent_va=apparent_va,
        power_factor=power_factor,
    )


def create_outlet_client(cfg: DeviceConfig) -> Any:
    """Create a persistent local TinyTuya OutletDevice client."""
    import tinytuya

    client = tinytuya.OutletDevice(
        dev_id=cfg.device_id,
        address=cfg.ip,
        local_key=cfg.local_key,
        version=cfg.version,
    )
    client.set_version(cfg.version)
    client.set_socketTimeout(5.0)
    client.set_socketPersistent(True)
    if hasattr(client, "set_socketRetryLimit"):
        client.set_socketRetryLimit(2)
    return client


def poll_device_status(
    client: Any,
    cfg: DeviceConfig,
    use_updatedps: bool = True,
    settle_delay: float = 1.0,
    wait_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Optionally refresh energy registers and read current DPs from the plug."""
    if use_updatedps:
        dp_ids = [
            int(cfg.dp_map.get("current_ma", 18)),
            int(cfg.dp_map.get("power_w", 19)),
            int(cfg.dp_map.get("voltage_v", 20)),
        ]
        client.updatedps(dp_ids)
        if settle_delay > 0:
            wait_fn(settle_delay)

    data = client.status()
    if not isinstance(data, dict) or "Error" in data or "dps" not in data:
        raise RuntimeError(f"Device error for '{cfg.name}': {data}")
    return data


class DeviceSessionLogger:
    """Writes telemetry CSVs with trapezoidal Wh/kWh integration and daily/session rotation."""

    def __init__(
        self,
        equipment: str,
        log_dir: Path,
        mode: str = "session",
        rate: float | None = None,
        start_time: datetime | None = None,
        start_mono: float | None = None,
        max_gap_seconds: float = 300.0,
    ) -> None:
        if mode not in ("session", "daily"):
            raise ValueError(f"Unsupported mode '{mode}'; expected 'session' or 'daily'.")

        self.equipment = equipment
        self.slug = slugify_equipment(equipment)
        self.log_dir = Path(log_dir)
        self.mode = mode
        self.rate = rate
        self.start_time = start_time or datetime.now().astimezone()
        self.start_mono = time.monotonic() if start_mono is None else start_mono
        self.max_gap_seconds = max_gap_seconds

        self.written_files: list[Path] = []
        self.sample_count = 0
        self._cumulative_wh = 0.0
        self._prev_ts: datetime | None = None
        self._prev_power_w: float | None = None
        self._current_path: Path | None = None
        self._handle: Any = None
        self._writer: Any = None

    @property
    def cumulative_kwh(self) -> float:
        """Total integrated energy in kilowatt-hours."""
        return self._cumulative_wh / 1000.0

    @property
    def estimated_cost(self) -> float | None:
        """Total estimated cost based on configured tariff rate."""
        if self.rate is None:
            return None
        return self.cumulative_kwh * self.rate

    def _target_path(self, dt: datetime) -> Path:
        if self.mode == "session":
            return self.log_dir / f"{self.slug}_{self.start_time.strftime('%Y-%m-%d_%H%M%S')}.csv"
        return self.log_dir / f"{self.slug}_{dt.strftime('%Y-%m-%d')}.csv"

    def _restore_daily_cumulative(self, csv_path: Path) -> None:
        """Resume cumulative kWh when appending to an existing same-day CSV."""
        try:
            with csv_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                last_kwh: float | None = None
                for row in reader:
                    raw_kwh = (row.get("Cumulative_kWh") or "").strip()
                    if raw_kwh:
                        try:
                            last_kwh = float(raw_kwh)
                        except ValueError:
                            continue
                if last_kwh is not None:
                    self._cumulative_wh = last_kwh * 1000.0
        except OSError as exc:
            LOGGER.warning("Could not resume cumulative total from '%s': %s", csv_path, exc)

    def _ensure_open(self, dt: datetime) -> None:
        target = self._target_path(dt)
        if self._current_path == target and self._handle is not None:
            return

        if self._handle is not None:
            self._handle.close()
            self._handle = None
            self._writer = None

        target.parent.mkdir(parents=True, exist_ok=True)
        is_new_or_empty = (not target.exists()) or target.stat().st_size == 0

        if not is_new_or_empty and self.mode == "daily" and self.sample_count == 0:
            self._restore_daily_cumulative(target)

        handle = target.open("a", encoding="utf-8", newline="")
        writer = csv.writer(handle)
        if is_new_or_empty:
            headers = [
                "Timestamp",
                "Elapsed_s",
                "Equipment",
                "Switch_State",
                "Power_W",
                "Current_mA",
                "Voltage_V",
                "Apparent_VA",
                "Power_Factor",
                "Fault",
                "Interval_Wh",
                "Cumulative_kWh",
            ]
            if self.rate is not None:
                headers.append("Estimated_Cost")
            writer.writerow(headers)
            handle.flush()

        self._handle = handle
        self._writer = writer
        self._current_path = target
        if target not in self.written_files:
            self.written_files.append(target)

    def record(
        self,
        reading: TelemetryReading,
        sample_mono: float | None = None,
    ) -> dict[str, Any]:
        """Append one reading to CSV and return updated energy/cost stats."""
        self._ensure_open(reading.timestamp)

        mono_now = time.monotonic() if sample_mono is None else sample_mono
        elapsed_s = max(0.0, mono_now - self.start_mono)

        interval_wh = 0.0
        if (
            self._prev_ts is not None
            and self._prev_power_w is not None
            and reading.power_w is not None
        ):
            dt_seconds = (reading.timestamp - self._prev_ts).total_seconds()
            if 0 < dt_seconds <= self.max_gap_seconds:
                avg_power = (self._prev_power_w + reading.power_w) / 2.0
                interval_wh = avg_power * (dt_seconds / 3600.0)
                self._cumulative_wh += interval_wh
            elif dt_seconds > self.max_gap_seconds:
                LOGGER.warning(
                    "Gap of %.1fs (> %.1fs) for '%s'; skipping Wh integration across gap.",
                    dt_seconds,
                    self.max_gap_seconds,
                    self.equipment,
                )

        if reading.power_w is not None:
            self._prev_ts = reading.timestamp
            self._prev_power_w = reading.power_w

        apparent_va = reading.apparent_va
        power_factor = reading.power_factor
        if apparent_va is None and reading.voltage_v is not None and reading.current_ma is not None:
            apparent_va, power_factor = compute_power_metrics(
                reading.power_w, reading.current_ma, reading.voltage_v
            )

        cumulative_kwh = self.cumulative_kwh
        cost = self.estimated_cost

        row: list[Any] = [
            reading.timestamp.isoformat(timespec="seconds"),
            f"{elapsed_s:.1f}",
            self.equipment,
            reading.switch_state,
            f"{reading.power_w:.2f}" if reading.power_w is not None else "",
            reading.current_ma if reading.current_ma is not None else "",
            f"{reading.voltage_v:.2f}" if reading.voltage_v is not None else "",
            f"{apparent_va:.2f}" if apparent_va is not None else "",
            f"{power_factor:.3f}" if power_factor is not None else "",
            reading.fault if reading.fault is not None else "",
            f"{interval_wh:.6f}",
            f"{cumulative_kwh:.6f}",
        ]
        if self.rate is not None and cost is not None:
            row.append(f"{cost:.4f}")

        assert self._writer is not None and self._handle is not None
        self._writer.writerow(row)
        self._handle.flush()
        self.sample_count += 1

        return {
            "elapsed_s": elapsed_s,
            "interval_wh": interval_wh,
            "cumulative_kwh": cumulative_kwh,
            "cost": cost,
            "apparent_va": apparent_va,
            "power_factor": power_factor,
            "fault": reading.fault,
        }

    def close(self) -> None:
        """Close the active CSV file handle if open."""
        if self._handle is not None:
            self._handle.close()
            self._handle = None
            self._writer = None


def _close_client_safely(client: Any) -> None:
    """Close a TinyTuya client socket without propagating cleanup errors."""
    if client is not None and hasattr(client, "close"):
        try:
            client.close()
        except Exception:
            pass


def run_inspect(
    devices: list[DeviceConfig],
    use_updatedps: bool = True,
    settle_delay: float = 1.0,
    client_factory: Callable[[DeviceConfig], Any] = create_outlet_client,
) -> int:
    """Poll each configured plug once and print raw DPs plus decoded values."""
    exit_code = 0
    for cfg in devices:
        client = None
        try:
            client = client_factory(cfg)
            raw = poll_device_status(
                client,
                cfg,
                use_updatedps=use_updatedps,
                settle_delay=settle_delay,
            )
            reading = parse_dps(raw.get("dps", {}), cfg.dp_map)
            print(f"=== {cfg.name} ({cfg.ip}, v{cfg.version}) ===")
            print(json.dumps(raw, indent=2, sort_keys=True))
            print(
                f"Decoded -> Switch: {reading.switch_state or 'N/A'} | "
                f"Power: {reading.power_w} W | Current: {reading.current_ma} mA | "
                f"Voltage: {reading.voltage_v} V | VA: {reading.apparent_va} | "
                f"PF: {reading.power_factor} | Fault: {reading.fault or 'N/A'}"
            )
        except Exception as exc:
            LOGGER.error("Inspect failed for '%s': %s", cfg.name, exc)
            exit_code = 1
        finally:
            _close_client_safely(client)
    return exit_code


def _format_live_line(
    cfg: DeviceConfig,
    reading: TelemetryReading,
    stats: dict[str, Any],
    currency: str,
) -> str:
    """Format a concise console status line for one sample."""
    power_txt = f"{reading.power_w:.1f} W" if reading.power_w is not None else "N/A W"
    curr_txt = f"{reading.current_ma} mA" if reading.current_ma is not None else "N/A mA"
    volt_txt = f"{reading.voltage_v:.1f} V" if reading.voltage_v is not None else "N/A V"
    pf_val = stats.get("power_factor")
    pf_txt = f"PF {pf_val:.2f}" if pf_val is not None else "PF N/A"
    fault_val = stats.get("fault")
    fault_txt = f" | Fault: {fault_val}" if fault_val and fault_val != "OK" else ""
    cost_val = stats.get("cost")
    cost_txt = f" | {currency} {cost_val:.2f}" if cost_val is not None else ""
    return (
        f"[{reading.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] {cfg.equipment}: "
        f"{reading.switch_state or '?'} | {power_txt} | {curr_txt} | {volt_txt} | "
        f"{pf_txt} | Total: {stats['cumulative_kwh']:.5f} kWh{cost_txt}{fault_txt}"
    )


def run_tracker(
    devices: list[DeviceConfig],
    interval: float = 10.0,
    hours: float | None = None,
    log_dir: Path = Path("logs"),
    mode: str = "session",
    rate: float | None = None,
    currency: str = "Rs",
    max_gap_seconds: float = 300.0,
    use_updatedps: bool = True,
    settle_delay: float = 1.0,
    once: bool = False,
    stop_event: threading.Event | None = None,
    client_factory: Callable[[DeviceConfig], Any] = create_outlet_client,
) -> dict[str, DeviceSessionLogger]:
    """Run drift-compensated telemetry polling loop across configured devices."""
    stop_flag = stop_event or threading.Event()
    start_dt = datetime.now().astimezone()
    start_mono = time.monotonic()
    deadline_mono = (start_mono + hours * 3600.0) if hours is not None else None

    loggers: dict[str, DeviceSessionLogger] = {
        cfg.device_id: DeviceSessionLogger(
            equipment=cfg.equipment,
            log_dir=log_dir,
            mode=mode,
            rate=rate,
            start_time=start_dt,
            start_mono=start_mono,
            max_gap_seconds=max_gap_seconds,
        )
        for cfg in devices
    }
    clients: dict[str, Any] = {}
    next_tick = start_mono

    try:
        while not stop_flag.is_set():
            for cfg in devices:
                if stop_flag.is_set():
                    break
                client = clients.get(cfg.device_id)
                try:
                    if client is None:
                        client = client_factory(cfg)
                        clients[cfg.device_id] = client
                    raw = poll_device_status(
                        client,
                        cfg,
                        use_updatedps=use_updatedps,
                        settle_delay=settle_delay,
                    )
                    sample_mono = time.monotonic()
                    reading = parse_dps(
                        raw.get("dps", {}),
                        cfg.dp_map,
                        timestamp=datetime.now().astimezone(),
                    )
                    stats = loggers[cfg.device_id].record(reading, sample_mono=sample_mono)
                    print(_format_live_line(cfg, reading, stats, currency))
                except Exception as exc:
                    LOGGER.warning(
                        "Poll failed for '%s' (%s); resetting socket: %s",
                        cfg.name,
                        cfg.ip,
                        exc,
                    )
                    _close_client_safely(clients.pop(cfg.device_id, None))

            if once:
                break

            now_mono = time.monotonic()
            if deadline_mono is not None and now_mono >= deadline_mono:
                break

            next_tick += interval
            if next_tick < now_mono:
                # Skip missed schedules rather than bursting polls after an outage.
                next_tick = now_mono + interval
            sleep_for = next_tick - now_mono
            if deadline_mono is not None:
                sleep_for = min(sleep_for, max(0.0, deadline_mono - now_mono))
            if sleep_for > 0:
                stop_flag.wait(sleep_for)
    finally:
        for client in clients.values():
            _close_client_safely(client)
        for logger_obj in loggers.values():
            logger_obj.close()

    return loggers


def build_arg_parser() -> argparse.ArgumentParser:
    """Define CLI arguments for PlugTracker."""
    parser = argparse.ArgumentParser(
        description="Log local Tuya/Wipro smart plug telemetry to CSV with energy integration."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("devices.json"),
        help="Path to devices JSON file (default: devices.json).",
    )
    parser.add_argument(
        "--device",
        type=str,
        default=None,
        help="Filter by plug name or device ID (defaults to all devices in config).",
    )
    parser.add_argument(
        "--equipment",
        type=str,
        default=None,
        help="Friendly appliance label for this run (e.g. AC_Night, Gaming_PC).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="Polling interval in seconds (default: 10.0; 30.0 recommended for AC runs).",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=None,
        help="Optional run duration in hours (e.g. 9 for a 9-hour overnight run).",
    )
    parser.add_argument(
        "--mode",
        choices=["session", "daily"],
        default=None,
        help="CSV rotation mode (default: session when --equipment/--hours is set, else daily).",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=None,
        help="Optional electricity tariff per kWh (e.g. 8.5) to track live cost.",
    )
    parser.add_argument(
        "--currency",
        type=str,
        default="Rs",
        help="Currency label for console output (default: Rs).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Directory to write CSV logs (default: logs).",
    )
    parser.add_argument(
        "--max-gap",
        type=float,
        default=300.0,
        help="Max gap in seconds before skipping Wh integration across outages (default: 300).",
    )
    parser.add_argument(
        "--settle-delay",
        type=float,
        default=1.0,
        help="Seconds to wait after updatedps() before calling status() (default: 1.0).",
    )
    parser.add_argument(
        "--no-updatedps",
        action="store_true",
        help="Skip updatedps() pre-refresh before status().",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Poll each selected plug once and exit.",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Print raw JSON status and decoded DPs once, then exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for PlugTracker."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = build_arg_parser().parse_args(argv)

    if args.interval <= 0:
        LOGGER.error("--interval must be positive.")
        return 2
    if args.hours is not None and args.hours <= 0:
        LOGGER.error("--hours must be positive.")
        return 2
    if args.rate is not None and args.rate < 0:
        LOGGER.error("--rate cannot be negative.")
        return 2
    if args.max_gap <= 0:
        LOGGER.error("--max-gap must be positive.")
        return 2
    if args.settle_delay < 0:
        LOGGER.error("--settle-delay cannot be negative.")
        return 2

    try:
        devices = load_devices(
            args.config,
            device_filter=args.device,
            equipment_override=args.equipment,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        LOGGER.error("%s", exc)
        return 1

    if args.inspect:
        return run_inspect(
            devices,
            use_updatedps=not args.no_updatedps,
            settle_delay=args.settle_delay,
        )

    mode = args.mode or ("session" if (args.equipment or args.hours is not None) else "daily")
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except ValueError:
                pass

    print(
        f"PlugTracker started ({mode} mode, interval={args.interval:g}s) for: "
        + ", ".join(f"{d.equipment} [{d.ip}, v{d.version}]" for d in devices)
    )

    started_mono = time.monotonic()
    loggers = run_tracker(
        devices=devices,
        interval=args.interval,
        hours=args.hours,
        log_dir=args.log_dir,
        mode=mode,
        rate=args.rate,
        currency=args.currency,
        max_gap_seconds=args.max_gap,
        use_updatedps=not args.no_updatedps,
        settle_delay=args.settle_delay,
        once=args.once,
        stop_event=stop_event,
    )
    elapsed_min = (time.monotonic() - started_mono) / 60.0

    print("\n--- Run Summary ---")
    for cfg in devices:
        logger_obj = loggers[cfg.device_id]
        cost_part = (
            f" | Cost: {args.currency} {logger_obj.estimated_cost:.2f}"
            if logger_obj.estimated_cost is not None
            else ""
        )
        files_part = ", ".join(str(p) for p in logger_obj.written_files) or "none"
        print(
            f"{cfg.equipment}: {logger_obj.sample_count} samples in {elapsed_min:.1f} min | "
            f"Energy: {logger_obj.cumulative_kwh:.5f} kWh{cost_part} | CSV: {files_part}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
