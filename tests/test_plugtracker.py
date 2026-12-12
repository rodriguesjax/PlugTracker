"""Offline unit tests for PlugTracker telemetry logging and energy/cost analysis."""

from __future__ import annotations

import csv
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import analyze  # noqa: E402
import tracker  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))


class FakeOutletClient:
    """In-memory stand-in for tinytuya.OutletDevice."""

    def __init__(self, responses: list[dict[str, Any] | Exception]) -> None:
        self._responses = list(responses)
        self.updatedps_calls: list[list[int]] = []
        self.closed = False

    def updatedps(self, dp_ids: list[int]) -> None:
        self.updatedps_calls.append(list(dp_ids))

    def status(self) -> dict[str, Any]:
        if not self._responses:
            return {"dps": {"1": True, "18": 1000, "19": 2300, "20": 2300}}
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class ConfigAndParsingTests(unittest.TestCase):
    def test_load_devices_wizard_list_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "devices.json"
            cfg_path.write_text(
                json.dumps(
                    [
                        {
                            "name": "Wipro 16A Plug",
                            "id": "dev123",
                            "key": "secretkey1234567",
                            "ip": "192.168.1.50",
                            "version": "3.4",
                        },
                        {
                            "name": "Wipro 10A Plug",
                            "id": "dev456",
                            "key": "secretkey7654321",
                            "ip": "192.168.1.51",
                            "ver": "3.3",
                        },
                    ]
                ),
                encoding="utf-8",
            )

            all_devs = tracker.load_devices(cfg_path)
            self.assertEqual(len(all_devs), 2)
            self.assertEqual(all_devs[0].version, 3.4)
            self.assertEqual(all_devs[1].version, 3.3)

            filtered = tracker.load_devices(
                cfg_path, device_filter="wipro 16a plug", equipment_override="Gaming_PC"
            )
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0].device_id, "dev123")
            self.assertEqual(filtered[0].equipment, "Gaming_PC")

    def test_load_devices_dict_wrapper_and_missing_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "devices.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "devices": [
                            {
                                "name": "Office Plug",
                                "device_id": "abc",
                                "local_key": "xyz",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            devs = tracker.load_devices(cfg_path)
            self.assertEqual(devs[0].ip, "Auto")
            self.assertEqual(devs[0].device_id, "abc")

            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps([{"name": "Broken"}]), encoding="utf-8")
            with self.assertRaises(ValueError):
                tracker.load_devices(bad_path)

    def test_parse_dps_scaling_and_partial_packets(self) -> None:
        reading = tracker.parse_dps(
            {"1": True, "18": 1520, "19": 3485, "20": 2302, "26": 0},
            tracker.DEFAULT_DP_MAP,
        )
        self.assertEqual(reading.switch_state, "ON")
        self.assertEqual(reading.current_ma, 1520)
        self.assertEqual(reading.power_w, 348.5)
        self.assertEqual(reading.voltage_v, 230.2)
        self.assertEqual(reading.fault, "OK")
        self.assertAlmostEqual(reading.apparent_va or 0.0, 349.90, places=2)
        self.assertAlmostEqual(reading.power_factor or 0.0, 0.996, places=3)

        faulted = tracker.parse_dps(
            {"1": True, "18": 100, "19": 74, "20": 2371, "26": 5},
            tracker.DEFAULT_DP_MAP,
        )
        self.assertEqual(faulted.fault, "ov_cr|ov_pwr")

        partial = tracker.parse_dps({"1": False}, tracker.DEFAULT_DP_MAP)
        self.assertEqual(partial.switch_state, "OFF")
        self.assertIsNone(partial.power_w)
        self.assertIsNone(partial.current_ma)
        self.assertIsNone(partial.voltage_v)
        self.assertIsNone(partial.fault)
        self.assertIsNone(partial.apparent_va)
        self.assertIsNone(partial.power_factor)

    def test_poll_device_status_updatedps_and_errors(self) -> None:
        cfg = tracker.DeviceConfig(
            name="Plug",
            device_id="id1",
            local_key="key1",
            ip="192.168.1.50",
            version=3.3,
            equipment="Plug",
        )
        client = FakeOutletClient([{"dps": {"1": True, "19": 1000}}])
        slept: list[float] = []
        raw = tracker.poll_device_status(
            client, cfg, use_updatedps=True, settle_delay=0.5, wait_fn=slept.append
        )
        self.assertEqual(client.updatedps_calls, [[18, 19, 20]])
        self.assertEqual(slept, [0.5])
        self.assertEqual(raw["dps"]["19"], 1000)

        err_client = FakeOutletClient([{"Error": "Network Error: Unable to Connect", "Err": "901"}])
        with self.assertRaises(RuntimeError):
            tracker.poll_device_status(err_client, cfg, use_updatedps=False)

    def test_poll_device_status_drains_async_partial_packets(self) -> None:
        cfg = tracker.DeviceConfig(
            name="Plug",
            device_id="id1",
            local_key="key1",
            ip="192.168.1.50",
            version=3.3,
            equipment="AC_Night",
        )

        class PersistentQueueClient:
            def __init__(self) -> None:
                self.socket = object()
                self.connection_timeout = 5.0
                self.timeout_history: list[float] = []
                # Queued async frames from updatedps, followed by a racing partial
                # frame on status(), and the full DP_QUERY reply behind it.
                self._async_frames: list[dict[str, Any] | None] = [
                    {"dps": {"19": 8140}},
                    None,
                    {"dps": {"1": True, "18": 3598, "19": 8144, "20": 2324, "26": 0}},
                    None,
                ]
                self._status_frames: list[dict[str, Any]] = [
                    {"dps": {"18": 3595}},
                ]

            def updatedps(self, _dp_ids: list[int]) -> None:
                return None

            def set_socketTimeout(self, timeout_s: float) -> None:
                self.connection_timeout = timeout_s
                self.timeout_history.append(timeout_s)

            def receive(self) -> dict[str, Any] | None:
                return self._async_frames.pop(0) if self._async_frames else None

            def status(self) -> dict[str, Any]:
                return self._status_frames.pop(0)

        client = PersistentQueueClient()
        raw = tracker.poll_device_status(client, cfg, use_updatedps=True, settle_delay=0.0)
        self.assertEqual(
            raw["dps"],
            {"1": True, "18": 3598, "19": 8144, "20": 2324, "26": 0},
        )
        self.assertEqual(client.connection_timeout, 5.0)
        self.assertEqual(client.timeout_history, [0.05, 5.0, 0.25, 5.0])


