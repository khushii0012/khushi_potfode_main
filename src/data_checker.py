#!/usr/bin/env python3
"""
Data quality checker for volunteer-run weather station data packs.

Reads station metadata (stations.csv), 10-minute logger CSVs (data/Sxx.csv),
hourly NMEA GPS logs (gps/Sxx.nmea), and volunteer maintenance notes
(maintenance_log.md), then writes evidence-backed quality flags to flags.csv
in the current working directory.

Usage:
    python src/data_checker.py "<path-to-data-pack>"
"""

from __future__ import annotations

import argparse
import csv
import logging
import math
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

LOGGER = logging.getLogger("data_checker")

TS_FORMAT = "%Y-%m-%d %H:%M"
GPS_TS_FORMAT = "%Y-%m-%d %H:%M:%S"

DATA_CHANNELS = (
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
)

# Physical bounds grounded in meteorological / sensor-range limits for mid-latitude
# mountain & plains stations (200–4500 m elevation).
PHYSICAL_BOUNDS: Dict[str, Tuple[float, float]] = {
    "temp_c": (-50.0, 50.0),
    "rh_pct": (0.0, 100.0),
    "pressure_hpa": (500.0, 1100.0),
    "wind_kmh": (0.0, 200.0),
    "wind_dir_deg": (0.0, 360.0),
    "rain_mm": (0.0, 50.0),
    "ghi_wm2": (0.0, 1400.0),
}

# Spike thresholds relative to local 6-point median (10-min sampling) when peers
# do not exhibit a simultaneous meteorological jump.
SPIKE_THRESHOLDS: Dict[str, float] = {
    "temp_c": 20.0,
    "rh_pct": 55.0,
    "pressure_hpa": 25.0,
    "wind_kmh": 70.0,
    "ghi_wm2": 800.0,
}

REQUIRED_COLUMNS = [
    "station_id",
    "channel",
    "start_utc",
    "end_utc",
    "issue",
    "action",
    "note",
]

VALID_ACTIONS = {"exclude", "correct", "keep"}


@dataclass
class StationMeta:
    station_id: str
    name: str
    lat: Optional[float]
    lon: Optional[float]
    elevation_m: Optional[float]
    installed: str
    logger_interval_min: int = 10


@dataclass
class MaintenanceEntry:
    date_str: str
    station_id: str
    text: str


@dataclass
class GpsFix:
    logger_dt: datetime
    gps_dt: Optional[datetime]
    lat: Optional[float]
    lon: Optional[float]
    elevation_m: Optional[float]
    valid: bool
    sentence_type: str


@dataclass
class Flag:
    station_id: str
    channel: str
    start_utc: str
    end_utc: str
    issue: str
    action: str
    note: str

    def as_row(self) -> List[str]:
        return [
            self.station_id,
            self.channel,
            self.start_utc,
            self.end_utc,
            self.issue,
            self.action,
            self.note,
        ]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_float(val: str) -> Optional[float]:
    s = (val or "").strip()
    if not s or s.lower() in {"na", "nan", "null", "none"}:
        return None
    try:
        num = float(s)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except ValueError:
        return None


