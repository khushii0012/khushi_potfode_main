Full Name: Parth Suryawanshi
Email: 1272250697@mitwpu.edu.in
Video: [UNLISTED YOUTUBE OR DRIVE LINK]
Run: python src/data_checker.py "ridgeline_data_pack (2)"

# Ridgeline Weather Network — Data Quality Checker

Automated quality checker for a volunteer-run network of automatic weather stations. Given a data pack with the same layout as the Ridgeline assignment pack, it reads station metadata, 10-minute logger CSVs, hourly NMEA GPS logs, and the maintenance notebook, then writes an evidence-backed `flags.csv` without modifying any source files.

## Repository structure

```
.
├── README.md
├── DECISIONS.md
├── report.html
├── flags.csv
├── requirements.txt
├── .gitignore
├── src/
│   ├── __init__.py
│   └── data_checker.py
├── tests/
│   ├── test_data_checker.py
│   └── fixtures/
└── ai_logs/
    └── README.md
```

The original data pack (`ridgeline_data_pack (2)/`) is **not** committed. Place it beside this repository (or pass its path) when you run the checker.

## Installation

Requires Python 3.10+.

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Dependencies

- **Runtime:** Python standard library only (csv, argparse, logging, math, statistics, datetime, pathlib, re).
- **Tests:** `pytest>=8.0.0` (listed in `requirements.txt`).

## How to run the checker

From the repository root:

```bash
python src/data_checker.py "ridgeline_data_pack (2)"
```

`flags.csv` is written to the **current working directory**.

Optional verbose logging:

```bash
python src/data_checker.py "ridgeline_data_pack (2)" -v
```

## What the checker validates

| Check | What it looks for |
|---|---|
| Discovery & metadata | Finds `data/S*.csv`, reads `stations.csv`, interval from metadata (default 10 min) |
| Missing intervals | Gaps longer than one logging step |
| Duplicate timestamps | Identical repeats (`correct`) vs conflicting values (`exclude`) |
| Empty files | Station CSV with no usable rows |
| Physical ranges | Impossible values (e.g. RH &gt; 100%, temp outside −50…50 °C) |
| Flatlines | Long stuck values while peer stations still vary |
| Spikes | Abrupt single-step jumps not shared by peers |
| Pressure step offsets | Abrupt lasting pressure jumps; optional maintenance match → `correct` |
| Wind scaling shift | Persistent ratio drop vs peers after sensor swap → `exclude` if uncalibrated |
| Clogged rain gauge | Dry while peers rain, then dump at cleanout |
| Daytime radiative bias | Daytime-only warm bias after shield/post change |
| Genuine extremes | Alpine cold / high wind kept when peers and shape support them |
| GPS / clock | Invalid or distant GPS; persistent logger↔GPS time offset |
| Maintenance cross-ref | Notes from `maintenance_log.md` cited in flag notes when dates/keywords align |

## `flags.csv` columns

Exact order:

`station_id`, `channel`, `start_utc`, `end_utc`, `issue`, `action`, `note`

| Action | Meaning |
|---|---|
| `exclude` | Data are unreliable for analysis |
| `correct` | A defensible reconstruction exists (method stated in `note`) |
| `keep` | Unusual but evidence supports a genuine reading / metadata warning |

Timestamps are UTC as `YYYY-MM-DD HH:MM`. Continuous problems are grouped into intervals rather than one row per sample.

## How to run tests

```bash
source .venv/bin/activate
pytest tests/ -v
```

Tests cover missing/empty inputs, duplicates, gaps, invalid ranges, flatlines, spikes, NMEA parsing, GPS mismatches, maintenance matching, flag format, all three actions, unseen station IDs, repeatability, and a smoke run against the real pack when present.

## Report and decisions

- `report.html` — two-page A4 network health summary for a non-technical coordinator.
- `DECISIONS.md` — answers for the assignment decision questions (complete personal placeholders yourself).

## Limitations / incomplete items

- Personal header fields in this README (name, email, video) must be filled by the submitter.
- `DECISIONS.md` AI-mistake quotes and the manual S04 solar-noon calculation must be completed by hand.
- Full unedited AI chat exports belong in `ai_logs/` (see that folder’s README).
- Pressure / wind corrections are documented in flags; the checker does **not** rewrite source CSVs.
- Peer comparisons assume a small regional network; thresholds are documented in `src/data_checker.py` and may need retuning for other climates.
- Git remote / GitHub push is left to the submitter.
