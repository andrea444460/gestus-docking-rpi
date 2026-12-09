#!/usr/bin/env python3
"""Prepara REC_*/upload_staging/ nel contratto pp_sw (senza PPK/base per ora).

- Legge device position dall'header (= segment OpenSim scritto dalla UI)
- SGS1: {segment}.obs + {segment}.bin (has_gnss true; .obs obbligatorio)
- SGS2: {segment}.bin (has_gnss false); se c'è *_gnss.obs lo stagea lo stesso
  (serve allo shift tempo IMU←RINEX lato pp_sw, senza far partire RTK)
- metadata.json con subject, devices, file_list
- Validazione fail-early (layout 3 o 7, file presenti, niente not-defined)

base.obs/nav: TODO (fuori scope).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import create_platform_session as cps  # noqa: E402

LOG = logging.getLogger("prepare_platform_session")

STAGING_NAME = "upload_staging"
LAYOUT_3 = frozenset({"torso", "calcn_l", "calcn_r"})
LAYOUT_7 = frozenset(
    {"pelvis", "femur_l", "femur_r", "tibia_l", "tibia_r", "calcn_l", "calcn_r"}
)
ALLOWED_SEGMENTS = LAYOUT_3 | LAYOUT_7
POS_RE = re.compile(r"device\s+position\s*:\s*(\S+)", re.IGNORECASE)

# Label UI docking → segment OpenSim (extract scrive la stringa grezza dell'header).
UI_POSITION_TO_OPENSIM = {
    "pelvis": "pelvis",
    "torso": "torso",
    "trunk": "torso",
    "chest": "torso",
    "left-thigh": "femur_l",
    "right-thigh": "femur_r",
    "left-tibia": "tibia_l",
    "right-tibia": "tibia_r",
    "left-foot": "calcn_l",
    "right-foot": "calcn_r",
    "left-shank": "tibia_l",
    "right-shank": "tibia_r",
    "left-calf": "tibia_l",
    "right-calf": "tibia_r",
}


def parse_device_position(header_path: Path) -> str:
    text = header_path.read_text(encoding="utf-8", errors="replace")
    m = POS_RE.search(text)
    if not m:
        return ""
    raw = m.group(1).strip().rstrip("\r")
    return UI_POSITION_TO_OPENSIM.get(raw, raw)


def has_gnss_for_device(device_id: str) -> bool:
    return device_id.upper().startswith("SGS1")


_DEVICE_ID_RE = re.compile(r"^(SGS[12][A-Za-z0-9]+)_", re.IGNORECASE)


def find_device_dirs(session_dir: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(session_dir.iterdir()):
        if not p.is_dir():
            continue
        if p.name.startswith(".") or p.name == STAGING_NAME:
            continue
        if list(p.glob("*_header.txt")) or list(p.glob("*_imu.bin")) or list(
            p.glob("*_gnss.obs")
        ):
            out.append(p)
    return out


def pick_one(device_dir: Path, patterns: tuple[str, ...]) -> Optional[Path]:
    matches: list[Path] = []
    for pat in patterns:
        matches.extend(device_dir.glob(pat))
    matches = sorted({m.resolve() for m in matches if m.is_file()})
    return matches[0] if matches else None


def device_id_from_dir(device_dir: Path) -> str:
    """ID sensore da nome file; la cartella extract è la posizione OpenSim."""
    for pat in ("*_imu.bin", "*_header.txt", "*_gnss.obs"):
        hit = pick_one(device_dir, (pat,))
        if hit is None:
            continue
        m = _DEVICE_ID_RE.match(hit.name)
        if m:
            return m.group(1)
    if device_dir.name.upper().startswith("SGS"):
        return device_dir.name
    raise SystemExit(
        f"Impossibile ricavare DEVICE_ID in {device_dir} "
        "(attesi file SGS*_imu.bin / header / obs)"
    )


def collect_devices(session_dir: Path) -> list[dict[str, Any]]:
    """Lista device con segment/has_gnss e path sorgente obs/bin."""
    devices: list[dict[str, Any]] = []
    seen_segments: dict[str, str] = {}
    for device_dir in find_device_dirs(session_dir):
        device_id = device_id_from_dir(device_dir)
        header = pick_one(device_dir, ("*_header.txt",))
        segment = parse_device_position(header) if header else ""
        if not segment or segment == "not-defined":
            raise SystemExit(
                f"Segment mancante/non valido per {device_id} "
                f"(device position in header={segment!r}). "
                "Imposta un segmento OpenSim dalla UI."
            )
        if segment not in ALLOWED_SEGMENTS:
            raise SystemExit(
                f"Segment non consentito per {device_id}: {segment!r}. "
                f"Ammessi: {sorted(ALLOWED_SEGMENTS)}"
            )
        if segment in seen_segments:
            raise SystemExit(
                f"Segment duplicato {segment!r}: {seen_segments[segment]} e {device_id}"
            )
        seen_segments[segment] = device_id

        gnss = has_gnss_for_device(device_id)
        imu = pick_one(device_dir, ("*_imu.bin",))
        if imu is None:
            raise SystemExit(f"Manca *_imu.bin in {device_dir}")
        # .obs sempre cercato: obbligatorio per SGS1, opzionale per SGS2 (time shift).
        obs = pick_one(device_dir, ("*_gnss.obs",))
        if gnss and obs is None:
            raise SystemExit(f"Manca *_gnss.obs per SGS1 {device_id} in {device_dir}")

        devices.append(
            {
                "id": device_id,
                "segment": segment,
                "has_gnss": gnss,
                "obs_src": obs,
                "bin_src": imu,
            }
        )
    if not devices:
        raise SystemExit(f"Nessun device in {session_dir}")
    return devices


def assert_layout(segments: set[str]) -> str:
    if segments == LAYOUT_3:
        return "3"
    if segments == LAYOUT_7:
        return "7"
    raise SystemExit(
        "Set segmenti non è layout 3 "
        f"({sorted(LAYOUT_3)}) né 7 ({sorted(LAYOUT_7)}): got {sorted(segments)}"
    )


def build_metadata(
    subject: str,
    devices: list[dict[str, Any]],
    file_list: list[str],
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "subject": subject,
        "devices": [
            {"id": d["id"], "segment": d["segment"], "has_gnss": bool(d["has_gnss"])}
            for d in devices
        ],
        "file_list": list(file_list),
    }
    if extra:
        for k, v in extra.items():
            if v is not None and v != "" and k not in meta:
                meta[k] = v
    return meta


def validate_staging(staging: Path, metadata: dict[str, Any]) -> None:
    try:
        devices = metadata["devices"]
        file_list = metadata["file_list"]
    except KeyError as exc:
        raise SystemExit(f"metadata incompleto: manca {exc}") from exc
    if not isinstance(devices, list) or not devices:
        raise SystemExit("metadata.devices vuoto")
    if not isinstance(file_list, list) or "metadata.json" not in file_list:
        raise SystemExit("metadata.file_list deve includere metadata.json")

    segments = {d["segment"] for d in devices}
    assert_layout(segments)

    for d in devices:
        seg = d["segment"]
        bin_path = staging / f"{seg}.bin"
        if not bin_path.is_file():
            raise SystemExit(f"Manca {bin_path.name} in staging")
        if d.get("has_gnss"):
            obs_path = staging / f"{seg}.obs"
            if not obs_path.is_file():
                raise SystemExit(f"Manca {obs_path.name} per has_gnss device {d.get('id')}")

    for name in file_list:
        if not (staging / name).is_file():
            raise SystemExit(f"file_list riferisce {name} assente in staging")

    # niente raw lunghi obbligatori lasciati come payload
    for p in staging.iterdir():
        if not p.is_file():
            continue
        if "_REC_" in p.name and p.suffix.lower() in {".obs", ".nav", ".bin"}:
            raise SystemExit(f"File raw non rinominato in staging: {p.name}")


def prepare_staging(
    session_dir: Path,
    subject: str,
    extra_meta: Optional[dict[str, Any]] = None,
) -> tuple[Path, dict[str, Any]]:
    devices = collect_devices(session_dir)
    assert_layout({d["segment"] for d in devices})

    staging = session_dir / STAGING_NAME
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    file_names: list[str] = []
    for d in devices:
        seg = d["segment"]
        bin_dst = staging / f"{seg}.bin"
        shutil.copy2(d["bin_src"], bin_dst)
        file_names.append(bin_dst.name)
        if d["obs_src"] is not None:
            obs_dst = staging / f"{seg}.obs"
            shutil.copy2(d["obs_src"], obs_dst)
            file_names.append(obs_dst.name)
            kind = "GNSS" if d["has_gnss"] else "IMU+obs time"
            LOG.info("%s -> %s.obs + %s.bin (%s)", d["id"], seg, seg, kind)
        else:
            LOG.info("%s -> %s.bin (IMU-only, no obs)", d["id"], seg)

    file_names = sorted(set(file_names))
    if "metadata.json" not in file_names:
        file_names.append("metadata.json")

    metadata = build_metadata(subject, devices, file_names, extra_meta)
    meta_path = staging / "metadata.json"
    meta_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    validate_staging(staging, metadata)
    LOG.info("Staging OK %s (%d file)", staging, len(list(staging.iterdir())))
    return staging, metadata


def subject_extra_from_api(
    base: str, token: str, subject_id: Optional[int]
) -> dict[str, Any]:
    if subject_id is None:
        return {}
    sub = cps.http_json("GET", f"{base}/api/v1/subject/{subject_id}", token=token)
    if not isinstance(sub, dict):
        return {}
    out: dict[str, Any] = {}
    if sub.get("height") is not None:
        out["height"] = sub["height"]
    if sub.get("weight") is not None:
        out["weight"] = sub["weight"]
    if sub.get("sex"):
        out["sex"] = sub["sex"]
    if sub.get("name"):
        out["subjectName"] = sub["name"]
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-dir", type=Path, required=True)
    parser.add_argument(
        "--subject",
        default="",
        help="metadata.subject (default: da marker/API se usato via upload)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    session_dir = args.session_dir.expanduser().resolve()
    subject = (args.subject or "unknown").strip()
    staging, meta = prepare_staging(session_dir, subject)
    print(json.dumps({"staging": str(staging), "metadata": meta}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