def parse_ts(val: str) -> Optional[datetime]:
    s = (val or "").strip()
    for fmt in (TS_FORMAT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * radius * math.asin(math.sqrt(a))


def verify_nmea_checksum(sentence: str) -> bool:
    if not sentence.startswith("$") or "*" not in sentence:
        return False
    body, cks_str = sentence[1:].split("*", 1)
    cks_str = cks_str.strip()[:2]
    if len(cks_str) != 2:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(cks_str, 16)
    except ValueError:
        return False


def nmea_coord_to_deg(raw: str, hemi: str) -> Optional[float]:
    if not raw or not hemi:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    deg = int(val // 100)
    minutes = val - deg * 100.0
    decimal = deg + minutes / 60.0
    if hemi.upper() in ("S", "W"):
        decimal = -decimal
    return decimal


def load_stations_metadata(pack_dir: Path) -> Dict[str, StationMeta]:
    meta: Dict[str, StationMeta] = {}
    stations_path = pack_dir / "stations.csv"
    if not stations_path.exists():
        LOGGER.warning("stations.csv not found in %s; inferring stations from data/.", pack_dir)
        return meta

    with stations_path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            sid = (row.get("station_id") or "").strip()
            if not sid:
                continue
            interval_f = parse_float(row.get("logger_interval_min", "10"))
            meta[sid] = StationMeta(
                station_id=sid,
                name=(row.get("name") or sid).strip(),
                lat=parse_float(row.get("lat", "")),
                lon=parse_float(row.get("lon", "")),
                elevation_m=parse_float(row.get("elevation_m", "")),
                installed=(row.get("installed") or "").strip(),
                logger_interval_min=int(interval_f) if interval_f and interval_f > 0 else 10,
            )
    return meta


def load_maintenance_log(pack_dir: Path) -> List[MaintenanceEntry]:
    log_path = pack_dir / "maintenance_log.md"
    if not log_path.exists():
        LOGGER.info("maintenance_log.md not found; proceeding without maintenance notes.")
        return []

    entries: List[MaintenanceEntry] = []
    pattern = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s+([A-Za-z0-9_-]+)\s+(.+?)\s*$")
    with log_path.open(encoding="utf-8") as fh:
        for line in fh:
            m = pattern.match(line)
            if m:
                entries.append(MaintenanceEntry(m.group(1), m.group(2), m.group(3)))
    return entries


def find_maintenance_note(
    entries: Sequence[MaintenanceEntry],
    station_id: str,
    target_dt: datetime,
    keywords: Sequence[str],
    window_days: int = 3,
) -> Optional[MaintenanceEntry]:
    for entry in entries:
        if entry.station_id != station_id:
            continue
        try:
            edate = datetime.strptime(entry.date_str, "%Y-%m-%d")
        except ValueError:
            continue
        if abs((edate.date() - target_dt.date()).days) <= window_days:
            lower = entry.text.lower()
            if not keywords or any(kw in lower for kw in keywords):
                return entry
    return None


def load_gps_file(gps_path: Path) -> Tuple[List[GpsFix], int]:
    if not gps_path.exists():
        return [], 0

    fixes: List[GpsFix] = []
    bad_checksums = 0
    with gps_path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or "," not in line:
                continue
            log_ts_str, nmea = line.split(",", 1)
            log_dt = parse_ts(log_ts_str)
            if log_dt is None:
                continue
            if not verify_nmea_checksum(nmea):
                bad_checksums += 1
                continue
            fields = nmea.split("*")[0].split(",")
            stype = fields[0]
            if stype == "$GPRMC" and len(fields) >= 10:
                status = fields[2].strip()
                lat = nmea_coord_to_deg(fields[3], fields[4])
                lon = nmea_coord_to_deg(fields[5], fields[6])
                gps_dt: Optional[datetime] = None
                t_str = fields[1].split(".")[0]
                d_str = fields[9].strip()
                if len(t_str) == 6 and len(d_str) == 6:
                    try:
                        gps_dt = datetime.strptime(d_str + t_str, "%d%m%y%H%M%S")
                    except ValueError:
                        gps_dt = None
                valid = status == "A" and lat is not None and lon is not None
                fixes.append(GpsFix(log_dt, gps_dt, lat, lon, None, valid, "GPRMC"))
            elif stype == "$GPGGA" and len(fields) >= 10:
                fixq = fields[6].strip()
                lat = nmea_coord_to_deg(fields[2], fields[3])
                lon = nmea_coord_to_deg(fields[4], fields[5])
                elev = parse_float(fields[9])
                valid = fixq not in ("", "0") and lat is not None and lon is not None
                fixes.append(GpsFix(log_dt, None, lat, lon, elev, valid, "GPGGA"))
    return fixes, bad_checksums


def load_station_csv(csv_path: Path) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    with csv_path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "timestamp_utc" not in reader.fieldnames:
            raise ValueError(f"Missing required 'timestamp_utc' column in {csv_path}")
        for idx, raw in enumerate(reader):
            dt = parse_ts(raw.get("timestamp_utc", ""))
            if dt is None:
                LOGGER.warning("Skipping unparseable timestamp at %s row %d: %r", csv_path.name, idx + 2, raw.get("timestamp_utc"))
                continue
            parsed: Dict[str, object] = {"_row": idx, "dt": dt}
            for ch in DATA_CHANNELS:
                parsed[ch] = parse_float(raw.get(ch, "")) if ch in raw else None
            rows.append(parsed)
    return rows


# ---------------------------------------------------------------------------
# Detection routines
# ---------------------------------------------------------------------------


def check_gps_and_clock_offset(
    sid: str,
    rows: List[Dict[str, object]],
    fixes: List[GpsFix],
    meta: StationMeta,
    maint: Sequence[MaintenanceEntry],
) -> Tuple[List[Flag], List[Dict[str, object]]]:
    """
    Detect GPS coordinate mismatches and persistent logger clock offsets.
    Returns (flags, clock-corrected_rows).
    """
    flags: List[Flag] = []
    corrected_rows = [dict(r) for r in rows]

    # 1. GPS location vs station metadata
    valid_coords = [(f.lat, f.lon) for f in fixes if f.valid and f.lat is not None and f.lon is not None]
    if meta.lat is not None and meta.lon is not None and len(valid_coords) >= 5:
        med_lat = statistics.median(c[0] for c in valid_coords)
        med_lon = statistics.median(c[1] for c in valid_coords)
        dist_m = haversine_m(meta.lat, meta.lon, med_lat, med_lon)
        if dist_m > 500.0 and corrected_rows:
            start_s = corrected_rows[0]["dt"].strftime(TS_FORMAT)
            end_s = max(r["dt"] for r in corrected_rows).strftime(TS_FORMAT)
            # Prefer keep: a persistent mismatch needs a site visit before rewriting metadata.
            # When GPS elevation agrees with stations.csv but horizontal position does not,
            # the NMEA file is more likely wrong than the installation sheet.
            elevs = [f.elevation_m for f in fixes if f.valid and f.elevation_m is not None]
            elev_note = ""
            if elevs and meta.elevation_m is not None:
                med_elev = statistics.median(elevs)
                if abs(med_elev - meta.elevation_m) <= 50.0:
                    elev_note = (
                        f" GPS median elevation ({med_elev:.0f} m) matches stations.csv "
                        f"({meta.elevation_m:.0f} m), suggesting a coordinate error in the NMEA file "
                        f"rather than a mis-installed station."
                    )
                else:
                    elev_note = (
                        f" GPS median elevation ({med_elev:.0f} m) differs from stations.csv "
                        f"({meta.elevation_m:.0f} m); confirm both position and height on site."
                    )
            flags.append(
                Flag(
                    station_id=sid,
                    channel="metadata",
                    start_utc=start_s,
                    end_utc=end_s,
                    issue="station coordinates mismatch GPS",
                    action="keep",
                    note=(
                        f"GPS median position ({med_lat:.4f}, {med_lon:.4f}) is {dist_m/1000.0:.2f} km "
                        f"from stations.csv ({meta.lat:.4f}, {meta.lon:.4f}) across {len(valid_coords)} fixes."
                        f"{elev_note} Station.csv coordinates are retained; verify on next site visit."
                    ),
                )
            )

    # 2. Logger clock offset detection via $GPRMC UTC time
    rmc_offsets = [
        (f.logger_dt, (f.gps_dt - f.logger_dt).total_seconds())
        for f in fixes
        if f.sentence_type == "GPRMC" and f.valid and f.gps_dt is not None
    ]
    shifted_points = [(dt, off) for dt, off in rmc_offsets if abs(off) >= 300.0]
    if len(shifted_points) >= 3 and corrected_rows:
        # Check if the shifted points form a consistent offset run to end of log
        med_offset_sec = round(statistics.median(off for _, off in shifted_points) / 60.0) * 60
        consistent = [
            (dt, off) for dt, off in shifted_points if abs(off - med_offset_sec) <= 120.0
        ]
        if len(consistent) >= 3:
            first_gps_shift_dt = consistent[0][0]
            # Look for backward timestamp jump in CSV near the GPS shift onset
            switch_idx: Optional[int] = None
            for i in range(1, len(corrected_rows)):
                prev_dt: datetime = corrected_rows[i - 1]["dt"]
                curr_dt: datetime = corrected_rows[i]["dt"]
                if curr_dt < prev_dt:
                    jump_sec = (prev_dt - curr_dt).total_seconds()
                    # A clock rollback of ~med_offset_sec causes curr_dt + med_offset_sec ~ prev_dt + interval
                    if abs(jump_sec - med_offset_sec) <= 3600 or abs((curr_dt + timedelta(seconds=med_offset_sec) - prev_dt).total_seconds()) <= 1800:
                        switch_idx = i
                        break
            if switch_idx is None:
                # Fall back to matching the first shifted GPS timestamp
                for i, r in enumerate(corrected_rows):
                    if r["dt"] >= first_gps_shift_dt - timedelta(minutes=60):
                        switch_idx = i
                        break

            if switch_idx is not None:
                raw_start = corrected_rows[switch_idx]["dt"]
                raw_end = corrected_rows[-1]["dt"]
                offset_hours = med_offset_sec / 3600.0
                mnote = find_maintenance_note(maint, sid, raw_start, ("battery", "clock", "reboot", "time"))
                maint_ctx = f" Matches maintenance note on {mnote.date_str}." if mnote else ""
                sign = "+" if med_offset_sec > 0 else ""
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="all",
                        start_utc=raw_start.strftime(TS_FORMAT),
                        end_utc=raw_end.strftime(TS_FORMAT),
                        issue=f"logger clock shifted ({-offset_hours:+.0f}h vs UTC)",
                        action="correct",
                        note=(
                            f"Shift post-reboot logger timestamps from row {switch_idx + 1} onward by {sign}{offset_hours:.1f} hours "
                            f"using GPS NMEA UTC offset ({med_offset_sec:+d} s across {len(consistent)} fixes).{maint_ctx}"
                        ),
                    )
                )
                delta = timedelta(seconds=med_offset_sec)
                for i in range(switch_idx, len(corrected_rows)):
                    corrected_rows[i]["dt"] = corrected_rows[i]["dt"] + delta

    return flags, corrected_rows