class LoggerAndIntegrationTests(unittest.TestCase):
    def test_session_mode_1000w_for_one_hour_and_midnight_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            start_dt = datetime(2026, 12, 10, 23, 30, 0, tzinfo=IST)
            logger_obj = tracker.DeviceSessionLogger(
                equipment="Space Heater",
                log_dir=log_dir,
                mode="session",
                rate=8.5,
                start_time=start_dt,
                start_mono=0.0,
            )

            # 361 samples at 10s intervals => 3600s (1.0 hour) crossing midnight into Dec 11
            for step in range(361):
                elapsed = step * 10.0
                ts = start_dt + timedelta(seconds=elapsed)
                stats = logger_obj.record(
                    tracker.TelemetryReading(
                        timestamp=ts,
                        switch_state="ON",
                        power_w=1000.0,
                        current_ma=4350,
                        voltage_v=230.0,
                    ),
                    sample_mono=elapsed,
                )
            logger_obj.close()

            self.assertEqual(len(logger_obj.written_files), 1)
            csv_path = logger_obj.written_files[0]
            self.assertEqual(csv_path.name, "space_heater_2026-12-10_233000.csv")
            self.assertAlmostEqual(stats["cumulative_kwh"], 1.0, places=6)
            self.assertAlmostEqual(stats["cost"], 8.5, places=4)

            with csv_path.open("r", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 361)
            self.assertEqual(rows[-1]["Elapsed_s"], "3600.0")
            self.assertAlmostEqual(float(rows[-1]["Cumulative_kWh"]), 1.0, places=5)
            self.assertAlmostEqual(float(rows[-1]["Estimated_Cost"]), 8.5, places=3)

    def test_daily_mode_rotates_at_midnight_and_resumes_cumulative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            t1 = datetime(2026, 12, 10, 23, 59, 50, tzinfo=IST)
            t2 = datetime(2026, 12, 11, 0, 0, 0, tzinfo=IST)
            t3 = datetime(2026, 12, 11, 0, 0, 10, tzinfo=IST)

            logger_obj = tracker.DeviceSessionLogger(
                equipment="Fridge",
                log_dir=log_dir,
                mode="daily",
                start_time=t1,
                start_mono=0.0,
            )
            logger_obj.record(tracker.TelemetryReading(t1, "ON", 360.0, 1600, 230.0), 0.0)
            logger_obj.record(tracker.TelemetryReading(t2, "ON", 360.0, 1600, 230.0), 10.0)
            logger_obj.record(tracker.TelemetryReading(t3, "ON", 360.0, 1600, 230.0), 20.0)
            logger_obj.close()

            self.assertEqual(len(logger_obj.written_files), 2)
            self.assertEqual(logger_obj.written_files[0].name, "fridge_2026-12-10.csv")
            self.assertEqual(logger_obj.written_files[1].name, "fridge_2026-12-11.csv")

            # Re-open same day file with resume_existing=True and ensure cumulative continues
            resumed = tracker.DeviceSessionLogger(
                equipment="Fridge",
                log_dir=log_dir,
                mode="daily",
                start_time=t3 + timedelta(seconds=10),
                start_mono=100.0,
                resume_existing=True,
            )
            resumed.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=10), "ON", 360.0, 1600, 230.0),
                100.0,
            )
            stats = resumed.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=20), "ON", 360.0, 1600, 230.0),
                110.0,
            )
            resumed.close()
            self.assertAlmostEqual(stats["cumulative_kwh"], 0.003, places=6)

    def test_hourly_mode_rotates_each_hour_and_resumes_cumulative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            t1 = datetime(2026, 12, 10, 23, 59, 30, tzinfo=IST)
            t2 = datetime(2026, 12, 11, 0, 0, 0, tzinfo=IST)
            t3 = datetime(2026, 12, 11, 0, 0, 30, tzinfo=IST)

            logger_obj = tracker.DeviceSessionLogger(
                equipment="AC_Night",
                log_dir=log_dir,
                mode="hourly",
                start_time=t1,
                start_mono=0.0,
            )
            logger_obj.record(tracker.TelemetryReading(t1, "ON", 1200.0, 5200, 230.0), 0.0)
            logger_obj.record(tracker.TelemetryReading(t2, "ON", 1200.0, 5200, 230.0), 30.0)
            logger_obj.record(tracker.TelemetryReading(t3, "ON", 1200.0, 5200, 230.0), 60.0)
            logger_obj.close()

            self.assertEqual(len(logger_obj.written_files), 2)
            self.assertEqual(logger_obj.written_files[0].name, "ac_night_2026-12-10_23.csv")
            self.assertEqual(logger_obj.written_files[1].name, "ac_night_2026-12-11_00.csv")

            # By default, restarting in the same hour creates a new file with a seconds suffix
            new_run = tracker.DeviceSessionLogger(
                equipment="AC_Night",
                log_dir=log_dir,
                mode="hourly",
                start_time=t3 + timedelta(seconds=30),
                start_mono=100.0,
            )
            new_run.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=30), "ON", 1200.0, 5200, 230.0),
                100.0,
            )
            new_stats = new_run.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=60), "ON", 1200.0, 5200, 230.0),
                130.0,
            )
            new_run.close()
            self.assertEqual(new_run.written_files[0].name, "ac_night_2026-12-11_00_0100.csv")
            self.assertAlmostEqual(new_stats["cumulative_kwh"], 0.01, places=6)

            # With resume_existing=True, reopening continues from previous 20 Wh (0.020 kWh)
            resumed = tracker.DeviceSessionLogger(
                equipment="AC_Night",
                log_dir=log_dir,
                mode="hourly",
                start_time=t3 + timedelta(seconds=30),
                start_mono=100.0,
                resume_existing=True,
            )
            resumed.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=30), "ON", 1200.0, 5200, 230.0),
                100.0,
            )
            stats = resumed.record(
                tracker.TelemetryReading(t3 + timedelta(seconds=60), "ON", 1200.0, 5200, 230.0),
                130.0,
            )
            resumed.close()
            self.assertEqual(resumed.written_files[0].name, "ac_night_2026-12-11_00.csv")
            self.assertAlmostEqual(stats["cumulative_kwh"], 0.03, places=6)

    def test_clock_alignment_snaps_30s_boundaries_to_00_and_30(self) -> None:
        t_a = datetime(2026, 12, 10, 23, 48, 17, 400_000, tzinfo=IST)
        next_a = tracker.next_aligned_wall_time(t_a, 30.0)
        self.assertEqual(next_a, datetime(2026, 12, 10, 23, 48, 30, tzinfo=IST))

        next_b = tracker.next_aligned_wall_time(next_a, 30.0)
        self.assertEqual(next_b, datetime(2026, 12, 10, 23, 49, 0, tzinfo=IST))

        t_end = datetime(2026, 12, 10, 23, 59, 30, 100_000, tzinfo=IST)
        next_c = tracker.next_aligned_wall_time(t_end, 30.0)
        self.assertEqual(next_c, datetime(2026, 12, 11, 0, 0, 0, tzinfo=IST))

    def test_keep_system_awake_sets_and_restores_execution_state(self) -> None:
        calls: list[int] = []

        def fake_set_state(flags: int) -> int:
            calls.append(flags)
            return tracker.ES_CONTINUOUS

        with tracker.keep_system_awake(enabled=True, set_state_fn=fake_set_state) as active:
            self.assertTrue(active)
        self.assertEqual(
            calls,
            [tracker.ES_CONTINUOUS | tracker.ES_SYSTEM_REQUIRED, tracker.ES_CONTINUOUS],
        )

        disabled_calls: list[int] = []
        with tracker.keep_system_awake(enabled=False, set_state_fn=disabled_calls.append) as active:
            self.assertFalse(active)
        self.assertEqual(disabled_calls, [])

        if sys.platform == "win32":
            with tracker.keep_system_awake(enabled=True) as active:
                self.assertTrue(active)
            ac_status = tracker.get_windows_ac_online()
            self.assertIn(ac_status, (True, False, None))

    def test_keep_awake_manager_refreshes_across_polls_and_ac_transitions(self) -> None:
        state_calls: list[int] = []
        ac_sequence = [False, False, True]

        class FakePowerRequest:
            events: list[tuple[str, bool]] = []

            def acquire(self, display_required: bool = False) -> bool:
                FakePowerRequest.events.append(("acquire", display_required))
                return True

            def release(self) -> None:
                FakePowerRequest.events.append(("release", False))

        def fake_set_state(flags: int) -> int:
            state_calls.append(flags)
            return tracker.ES_CONTINUOUS

        with tracker.KeepAwakeManager(
            enabled=True,
            keep_display_on=False,
            set_state_fn=fake_set_state,
            power_request_factory=FakePowerRequest,
            ac_status_fn=lambda: ac_sequence.pop(0),
        ) as mgr:
            self.assertTrue(mgr.active)
            self.assertTrue(mgr.refresh(recreate_request=False))
            self.assertTrue(mgr.refresh(recreate_request=False))

        expected_flag = tracker.ES_CONTINUOUS | tracker.ES_SYSTEM_REQUIRED
        self.assertEqual(
            state_calls,
            [expected_flag, expected_flag, expected_flag, tracker.ES_CONTINUOUS],
        )
        # Acquired at startup, recreated on False -> True AC transition, released on exit
        self.assertEqual(
            FakePowerRequest.events,
            [
                ("acquire", False),
                ("release", False),
                ("acquire", False),
                ("release", False),
            ],
        )

    def test_run_tracker_refreshes_keep_awake_each_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = tracker.DeviceConfig(
                name="Plug",
                device_id="dev1",
                local_key="key1",
                ip="192.168.1.50",
                version=3.3,
                equipment="AC_Unit",
            )
            stop_event = threading.Event()
            state_calls: list[int] = []

            class StopAfterTwoPolls(FakeOutletClient):
                def __init__(self) -> None:
                    super().__init__(
                        [
                            {"dps": {"1": True, "18": 200, "19": 450, "20": 2300}},
                            {"dps": {"1": True, "18": 200, "19": 460, "20": 2300}},
                        ]
                    )
                    self._count = 0

                def status(self) -> dict[str, Any]:
                    self._count += 1
                    res = super().status()
                    if self._count >= 2:
                        stop_event.set()
                    return res

            mgr = tracker.KeepAwakeManager(
                enabled=True,
                keep_display_on=True,
                set_state_fn=lambda flags: (state_calls.append(flags), tracker.ES_CONTINUOUS)[1],
            )
            tracker.run_tracker(
                devices=[cfg],
                interval=0.01,
                log_dir=Path(tmp) / "logs",
                mode="session",
                use_updatedps=False,
                settle_delay=0.0,
                once=False,
                align_clock=False,
                stop_event=stop_event,
                client_factory=lambda _c: StopAfterTwoPolls(),
                keep_awake_manager=mgr,
            )
            expected_flag = (
                tracker.ES_CONTINUOUS | tracker.ES_SYSTEM_REQUIRED | tracker.ES_DISPLAY_REQUIRED
            )
            self.assertEqual(
                state_calls,
                [expected_flag, expected_flag, expected_flag, tracker.ES_CONTINUOUS],
            )

    def test_gap_guard_skips_oversized_outage_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            t1 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=IST)
            logger_obj = tracker.DeviceSessionLogger(
                equipment="TV",
                log_dir=log_dir,
                mode="session",
                start_time=t1,
                start_mono=0.0,
                max_gap_seconds=60.0,
            )
            logger_obj.record(tracker.TelemetryReading(t1, "ON", 500.0, 2200, 230.0), 0.0)
            # 1-hour sleep gap exceeds max_gap_seconds=60s -> should NOT add 500 Wh!
            stats = logger_obj.record(
                tracker.TelemetryReading(t1 + timedelta(hours=1), "ON", 500.0, 2200, 230.0),
                3600.0,
            )
            logger_obj.close()
            self.assertEqual(stats["interval_wh"], 0.0)
            self.assertEqual(stats["cumulative_kwh"], 0.0)

    def test_run_tracker_recovers_from_transient_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = tracker.DeviceConfig(
                name="Plug",
                device_id="dev1",
                local_key="key1",
                ip="192.168.1.50",
                version=3.3,
                equipment="Monitor",
            )
            stop_event = threading.Event()

            class StopAfterSuccessClient(FakeOutletClient):
                def status(self) -> dict[str, Any]:
                    res = super().status()
                    stop_event.set()
                    return res

            clients: list[FakeOutletClient] = [
                FakeOutletClient([RuntimeError("timeout")]),
                StopAfterSuccessClient([{"dps": {"1": True, "18": 200, "19": 450, "20": 2300}}]),
            ]

            def factory(_cfg: tracker.DeviceConfig) -> FakeOutletClient:
                return clients.pop(0)

            loggers = tracker.run_tracker(
                devices=[cfg],
                interval=0.01,
                log_dir=Path(tmp) / "logs",
                mode="session",
                use_updatedps=True,
                settle_delay=0.0,
                once=False,
                stop_event=stop_event,
                client_factory=factory,
            )
            self.assertEqual(loggers["dev1"].sample_count, 1)

            # Verify run_inspect handles success & error cleanly
            self.assertEqual(
                tracker.run_inspect(
                    [cfg],
                    use_updatedps=False,
                    settle_delay=0.0,
                    client_factory=lambda _c: FakeOutletClient(
                        [{"dps": {"1": True, "18": 200, "19": 450, "20": 2300}}]
                    ),
                ),
                0,
            )
            self.assertEqual(
                tracker.run_inspect(
                    [cfg],
                    use_updatedps=False,
                    settle_delay=0.0,
                    client_factory=lambda _c: FakeOutletClient([RuntimeError("boom")]),
                ),
                1,
            )


