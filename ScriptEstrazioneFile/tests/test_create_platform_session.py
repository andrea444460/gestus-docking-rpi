#!/usr/bin/env python3
"""Check minimi per create_platform_session (senza rete, senza unittest)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "create_platform_session", ROOT / "create_platform_session.py"
)
mod = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(mod)


def main() -> int:
    # fallback manifest-only (no obs)
    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        started, ended, duration = mod.recording_times(
            {
                "start_timestamp": "2026-11-25T13:05:21.292",
                "sensors": [
                    {
                        "device_id": "SGS1",
                        "files": [{"source_timestamp": "2026-11-25T13:05:21.292"}],
                    }
                ],
            },
            session,
        )
        assert started == "2026-11-25T13:05:21.292Z", started
        assert ended is None and duration is None

        started, ended, duration = mod.recording_times(
            {
                "start_timestamp": "2026-11-27T11:03:32.106",
                "sensors": [
                    {
                        "device_id": "SGS1",
                        "files": [
                            {"source_timestamp": "2026-11-27T11:03:32.106"},
                            {"source_timestamp": "2026-11-27T11:04:31.913"},
                        ],
                    }
                ],
            },
            session,
        )
        assert started == "2026-11-27T11:03:32.106Z", started
        assert ended == "2026-11-27T11:04:31.913Z", ended
        assert duration == 59, duration

    # RINEX span wins over filename timestamps
    with tempfile.TemporaryDirectory() as tmp:
        session = Path(tmp)
        sensor = session / "SGS1"
        sensor.mkdir()
        obs = sensor / "SGS1_REC_x_gnss.obs"
        obs.write_text(
            "     3.04           OBSERVATION DATA    M: Mixed            RINEX VERSION / TYPE\n"
            "  2026    11    25    12    05   40.3000000     GPS         TIME OF FIRST OBS\n"
            "  2026    11    25    12    44   54.4000000     GPS         TIME OF LAST OBS\n"
            "                                                            END OF HEADER\n",
            encoding="utf-8",
        )
        started, ended, duration = mod.recording_times(
            {
                "start_timestamp": "2026-11-25T13:05:21.292",
                "sensors": [{"device_id": "SGS1", "files": []}],
            },
            session,
        )
        assert started == "2026-11-25T12:05:40.300Z", started
        assert ended == "2026-11-25T12:44:54.400Z", ended
        assert duration == 2354, duration

    body = mod.recording_body(
        {"id": 51, "name": "Monica"},
        {"id": 51, "name": "DockingStation", "ip": "10.8.0.142"},
        1,
        "2026-11-25T12:05:40.300Z",
        "2026-11-25T12:44:54.400Z",
        2354,
    )
    assert body["deviceName"] == "DockingStation"
    assert body["deviceIp"] == "10.8.0.142"
    assert body["subjectName"] == "Monica"
    assert body["durationSeconds"] == 2354

    # upload path from insights.outputPrefix
    up_spec = importlib.util.spec_from_file_location(
        "upload_platform_session", ROOT / "upload_platform_session.py"
    )
    up = importlib.util.module_from_spec(up_spec)
    assert up_spec.loader is not None
    up_spec.loader.exec_module(up)
    rec, out = up.recording_prefix_from_insights(
        {"outputPrefix": "andreamaffia/Monica/152/output/"}
    )
    assert rec == "andreamaffia/Monica/152/", rec
    assert out == "andreamaffia/Monica/152/output/", out

    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