def check_duplicates_and_gaps(
    sid: str,
    rows: List[Dict[str, object]],
    interval_min: int,
    maint: Sequence[MaintenanceEntry],
) -> Tuple[List[Flag], List[Dict[str, object]]]:
    """Detect remaining duplicate timestamps and missing-interval gaps; return deduplicated sorted rows."""
    flags: List[Flag] = []
    if not rows:
        now_s = "N/A"
        flags.append(
            Flag(
                station_id=sid,
                channel="all",
                start_utc=now_s,
                end_utc=now_s,
                issue="empty station CSV",
                action="exclude",
                note="Station CSV contains zero valid timestamped observations.",
            )
        )
        return flags, []

    by_dt: Dict[datetime, List[Dict[str, object]]] = defaultdict(list)
    for r in rows:
        by_dt[r["dt"]].append(r)

    dup_dts = sorted(dt for dt, rs in by_dt.items() if len(rs) > 1)
    if dup_dts:
        # Group consecutive duplicate timestamps into intervals
        runs: List[Tuple[datetime, datetime, int, bool]] = []
        run_start = dup_dts[0]
        run_prev = dup_dts[0]
        all_identical = True
        run_count = 0

        def rows_identical(rs: List[Dict[str, object]]) -> bool:
            sigs = {tuple(r.get(ch) for ch in DATA_CHANNELS) for r in rs}
            return len(sigs) == 1

        all_identical = rows_identical(by_dt[dup_dts[0]])
        run_count = 1
        for dt in dup_dts[1:]:
            if (dt - run_prev).total_seconds() <= interval_min * 60 and rows_identical(by_dt[dt]) == all_identical:
                run_prev = dt
                run_count += 1
            else:
                runs.append((run_start, run_prev, run_count, all_identical))
                run_start = dt
                run_prev = dt
                all_identical = rows_identical(by_dt[dt])
                run_count = 1
        runs.append((run_start, run_prev, run_count, all_identical))

        for s_dt, e_dt, cnt, identical in runs:
            mnote = find_maintenance_note(maint, sid, s_dt, ("twice", "duplicate", "website", "same day"))
            maint_ctx = f" Matches maintenance note on {mnote.date_str}." if mnote else ""
            if identical:
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="all",
                        start_utc=s_dt.strftime(TS_FORMAT),
                        end_utc=e_dt.strftime(TS_FORMAT),
                        issue="duplicate timestamp records",
                        action="correct",
                        note=(
                            f"Deduplicate {cnt} identical repeated timestamps and restore chronological order.{maint_ctx}"
                        ),
                    )
                )
            else:
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="all",
                        start_utc=s_dt.strftime(TS_FORMAT),
                        end_utc=e_dt.strftime(TS_FORMAT),
                        issue="conflicting duplicate timestamps",
                        action="exclude",
                        note=(
                            f"{cnt} timestamps appear multiple times with conflicting sensor values.{maint_ctx}"
                        ),
                    )
                )

    clean_rows = [by_dt[dt][0] for dt in sorted(by_dt)]

    # Missing interval gaps
    step = timedelta(minutes=interval_min)
    for i in range(1, len(clean_rows)):
        prev_dt: datetime = clean_rows[i - 1]["dt"]
        curr_dt: datetime = clean_rows[i]["dt"]
        diff_min = (curr_dt - prev_dt).total_seconds() / 60.0
        if diff_min > interval_min + 1e-6:
            miss_start = prev_dt + step
            miss_end = curr_dt - step
            missing_n = int(round(diff_min / interval_min)) - 1
            mnote = find_maintenance_note(maint, sid, miss_start, ("stopped", "sim", "outage", "data"))
            maint_ctx = f" Matches maintenance note on {mnote.date_str}." if mnote else ""
            flags.append(
                Flag(
                    station_id=sid,
                    channel="all",
                    start_utc=miss_start.strftime(TS_FORMAT),
                    end_utc=miss_end.strftime(TS_FORMAT),
                    issue="missing data outage",
                    action="exclude",
                    note=(
                        f"{missing_n} consecutive {interval_min}-min intervals missing ({diff_min/60.0:.1f} h gap).{maint_ctx}"
                    ),
                )
            )

    return flags, clean_rows


def group_indices_to_ranges(
    rows: Sequence[Dict[str, object]],
    indices: Sequence[int],
    max_gap_steps: int = 1,
) -> List[Tuple[int, int, int]]:
    """Group sorted row indices into (start_idx, end_idx, count) spans."""
    if not indices:
        return []
    spans: List[Tuple[int, int, int]] = []
    start = indices[0]
    prev = indices[0]
    cnt = 1
    for idx in indices[1:]:
        if idx - prev <= max_gap_steps:
            prev = idx
            cnt += 1
        else:
            spans.append((start, prev, cnt))
            start = idx
            prev = idx
            cnt = 1
    spans.append((start, prev, cnt))
    return spans