class AnalyzerTests(unittest.TestCase):
    def _write_sample_csv(
        self,
        path: Path,
        equipment: str,
        start_dt: datetime,
        power_w: float,
        duration_hours: float,
        interval_s: int = 10,
    ) -> None:
        steps = int((duration_hours * 3600) / interval_s)
        logger_obj = tracker.DeviceSessionLogger(
            equipment=equipment,
            log_dir=path.parent,
            mode="session",
            start_time=start_dt,
            start_mono=0.0,
        )
        # Override internal target path so test writes to deterministic path
        logger_obj._target_path = lambda _dt: path  # type: ignore[method-assign]
        for idx in range(steps + 1):
            elapsed = float(idx * interval_s)
            ts = start_dt + timedelta(seconds=elapsed)
            logger_obj.record(
                tracker.TelemetryReading(ts, "ON", power_w, 1000, 230.0),
                sample_mono=elapsed,
            )
        logger_obj.close()

    def test_compare_equipment_and_export_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            logs_dir.mkdir()
            pc_csv = logs_dir / "gaming_pc.csv"
            cooler_csv = logs_dir / "air_cooler.csv"

            # Gaming PC: 200 W for 9 hours => 1.800 kWh
            self._write_sample_csv(
                pc_csv,
                "Gaming_PC",
                datetime(2026, 12, 10, 9, 0, 0, tzinfo=IST),
                power_w=200.0,
                duration_hours=9.0,
            )
            # Air Cooler: 100 W for 4.5 hours => 0.450 kWh (normalized 9h => 0.900 kWh)
            self._write_sample_csv(
                cooler_csv,
                "Air_Cooler",
                datetime(2026, 12, 11, 9, 0, 0, tzinfo=IST),
                power_w=100.0,
                duration_hours=4.5,
            )

            export_csv = logs_dir / "comparison.csv"
            rc = analyze.main(
                [
                    str(logs_dir / "*.csv"),
                    "--rate",
                    "8.5",
                    "--currency",
                    "Rs",
                    "--hours",
                    "9",
                    "--export",
                    str(export_csv),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(export_csv.exists())

            with export_csv.open("r", encoding="utf-8") as handle:
                exported = list(csv.DictReader(handle))
            self.assertEqual(len(exported), 2)

            by_name = {row["Equipment"]: row for row in exported}
            self.assertAlmostEqual(float(by_name["Gaming_PC"]["Total_kWh"]), 1.8, places=4)
            self.assertAlmostEqual(float(by_name["Gaming_PC"]["Actual_Cost"]), 15.3, places=2)
            self.assertAlmostEqual(float(by_name["Air_Cooler"]["Total_kWh"]), 0.45, places=4)
            self.assertAlmostEqual(float(by_name["Air_Cooler"]["Actual_Cost"]), 3.825, places=3)
            self.assertAlmostEqual(
                float(by_name["Air_Cooler"]["Normalized_9h_kWh"]), 0.9, places=4
            )
            self.assertAlmostEqual(
                float(by_name["Air_Cooler"]["Normalized_9h_Cost"]), 7.65, places=2
            )
            self.assertAlmostEqual(
                float(by_name["Air_Cooler"]["Projected_30d_9h_Cost"]), 229.5, places=2
            )

            # Re-running analyze across logs/*.csv safely skips comparison.csv
            re_summaries = analyze.analyze_files(
                analyze.expand_input_paths([str(logs_dir)]),
                rate=8.5,
                window_hours=9.0,
            )
            self.assertEqual(len(re_summaries), 2)

    def test_analyze_time_window_filter_and_group_by_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            logs_dir.mkdir()
            run1 = logs_dir / "pc_day1.csv"
            run2 = logs_dir / "pc_day2.csv"

            # Day 1: 100 W for 2 hours; Day 2: 200 W for 1 hour
            self._write_sample_csv(
                run1,
                "Gaming_PC",
                datetime(2026, 12, 10, 9, 0, 0, tzinfo=IST),
                power_w=100.0,
                duration_hours=2.0,
            )
            self._write_sample_csv(
                run2,
                "Gaming_PC",
                datetime(2026, 12, 11, 9, 0, 0, tzinfo=IST),
                power_w=200.0,
                duration_hours=1.0,
            )

            # group_by="equipment" merges both runs without bridging the 22-hour gap
            merged = analyze.analyze_files(
                [run1, run2], rate=10.0, window_hours=9.0, group_by="equipment"
            )
            self.assertEqual(len(merged), 1)
            self.assertAlmostEqual(merged[0].monitored_hours, 3.0, places=4)
            self.assertAlmostEqual(merged[0].total_kwh, 0.4, places=4)
            self.assertEqual(merged[0].gap_count, 1)

            # group_by="file" keeps each file separate
            per_file = analyze.analyze_files(
                [run1, run2], rate=10.0, window_hours=9.0, group_by="file"
            )
            self.assertEqual(len(per_file), 2)

            # --start / --end filter selects only first 1 hour of Day 1
            windowed = analyze.analyze_files(
                [run1, run2],
                rate=10.0,
                window_hours=9.0,
                start_bound=datetime(2026, 12, 10, 9, 0, 0),
                end_bound=datetime(2026, 12, 10, 10, 0, 0),
            )
            self.assertEqual(len(windowed), 1)
            self.assertAlmostEqual(windowed[0].monitored_hours, 1.0, places=4)
            self.assertAlmostEqual(windowed[0].total_kwh, 0.1, places=4)

    def test_cli_parsers_accept_expected_flags(self) -> None:
        defaults = tracker.build_arg_parser().parse_args([])
        self.assertEqual(defaults.interval, 30.0)
        self.assertEqual(defaults.mode, "hourly")
        self.assertFalse(defaults.allow_sleep)
        self.assertFalse(defaults.keep_display_on)

        t_args = tracker.build_arg_parser().parse_args(
            ["--equipment", "AC", "--interval", "10", "--hours", "9", "--rate", "8.5", "--keep-display-on"]
        )
        self.assertEqual(t_args.equipment, "AC")
        self.assertEqual(t_args.interval, 10.0)
        self.assertEqual(t_args.hours, 9.0)
        self.assertEqual(t_args.rate, 8.5)
        self.assertTrue(t_args.keep_display_on)

        a_args = analyze.build_arg_parser().parse_args(
            ["logs/*.csv", "--rate", "8.5", "--currency", "INR", "--hours", "9"]
        )
        self.assertEqual(a_args.rate, 8.5)
        self.assertEqual(a_args.currency, "INR")
        self.assertEqual(a_args.hours, 9.0)


if __name__ == "__main__":
    unittest.main()
