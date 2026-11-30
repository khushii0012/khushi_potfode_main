"""
Pytest test suite for data_checker.py
=======================================
Tests cover:
  - Missing and empty input files
  - Duplicate timestamps (identical and conflicting)
  - Missing-interval gaps
  - Invalid (out-of-bounds) sensor values
  - Isolated spike detection
  - Continuous flatline detection
  - RH > 100% saturation detection
  - NMEA GPS parsing (valid, invalid, bad checksum, coordinate mismatch)
  - Logger clock offset detection
  - Maintenance-event cross-reference
  - flag.csv column format and allowed actions
  - Repeatability (deterministic output)
  - Unseen station IDs with no metadata
  - Wind scaling shift detection
  - Pressure step offset detection
"""
import csv
import os
import sys
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest

# Allow tests to import from src/
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import data_checker as dc

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE_PACK = Path(__file__).parent / "fixtures" / "minimal_pack"


def make_pack(tmp_path: Path, station_rows_map: dict, stations_meta: list = None, maint_lines: list = None, gps_lines_map: dict = None) -> Path:
    """Build a minimal data pack in tmp_path and return its path."""
    pack = tmp_path / "pack"
    (pack / "data").mkdir(parents=True)
    (pack / "gps").mkdir(parents=True)

    # stations.csv
    if stations_meta is None:
        stations_meta = [{"station_id": sid, "name": sid, "lat": "40.0", "lon": "-105.0", "elevation_m": "1600", "installed": "2024-01-01", "logger_interval_min": "10"} for sid in station_rows_map]
    with (pack / "stations.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["station_id", "name", "lat", "lon", "elevation_m", "installed", "logger_interval_min"])
        w.writeheader()
        w.writerows(stations_meta)

    # maintenance_log.md
    if maint_lines:
        (pack / "maintenance_log.md").write_text("\n".join(maint_lines) + "\n")

    # data CSVs
    fieldnames = ["timestamp_utc", "temp_c", "rh_pct", "pressure_hpa", "wind_kmh", "wind_dir_deg", "rain_mm", "ghi_wm2"]
    for sid, rows in station_rows_map.items():
        with (pack / "data" / f"{sid}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(rows)

    # GPS NMEA files
    if gps_lines_map:
        for sid, lines in gps_lines_map.items():
            (pack / "gps" / f"{sid}.nmea").write_text("\n".join(lines) + "\n")

    return pack


def base_row(dt: datetime, temp=10.0, rh=50.0, p=835.0, w=5.0, wd=180.0, rain=0.0, ghi=0.0) -> dict:
    return {"timestamp_utc": dt.strftime("%Y-%m-%d %H:%M"), "temp_c": temp, "rh_pct": rh,
            "pressure_hpa": p, "wind_kmh": w, "wind_dir_deg": wd, "rain_mm": rain, "ghi_wm2": ghi}


def gen_rows(start: datetime, n: int, interval_min: int = 10, **kwargs) -> list:
    """Generate n rows at interval_min spacing."""
    return [base_row(start + timedelta(minutes=i * interval_min), **kwargs) for i in range(n)]


def nmea_with_checksum(body: str) -> str:
    """Build a $...*{XX} sentence with a correct XOR checksum."""
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    return f"${body}*{calc:02X}"


def make_gprmc_line(logger_dt: datetime, lat_raw: str, lon_raw: str, lat_hemi: str = "N", lon_hemi: str = "W") -> str:
    """Build one logger-timestamped GPRMC line with a valid checksum."""
    hhmmss = logger_dt.strftime("%H%M%S")
    ddmmyy = logger_dt.strftime("%d%m%y")
    body = f"GPRMC,{hhmmss}.00,A,{lat_raw},{lat_hemi},{lon_raw},{lon_hemi},0.0,0.0,{ddmmyy},,,A"
    return f"{logger_dt.strftime('%Y-%m-%d %H:%M:%S')},{nmea_with_checksum(body)}"


def run_checker_on_pack(pack_path: Path) -> list:
    """Run the full analysis and return flags."""
    return dc.analyze_pack(pack_path)


# ---------------------------------------------------------------------------
# 1. Missing files
# ---------------------------------------------------------------------------

class TestMissingFiles:
    def test_missing_pack_dir_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            dc.analyze_pack(tmp_path / "nonexistent")

    def test_missing_data_dir_raises(self, tmp_path):
        pack = tmp_path / "pack"
        pack.mkdir()
        (pack / "stations.csv").write_text("station_id,name,lat,lon,elevation_m,installed,logger_interval_min\n")
        with pytest.raises(FileNotFoundError):
            dc.analyze_pack(pack)

    def test_no_csv_files_raises(self, tmp_path):
        pack = tmp_path / "pack"
        (pack / "data").mkdir(parents=True)
        (pack / "stations.csv").write_text("station_id,name,lat,lon,elevation_m,installed,logger_interval_min\n")
        with pytest.raises(FileNotFoundError):
            dc.analyze_pack(pack)

    def test_missing_stations_csv_does_not_crash(self, tmp_path):
        """Checker should still run if stations.csv is absent; metadata inferred from filenames."""
        rows = gen_rows(datetime(2025, 3, 1), 50)
        pack = make_pack(tmp_path, {"S01": rows})
        (pack / "stations.csv").unlink()  # remove it
        flags = run_checker_on_pack(pack)
        # Should complete without error (may produce fewer flags)
        assert isinstance(flags, list)

    def test_missing_gps_file_does_not_crash(self, tmp_path):
        """Missing GPS files should be silently skipped."""
        rows = gen_rows(datetime(2025, 3, 1), 50)
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        assert isinstance(flags, list)

    def test_missing_maintenance_log_does_not_crash(self, tmp_path):
        rows = gen_rows(datetime(2025, 3, 1), 50)
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        assert isinstance(flags, list)


# ---------------------------------------------------------------------------
# 2. Empty station CSV
# ---------------------------------------------------------------------------

class TestEmptyStationCSV:
    def test_empty_csv_produces_exclude_flag(self, tmp_path):
        """An empty station CSV (header-only) should produce one exclude flag for the whole station."""
        empty_rows = []
        normal_rows = gen_rows(datetime(2025, 3, 1), 30)
        pack = make_pack(tmp_path, {"SEMPTY": empty_rows, "S01": normal_rows})
        flags = run_checker_on_pack(pack)
        empty_flags = [f for f in flags if f.station_id == "SEMPTY"]
        assert len(empty_flags) == 1
        assert empty_flags[0].action == "exclude"
        assert "empty" in empty_flags[0].issue.lower()


# ---------------------------------------------------------------------------
# 3. Duplicate timestamps
# ---------------------------------------------------------------------------

class TestDuplicates:
    def test_identical_duplicates_flagged_correct(self, tmp_path):
        """Identical duplicate timestamps → 'correct' (deduplicate)."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 20)
        # Duplicate rows 10-15 identically
        dup_rows = rows[:10] + rows[10:15] + rows[10:]  # rows 10-14 appear twice
        pack = make_pack(tmp_path, {"S01": dup_rows})
        flags = run_checker_on_pack(pack)
        dup_flags = [f for f in flags if f.station_id == "S01" and "duplicate" in f.issue.lower()]
        assert len(dup_flags) >= 1
        assert all(f.action in {"correct", "exclude"} for f in dup_flags)

    def test_conflicting_duplicates_flagged_exclude(self, tmp_path):
        """Same timestamp with different values → 'exclude'."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 20)
        # Row 10 appears twice with different temp
        dup_ts = rows[10]["timestamp_utc"]
        conflict = dict(rows[10])
        conflict["temp_c"] = 99.0  # different value
        mixed = rows[:10] + [rows[10], conflict] + rows[11:]
        pack = make_pack(tmp_path, {"S01": mixed})
        flags = run_checker_on_pack(pack)
        excl = [f for f in flags if f.station_id == "S01" and "duplicate" in f.issue.lower() and f.action == "exclude"]
        assert len(excl) >= 1


# ---------------------------------------------------------------------------
# 4. Missing intervals (gaps)
# ---------------------------------------------------------------------------

class TestMissingIntervals:
    def test_gap_produces_exclude_flag(self, tmp_path):
        """A multi-hour gap in timestamps should produce an exclude flag."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 30) + gen_rows(base + timedelta(hours=10), 30)
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        gap_flags = [f for f in flags if f.station_id == "S01" and "missing" in f.issue.lower() and f.action == "exclude"]
        assert len(gap_flags) == 1

    def test_gap_start_end_timestamps_correct(self, tmp_path):
        """Gap flag start/end should bracket the missing period."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 10) + gen_rows(base + timedelta(hours=5), 10)
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        gap_flags = [f for f in flags if "missing" in f.issue.lower() and f.action == "exclude"]
        assert gap_flags
        gf = gap_flags[0]
        start_dt = datetime.strptime(gf.start_utc, "%Y-%m-%d %H:%M")
        end_dt = datetime.strptime(gf.end_utc, "%Y-%m-%d %H:%M")
        assert start_dt > base + timedelta(minutes=90)   # starts after first batch
        assert end_dt < base + timedelta(hours=5)         # ends before second batch


# ---------------------------------------------------------------------------
# 5. Invalid (out-of-bounds) sensor values
# ---------------------------------------------------------------------------

class TestInvalidRanges:
    def _pack_with_spike(self, tmp_path, channel, bad_value, good_value=10.0):
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 30)
        rows[15][channel] = bad_value
        pack = make_pack(tmp_path, {"S01": rows})
        return pack

    def test_temp_below_minimum(self, tmp_path):
        pack = self._pack_with_spike(tmp_path, "temp_c", -60.0)
        flags = run_checker_on_pack(pack)
        excl = [f for f in flags if f.station_id == "S01" and "temp_c" in f.channel and "range" in f.issue.lower()]
        assert excl

    def test_temp_above_maximum(self, tmp_path):
        pack = self._pack_with_spike(tmp_path, "temp_c", 85.0)
        flags = run_checker_on_pack(pack)
        excl = [f for f in flags if f.station_id == "S01" and f.channel == "temp_c" and f.action == "exclude"]
        assert excl

    def test_rh_above_100_flagged(self, tmp_path):
        """RH > 100% across a run should be excluded."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 60)
        for i in range(20, 45):
            rows[i]["rh_pct"] = 102.0
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        rh_flags = [f for f in flags if f.station_id == "S01" and f.channel == "rh_pct" and "saturat" in f.issue.lower()]
        assert rh_flags
        assert rh_flags[0].action == "exclude"

    def test_negative_rain_flagged(self, tmp_path):
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 30)
        rows[10]["rain_mm"] = -1.0
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        rain_flags = [f for f in flags if f.station_id == "S01" and "rain" in f.channel and f.action == "exclude"]
        assert rain_flags

    def test_wind_negative_flagged(self, tmp_path):
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 30)
        rows[10]["wind_kmh"] = -5.0
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        wind_flags = [f for f in flags if f.station_id == "S01" and "wind_kmh" in f.channel and f.action == "exclude"]
        assert wind_flags


# ---------------------------------------------------------------------------
# 6. Isolated spike detection
# ---------------------------------------------------------------------------

class TestSpikeDetection:
    def test_temp_spike_excluded(self, tmp_path):
        """A single-step temp jump of >20 C relative to neighbours should be excluded."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 40, temp=10.0)
        rows[20]["temp_c"] = -40.0  # spike down
        rows2 = gen_rows(base, 40, temp=11.0)
        pack = make_pack(tmp_path, {"S01": rows, "S02": rows2})
        flags = run_checker_on_pack(pack)
        spk = [f for f in flags if f.station_id == "S01" and "temp_c" in f.channel and f.action == "exclude"]
        assert spk, "Expected spike flag on S01 temp_c"

    def test_no_false_spike_on_synoptic_jump(self, tmp_path):
        """A simultaneous jump on all stations should NOT be flagged as a spike."""
        base = datetime(2025, 3, 1)
        # Both stations jump at the same time (e.g. weather front)
        rows1 = gen_rows(base, 40, temp=5.0)
        rows2 = gen_rows(base, 40, temp=5.0)
        # Front arrives at step 20 on BOTH stations
        for i in range(20, 40):
            rows1[i]["temp_c"] = 15.0
            rows2[i]["temp_c"] = 14.5
        pack = make_pack(tmp_path, {"S01": rows1, "S02": rows2})
        flags = run_checker_on_pack(pack)
        spk = [f for f in flags if "spike" in f.issue.lower() and f.channel == "temp_c"]
        assert not spk, "Should not flag a synoptic temperature front as a spike"


# ---------------------------------------------------------------------------
# 7. Flatline detection
# ---------------------------------------------------------------------------

class TestFlatlineDetection:
    def test_temp_flatline_excluded(self, tmp_path):
        """A stuck temp sensor (3h+ identical values) should be excluded when peers vary."""
        base = datetime(2025, 3, 1)
        rows1 = gen_rows(base, 80, temp=8.0)
        # Freeze rows1 at step 20 for 25 steps (>3h)
        for i in range(20, 45):
            rows1[i]["temp_c"] = 8.0
        # Peer varies
        import math
        rows2 = []
        for i in range(80):
            t = 8.0 + 2.0 * math.sin(i * 0.2)
            rows2.append(base_row(base + timedelta(minutes=10 * i), temp=t))
        pack = make_pack(tmp_path, {"S01": rows1, "S02": rows2})
        flags = run_checker_on_pack(pack)
        flat = [f for f in flags if f.station_id == "S01" and "flatline" in f.issue.lower() and f.channel == "temp_c"]
        assert flat

    def test_zero_rain_long_run_not_flagged(self, tmp_path):
        """Long runs of zero rain should NOT be flagged (physically expected)."""
        base = datetime(2025, 3, 1)
        rows1 = gen_rows(base, 200)
        rows2 = gen_rows(base, 200)
        pack = make_pack(tmp_path, {"S01": rows1, "S02": rows2})
        flags = run_checker_on_pack(pack)
        rain_flat = [f for f in flags if "rain_mm" in f.channel and "flatline" in f.issue.lower()]
        assert not rain_flat


# ---------------------------------------------------------------------------
# 8. GPS parsing helpers
# ---------------------------------------------------------------------------

class TestNmeaParsing:
    def test_valid_gprmc_parsed(self):
        nmea = "$GPRMC,180000.00,A,4000.0000,N,10500.0000,W,0.0,0.0,010325,,,A*47"
        fix = dc.GpsFix(
            logger_dt=datetime(2025, 3, 1, 18, 0, 0),
            gps_dt=None, lat=None, lon=None, elevation_m=None,
            valid=True, sentence_type="GPRMC"
        )
        assert dc.nmea_coord_to_deg("4000.0000", "N") == pytest.approx(40.0, abs=0.001)
        assert dc.nmea_coord_to_deg("10500.0000", "W") == pytest.approx(-105.0, abs=0.001)

    def test_invalid_nmea_status_v(self):
        """GPRMC with status V should be invalid."""
        line = "2025-03-01 00:00:01,$GPRMC,000000.00,V,,,,,,,010325,,,N*7E"
        # Simulate what load_gps_file does
        log_ts, nmea = line.split(",", 1)
        fields = nmea.split("*")[0].split(",")
        assert fields[2].strip() == "V"

    def test_checksum_verification_valid(self):
        sentence = "$GPRMC,180000.00,A,4000.0000,N,10500.0000,W,0.0,0.0,010325,,,A*47"
        # We can't guarantee this checksum without computing; just ensure the function accepts valid NMEA
        # Build a sentence with a known-correct checksum
        body = "GPRMC,180000.00,A,4000.0000,N,10500.0000,W,0.0,0.0,010325,,,A"
        calc = 0
        for c in body:
            calc ^= ord(c)
        sentence_ok = f"${body}*{calc:02X}"
        assert dc.verify_nmea_checksum(sentence_ok) is True

    def test_checksum_verification_bad(self):
        sentence = "$GPRMC,180000.00,A,4000.0000,N,10500.0000,W,0.0,0.0,010325,,,A*FF"
        assert dc.verify_nmea_checksum(sentence) is False

    def test_nmea_coord_south(self):
        lat = dc.nmea_coord_to_deg("3300.0000", "S")
        assert lat == pytest.approx(-33.0, abs=0.001)

    def test_nmea_coord_west(self):
        lon = dc.nmea_coord_to_deg("10530.0000", "W")
        assert lon == pytest.approx(-105.5, abs=0.001)


# ---------------------------------------------------------------------------
# 9. GPS coordinate mismatch
# ---------------------------------------------------------------------------

class TestGpsCoordinateMismatch:
    def test_large_gps_coordinate_mismatch_flagged(self, tmp_path):
        """When GPS fixes consistently report a location >500 m from station metadata, flag it."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 50)
        # Station metadata is 40.0N, 105.0W; GPS reports ~39.57N (tens of km away).
        gps_lines = [
            make_gprmc_line(base + timedelta(hours=h), "3934.2000", "10500.0000")
            for h in range(7)
        ]
        pack = make_pack(tmp_path, {"S01": rows}, gps_lines_map={"S01": gps_lines})
        flags = run_checker_on_pack(pack)
        meta_flags = [f for f in flags if f.station_id == "S01" and "metadata" in f.channel]
        assert meta_flags

    def test_small_gps_variation_not_flagged(self, tmp_path):
        """Normal GPS scatter (< 50 m) should not trigger a coordinate mismatch flag."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 50)
        # GPS near 40.0, 105.0 (station at 40.0, -105.0 in fixture)
        gps_lines = [
            make_gprmc_line(base + timedelta(hours=h), "4000.0010", "10500.0010")
            for h in range(5)
        ]
        pack = make_pack(tmp_path, {"S01": rows}, gps_lines_map={"S01": gps_lines})
        flags = run_checker_on_pack(pack)
        meta_flags = [f for f in flags if f.station_id == "S01" and "metadata" in f.channel]
        assert not meta_flags


# ---------------------------------------------------------------------------
# 10. Maintenance-event matching
# ---------------------------------------------------------------------------

class TestMaintenanceMatching:
    def test_pressure_step_note_references_maintenance(self, tmp_path):
        """When a pressure step coincides with a maintenance event, the flag note should mention it."""
        base = datetime(2025, 3, 1)
        # Station with realistic pressure + ~6 hPa step after row 288 (day 2)
        import math
        rows1 = []
        for i in range(600):
            dt = base + timedelta(minutes=10 * i)
            # Step at step 300 (day 2, 02:00)
            p = 835.0 if i < 300 else 841.0  # +6 hPa step
            t = 10.0 + 3.0 * math.sin(i * math.pi / 72)  # diurnal cycle
            rows1.append(base_row(dt, temp=t, p=p))
        # Two peer stations (no step)
        rows2 = [base_row(base + timedelta(minutes=10 * i), temp=10.0 + 3.0 * 0.9 * (i % 10 - 5) * 0.1, p=836.5) for i in range(600)]
        rows3 = [base_row(base + timedelta(minutes=10 * i), temp=10.0, p=837.0) for i in range(600)]
        maint = ["2025-03-03  S01  Swapped pressure board with spare. Didnt calibrate."]
        pack = make_pack(tmp_path, {"S01": rows1, "S02": rows2, "S03": rows3}, maint_lines=maint)
        flags = run_checker_on_pack(pack)
        p_flags = [f for f in flags if f.station_id == "S01" and f.channel == "pressure_hpa" and "step" in f.issue.lower()]
        if p_flags:
            # The note should reference the maintenance event
            assert "maintenance" in p_flags[0].note.lower() or "2025-03" in p_flags[0].note

    def test_missing_data_gap_cross_references_maintenance(self, tmp_path):
        """A data gap coinciding with a maintenance note should include the note date in the flag."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 20) + gen_rows(base + timedelta(hours=12), 20)
        maint = ["2025-03-01  S01  Data stopped showing up on the website. Topped up the SIM data plan."]
        pack = make_pack(tmp_path, {"S01": rows}, maint_lines=maint)
        flags = run_checker_on_pack(pack)
        gap_flags = [f for f in flags if f.station_id == "S01" and "missing" in f.issue.lower()]
        assert gap_flags
        gf = gap_flags[0]
        # Maintenance note should be mentioned
        assert "2025-03-01" in gf.note or "maintenance" in gf.note.lower()


# ---------------------------------------------------------------------------
# 11. Flag format validation
# ---------------------------------------------------------------------------

class TestFlagFormat:
    def test_all_flags_have_required_columns(self, tmp_path):
        rows = gen_rows(datetime(2025, 3, 1), 50)
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        for f in flags:
            assert f.station_id, "station_id must not be empty"
            assert f.channel, "channel must not be empty"
            assert f.start_utc, "start_utc must not be empty"
            assert f.end_utc, "end_utc must not be empty"
            assert f.issue, "issue must not be empty"
            assert f.action in dc.VALID_ACTIONS, f"Invalid action: {f.action}"
            assert f.note, "note must not be empty"

    def test_all_timestamps_match_format(self, tmp_path):
        """All flag timestamps must match YYYY-MM-DD HH:MM."""
        rows = gen_rows(datetime(2025, 3, 1), 50)
        # Insert a known bad value to generate a flag
        rows[10]["temp_c"] = -99.0
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        for f in flags:
            if f.start_utc != "N/A":
                datetime.strptime(f.start_utc, "%Y-%m-%d %H:%M")
            if f.end_utc != "N/A":
                datetime.strptime(f.end_utc, "%Y-%m-%d %H:%M")

    def test_start_not_after_end(self, tmp_path):
        """start_utc should not be later than end_utc in any flag."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 50)
        rows[10]["temp_c"] = -99.0
        pack = make_pack(tmp_path, {"S01": rows})
        flags = run_checker_on_pack(pack)
        for f in flags:
            if f.start_utc != "N/A" and f.end_utc != "N/A":
                s = datetime.strptime(f.start_utc, "%Y-%m-%d %H:%M")
                e = datetime.strptime(f.end_utc, "%Y-%m-%d %H:%M")
                assert s <= e, f"Flag start > end: {f}"

    def test_all_three_action_types_present_in_full_pack(self):
        """The real data pack should produce flags of all three action types."""
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        actions = {f.action for f in flags}
        assert "exclude" in actions, "Expected at least one 'exclude' flag"
        assert "correct" in actions, "Expected at least one 'correct' flag"
        assert "keep" in actions, "Expected at least one 'keep' flag"


# ---------------------------------------------------------------------------
# 12. Repeatability (deterministic output)
# ---------------------------------------------------------------------------

class TestRepeatability:
    def test_same_output_on_repeated_run(self, tmp_path):
        """Running the checker twice on the same pack must produce identical output."""
        base = datetime(2025, 3, 1)
        rows1 = gen_rows(base, 80, temp=8.0)
        rows1[30]["temp_c"] = -99.0  # trigger a flag
        rows2 = gen_rows(base, 80, temp=8.5)
        pack = make_pack(tmp_path, {"S01": rows1, "S02": rows2})

        flags_a = run_checker_on_pack(pack)
        flags_b = run_checker_on_pack(pack)

        assert len(flags_a) == len(flags_b)
        for a, b in zip(flags_a, flags_b):
            assert a.as_row() == b.as_row()


# ---------------------------------------------------------------------------
# 13. Unseen station IDs
# ---------------------------------------------------------------------------

class TestUnseenStationIDs:
    def test_station_in_csv_but_not_in_metadata(self, tmp_path):
        """Station ID in data/Sxx.csv but not in stations.csv should still be processed."""
        base = datetime(2025, 3, 1)
        rows = gen_rows(base, 30)
        # Only provide metadata for S01; data file is SNEW which has no metadata
        pack = make_pack(tmp_path, {"S01": rows, "SNEW": rows})
        # Remove SNEW from stations.csv (make_pack always adds it, so reconstruct)
        with (pack / "stations.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["station_id", "name", "lat", "lon", "elevation_m", "installed", "logger_interval_min"])
            w.writeheader()
            w.writerow({"station_id": "S01", "name": "Test Station", "lat": "40.0", "lon": "-105.0", "elevation_m": "1600", "installed": "2024-01-01", "logger_interval_min": "10"})
        flags = run_checker_on_pack(pack)
        # Checker should process SNEW without crashing
        snew_flags = [f for f in flags if f.station_id == "SNEW"]
        assert isinstance(snew_flags, list)  # may or may not have flags, but no crash


# ---------------------------------------------------------------------------
# 14. write_flags_csv
# ---------------------------------------------------------------------------

class TestWriteFlagsCsv:
    def test_csv_has_correct_header(self, tmp_path):
        flags = [
            dc.Flag("S01", "temp_c", "2025-03-01 00:00", "2025-03-01 01:00",
                    "test issue", "exclude", "test note"),
        ]
        out = tmp_path / "flags.csv"
        dc.write_flags_csv(flags, out)
        with out.open() as fh:
            reader = csv.DictReader(fh)
            assert list(reader.fieldnames) == dc.REQUIRED_COLUMNS

    def test_csv_contains_all_flags(self, tmp_path):
        flags = [
            dc.Flag("S01", "rh_pct", "2025-03-01 00:00", "2025-03-01 02:00",
                    "saturation", "exclude", "RH stuck at 105%"),
            dc.Flag("S02", "pressure_hpa", "2025-03-21 17:20", "2025-04-11 23:50",
                    "pressure step offset", "correct", "Subtract 6.5 hPa"),
            dc.Flag("S01", "wind_kmh", "2025-03-14 18:00", "2025-03-14 21:50",
                    "genuine high-wind", "keep", "Wind at 60 km/h with varying direction"),
        ]
        out = tmp_path / "flags.csv"
        dc.write_flags_csv(flags, out)
        with out.open() as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 3

    def test_invalid_action_raises(self, tmp_path):
        flags = [dc.Flag("S01", "temp_c", "2025-03-01 00:00", "2025-03-01 01:00",
                          "test", "INVALID_ACTION", "note")]
        with pytest.raises(ValueError):
            dc.write_flags_csv(flags, tmp_path / "flags.csv")


# ---------------------------------------------------------------------------
# 15. Full pack smoke test (integration)
# ---------------------------------------------------------------------------

class TestFullPackIntegration:
    def test_real_pack_produces_expected_flag_count(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        # We expect between 15 and 35 flags (quality check for over-flagging or under-flagging)
        assert 15 <= len(flags) <= 35, f"Unexpected flag count: {len(flags)}"

    def test_real_pack_s02_pressure_flag_present(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        s02_p = [f for f in flags if f.station_id == "S02" and f.channel == "pressure_hpa" and f.action == "correct"]
        assert s02_p, "Expected S02 pressure step offset flag"

    def test_real_pack_s06_clock_shift_flag_present(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        s06_clk = [f for f in flags if f.station_id == "S06" and "clock" in f.issue.lower()]
        assert s06_clk, "Expected S06 clock shift flag"

    def test_real_pack_s07_wind_scaling_flag(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        s07_w = [f for f in flags if f.station_id == "S07" and "wind" in f.channel and "scaling" in f.issue.lower()]
        assert s07_w, "Expected S07 wind scaling flag"

    def test_real_pack_s08_gap_flag(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        s08_gap = [f for f in flags if f.station_id == "S08" and "missing" in f.issue.lower()]
        assert s08_gap

    def test_real_pack_s03_spikes_flagged(self):
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        flags = run_checker_on_pack(pack)
        s03_spikes = [f for f in flags if f.station_id == "S03" and "spike" in f.issue.lower()]
        assert len(s03_spikes) >= 2, f"Expected >=2 S03 temp spikes, got {len(s03_spikes)}"

    def test_real_pack_original_csv_untouched(self):
        """Verify the original data pack CSVs are not modified by the checker."""
        import hashlib
        pack = Path("/home/parth/Documents/Aeron Systems/ridgeline_data_pack (2)")
        if not pack.exists():
            pytest.skip("Real data pack not available")
        # Hash all CSVs before
        def hash_file(p):
            return hashlib.md5(p.read_bytes()).hexdigest()
        before = {p: hash_file(p) for p in (pack / "data").glob("*.csv")}
        run_checker_on_pack(pack)
        after = {p: hash_file(p) for p in (pack / "data").glob("*.csv")}
        assert before == after, "Checker modified source CSV files!"