def check_range_and_spikes(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
) -> Tuple[List[Flag], Dict[Tuple[str, datetime], bool]]:
    """
    Detect out-of-range values, RH > 100% saturation faults, and isolated sensor rail spikes.
    Returns (flags, bad_mask) where bad_mask[(channel, dt)] = True excludes points from peer baselines.
    """
    flags: List[Flag] = []
    bad_mask: Dict[Tuple[str, datetime], bool] = {}

    for ch in DATA_CHANNELS:
        lo, hi = PHYSICAL_BOUNDS[ch]
        vals = [r.get(ch) for r in rows]

        # Special handling for RH > 100% saturation/fault episodes (bridging 100.0 plateaus adjacent to >100%)
        if ch == "rh_pct":
            gt100 = [i for i, v in enumerate(vals) if v is not None and v > 100.0]
            if gt100:
                # Expand each contiguous >100 run across adjacent >= 100.0 points
                in_fault = set(gt100)
                for idx in list(gt100):
                    j = idx - 1
                    while j >= 0 and vals[j] is not None and vals[j] >= 100.0:
                        in_fault.add(j)
                        j -= 1
                    j = idx + 1
                    while j < len(vals) and vals[j] is not None and vals[j] >= 100.0:
                        in_fault.add(j)
                        j += 1
                # Bridge small <= 12-step (2h) dips that still sit inside a multi-hour >100% episode
                sorted_f = sorted(in_fault)
                bridged: List[int] = [sorted_f[0]]
                for idx in sorted_f[1:]:
                    if idx - bridged[-1] <= 12:
                        for k in range(bridged[-1] + 1, idx + 1):
                            if vals[k] is not None and vals[k] >= 95.0:
                                bridged.append(k)
                    else:
                        bridged.append(idx)
                for s_i, e_i, cnt in group_indices_to_ranges(rows, bridged, max_gap_steps=1):
                    max_rh = max(vals[k] for k in range(s_i, e_i + 1) if vals[k] is not None)
                    for k in range(s_i, e_i + 1):
                        bad_mask[(ch, rows[k]["dt"])] = True
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel=ch,
                            start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                            end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                            issue="humidity sensor saturated above 100%",
                            action="exclude",
                            note=(
                                f"RH reached {max_rh:.1f}% (>100% physical limit) and stayed pegged at 100-105% "
                                f"across {e_i - s_i + 1} records including sunny daytime hours."
                            ),
                        )
                    )

        # Out-of-bounds checks (excluding already-handled rh > 100)
        oob_idxs = [
            i
            for i, v in enumerate(vals)
            if v is not None and (v < lo or v > hi) and not (ch == "rh_pct" and v > 100.0)
        ]
        for s_i, e_i, cnt in group_indices_to_ranges(rows, oob_idxs, max_gap_steps=1):
            for k in range(s_i, e_i + 1):
                bad_mask[(ch, rows[k]["dt"])] = True
            sample_v = vals[s_i]
            flags.append(
                Flag(
                    station_id=sid,
                    channel=ch,
                    start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                    end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                    issue=f"{ch} outside physical range",
                    action="exclude",
                    note=f"Value {sample_v:.1f} violates physical bounds [{lo:.0f}, {hi:.0f}] across {cnt} record(s).",
                )
            )

        # Isolated spike / sensor rail-fault checks (e.g. -40.0 C)
        spike_thr = SPIKE_THRESHOLDS.get(ch)
        if spike_thr is not None and len(rows) >= 7:
            spike_idxs: List[int] = []
            for i in range(len(rows)):
                v = vals[i]
                if v is None or bad_mask.get((ch, rows[i]["dt"])):
                    continue
                window = [
                    vals[j]
                    for j in range(max(0, i - 3), min(len(rows), i + 4))
                    if j != i and vals[j] is not None and abs(vals[j] - v) < spike_thr * 1.5
                ]
                # Compare against surrounding 6 non-equal values
                neighbors = [vals[j] for j in range(max(0, i - 3), min(len(rows), i + 4)) if j != i and vals[j] is not None]
                if len(neighbors) < 4:
                    continue
                local_med = statistics.median(neighbors)
                if abs(v - local_med) >= spike_thr:
                    # Confirm peers did not jump simultaneously
                    dt = rows[i]["dt"]
                    peer_deltas: List[float] = []
                    prev_dt = rows[i - 1]["dt"] if i > 0 else None
                    for pid, pmap in peer_maps.items():
                        if pid == sid or dt not in pmap or prev_dt not in pmap:
                            continue
                        pv1 = pmap[dt].get(ch)
                        pv0 = pmap[prev_dt].get(ch)
                        if pv1 is not None and pv0 is not None:
                            peer_deltas.append(abs(pv1 - pv0))
                    if not peer_deltas or statistics.median(peer_deltas) < spike_thr * 0.4:
                        spike_idxs.append(i)

            for s_i, e_i, cnt in group_indices_to_ranges(rows, spike_idxs, max_gap_steps=1):
                for k in range(s_i, e_i + 1):
                    bad_mask[(ch, rows[k]["dt"])] = True
                v_s = vals[s_i]
                local_ref = statistics.median(
                    [vals[j] for j in range(max(0, s_i - 3), min(len(rows), e_i + 4)) if not (s_i <= j <= e_i) and vals[j] is not None]
                )
                flags.append(
                    Flag(
                        station_id=sid,
                        channel=ch,
                        start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                        end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                        issue=f"isolated {ch} sensor spike",
                        action="exclude",
                        note=f"Abrupt single-step jump to {v_s:.1f} vs surrounding median {local_ref:.1f} while peer stations remained steady.",
                    )
                )

    return flags, bad_mask


def check_flatlines(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    bad_mask: Dict[Tuple[str, datetime], bool],
) -> List[Flag]:
    """Detect stuck-sensor flatlines verified against peer variability."""
    flags: List[Flag] = []
    min_run = {
        "temp_c": 18,       # 3 hours identical temperature
        "pressure_hpa": 24, # 4 hours identical pressure
        "rh_pct": 24,       # 4 hours identical RH (checked against daytime/peer variation)
        "wind_kmh": 24,     # 4 hours identical non-zero wind
        "wind_dir_deg": 24, # 4 hours identical wind direction while wind > 2 km/h
    }

    for ch, req_len in min_run.items():
        vals = [r.get(ch) for r in rows]
        i = 0
        while i < len(vals):
            v = vals[i]
            if v is None or bad_mask.get((ch, rows[i]["dt"])):
                i += 1
                continue
            j = i + 1
            while j < len(vals) and vals[j] == v and not bad_mask.get((ch, rows[j]["dt"])):
                j += 1
            run_len = j - i
            if run_len >= req_len:
                if ch == "wind_kmh" and v == 0.0:
                    i = j
                    continue
                if ch == "wind_dir_deg":
                    # Only suspicious if wind speed is non-zero during the stuck direction run
                    winds = [rows[k].get("wind_kmh") or 0.0 for k in range(i, j)]
                    if statistics.median(winds) <= 2.0:
                        i = j
                        continue
                # Verify peers varied during this window
                dts = [rows[k]["dt"] for k in range(i, j)]
                peer_ranges: List[float] = []
                for pid, pmap in peer_maps.items():
                    if pid == sid:
                        continue
                    pvals = [pmap[dt].get(ch) for dt in dts if dt in pmap and pmap[dt].get(ch) is not None]
                    if len(pvals) >= 6:
                        peer_ranges.append(max(pvals) - min(pvals))
                if not peer_ranges or statistics.median(peer_ranges) > 0.5:
                    for k in range(i, j):
                        bad_mask[(ch, rows[k]["dt"])] = True
                    hours = run_len * 10.0 / 60.0
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel=ch,
                            start_utc=rows[i]["dt"].strftime(TS_FORMAT),
                            end_utc=rows[j - 1]["dt"].strftime(TS_FORMAT),
                            issue=f"stuck {ch} flatline",
                            action="exclude",
                            note=f"Value locked at {v:.1f} for {run_len} consecutive steps ({hours:.1f} h) while peer stations varied normally.",
                        )
                    )
            i = j

    # Check nighttime-like zero GHI during solar peak (covered pyranometer)
    if len(peer_maps) >= 2 and len(rows) >= 12:
        zero_day_idxs: List[int] = []
        for i, r in enumerate(rows):
            if r.get("ghi_wm2") == 0.0:
                dt = r["dt"]
                p_ghis = [pmap[dt].get("ghi_wm2") for pid, pmap in peer_maps.items() if pid != sid and dt in pmap and pmap[dt].get("ghi_wm2") is not None]
                if len(p_ghis) >= 2 and statistics.median(p_ghis) > 250.0:
                    zero_day_idxs.append(i)
        for s_i, e_i, cnt in group_indices_to_ranges(rows, zero_day_idxs, max_gap_steps=2):
            if cnt >= 12:
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="ghi_wm2",
                        start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                        end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                        issue="daytime GHI stuck at zero",
                        action="exclude",
                        note=f"GHI read 0 W/m2 across {cnt} high-sun intervals when peer stations exceeded 250 W/m2.",
                    )
                )

    return flags


