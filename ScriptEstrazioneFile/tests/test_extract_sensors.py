"""Prove sullo script di estrazione GNSS/IMU, senza hardware."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extract_sensors import (  # noqa: E402
    SensorFile,
    _drop_dat,
    _drop_gnss,
    cluster_sessions,
    main,
    parse_lsblk,
    receiver_format,
    scan_roots,
)


def _write(root: Path, name: str, payload: bytes = b"data") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _sensor(device: str, when: datetime, name: str | None = None) -> SensorFile:
    stamp = when.strftime("%Y%m%d%H%M%S") + f"{when.microsecond // 1000:03d}"
    filename = name or f"{device}_REC_{stamp}.dat"
    return SensorFile(path=Path(filename), device_id=device, timestamp=when, size=1)


class FormatTests(unittest.TestCase):
    def test_sgs_family_maps_to_convbin_format(self) -> None:
        self.assertEqual(receiver_format("SGS1A26110001"), "unicore")
        self.assertEqual(receiver_format("SGS2A26110002"), "rtcm3")
        self.assertIsNone(receiver_format("IMU9"))


class CleanupTests(unittest.TestCase):
    def test_dat_and_gnss_go_only_after_their_products(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dat = root / "SGS1A_REC_20261125165856873.dat"
            dat.write_bytes(b"big")
            self.assertFalse(_drop_dat(dat))
            self.assertTrue(dat.is_file())
            header = root / "SGS1A_REC_20261125165856873_header.txt"
            gnss = root / "SGS1A_REC_20261125165856873_gnss.bin"
            imu = root / "SGS1A_REC_20261125165856873_imu.bin"
            header.write_text("h", encoding="utf-8")
            gnss.write_bytes(b"g")
            imu.write_bytes(b"i")
            self.assertTrue(_drop_dat(dat))
            self.assertFalse(dat.exists())
            self.assertFalse(_drop_gnss(gnss))
            self.assertTrue(gnss.is_file())
            obs = root / "SGS1A_REC_20261125165856873_gnss.obs"
            obs.write_text("rinex", encoding="utf-8")
            self.assertTrue(_drop_gnss(gnss))
            self.assertFalse(gnss.exists())
            self.assertTrue(imu.is_file())
            self.assertTrue(obs.is_file())


class ClusterTests(unittest.TestCase):
    def test_files_across_the_minute_share_one_session(self) -> None:
        first = _sensor("SGS1A26110001", datetime(2026, 11, 25, 16, 58, 56, 873000))
        second = _sensor("SGS1A26110002", datetime(2026, 11, 25, 16, 59, 5, 114000))
        sessions = cluster_sessions([second, first], 90)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].session_id, "REC_20261125_165856")
        self.assertEqual(
            [item.device_id for item in sessions[0].files],
            ["SGS1A26110001", "SGS1A26110002"],
        )

    def test_two_recordings_on_the_same_day_stay_apart(self) -> None:
        morning = _sensor("SGS1A26110001", datetime(2026, 11, 25, 16, 58, 56))
        later = _sensor("SGS1A26110001", datetime(2026, 11, 25, 18, 10, 0))
        sessions = cluster_sessions([later, morning], 90)
        self.assertEqual(
            [session.session_id for session in sessions],
            ["REC_20261125_165856", "REC_20261125_181000"],
        )

    def test_window_is_measured_from_the_first_file(self) -> None:
        start = datetime(2026, 11, 25, 10, 0, 0)
        files = [
            _sensor("A", start),
            _sensor("B", datetime(2026, 11, 25, 10, 1, 20)),
            _sensor("C", datetime(2026, 11, 25, 10, 2, 40)),
        ]
        sessions = cluster_sessions(files, 90)
        self.assertEqual(len(sessions), 2)
        self.assertEqual([item.device_id for item in sessions[0].files], ["A", "B"])
        self.assertEqual([item.device_id for item in sessions[1].files], ["C"])

    def test_duplicate_device_in_the_window_is_warned(self) -> None:
        files = [
            _sensor("SGS1A26110002", datetime(2026, 11, 25, 16, 58, 56)),
            _sensor("SGS1A26110002", datetime(2026, 11, 25, 16, 59, 20)),
        ]
        with self.assertLogs("extract_sensors", level="WARNING") as captured:
            sessions = cluster_sessions(files, 90)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(len(sessions[0].files), 2)
        self.assertTrue(any("SGS1A26110002" in line for line in captured.output))


class LsblkTests(unittest.TestCase):
    def test_usb_mounts_and_unmounted_partitions(self) -> None:
        data = {
            "blockdevices": [
                {
                    "name": "sda",
                    "tran": "usb",
                    "rm": True,
                    "mountpoint": None,
                    "children": [
                        {
                            "name": "sda1",
                            "tran": None,
                            "rm": True,
                            "mountpoint": "/media/admin/0073-6000",
                        }
                    ],
                },
                {
                    "name": "sdb",
                    "tran": "usb",
                    "rm": True,
                    "mountpoint": None,
                    "children": [
                        {"name": "sdb1", "tran": None, "rm": True, "mountpoint": None}
                    ],
                },
                {
                    "name": "mmcblk0",
                    "tran": "mmc",
                    "rm": False,
                    "mountpoint": None,
                    "children": [
                        {"name": "mmcblk0p1", "tran": "mmc", "rm": False, "mountpoint": "/boot/firmware"},
                        {"name": "mmcblk0p2", "tran": "mmc", "rm": False, "mountpoint": "/"},
                    ],
                },
            ]
        }
        mounts, unmounted = parse_lsblk(data)
        self.assertEqual(mounts, ["/media/admin/0073-6000"])
        self.assertEqual(unmounted, ["/dev/sdb1"])


class ExtractTests(unittest.TestCase):
    def test_date_keeps_only_that_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb = root / "usb"
            output = root / "out"
            _write(usb, "SGS1A26110001_REC_20261125165856873.dat", b"day25")
            _write(usb, "SGS1A26110001_REC_20261127104240227.dat", b"day27")
            code = main(
                [
                    "--output-dir",
                    str(output),
                    "--usb-roots",
                    str(usb),
                    "--date",
                    "2026-11-27",
                ]
            )
            self.assertEqual(code, 0)
            names = {path.name for path in output.rglob("*") if path.is_file()}
            self.assertIn("SGS1A26110001_REC_20261127104240227.dat", names)
            self.assertNotIn("SGS1A26110001_REC_20261125165856873.dat", names)
            day27 = list(
                output.rglob("SGS1A26110001_REC_20261127104240227.dat")
            )
            self.assertEqual(len(day27), 1)
            # <soggetto>/<esperimento>/sessione_N/<posizione>/file
            self.assertEqual(
                day27[0].parts[-5:],
                (
                    "_UNKNOWN_SUBJECT",
                    "_UNKNOWN_EXPERIMENT",
                    "sessione_0",
                    "not-defined",
                    "SGS1A26110001_REC_20261127104240227.dat",
                ),
            )

    def test_brief_hides_the_step_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb = root / "usb"
            output = root / "out"
            _write(usb, "SGS1A26110001_REC_20261127104240227.dat", b"day27")
            console = io.StringIO()
            with contextlib.redirect_stdout(console):
                code = main(
                    [
                        "--output-dir",
                        str(output),
                        "--usb-roots",
                        str(usb),
                        "--date",
                        "2026-11-27",
                        "--brief",
                    ]
                )
            text = console.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("27 novembre 2026", text)
            self.assertIn("PROGRESS ", text)
            self.assertIn("Divisione ", text)
            self.assertIn("Registrazioni: 1", text)
            self.assertIn("Errori: 0", text)
            self.assertNotIn("=== Step", text)

    def test_end_to_end_layout_ignore_and_idempotent_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb_a = root / "usb-a"
            usb_b = root / "usb-b" / "nested"
            output = root / "out"
            payload_a = b"sensor-a"
            payload_b = b"sensor-b-minute"
            payload_later = b"later-recording"
            payload_old = b"epoch"
            _write(usb_a, "SGS1A26110001_REC_20261125165856873.dat", payload_a)
            _write(usb_b, "SGS1A26110002_REC_20261125165905114.dat", payload_b)
            _write(usb_a, "SGS1A26110001_REC_20261125181000000.dat", payload_later)
            _write(usb_a, "SGS1A26110005_REC_19700101000012000.dat", payload_old)
            _write(usb_a, "im19_config.dat", b"cfg")
            _write(usb_a, "notes.txt", b"nope")
            _write(usb_b, "WPSettings.dat", b"win")

            args = [
                "--output-dir",
                str(output),
                "--usb-roots",
                str(usb_a),
                str(root / "usb-b"),
                "--verify-hash",
            ]
            self.assertEqual(main(args), 0)
            session = (
                output
                / "_UNKNOWN_SUBJECT"
                / "_UNKNOWN_EXPERIMENT"
                / "sessione_0"
            )
            self.assertTrue(
                (
                    session
                    / "not-defined"
                    / "SGS1A26110001_REC_20261125165856873.dat"
                ).is_file()
            )
            crossed = (
                session
                / "not-defined"
                / "SGS1A26110002_REC_20261125165905114.dat"
            )
            self.assertEqual(crossed.read_bytes(), payload_b)
            later = (
                output
                / "_UNKNOWN_SUBJECT"
                / "_UNKNOWN_EXPERIMENT"
                / "sessione_0_2"
            )
            self.assertTrue(later.is_dir())
            unsynced = list(
                (output / "_UNSYNCED_TIME").rglob(
                    "SGS1A26110005_REC_19700101000012000.dat"
                )
            )
            self.assertEqual(len(unsynced), 1)
            self.assertEqual(unsynced[0].read_bytes(), payload_old)
            copied_names = {path.name for path in output.rglob("*") if path.is_file()}
            self.assertNotIn("im19_config.dat", copied_names)
            self.assertNotIn("notes.txt", copied_names)
            self.assertNotIn("WPSettings.dat", copied_names)

            manifest = json.loads((session / "session_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["session_id"], "sessione_0")
            self.assertEqual(manifest["window_seconds"], 90)
            self.assertEqual(manifest["start_timestamp"], "2026-11-25T16:58:56.873")
            files = {
                entry["filename"]: entry
                for sensor in manifest["sensors"]
                for entry in sensor["files"]
            }
            self.assertEqual(files["SGS1A26110001_REC_20261125165856873.dat"]["sha256"], hashlib.sha256(payload_a).hexdigest())
            self.assertEqual(files["SGS1A26110001_REC_20261125165856873.dat"]["size_bytes"], len(payload_a))

            copied_mtime = crossed.stat().st_mtime_ns
            manifest_mtime = (session / "session_manifest.json").stat().st_mtime_ns
            self.assertEqual(main(args), 0)
            self.assertEqual(crossed.stat().st_mtime_ns, copied_mtime)
            self.assertEqual((session / "session_manifest.json").stat().st_mtime_ns, manifest_mtime)
            self.assertEqual(len(list(session.rglob("*.dat"))), 2)
            self.assertEqual(len(list(later.rglob("*.dat"))), 1)
            self.assertEqual(len(list((output / "_UNSYNCED_TIME").rglob("*.dat"))), 1)
            self.assertEqual(usb_a.joinpath("SGS1A26110001_REC_20261125165856873.dat").read_bytes(), payload_a)

    def test_same_device_twice_keeps_both_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb = root / "usb"
            output = root / "out"
            _write(usb, "SGS1A26110002_REC_20261127105640966.dat", b"one")
            _write(usb, "SGS1A26110002_REC_20261127105713207.dat", b"two")
            self.assertEqual(
                main(["--output-dir", str(output), "--usb-roots", str(usb)]),
                0,
            )
            device_dir = (
                output
                / "_UNKNOWN_SUBJECT"
                / "_UNKNOWN_EXPERIMENT"
                / "sessione_0"
                / "not-defined"
            )
            self.assertEqual(
                sorted(path.name for path in device_dir.glob("*.dat")),
                [
                    "SGS1A26110002_REC_20261127105640966.dat",
                    "SGS1A26110002_REC_20261127105713207.dat",
                ],
            )

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb = root / "usb"
            output = root / "out"
            _write(usb, "SGS1A26110001_REC_20261125165856873.dat", b"abc")
            code = main(
                ["--output-dir", str(output), "--usb-roots", str(usb), "--dry-run"]
            )
            self.assertEqual(code, 0)
            self.assertFalse(output.exists())

    def test_non_matching_files_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            usb = Path(tmp)
            _write(usb, "SGS1A26110001_REC_20261125165856873.dat", b"ok")
            _write(usb, "im19_config.dat", b"cfg")
            _write(usb, "SGS1A26110001_REC_baddate.dat", b"bad")
            files, ignored, errors = scan_roots([usb])
            self.assertEqual(errors, 0)
            self.assertEqual(len(files), 1)
            self.assertGreaterEqual(ignored, 2)
            self.assertEqual(files[0].device_id, "SGS1A26110001")

    def test_unreadable_sensor_does_not_stop_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            usb = root / "usb"
            output = root / "out"
            good = _write(usb, "SGS1A26110001_REC_20261125165856873.dat", b"good")
            bad = _write(usb, "SGS1A26110002_REC_20261125165857000.dat", b"hidden")
            os.chmod(bad, 0)
            try:
                code = main(["--output-dir", str(output), "--usb-roots", str(usb)])
                self.assertEqual(code, 1)
                copied = (
                    output
                    / "_UNKNOWN_SUBJECT"
                    / "_UNKNOWN_EXPERIMENT"
                    / "sessione_0"
                    / "not-defined"
                )
                self.assertEqual((copied / good.name).read_bytes(), b"good")
                self.assertFalse(list(output.rglob("*.tmp")))
                self.assertEqual(good.read_bytes(), b"good")
            finally:
                os.chmod(bad, stat.S_IRUSR | stat.S_IWUSR)

    def test_missing_source_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            code = main(
                ["--output-dir", str(output), "--usb-roots", str(Path(tmp) / "missing")]
            )
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
