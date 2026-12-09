#!/usr/bin/env python3
"""Check minimi per prepare_platform_session (senza rete)."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "prepare_platform_session", ROOT / "prepare_platform_session.py"
)
mod = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(mod)


def _device(session: Path, device_id: str, segment: str, *, with_obs: bool) -> None:
    d = session / device_id
    d.mkdir()
    (d / f"{device_id}_REC_x_header.txt").write_text(
        "Recording Information\n---------------------\n"
        f"device position: {segment}\n\nCRC: OK\n",
        encoding="utf-8",
    )
    (d / f"{device_id}_REC_x_imu.bin").write_bytes(b"IMU")
    if with_obs:
        (d / f"{device_id}_REC_x_gnss.obs").write_text("obs\n", encoding="utf-8")


def main() -> int:
    assert mod.parse_device_position.__doc__ is None or True
    assert mod.has_gnss_for_device("SGS1A26110001") is True
    assert mod.has_gnss_for_device("SGS2A26110001") is False

    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        # layout 3: cartelle = posizione OpenSim (come extract), non device id
        def _pos_device(seg: str, device_id: str, *, with_obs: bool) -> None:
            d = session / seg
            d.mkdir()
            (d / f"{device_id}_REC_x_header.txt").write_text(
                "Recording Information\n---------------------\n"
                f"device position: {seg}\n\nCRC: OK\n",
                encoding="utf-8",
            )
            (d / f"{device_id}_REC_x_imu.bin").write_bytes(b"IMU")
            if with_obs:
                (d / f"{device_id}_REC_x_gnss.obs").write_text("obs\n", encoding="utf-8")

        _pos_device("torso", "SGS1A26110001", with_obs=True)
        _pos_device("calcn_l", "SGS2A26110001", with_obs=True)
        _pos_device("calcn_r", "SGS2A26110002", with_obs=False)

        staging, meta = mod.prepare_staging(session, "testsubject")
        assert staging.is_dir()
        assert (staging / "torso.obs").is_file()
        assert (staging / "torso.bin").is_file()
        assert (staging / "calcn_l.bin").is_file()
        assert (staging / "calcn_l.obs").is_file()
        assert not (staging / "calcn_r.obs").exists()
        assert (staging / "metadata.json").is_file()
        assert meta["subject"] == "testsubject"
        assert {d["segment"] for d in meta["devices"]} == {
            "torso",
            "calcn_l",
            "calcn_r",
        }
        assert "calcn_l.obs" in meta["file_list"]
        assert "metadata.json" in meta["file_list"]
        loaded = json.loads((staging / "metadata.json").read_text(encoding="utf-8"))
        by_seg = {d["segment"]: d for d in loaded["devices"]}
        assert by_seg["torso"]["id"] == "SGS1A26110001"
        assert by_seg["torso"]["has_gnss"] is True
        assert by_seg["calcn_l"]["has_gnss"] is False
        assert by_seg["calcn_r"]["has_gnss"] is False

    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        _device(session, "SGS1A1", "not-defined", with_obs=True)
        try:
            mod.prepare_staging(session, "x")
            raise AssertionError("atteso fail su not-defined")
        except SystemExit:
            pass

    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        # header assente di segment OpenSim (legacy shoulder)
        d = session / "SGS1A1"
        d.mkdir()
        (d / "SGS1A1_header.txt").write_text(
            "device position: right-shoulder\n", encoding="utf-8"
        )
        (d / "SGS1A1_imu.bin").write_bytes(b"x")
        (d / "SGS1A1_gnss.obs").write_text("o\n", encoding="utf-8")
        try:
            mod.prepare_staging(session, "x")
            raise AssertionError("atteso fail su segment non consentito")
        except SystemExit:
            pass

    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        # Label UI (left-foot…) → OpenSim, cartelle = posizione UI come extract
        ui = [
            ("pelvis", "pelvis", "SGS1A26110001", True),
            ("right-thigh", "femur_r", "SGS1A26110002", True),
            ("left-thigh", "femur_l", "SGS1A26110003", True),
            ("right-tibia", "tibia_r", "SGS2A26110001", True),
            ("left-tibia", "tibia_l", "SGS2A26110002", True),
            ("right-foot", "calcn_r", "SGS2A26110003", True),
            ("left-foot", "calcn_l", "SGS2A26110004", True),
        ]
        for folder, _seg, did, with_obs in ui:
            d = session / folder
            d.mkdir()
            (d / f"{did}_REC_x_header.txt").write_text(
                f"device position: {folder}\n", encoding="utf-8"
            )
            (d / f"{did}_REC_x_imu.bin").write_bytes(b"IMU")
            if with_obs:
                (d / f"{did}_REC_x_gnss.obs").write_text("obs\n", encoding="utf-8")
        staging, meta = mod.prepare_staging(session, "ui-map")
        segs = {d["segment"] for d in meta["devices"]}
        assert segs == mod.LAYOUT_7
        assert (staging / "calcn_l.bin").is_file()
        assert (staging / "femur_r.obs").is_file()
        assert mod.parse_device_position(
            session / "left-foot" / "SGS2A26110004_REC_x_header.txt"
        ) == "calcn_l"

    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