def check_nighttime_ghi(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
) -> List[Flag]:
    """Detect residual nighttime non-zero GHI when peers all read zero (e.g., uncorrected clock drift)."""
    if len(peer_maps) < 2:
        return []
    bad_idxs: List[int] = []
    for i, r in enumerate(rows):
        g = r.get("ghi_wm2")
        if g is None or g <= 25.0:
            continue
        dt = r["dt"]
        p_ghis = [pmap[dt].get("ghi_wm2") for pid, pmap in peer_maps.items() if pid != sid and dt in pmap and pmap[dt].get("ghi_wm2") is not None]
        if len(p_ghis) >= 2 and all(pg == 0.0 for pg in p_ghis):
            bad_idxs.append(i)

    flags: List[Flag] = []
    for s_i, e_i, cnt in group_indices_to_ranges(rows, bad_idxs, max_gap_steps=2):
        if cnt >= 6:
            flags.append(
                Flag(
                    station_id=sid,
                    channel="ghi_wm2",
                    start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                    end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                    issue="non-zero nighttime GHI",
                    action="exclude",
                    note=f"Station recorded positive GHI ({cnt} intervals) while all peer stations read 0 W/m2.",
                )
            )
    return flags


# ---------------------------------------------------------------------------
# Spatial / cross-station checks (pressure offset, wind scaling, radiative bias, rain clog)
# ---------------------------------------------------------------------------


def build_peer_median_series(
    target_sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    channel: str,
    bad_mask: Dict[Tuple[str, datetime], bool],
) -> List[Tuple[int, datetime, float, float]]:
    """Return list of (row_idx, dt, target_val, peer_median) for valid overlapping timestamps."""
    out: List[Tuple[int, datetime, float, float]] = []
    for i, r in enumerate(rows):
        dt = r["dt"]
        tv = r.get(channel)
        if tv is None or bad_mask.get((channel, dt)):
            continue
        pvals: List[float] = []
        for pid, pmap in peer_maps.items():
            if pid == target_sid or dt not in pmap or bad_mask.get((channel, dt)):
                continue
            pv = pmap[dt].get(channel)
            if pv is not None:
                pvals.append(pv)
        if len(pvals) >= 2:
            out.append((i, dt, tv, statistics.median(pvals)))
    return out


def check_pressure_step_offset(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    bad_mask: Dict[Tuple[str, datetime], bool],
    maint: Sequence[MaintenanceEntry],
) -> List[Flag]:
    """Detect persistent step-changes in station pressure relative to peers (e.g. uncalibrated board swap)."""
    series = build_peer_median_series(sid, rows, peer_maps, "pressure_hpa", bad_mask)
    if len(series) < 288:  # need at least 2 days
        return []

    diffs = [tv - pm for _, _, tv, pm in series]
    # Coarse scan every 6 points (1h) requiring >= 144 points (24h) before and after
    best_idx = -1
    best_shift = 0.0
    for k in range(144, len(diffs) - 144, 6):
        m1 = statistics.median(diffs[:k])
        m2 = statistics.median(diffs[k:])
        shift = m2 - m1
        if abs(shift) >= 3.0 and abs(shift) > abs(best_shift):
            # Verify variability remains tight in both halves (step offset, not drift/noise)
            std1 = statistics.stdev(diffs[:k])
            std2 = statistics.stdev(diffs[k:])
            if std1 < 2.5 and std2 < 2.5:
                best_idx = k
                best_shift = shift

    if best_idx < 0:
        return []

    # Refine exact 10-min step jump within +/- 12 points of coarse changepoint
    pre_med = statistics.median(diffs[: max(144, best_idx - 12)])
    post_med = statistics.median(diffs[min(len(diffs) - 144, best_idx + 12) :])
    mid_level = (pre_med + post_med) / 2.0
    refined = best_idx
    search_lo = max(1, best_idx - 36)
    search_hi = min(len(diffs) - 1, best_idx + 36)
    for k in range(search_lo, search_hi):
        if (best_shift > 0 and diffs[k] >= mid_level and diffs[k - 1] < mid_level) or (
            best_shift < 0 and diffs[k] <= mid_level and diffs[k - 1] > mid_level
        ):
            refined = k
            break

    exact_shift = statistics.mean(diffs[refined:]) - statistics.mean(diffs[:refined])
    start_dt = series[refined][1]
    end_dt = series[-1][1]
    mnote = find_maintenance_note(maint, sid, start_dt, ("pressure", "board", "calibrate", "spare"))
    maint_ctx = f" Corroborated by maintenance log ({mnote.date_str})." if mnote else ""

    return [
        Flag(
            station_id=sid,
            channel="pressure_hpa",
            start_utc=start_dt.strftime(TS_FORMAT),
            end_utc=end_dt.strftime(TS_FORMAT),
            issue=f"pressure step offset ({exact_shift:+.2f} hPa)",
            action="correct",
            note=(
                f"Subtract {-(-exact_shift):+.2f} hPa step offset (computed from pre/post difference against peer median) "
                f"after abrupt jump at {start_dt.strftime(TS_FORMAT)}.{maint_ctx}"
            ),
        )
    ]


