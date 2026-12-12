# PlugTracker

Local Python telemetry and electricity-cost analysis utility for Tuya-compatible smart plugs (such as **Wipro 10A / 16A Wi-Fi Smart Plugs**) using [`tinytuya`](https://github.com/jasonacox/tinytuya).

PlugTracker polls your smart plug every **10 seconds** over your local 2.4 GHz Wi-Fi network (no continuous cloud dependency), logs `Power_W`, `Current_mA`, `Voltage_V`, and integrated `Wh`/`kWh` to CSV files, and compares different appliances over standardized windows (e.g., **9-hour runs**) to calculate total energy usage and electricity cost.

---

## Features

* **10-Second Local Telemetry:** Drift-compensated polling loop (`tracker.py`) with persistent local sockets and automatic reconnects if Wi-Fi drops briefly.
* **Equipment-Tagged Comparison Runs:** Label each test (`--equipment "Gaming_PC"`, `--equipment "Air_Cooler"`) and auto-stop after a fixed duration (`--hours 9`). Includes `Elapsed_s` (`0, 10, 20, ...`) so runs recorded on different days align on the same X-axis chart in Excel or Google Sheets.
* **Accurate Energy Integration:** Uses trapezoidal integration over actual sample timestamps (`Interval_Wh` and `Cumulative_kWh`) rather than relying on coarse plug internal counters.
* **Cost & Comparison Calculator (`analyze.py`):** Computes min/avg/peak `Power_W`, total `kWh` (electricity units), actual cost, normalized cost per 9h window, cost/hour, and 30-day projected cost across one or more equipment logs.
* **Git-Safe Secrets Separation:** Keeps `devices.json`, `tinytuya.json`, raw cloud dumps, and `logs/` out of version control.

---

## Repository Layout

```text
PlugTracker/
├── .gitignore
├── plan.md
├── README.md
├── requirements.txt
├── devices.example.json
├── tracker.py
├── analyze.py
└── logs/                  # Ignored by Git; stores telemetry & summary CSVs
```

---

## 1. Setup

### Prerequisites
* Python **3.10+**
* Smart plug paired in the Wipro Next Smart Home / Smart Life app on a **2.4 GHz Wi-Fi** network
* *(Recommended)* Router **DHCP reservation** so your smart plug keeps a fixed local IP address

### Install Dependencies
```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Configure `devices.json` (One-Time Local Key Extraction)
Option A — **Automatic via TinyTuya Wizard (recommended):**
```bash
python -m tinytuya wizard
```
Follow the wizard prompts with your Tuya IoT Platform project credentials once. It generates `devices.json` (plus `tinytuya.json` / `tuya-raw.json`, all ignored by Git).

Option B — **Manual:**
Copy `devices.example.json` to `devices.json` and fill in your plug's `id`, 16-character `key` (LocalKey), local `ip`, and protocol `version` (`3.3`, `3.4`, or `3.5`).

---

## 2. Verify Data Points (`--inspect`)

Before starting a 9-hour test, confirm your plug's protocol version and Data Point (DP) mapping:

```bash
python tracker.py --inspect
```

Standard Wipro 10A/16A smart plugs typically map:
* DP `1` -> `Switch_State` (`ON` / `OFF`)
* DP `18` -> `Current_mA`
* DP `19` -> `Power_W` (raw `0.1 W` ÷ `10.0`)
* DP `20` -> `Voltage_V` (raw `0.1 V` ÷ `10.0`)
* DP `26` -> `Fault` (`OK` or bitmask flags such as `ov_cr`, `ov_vol`, `ov_pwr`)

If your firmware uses different DP IDs or scales, override them inside the device's `dp_map` block in `devices.json` (see `devices.example.json`).

---

## 3. Recording Equipment Telemetry (`tracker.py`)

### Example: Compare Two Appliances Over 9 Hours Each

Run **Appliance 1** (e.g., Gaming PC) for 9 hours at 30-second clock-aligned intervals (`:00` and `:30`) with your electricity tariff (e.g., ₹8.50/kWh):
```bash
python tracker.py --equipment "Gaming_PC" --hours 9 --rate 8.5 --currency Rs
```

Later, plug **Appliance 2** (e.g., Air Cooler) into the same smart plug and record its 9-hour run:
```bash
python tracker.py --equipment "Air_Cooler" --hours 9 --rate 8.5 --currency Rs
```

By default (`--mode hourly`), each hour is saved in a separate CSV file under `logs/`, such as:
* `logs/gaming_pc_2026-12-10_18.csv`
* `logs/gaming_pc_2026-12-10_19.csv`

### Other Useful Modes
* **Overnight fixed-speed AC run (30s aligned `:00`/`:30` default interval, hourly CSVs, 9 hours):**
  ```bash
  python tracker.py --equipment "AC_Night" --hours 9 --rate 8.5 --currency Rs
  ```
  Writes one CSV per hour (`logs/ac_night_YYYY-MM-DD_HH.csv`). If a file with the same name already exists, a new file with a seconds suffix is created automatically (e.g., `ac_night_YYYY-MM-DD_HH_MMSS.csv`); pass `--resume` to append instead.
* **Single reading test:** `python tracker.py --once`
* **Single contiguous session file (`--mode session`):** `python tracker.py --mode session --equipment "Gaming_PC" --hours 9`
* **24/7 daily-rotating mode (`--mode daily`):** `python tracker.py --mode daily` (rotates `logs/<plug>_YYYY-MM-DD.csv` at midnight)
* **Specific plug from multi-plug `devices.json`:** `python tracker.py --device "Wipro 16A Plug" --equipment "Monitor"`
* **Windows keep-awake:** Continuous runs automatically keep Windows awake (`SetThreadExecutionState` + `PowerCreateRequest`, refreshed on every poll and after sleep/AC transitions) while plugged into AC power, allowing the display to turn off (pass `--keep-display-on` to also keep the screen awake, or `--allow-sleep` to disable). On battery power, Windows Modern Standby enforces a ~5-minute limit and warns accordingly.

### CSV Output Columns
| Column | Description |
| :--- | :--- |
| `Timestamp` | Local ISO-8601 timestamp |
| `Elapsed_s` | Seconds elapsed since test start (`0.0`, `30.0`, …) for easy curve overlay |
| `Equipment` | Appliance label (`--equipment` or plug name) |
| `Switch_State` | `ON` / `OFF` |
| `Power_W` | Instantaneous active power in Watts |
| `Current_mA` | Current in milliamps |
| `Voltage_V` | Line voltage in Volts |
| `Apparent_VA` | Apparent power (`Voltage_V * Current_mA / 1000`) |
| `Power_Factor` | Computed power factor (`Power_W / Apparent_VA`) |
| `Fault` | Decoded `DP 26` protection status (`OK` or active fault flags) |
| `Interval_Wh` | Trapezoidal Watt-hours consumed since the previous reading |
| `Cumulative_kWh` | Running energy total in kilowatt-hours (1 kWh = 1 electricity unit) |
| `Estimated_Cost` | *(Present if `--rate` is passed)* Running cost (`Cumulative_kWh * rate`) |

---

## 4. Comparing Energy & Calculating Cost (`analyze.py`)

Compare all recorded equipment logs at a given electricity rate (e.g., ₹8.50/kWh):

```bash
python analyze.py logs/*.csv --rate 8.5 --currency Rs --hours 9
```

To save the comparison table as a CSV report:
```bash
python analyze.py logs/*.csv --rate 8.5 --currency Rs --hours 9 --export logs/comparison.csv
```

Example terminal output:
```text
Equipment  | Hours | Samples |  ON% | Min_W | Avg_W | Peak_W | Total_kWh | Cost(Rs) | 9h_kWh | 9h_Cost | 30d(9h)
-----------+-------+---------+------+-------+-------+--------+-----------+----------+--------+---------+--------
Gaming_PC  |  9.00 |    3241 | 100% |  68.4 | 210.5 |  385.0 |    1.8945 |    16.10 | 1.8945 |   16.10 |  483.10
Air_Cooler |  9.00 |    3241 | 100% |  95.0 | 132.2 |  165.0 |    1.1898 |    10.11 | 1.1898 |   10.11 |  303.40
-----------+-------+---------+------+-------+-------+--------+-----------+----------+--------+---------+--------
Tariff: Rs 8.50/kWh | Combined Energy: 3.0843 kWh | Combined Cost: Rs 26.22
```

### Useful `analyze.py` Options
* `--group-by file`: Compare individual test sessions separately instead of merging logs with the same `Equipment` label.
* `--start` / `--end`: Filter to a specific ISO time window (e.g., `--start 2026-12-10T09:00:00 --end 2026-12-10T18:00:00`).

---

## 5. Troubleshooting

* **`Err 914` or decode/decrypt errors:** Check that `"version"` in `devices.json` (`3.3`, `3.4`, or `3.5`) matches your plug's firmware and that `"key"` matches the current LocalKey (re-pairing a plug regenerates its LocalKey; re-run `python -m tinytuya wizard`).
* **`Power_W` reads `0.0` even when a load is connected:** Keep `updatedps` enabled (default). If `updatedps()` causes timeouts on a specific firmware, try `python tracker.py --inspect --no-updatedps`.
* **Connection timeouts / unreachable plug:** Confirm the computer and plug are on the same 2.4 GHz subnet (disable Wi-Fi AP/client isolation on your router) and that the plug's IP hasn't changed via DHCP.