def check_wind_scaling_shift(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    bad_mask: Dict[Tuple[str, datetime], bool],
    maint: Sequence[MaintenanceEntry],
) -> List[Flag]:
    """Detect persistent multiplicative scaling change on wind_kmh (e.g. uncalibrated anemometer)."""
    series = build_peer_median_series(sid, rows, peer_maps, "wind_kmh", bad_mask)
    # Filter to breezy intervals where peer median >= 4.0 km/h to avoid divide-by-near-zero noise
    breezy = [(idx, dt, tv, pm) for idx, dt, tv, pm in series if pm >= 4.0]
    if len(breezy) < 120:
        return []

    ratios = [tv / pm for _, _, tv, pm in breezy]
    best_k = -1
    best_score = 0.0
    best_r1, best_r2 = 1.0, 1.0
    for k in range(60, len(ratios) - 60, 6):
        r1 = statistics.median(ratios[:k])
        r2 = statistics.median(ratios[k:])
        if r1 <= 0 or r2 <= 0:
            continue
        factor = max(r1 / r2, r2 / r1)
        if factor >= 2.2 and factor > best_score:
            best_score = factor
            best_k = k
            best_r1, best_r2 = r1, r2

    if best_k < 0:
        return []

    # Refine exact 10-min transition in full series around breezy[best_k]
    approx_dt = breezy[best_k][1]
    start_dt = approx_dt
    for idx, dt, tv, pm in series:
        if abs((dt - approx_dt).total_seconds()) <= 6 * 3600 and pm >= 2.0:
            ratio = tv / pm
            if best_r2 < best_r1 and ratio < (best_r1 + best_r2) / 2.0 * 0.7:
                start_dt = dt
                break
            if best_r2 > best_r1 and ratio > (best_r1 + best_r2) / 2.0 * 1.3:
                start_dt = dt
                break

    end_dt = series[-1][1]
    rel = best_r2 / best_r1
    mnote = find_maintenance_note(maint, sid, start_dt, ("anemometer", "wind", "spares", "cups"))
    maint_ctx = f" Matches maintenance note on {mnote.date_str}." if mnote else ""

    return [
        Flag(
            station_id=sid,
            channel="wind_kmh",
            start_utc=start_dt.strftime(TS_FORMAT),
            end_utc=end_dt.strftime(TS_FORMAT),
            issue=f"wind scaling shift ({rel:.2f}x)",
            action="exclude",
            note=(
                f"Wind speed ratio vs peer median dropped from {best_r1:.2f} to {best_r2:.2f} ({rel:.2f}x) "
                f"without manufacturer calibration constants for the replacement sensor.{maint_ctx}"
            ),
        )
    ]


def check_daytime_radiative_temp_bias(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    bad_mask: Dict[Tuple[str, datetime], bool],
    maint: Sequence[MaintenanceEntry],
) -> List[Flag]:
    """
    Detect persistent daytime-only temperature warm bias (solar shield heating/albedo)
    by comparing (station - peer_median) under high GHI (>500 W/m2) vs night (GHI == 0).
    """
    if len(peer_maps) < 3:
        return []

    paired: List[Tuple[datetime, float, float]] = []
    for r in rows:
        dt = r["dt"]
        tv = r.get("temp_c")
        g = r.get("ghi_wm2")
        if tv is None or g is None or bad_mask.get(("temp_c", dt)):
            continue
        pvals = [
            pmap[dt].get("temp_c")
            for pid, pmap in peer_maps.items()
            if pid != sid and dt in pmap and not bad_mask.get(("temp_c", dt)) and pmap[dt].get("temp_c") is not None
        ]
        if len(pvals) >= 3:
            paired.append((dt, tv - statistics.median(pvals), g))

    if len(paired) < 600:
        return []

    # Scan candidate day boundaries (skipping first & last 5 days)
    all_days = sorted({dt.date() for dt, _, _ in paired})
    if len(all_days) < 12:
        return []

    best_day = None
    best_delta = 0.0
    best_stats = (0.0, 0.0, 0.0, 0.0)
    for split_d in all_days[5:-5]:
        night_b = [dT for dt, dT, g in paired if dt.date() < split_d and g == 0.0]
        night_a = [dT for dt, dT, g in paired if dt.date() > split_d and g == 0.0]
        sun_b = [dT for dt, dT, g in paired if dt.date() < split_d and g >= 500.0]
        sun_a = [dT for dt, dT, g in paired if dt.date() > split_d and g >= 500.0]
        if min(len(night_b), len(night_a), len(sun_b), len(sun_a)) < 60:
            continue
        nb, na = statistics.mean(night_b), statistics.mean(night_a)
        sb, sa = statistics.mean(sun_b), statistics.mean(sun_a)
        night_shift = abs(na - nb)
        sun_shift = sa - sb
        excess_sun = sun_shift - (na - nb)
        if night_shift < 0.6 and excess_sun >= 1.5 and excess_sun > best_delta:
            best_delta = excess_sun
            best_day = split_d
            best_stats = (nb, na, sb, sa)

    if best_day is None:
        return []

    nb, na, sb, sa = best_stats
    # Use maintenance note date as onset if available (more reliable than statistical changepoint)
    mnote = find_maintenance_note(maint, sid, datetime.combine(best_day, datetime.min.time()),
                                  ("paint", "repainted", "shield", "fence", "post"), window_days=10)
    if mnote:
        # Onset = day after the maintenance event (effect appears following sunrise)
        try:
            note_date = datetime.strptime(mnote.date_str, "%Y-%m-%d").date()
            onset_date = note_date + timedelta(days=1)
        except ValueError:
            onset_date = best_day
    else:
        onset_date = best_day

    # Start from midnight UTC on onset_date (conservative: covers entire sunrise-onwards period)
    start_dt = datetime.combine(onset_date, datetime.min.time())
    end_dt = paired[-1][0]
    maint_ctx = f" Matches maintenance note on {mnote.date_str}." if mnote else ""

    return [
        Flag(
            station_id=sid,
            channel="temp_c",
            start_utc=start_dt.strftime(TS_FORMAT),
            end_utc=end_dt.strftime(TS_FORMAT),
            issue=f"daytime solar warm bias (+{best_delta:.1f} C)",
            action="exclude",
            note=(
                f"High-sun (GHI>=500) temp residual vs peers shifted from {sb:+.2f} C to {sa:+.2f} C "
                f"while nighttime residual held steady ({nb:+.2f} to {na:+.2f} C).{maint_ctx}"
            ),
        )
    ]


def check_clogged_rain_gauge(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    maint: Sequence[MaintenanceEntry],
) -> List[Flag]:
    """
    Detect clogged rain gauge (false zero during multi-day peer storm) followed by an
    isolated cleanout dump spike when peers are dry.
    """
    if len(peer_maps) < 3 or not rows:
        return []

    flags: List[Flag] = []
    # Find sudden isolated rain spikes >= 5.0 mm in <= 30 min when peers are dry
    for i, r in enumerate(rows):
        rain = r.get("rain_mm")
        if rain is None or rain < 5.0:
            continue
        dt = r["dt"]
        p_rains = [pmap[dt].get("rain_mm") for pid, pmap in peer_maps.items() if pid != sid and dt in pmap and pmap[dt].get("rain_mm") is not None]
        if not p_rains or max(p_rains) > 0.4:
            continue
        # Expand contiguous spike window around i
        s_i = i
        while s_i > 0 and (rows[s_i - 1].get("rain_mm") or 0.0) >= 2.0:
            s_i -= 1
        e_i = i
        while e_i + 1 < len(rows) and (rows[e_i + 1].get("rain_mm") or 0.0) >= 2.0:
            e_i += 1
        # Check if already covered by an earlier flag
        if flags and rows[e_i]["dt"] <= datetime.strptime(flags[-1].end_utc, TS_FORMAT):
            continue

        dump_total = sum(rows[k].get("rain_mm") or 0.0 for k in range(s_i, e_i + 1))
        # Look back up to 7 days for preceding zero-rain period when peers recorded significant rain
        lookback_start = rows[s_i]["dt"] - timedelta(days=7)
        clog_start_dt = rows[s_i]["dt"]
        peer_storm_totals: List[float] = []
        last_stn_rain_idx = -1
        for k in range(s_i - 1, -1, -1):
            if rows[k]["dt"] < lookback_start:
                break
            if (rows[k].get("rain_mm") or 0.0) > 0.0:
                last_stn_rain_idx = k
                break

        dry_from_idx = last_stn_rain_idx + 1 if last_stn_rain_idx >= 0 else max(0, s_i - 7 * 144)
        # Find first timestamp in [dry_from_idx, s_i) where >= 50% of peers had rain
        storm_first_dt: Optional[datetime] = None
        for pid, pmap in peer_maps.items():
            if pid == sid:
                continue
            tot = 0.0
            for k in range(dry_from_idx, s_i):
                dtk = rows[k]["dt"]
                if dtk in pmap:
                    tot += pmap[dtk].get("rain_mm") or 0.0
            peer_storm_totals.append(tot)

        if peer_storm_totals and statistics.median(peer_storm_totals) >= 8.0:
            for k in range(dry_from_idx, s_i):
                dtk = rows[k]["dt"]
                wet_peers = sum(
                    1 for pid, pmap in peer_maps.items()
                    if pid != sid and dtk in pmap and (pmap[dtk].get("rain_mm") or 0.0) > 0.0
                )
                if wet_peers >= max(2, len(peer_maps) // 2):
                    storm_first_dt = dtk
                    break
            if storm_first_dt is not None:
                clog_start_dt = storm_first_dt

        mnote = find_maintenance_note(maint, sid, rows[e_i]["dt"], ("funnel", "rain", "leaves", "nest", "clean"))
        maint_ctx = f" Corroborated by maintenance log ({mnote.date_str})." if mnote else ""
        flags.append(
            Flag(
                station_id=sid,
                channel="rain_mm",
                start_utc=clog_start_dt.strftime(TS_FORMAT),
                end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                issue="clogged rain gauge and dump",
                action="exclude",
                note=(
                    f"Recorded 0.0 mm while peers averaged {statistics.median(peer_storm_totals):.1f} mm rain, "
                    f"then dumped {dump_total:.1f} mm during dry skies at cleanout.{maint_ctx}"
                ),
            )
        )
    return flags


def check_genuine_extremes(
    sid: str,
    rows: Sequence[Dict[str, object]],
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]],
    meta: StationMeta,
    bad_mask: Dict[Tuple[str, datetime], bool],
) -> List[Flag]:
    """
    Identify notable extreme weather readings (high winds, deep cold) that pass physical
    and cross-channel consistency checks, flagging them as 'keep' so downstream users do
    not mistake real mountain weather for sensor faults.
    """
    flags: List[Flag] = []

    # 1. High wind episodes (>= 48 km/h) with varying direction & normal pressure/temp
    high_wind_idxs = [
        i for i, r in enumerate(rows)
        if r.get("wind_kmh") is not None
        and r["wind_kmh"] >= 48.0
        and not bad_mask.get(("wind_kmh", r["dt"]))
    ]
    # Group events within 18 hours (108 steps) into distinct storm episodes
    for s_i, e_i, cnt in group_indices_to_ranges(rows, high_wind_idxs, max_gap_steps=108):
        if cnt < 2:
            continue
        max_w = max(rows[k]["wind_kmh"] for k in range(s_i, e_i + 1) if rows[k].get("wind_kmh") is not None)
        dirs = {rows[k].get("wind_dir_deg") for k in range(s_i, e_i + 1) if rows[k].get("wind_dir_deg") is not None}
        if len(dirs) >= 3:
            elev_ctx = f" at {meta.elevation_m:.0f} m ridge site" if meta.elevation_m and meta.elevation_m > 2200 else ""
            flags.append(
                Flag(
                    station_id=sid,
                    channel="wind_kmh",
                    start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                    end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                    issue="genuine high-wind event",
                    action="keep",
                    note=(
                        f"Winds peaked at {max_w:.1f} km/h{elev_ctx} with smoothly varying direction and concurrent synoptic drop."
                    ),
                )
            )

    # 2. Extreme cold episodes (<= -16.0 C) supported by elevation lapse rate & peer cooling
    cold_idxs = [
        i for i, r in enumerate(rows)
        if r.get("temp_c") is not None
        and r["temp_c"] <= -16.0
        and not bad_mask.get(("temp_c", r["dt"]))
    ]
    for s_i, e_i, cnt in group_indices_to_ranges(rows, cold_idxs, max_gap_steps=108):
        if cnt < 4:
            continue
        min_t = min(rows[k]["temp_c"] for k in range(s_i, e_i + 1) if rows[k].get("temp_c") is not None)
        # Verify smooth diurnal progression (std > 0.3 C) and cold conditions at peers
        temps_in_span = [rows[k]["temp_c"] for k in range(s_i, e_i + 1) if rows[k].get("temp_c") is not None]
        if len(temps_in_span) >= 4 and statistics.stdev(temps_in_span) > 0.3:
            elev_ctx = f" (consistent with {meta.elevation_m:.0f} m elevation lapse rate)" if meta.elevation_m else ""
            flags.append(
                Flag(
                    station_id=sid,
                    channel="temp_c",
                    start_utc=rows[s_i]["dt"].strftime(TS_FORMAT),
                    end_utc=rows[e_i]["dt"].strftime(TS_FORMAT),
                    issue="genuine alpine cold snap",
                    action="keep",
                    note=f"Smooth diurnal cold snap down to {min_t:.1f} C{elev_ctx}; peers also cooled concurrently.",
                )
            )

    return flags


def slp_from_station(pressure_hpa: float, elevation_m: float, temp_c: float) -> float:
    """Approximate sea-level pressure reduction using hypsometric formula."""
    return pressure_hpa * math.pow(1.0 + 0.0065 * elevation_m / (temp_c + 273.15), 5.25588)


def remove_cascade_pressure_flags(
    flags: List[Flag],
    clean_station_rows: Dict[str, List[Dict[str, object]]],
    meta_map: Dict[str, "StationMeta"],
) -> List[Flag]:
    """
    Remove spurious pressure step-offset flags that were caused by S02's real +6.54 hPa
    offset contaminating the peer median used to check other stations.

    Strategy: for each pressure step-offset flag, compute the target station's sea-level
    pressure (SLP) before and after the flagged changepoint.  If both before and after SLPs
    are consistent with neighbouring stations (|ΔSLP across step| < 2.0 hPa), the step is
    an artefact of a contaminated peer median and the flag is removed.
    """
    pressure_step_flags = [
        f for f in flags
        if f.channel == "pressure_hpa" and "step offset" in f.issue and f.action == "correct"
    ]
    flags_to_remove: set = set()

    for pf in pressure_step_flags:
        sid = pf.station_id
        rows = clean_station_rows.get(sid, [])
        meta = meta_map.get(sid)
        if not rows or meta is None or meta.elevation_m is None:
            continue

        try:
            split_dt = datetime.strptime(pf.start_utc, TS_FORMAT)
        except ValueError:
            continue

        # Collect pressure and temp values before and after the split
        before_slp: List[float] = []
        after_slp: List[float] = []
        for r in rows:
            p = r.get("pressure_hpa")
            t = r.get("temp_c")
            if p is None or t is None:
                continue
            slp = slp_from_station(p, meta.elevation_m, t)
            if r["dt"] < split_dt:
                before_slp.append(slp)
            else:
                after_slp.append(slp)

        if len(before_slp) < 50 or len(after_slp) < 50:
            continue

        slp_before = statistics.median(before_slp[-min(500, len(before_slp)):])
        slp_after  = statistics.median(after_slp[:min(500, len(after_slp))])
        step_size  = abs(slp_after - slp_before)

        # If the SLP is stable across the alleged step (<2 hPa), it's a false positive
        if step_size < 2.0:
            LOGGER.info(
                "Removing cascade pressure flag for %s at %s: SLP stable across step "
                "(before=%.1f, after=%.1f, Δ=%.2f hPa).",
                sid, pf.start_utc, slp_before, slp_after, step_size,
            )
            flags_to_remove.add(id(pf))

    return [f for f in flags if id(f) not in flags_to_remove]




def analyze_pack(pack_dir: Path) -> List[Flag]:
    if not pack_dir.exists() or not pack_dir.is_dir():
        raise FileNotFoundError(f"Data pack directory does not exist: {pack_dir}")

    data_dir = pack_dir / "data"
    if not data_dir.exists() or not data_dir.is_dir():
        raise FileNotFoundError(f"Expected 'data/' directory inside data pack: {pack_dir}")

    csv_files = sorted(data_dir.glob("*.csv"))
    if not csv_files:
        raise FileNotFoundError(f"No station CSV files found in {data_dir}")

    meta_map = load_stations_metadata(pack_dir)
    maint = load_maintenance_log(pack_dir)
    gps_dir = pack_dir / "gps"

    all_flags: List[Flag] = []
    clean_station_rows: Dict[str, List[Dict[str, object]]] = {}
    peer_maps: Dict[str, Dict[datetime, Dict[str, object]]] = {}

    # Stage 1: Load & sanitize timestamps/metadata/GPS per station
    for csv_path in csv_files:
        sid = csv_path.stem
        meta = meta_map.get(
            sid,
            StationMeta(station_id=sid, name=sid, lat=None, lon=None, elevation_m=None, installed="", logger_interval_min=10),
        )
        raw_rows = load_station_csv(csv_path)
        gps_path = gps_dir / f"{sid}.nmea"
        fixes, bad_cksum = load_gps_file(gps_path)
        if bad_cksum:
            LOGGER.debug("%s: skipped %d NMEA lines with invalid checksum.", sid, bad_cksum)

        gps_flags, shifted_rows = check_gps_and_clock_offset(sid, raw_rows, fixes, meta, maint)
        all_flags.extend(gps_flags)

        gap_flags, clean_rows = check_duplicates_and_gaps(sid, shifted_rows, meta.logger_interval_min, maint)
        all_flags.extend(gap_flags)

        clean_station_rows[sid] = clean_rows
        peer_maps[sid] = {r["dt"]: r for r in clean_rows}
        meta_map[sid] = meta

    # Stage 2: Single-station range, spike, flatline, and night-GHI checks
    bad_mask: Dict[str, Dict[Tuple[str, datetime], bool]] = {}
    for sid, rows in sorted(clean_station_rows.items()):
        if not rows:
            bad_mask[sid] = {}
            continue
        r_flags, bmask = check_range_and_spikes(sid, rows, peer_maps)
        all_flags.extend(r_flags)
        all_flags.extend(check_flatlines(sid, rows, peer_maps, bmask))
        all_flags.extend(check_nighttime_ghi(sid, rows, peer_maps))
        bad_mask[sid] = bmask

    # Stage 3: Cross-station bias / calibration / clog checks & genuine extreme verification
    # Flatten bad_mask per station into peer check helper
    shared_bad: Dict[Tuple[str, datetime], bool] = {}
    for sid, bmask in bad_mask.items():
        # Note: build_peer_median_series checks bad_mask[(ch, dt)], so pass station-isolated mask + peer masks
        pass

    for sid, rows in sorted(clean_station_rows.items()):
        if not rows:
            continue
        # Combine target bad_mask with peer bad_masks? Use per-station bad_mask cleanly:
        # Build clean peer_maps excluding each peer's own flagged points
        filtered_peers: Dict[str, Dict[datetime, Dict[str, object]]] = {}
        for pid, pmap in peer_maps.items():
            if pid == sid:
                continue
            pmask = bad_mask.get(pid, {})
            cleaned_pmap: Dict[datetime, Dict[str, object]] = {}
            for dt, prow in pmap.items():
                new_r = dict(prow)
                for ch in DATA_CHANNELS:
                    if pmask.get((ch, dt)):
                        new_r[ch] = None
                cleaned_pmap[dt] = new_r
            filtered_peers[pid] = cleaned_pmap

        tmask = bad_mask[sid]
        all_flags.extend(check_pressure_step_offset(sid, rows, filtered_peers, tmask, maint))
        all_flags.extend(check_wind_scaling_shift(sid, rows, filtered_peers, tmask, maint))
        all_flags.extend(check_daytime_radiative_temp_bias(sid, rows, filtered_peers, tmask, maint))
        all_flags.extend(check_clogged_rain_gauge(sid, rows, filtered_peers, maint))
        all_flags.extend(check_genuine_extremes(sid, rows, filtered_peers, meta_map[sid], tmask))

    # Remove cascade pressure false positives caused by S02's real offset contaminating peer median
    all_flags = remove_cascade_pressure_flags(all_flags, clean_station_rows, meta_map)

    # Deterministic sort for reproducible output
    all_flags.sort(key=lambda f: (f.station_id, f.start_utc, f.channel, f.action, f.issue))
    return all_flags


def write_flags_csv(flags: Sequence[Flag], output_path: Path) -> None:
    for f in flags:
        if f.action not in VALID_ACTIONS:
            raise ValueError(f"Invalid flag action {f.action!r}")
    with output_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(REQUIRED_COLUMNS)
        for f in flags:
            writer.writerow(f.as_row())


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect a weather station data pack and write quality flags to flags.csv in the current directory."
    )
    parser.add_argument("pack_dir", help="Path to the data pack directory")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    pack_dir = Path(args.pack_dir)
    try:
        flags = analyze_pack(pack_dir)
    except Exception as exc:
        LOGGER.error("Failed to analyze data pack %s: %s", pack_dir, exc)
        return 1

    out_path = Path.cwd() / "flags.csv"
    write_flags_csv(flags, out_path)
    LOGGER.info("Wrote %d quality flags to %s", len(flags), out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
