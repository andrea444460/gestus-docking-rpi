#!/usr/bin/env python3
"""Copia le registrazioni GNSS/IMU dalle chiavette USB.

Organizza in ``<soggetto>/<esperimento>/sessione_<N>/<posizione>/``.
Se lo stesso N compare più volte, usa ``sessione_N_2``, ``sessione_N_3``, …

Lo script è di sola lettura sui sensori: non cancella e non modifica i file
sulle memorie USB. Scrive solo dentro ``--output-dir``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

LOG = logging.getLogger("extract_sensors")

# DEVICE_ID _REC_ YYYY MM DD HH mm ss mmm .dat
FILENAME_RE = re.compile(
    r"^([A-Za-z0-9_-]+)_REC_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{3})\.dat$"
)
SESSION_DIR_RE = re.compile(r"^sessione_(\d+)(?:_(\d+))?$")
POS_RE = re.compile(r"device\s+position\s*:\s*(\S+)", re.IGNORECASE)
JSON_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)

MIN_VALID_YEAR = 2020
COPY_CHUNK = 1024 * 1024
UNSYNCED_DIRNAME = "_UNSYNCED_TIME"
UNKNOWN_SUBJECT = "_UNKNOWN_SUBJECT"
UNKNOWN_EXPERIMENT = "_UNKNOWN_EXPERIMENT"
UNKNOWN_POSITION = "not-defined"
SYSTEM_MOUNTS = {"/", "/boot", "/boot/firmware"}
INTERNAL_TRANS = {"mmc", "nvme", "sata", "sas", "ide", "virtio"}
INTERNAL_NAME_PREFIXES = ("mmcblk", "nvme", "loop", "zram", "dm-")
GESTUS_MAGIC = b"GESTUS DATA FILE"
RINEX_VERSION = "3.04"
WORK_DIRNAME = ".split-work"
META_READ_BYTES = 8192


@dataclass
class RecordingMeta:
    """Metadati letti dal blocco INFO del ``.dat`` (UI Gestus)."""

    soggetto: str
    esperimento: str
    sessione: int
    posizione: str
    subject: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SensorFile:
    """Un file ``.dat`` il cui nome rispetta il pattern di registrazione."""

    path: Path
    device_id: str
    timestamp: datetime
    size: int


@dataclass
class Session:
    """Gruppo di file avviati entro la finestra temporale della sessione."""

    start: datetime
    files: list[SensorFile] = field(default_factory=list)

    @property
    def session_id(self) -> str:
        """Nome cartella ``REC_YYYYMMDD_HHMMSS`` dal file più vecchio."""
        return self.start.strftime("REC_%Y%m%d_%H%M%S")


@dataclass
class ExistingSession:
    directory: Path
    start: datetime
    manifest: dict


@dataclass
class Stats:
    usb_mounted: int = 0
    usb_unmounted: int = 0
    unmounted_devices: list[str] = field(default_factory=list)
    sessions_created: int = 0
    sessions_updated: int = 0
    copied: int = 0
    skipped: int = 0
    unsynced_copied: int = 0
    ignored: int = 0
    day: str = ""
    outside_date: int = 0
    split_done: int = 0
    split_truncated: int = 0
    converted: int = 0
    errors: int = 0
    progress: object = None


def _cli_date(value: str):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("usa la forma YYYY-MM-DD") from exc


def _slug(value: str, fallback: str) -> str:
    """Nome cartella sicuro: spazi → _, niente path separators."""
    text = (value or "").strip()
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^\w.\-]+", "_", text, flags=re.UNICODE)
    text = text.strip(".")
    return text or fallback


def _session_dir_name(sessione: int, suffix: int) -> str:
    if suffix <= 1:
        return f"sessione_{sessione}"
    return f"sessione_{sessione}_{suffix}"


def parse_dat_meta(path: Path) -> RecordingMeta:
    """Legge soggetto/esperimento/sessione/posizione dal blocco INFO del .dat."""
    try:
        raw = path.read_bytes()[:META_READ_BYTES]
    except OSError:
        raw = b""
    text = raw.decode("utf-8", errors="replace")
    pos_m = POS_RE.search(text)
    posizione = pos_m.group(1).strip().rstrip("\r") if pos_m else UNKNOWN_POSITION
    subject: dict = {}
    for jm in JSON_RE.finditer(text):
        try:
            obj = json.loads(jm.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and (
            "nome" in obj or "name" in obj or "esperimento" in obj or "id" in obj
        ):
            subject = obj
            break
    nome = str(subject.get("nome") or subject.get("name") or "").strip()
    soggetto = nome or str(subject.get("id") or "").strip() or UNKNOWN_SUBJECT
    esperimento = str(subject.get("esperimento") or "").strip() or UNKNOWN_EXPERIMENT
    try:
        sessione = int(subject.get("sessione", 0))
    except (TypeError, ValueError):
        sessione = 0
    return RecordingMeta(
        soggetto=soggetto,
        esperimento=esperimento,
        sessione=sessione,
        posizione=posizione or UNKNOWN_POSITION,
        subject=subject,
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Rileva le memorie USB dei sensori GNSS/IMU, copia i file di "
            "registrazione .dat e li organizza in "
            "<soggetto>/<esperimento>/sessione_<N>/<posizione>/."
        )
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="Cartella base di destinazione.",
    )
    parser.add_argument(
        "--usb-roots",
        nargs="+",
        type=Path,
        help=(
            "Cartelle sorgente da scansionare al posto del rilevamento USB "
            "automatico. Utile per prove senza hardware."
        ),
    )
    parser.add_argument(
        "--date",
        type=_cli_date,
        help="Estrae solo le registrazioni di questo giorno (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--window-seconds",
        type=int,
        default=90,
        help=(
            "Secondi massimi fra l'inizio della sessione e l'avvio di un file "
            "per considerarlo della stessa registrazione (default: 90)."
        ),
    )
    parser.add_argument(
        "--verify-hash",
        action="store_true",
        help="Confronta anche lo SHA-256 dopo la copia, oltre alla dimensione.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Calcola le sessioni e mostra la struttura senza copiare nulla.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        help="Scrive il log anche su questo file.",
    )
    parser.add_argument(
        "--brief",
        action="store_true",
        help="Sulla console solo un riepilogo corto. Il log completo resta su --log-file.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Abilita i messaggi DEBUG (file ignorati compresi).",
    )
    args = parser.parse_args(argv)
    if args.window_seconds < 0:
        parser.error("--window-seconds deve essere >= 0")
    return args


_MONTHS = (
    "gennaio",
    "febbraio",
    "marzo",
    "aprile",
    "maggio",
    "giugno",
    "luglio",
    "agosto",
    "settembre",
    "ottobre",
    "novembre",
    "dicembre",
)


def setup_logging(verbose: bool, log_file: Optional[Path], brief: bool = False) -> None:
    logger = logging.getLogger("extract_sensors")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    if brief and not verbose:
        stream.setLevel(logging.ERROR)
    logger.addHandler(stream)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)


def parse_recording_name(name: str) -> Optional[tuple[str, datetime]]:
    """Estrae device id e timestamp dal nome file, oppure ``None``."""
    match = FILENAME_RE.match(name)
    if match is None:
        return None
    device_id = match.group(1)
    try:
        timestamp = datetime(
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
            int(match.group(6)),
            int(match.group(7)),
            int(match.group(8)) * 1000,
        )
    except ValueError:
        return None
    return device_id, timestamp


def scan_roots(
    roots: Iterable[Path],
    output_dir: Optional[Path] = None,
) -> tuple[list[SensorFile], int, int]:
    """Cerca ricorsivamente i ``.dat`` di registrazione. Non scrive sulle sorgenti."""
    output_resolved = _resolve(output_dir) if output_dir is not None else None
    found: list[SensorFile] = []
    ignored = 0
    errors = 0

    def on_walk_error(err: OSError) -> None:
        nonlocal errors
        errors += 1
        LOG.error("Lettura sorgente fallita %s: %s", getattr(err, "filename", "?"), err)

    for root in roots:
        if not root.exists():
            errors += 1
            LOG.error("Sorgente inesistente: %s", root)
            continue
        if not root.is_dir():
            errors += 1
            LOG.error("Sorgente non è una cartella: %s", root)
            continue
        root_resolved = _resolve(root)
        if output_resolved is not None and _is_within(root_resolved, output_resolved):
            LOG.warning("Ignoro la sorgente %s perché coincide con la destinazione", root)
            continue
        for dirpath, dirnames, filenames in os.walk(root, onerror=on_walk_error):
            current = _resolve(Path(dirpath))
            if output_resolved is not None and _is_within(current, output_resolved):
                dirnames.clear()
                continue
            for name in filenames:
                path = Path(dirpath) / name
                parsed = parse_recording_name(name)
                if parsed is None:
                    ignored += 1
                    LOG.debug("Ignorato (pattern non conforme): %s", path)
                    continue
                device_id, timestamp = parsed
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    errors += 1
                    LOG.error("Impossibile leggere %s: %s", path, exc)
                    continue
                found.append(
                    SensorFile(
                        path=path,
                        device_id=device_id,
                        timestamp=timestamp,
                        size=size,
                    )
                )
    return found, ignored, errors


def select_day(files: Sequence[SensorFile], day) -> tuple[list[SensorFile], int]:
    """Tiene i file il cui timestamp nel nome cade in ``day``. ``None`` non filtra."""
    if day is None:
        return list(files), 0
    kept = [item for item in files if item.timestamp.date() == day]
    return kept, len(files) - len(kept)


def partition_clock(files: Sequence[SensorFile]) -> tuple[list[SensorFile], list[SensorFile]]:
    """Separa i file con anno < 2020 (RTC non allineato) dagli altri."""
    synced: list[SensorFile] = []
    unsynced: list[SensorFile] = []
    for item in files:
        if item.timestamp.year < MIN_VALID_YEAR:
            unsynced.append(item)
        else:
            synced.append(item)
    return synced, unsynced


def cluster_sessions(files: Sequence[SensorFile], window_seconds: int) -> list[Session]:
    """Raggruppa i file ordinati per istante di avvio.

    Un file entra nella sessione corrente se la differenza rispetto al
    timestamp del primo file della sessione è ``<= window_seconds``.
    Il riferimento è l'inizio sessione, non il minuto troncato e non il
    file precedente: così ``16:58:56`` e ``16:59:05`` stanno insieme, mentre
    una catena di registrazioni distanziate di poco meno della finestra non
    diventa una sola sessione lunga ore.

    ponytail: finestra fissa sull'ancora (file più vecchio). Se in campo gli
    orologi dei sensori divergono più della finestra rispetto al primo avvio,
    passare al confronto con l'ultimo file del cluster (single-linkage).
    """
    ordered = sorted(files, key=lambda item: (item.timestamp, item.device_id, item.path.name))
    sessions: list[Session] = []
    for item in ordered:
        if (
            not sessions
            or (item.timestamp - sessions[-1].start).total_seconds() > window_seconds
        ):
            sessions.append(Session(start=item.timestamp, files=[item]))
        else:
            sessions[-1].files.append(item)
    for session in sessions:
        _warn_duplicate_devices(session, window_seconds)
    return sessions


def _warn_duplicate_devices(session: Session, window_seconds: int) -> None:
    by_device: dict[str, list[str]] = {}
    for item in session.files:
        by_device.setdefault(item.device_id, []).append(item.path.name)
    for device_id in sorted(by_device):
        names = by_device[device_id]
        if len(names) < 2:
            continue
        LOG.warning(
            "DEVICE_ID %s compare %d volte nella sessione %s (finestra %ss): %s. "
            "Copio tutti i file senza sovrascriverli.",
            device_id,
            len(names),
            session.session_id,
            window_seconds,
            ", ".join(names),
        )


def _rm_flag(value: object) -> bool:
    return value is True or value == 1 or value == "1"


def _node_mountpoint(node: dict) -> str:
    mountpoint = node.get("mountpoint")
    if isinstance(mountpoint, str) and mountpoint:
        return mountpoint
    for item in node.get("mountpoints") or []:
        if item:
            return str(item)
    return ""


def _usable_mount(mountpoint: str) -> bool:
    if not mountpoint or mountpoint == "[SWAP]":
        return False
    if mountpoint in SYSTEM_MOUNTS or mountpoint.startswith("/boot/"):
        return False
    return True


def _is_internal_node(node: dict) -> bool:
    name = str(node.get("name") or "")
    tran = str(node.get("tran") or "")
    if tran in INTERNAL_TRANS:
        return True
    return name.startswith(INTERNAL_NAME_PREFIXES)


def parse_lsblk(data: dict) -> tuple[list[str], list[str]]:
    """Dal JSON di ``lsblk -J`` ricava mount USB e device collegati ma non montati.

    I figli di un disco USB hanno spesso ``tran`` vuoto: l'attributo USB si
    eredita dal disco padre. ``/``, ``/boot`` e ``/boot/firmware`` sono esclusi.
    """
    mounts: list[str] = []
    unmounted: list[str] = []

    def walk(node: dict, inherited_usb: bool) -> None:
        if not isinstance(node, dict):
            return
        internal = _is_internal_node(node)
        usb = False if internal else (
            inherited_usb or str(node.get("tran") or "") == "usb" or _rm_flag(node.get("rm"))
        )
        children = node.get("children") or []
        if children:
            for child in children:
                walk(child, usb)
            return
        if not usb:
            return
        mountpoint = _node_mountpoint(node)
        if _usable_mount(mountpoint):
            mounts.append(mountpoint)
            return
        name = node.get("name")
        if name and not mountpoint:
            unmounted.append(f"/dev/{name}")

    for device in data.get("blockdevices") or []:
        walk(device, False)

    deduped: list[str] = []
    seen: set[str] = set()
    for mountpoint in mounts:
        key = os.path.normpath(mountpoint)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(key)
    return deduped, unmounted


def detect_usb_mounts() -> tuple[list[Path], list[str]]:
    """Mount delle memorie USB e nomi ``/dev/sdX`` collegati ma non montati."""
    try:
        completed = subprocess.run(
            ["lsblk", "-J", "-o", "NAME,TRAN,RM,MOUNTPOINT,FSTYPE,TYPE"],
            check=True,
            capture_output=True,
            text=True,
        )
        mounts, unmounted = parse_lsblk(json.loads(completed.stdout))
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        LOG.warning("lsblk non utilizzabile (%s); scansione di /media e /mnt", exc)
        mounts, unmounted = _fallback_media_mounts(), []
    return [Path(mount) for mount in mounts], unmounted


def _fallback_media_mounts() -> list[str]:
    """Se ``lsblk`` manca, usa i mount sotto ``/media`` e ``/mnt``."""
    found: list[str] = []
    try:
        lines = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        LOG.error("Impossibile leggere /proc/mounts: %s", exc)
        return found
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        target = parts[1].replace("\\040", " ")
        if not (target.startswith("/media/") or target.startswith("/mnt/")):
            continue
        if _usable_mount(target):
            found.append(os.path.normpath(target))
    return found


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(COPY_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_copy(src: Path, dest: Path, verify_hash: bool) -> tuple[int, str]:
    """Copia ``src`` su un ``.tmp`` nella destinazione, verifica, poi rinomina.

    Il file sorgente è solo letto. In caso di errore il temporaneo viene rimosso.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    if tmp.exists():
        LOG.warning("Rimuovo copia parziale %s", tmp)
        tmp.unlink()
    try:
        shutil.copy2(src, tmp)
        copied_size = tmp.stat().st_size
        source_size = src.stat().st_size
        if copied_size != source_size:
            raise OSError(
                f"dimensione diversa dopo la copia ({copied_size} != {source_size})"
            )
        digest = sha256_file(tmp)
        if verify_hash and digest != sha256_file(src):
            raise OSError("SHA-256 diverso dopo la copia")
        os.replace(tmp, dest)
        return copied_size, digest
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup_error:
            LOG.error("Impossibile rimuovere %s: %s", tmp, cleanup_error)
        raise


def _identical(dest: Path, src: Path, verify_hash: bool) -> bool:
    try:
        if not dest.is_file():
            return False
        if dest.stat().st_size != src.stat().st_size:
            return False
        if not verify_hash:
            return True
        return sha256_file(dest) == sha256_file(src)
    except OSError as exc:
        LOG.error("Confronto fallito fra %s e %s: %s", src, dest, exc)
        return False


def _allocate_destination(
    directory: Path,
    filename: str,
    src: Path,
    verify_hash: bool,
) -> tuple[Path, bool]:
    """Sceglie il percorso di destinazione. Il secondo valore è True se si può saltare."""
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    for index in range(1, 100):
        name = filename if index == 1 else f"{stem}__{index}{suffix}"
        candidate = directory / name
        if not candidate.exists():
            if index > 1:
                LOG.warning(
                    "File già presente con contenuto diverso, copio %s come %s",
                    filename,
                    name,
                )
            return candidate, False
        if _identical(candidate, src, verify_hash):
            return candidate, True
    raise OSError(f"troppi file omonimi per {filename} in {directory}")


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def load_existing_sessions(output_dir: Path) -> list[ExistingSession]:
    """Trova tutte le cartelle ``sessione_*`` con ``session_manifest.json``."""
    if not output_dir.is_dir():
        return []
    existing: list[ExistingSession] = []
    for manifest_path in sorted(output_dir.rglob("session_manifest.json")):
        if WORK_DIRNAME in manifest_path.parts:
            continue
        directory = manifest_path.parent
        if not SESSION_DIR_RE.match(directory.name):
            continue
        manifest: dict = {}
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("Manifest illeggibile %s: %s", manifest_path, exc)
            continue
        start = _parse_iso(str(manifest.get("start_timestamp", "")))
        if start is None:
            continue
        existing.append(ExistingSession(directory=directory, start=start, manifest=manifest))
    return existing


def _allocate_session_root(
    output_dir: Path,
    meta: RecordingMeta,
    matched: Optional[ExistingSession],
    claimed: set[Path],
) -> Path:
    """``…/soggetto/esperimento/sessione_N`` o ``sessione_N_k`` se N già usato."""
    if matched is not None:
        claimed.add(matched.directory.resolve())
        return matched.directory
    base = (
        output_dir
        / _slug(meta.soggetto, UNKNOWN_SUBJECT)
        / _slug(meta.esperimento, UNKNOWN_EXPERIMENT)
    )
    suffix = 1
    while suffix < 1000:
        candidate = base / _session_dir_name(meta.sessione, suffix)
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved not in claimed and not candidate.exists():
            claimed.add(resolved)
            return candidate
        suffix += 1
    raise OSError(f"troppe sessioni {meta.sessione} sotto {base}")


def _parse_iso(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def match_existing(
    start: datetime,
    existing: Sequence[ExistingSession],
    window_seconds: int,
) -> Optional[ExistingSession]:
    best: Optional[ExistingSession] = None
    best_delta: Optional[float] = None
    for session in existing:
        delta = abs((start - session.start).total_seconds())
        if delta <= window_seconds and (best_delta is None or delta < best_delta):
            best = session
            best_delta = delta
    return best


def _manifest_index(manifest: dict) -> dict[tuple[str, str], dict]:
    index: dict[tuple[str, str], dict] = {}
    for sensor in manifest.get("sensors") or []:
        if not isinstance(sensor, dict):
            continue
        device_id = str(sensor.get("device_id") or "")
        for entry in sensor.get("files") or []:
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("filename") or "")
            if device_id and filename:
                index[(device_id, filename)] = entry
    return index


def _iso_ms(timestamp: datetime) -> str:
    return timestamp.isoformat(timespec="milliseconds")


def _build_manifest(
    session_id: str,
    start: datetime,
    window_seconds: int,
    entries: dict[tuple[str, str], dict],
    meta: RecordingMeta,
) -> dict:
    by_device: dict[str, list[dict]] = {}
    for (device_id, _filename), entry in entries.items():
        by_device.setdefault(device_id, []).append(entry)
    sensors = []
    for device_id in sorted(by_device):
        files = sorted(
            by_device[device_id],
            key=lambda entry: (str(entry.get("source_timestamp")), str(entry.get("filename"))),
        )
        sensors.append({"device_id": device_id, "files": files})
    return {
        "session_id": session_id,
        "start_timestamp": _iso_ms(start),
        "window_seconds": window_seconds,
        "soggetto": meta.soggetto,
        "esperimento": meta.esperimento,
        "sessione": meta.sessione,
        "subject": meta.subject,
        "sensors": sensors,
    }


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _entry_from_existing(existing: dict, fallback_hash_path: Optional[Path]) -> dict:
    entry = dict(existing)
    if entry.get("sha256") or fallback_hash_path is None:
        return entry
    entry["sha256"] = sha256_file(fallback_hash_path)
    return entry


def _remove_empty_tree(root: Path) -> None:
    if not root.is_dir():
        return
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        folder = Path(dirpath)
        try:
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            return


def receiver_format(device_id: str) -> Optional[str]:
    """Formato GNSS per convbin. SGS1 è Unicorecomm, SGS2 è RTCM3."""
    if device_id.startswith("SGS1"):
        return "unicore"
    if device_id.startswith("SGS2"):
        return "rtcm3"
    return None


def _split_paths(dat: Path) -> tuple[Path, Path, Path]:
    base = dat.with_suffix("")
    return (
        Path(str(base) + "_header.txt"),
        Path(str(base) + "_gnss.bin"),
        Path(str(base) + "_imu.bin"),
    )


def _is_gestus(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(GESTUS_MAGIC)) == GESTUS_MAGIC
    except OSError:
        return False


def _products_ready(dat: Path) -> bool:
    header, gnss, imu = _split_paths(dat)
    try:
        return header.is_file() and gnss.is_file() and gnss.stat().st_size > 0 and imu.is_file()
    except OSError:
        return False


def _extracted(dat: Path) -> bool:
    """Header e IMU già in cartella: il .dat grosso non serve più."""
    header, _gnss, imu = _split_paths(dat)
    return header.is_file() and imu.is_file()


def _drop_dat(dat: Path) -> bool:
    header, gnss, imu = _split_paths(dat)
    if not dat.is_file() or not header.is_file() or not imu.is_file():
        return False
    if not gnss.is_file() and not (gnss.with_suffix(".obs").is_file()):
        return False
    dat.unlink()
    LOG.info("Rimosso %s", dat.name)
    return True


def _drop_gnss(gnss: Path) -> bool:
    obs = gnss.with_suffix(".obs")
    try:
        if not gnss.is_file() or not obs.is_file() or obs.stat().st_size <= 0:
            return False
    except OSError:
        return False
    gnss.unlink()
    LOG.info("Rimosso %s", gnss.name)
    return True


def _load_gestus_split():
    path = Path(__file__).with_name("gestus_split.py")
    spec = importlib.util.spec_from_file_location("gestus_split", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Impossibile caricare {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_convbin() -> Optional[Path]:
    found = shutil.which("convbin")
    if found:
        return Path(found)
    local = Path.home() / ".local" / "bin" / "convbin"
    if local.is_file():
        return local
    return None


def _copy_if_needed(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size == src.stat().st_size:
        return
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            raise OSError(f"dimensione diversa copiando {src.name}")
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass
class _Job:
    item: SensorFile
    dest_dir: Path


def _split_one(job: _Job, work_root: Path, splitter, stats: Stats) -> Optional[Path]:
    """Divide il .dat in header, gnss.bin e imu.bin in un'area di lavoro, non sulla USB."""
    dest_dat = job.dest_dir / job.item.path.name
    if _extracted(dest_dat):
        return None
    source = dest_dat if dest_dat.is_file() and dest_dat.stat().st_size == job.item.size else job.item.path
    if not _is_gestus(source):
        LOG.warning("File non GESTUS, split saltato: %s", job.item.path.name)
        return None
    stage_dir = work_root / job.item.device_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_dir / job.item.path.name
    try:
        # Legge dalla USB / destinazione e scrive solo i prodotti in staging,
        # senza ricopiare tutto il .dat (i file da 70 MB altrimenti raddoppiano tempo e spazio).
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            splitter.split_gestus_file(source, output_dir=stage_dir)
    except OSError as exc:
        stats.errors += 1
        LOG.error("Split fallito %s: %s", job.item.path.name, exc)
        return None
    except Exception as exc:
        stats.errors += 1
        LOG.error("Split fallito %s: %s", job.item.path.name, exc)
        return None
    if not _products_ready(staged):
        stats.errors += 1
        LOG.error("Split incompleto: %s", job.item.path.name)
        return None
    stats.split_done += 1
    trunc_line = next(
        (ln.strip() for ln in captured.getvalue().splitlines() if "Warning: truncated file" in ln),
        None,
    )
    if trunc_line:
        stats.split_truncated += 1
        LOG.warning("Split %s: %s", job.item.path.name, trunc_line)
    else:
        LOG.info("Split %s", job.item.path.name)
    return staged


def _publish_split(staged: Path, dest_dir: Path) -> None:
    for src in _split_paths(staged):
        if src.is_file():
            _copy_if_needed(src, dest_dir / src.name)


def _convert_one(job: _Job, convbin: Path, stats: Stats) -> None:
    _tick(stats, f"RINEX {job.item.path.name}")
    dat = job.dest_dir / job.item.path.name
    _header, gnss, _imu = _split_paths(dat)
    if not gnss.is_file():
        return
    fmt = receiver_format(job.item.device_id)
    if fmt is None:
        LOG.warning("Formato GNSS sconosciuto per %s, conversione saltata", job.item.device_id)
        return
    obs = gnss.with_suffix(".obs")
    try:
        if obs.is_file() and obs.stat().st_size > 0 and obs.stat().st_mtime >= gnss.stat().st_mtime:
            _drop_gnss(gnss)
            return
    except OSError:
        pass
    completed = subprocess.run(
        [
            str(convbin),
            "-r",
            fmt,
            "-v",
            RINEX_VERSION,
            "-os",
            "-od",
            "-d",
            str(gnss.parent),
            str(gnss),
        ],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0 or not obs.is_file():
        stats.errors += 1
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        LOG.error(
            "Conversione fallita %s (%s): %s",
            gnss.name,
            fmt,
            detail[-1] if detail else f"exit {completed.returncode}",
        )
        return
    stats.converted += 1
    LOG.info("RINEX %s (%s)", gnss.name, fmt)
    _drop_gnss(gnss)


def _session_meta(session: Session) -> RecordingMeta:
    """Metadati della sessione dal primo file (soggetto/esperimento/N comuni)."""
    return parse_dat_meta(session.files[0].path)


def _jobs(
    sessions: Sequence[Session],
    unsynced: Sequence[SensorFile],
    output_dir: Path,
    window_seconds: int,
    session_roots: dict[int, Path],
) -> list[_Job]:
    jobs: list[_Job] = []
    for session in sessions:
        directory = session_roots[id(session)]
        for item in session.files:
            meta = parse_dat_meta(item.path)
            pos = _slug(meta.posizione, UNKNOWN_POSITION)
            jobs.append(_Job(item=item, dest_dir=directory / pos))
    for item in unsynced:
        meta = parse_dat_meta(item.path)
        pos = _slug(meta.posizione, UNKNOWN_POSITION)
        jobs.append(
            _Job(
                item=item,
                dest_dir=output_dir / UNSYNCED_DIRNAME / pos / item.device_id,
            )
        )
    return jobs


def _plan_session_roots(
    sessions: Sequence[Session],
    output_dir: Path,
    window_seconds: int,
) -> tuple[dict[int, Path], list[ExistingSession], set[Path]]:
    existing = load_existing_sessions(output_dir)
    claimed: set[Path] = set()
    roots: dict[int, Path] = {}
    for session in sessions:
        matched = match_existing(session.start, existing, window_seconds)
        meta = _session_meta(session)
        roots[id(session)] = _allocate_session_root(
            output_dir, meta, matched, claimed
        )
    return roots, existing, claimed


def export_sessions(
    sessions: Sequence[Session],
    unsynced: Sequence[SensorFile],
    output_dir: Path,
    window_seconds: int,
    verify_hash: bool,
    dry_run: bool,
    stats: Stats,
) -> None:
    """Step 1 split fuori dalla USB, step 2 copia nelle cartelle, step 3 RINEX."""
    session_roots, existing, _claimed = _plan_session_roots(
        sessions, output_dir, window_seconds
    )
    jobs = _jobs(sessions, unsynced, output_dir, window_seconds, session_roots)
    staged: dict[int, Path] = {}
    work = output_dir / WORK_DIRNAME

    LOG.info("=== Step 1: split ===")
    if dry_run:
        LOG.info("Dry-run: nessuno split (%d registrazioni)", len(jobs))
    else:
        try:
            splitter = _load_gestus_split()
        except Exception as exc:
            splitter = None
            stats.errors += 1
            LOG.error("gestus_split non disponibile: %s", exc)
        if splitter is not None:
            work.mkdir(parents=True, exist_ok=True)
            for job in jobs:
                _tick(stats, f"Divisione {job.item.path.name}")
                result = _split_one(job, work, splitter, stats)
                if result is not None:
                    staged[id(job)] = result

    LOG.info("=== Step 2: copia nelle cartelle sul Raspberry ===")
    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
    for session in sessions:
        _export_one_session(
            session,
            session_roots[id(session)],
            window_seconds,
            verify_hash,
            dry_run,
            existing,
            stats,
        )
    _export_unsynced(unsynced, output_dir, verify_hash, dry_run, stats)
    if not dry_run:
        for job in jobs:
            staged_dat = staged.get(id(job))
            if staged_dat is None:
                continue
            try:
                _publish_split(staged_dat, job.dest_dir)
            except OSError as exc:
                stats.errors += 1
                LOG.error("Copia prodotti split fallita %s: %s", job.item.path.name, exc)
        for job in jobs:
            try:
                _drop_dat(job.dest_dir / job.item.path.name)
            except OSError as exc:
                stats.errors += 1
                LOG.error("Rimozione .dat fallita %s: %s", job.item.path.name, exc)
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)

    LOG.info("=== Step 3: conversione RINEX ===")
    if dry_run:
        return
    convbin = _find_convbin()
    if convbin is None:
        stats.errors += 1
        LOG.error("convbin non trovato in PATH né in ~/.local/bin")
        return
    for job in jobs:
        _convert_one(job, convbin, stats)


def _export_one_session(
    session: Session,
    directory: Path,
    window_seconds: int,
    verify_hash: bool,
    dry_run: bool,
    existing: list[ExistingSession],
    stats: Stats,
) -> None:
    matched = match_existing(session.start, existing, window_seconds)
    created = matched is None
    meta = _session_meta(session)
    if matched is not None:
        directory = matched.directory
        manifest = matched.manifest
        known_start = min(matched.start, session.start)
        if session.start < matched.start:
            LOG.warning(
                "Il file più vecchio di %s è anteriore alla sessione esistente %s "
                "ma rientra nella finestra: lo aggiungo lì senza rinominare la cartella.",
                session.session_id,
                directory.name,
            )
    else:
        manifest = {}
        known_start = session.start
    session_id = directory.name
    previous = _manifest_index(manifest)
    entries = dict(previous)
    changed = False
    span = (session.files[-1].timestamp - session.files[0].timestamp).total_seconds()
    devices = ", ".join(sorted({item.device_id for item in session.files}))
    LOG.info(
        "Sessione %s (%s / %s): %d file, scarto avvii %.1fs, sensori %s",
        session_id,
        meta.soggetto,
        meta.esperimento,
        len(session.files),
        span,
        devices,
    )
    for item in session.files:
        item_meta = parse_dat_meta(item.path)
        pos = _slug(item_meta.posizione, UNKNOWN_POSITION)
        try:
            stored, did_change = _place_file(
                item,
                directory / pos,
                previous,
                verify_hash,
                dry_run,
                stats,
            )
        except OSError as exc:
            stats.errors += 1
            LOG.error("Copia fallita %s: %s", item.path, exc)
            continue
        if stored is not None:
            stored = dict(stored)
            stored["posizione"] = item_meta.posizione
            stored["device_id"] = item.device_id
            entries[(item.device_id, stored["filename"])] = stored
        changed = changed or did_change
    if dry_run:
        if created and changed:
            stats.sessions_created += 1
        elif changed:
            stats.sessions_updated += 1
        return
    if not changed:
        return
    start = known_start
    for item in session.files:
        if item.timestamp < start:
            start = item.timestamp
    payload = _build_manifest(session_id, start, window_seconds, entries, meta)
    try:
        _write_json_atomic(directory / "session_manifest.json", payload)
    except OSError as exc:
        stats.errors += 1
        LOG.error("Manifest non scritto %s: %s", directory, exc)
        return
    if created:
        stats.sessions_created += 1
        existing.append(ExistingSession(directory=directory, start=start, manifest=payload))
    else:
        stats.sessions_updated += 1
    if not any(directory.rglob("*.dat")) and created:
        _remove_empty_tree(directory)


def _place_file(
    item: SensorFile,
    device_dir: Path,
    previous: dict[tuple[str, str], dict],
    verify_hash: bool,
    dry_run: bool,
    stats: Stats,
) -> tuple[Optional[dict], bool]:
    """Copia o salta un file. Ritorna la voce di manifest e se la sessione cambia."""
    _tick(stats, f"Copia {item.path.name}")
    if _extracted(device_dir / item.path.name):
        stats.skipped += 1
        LOG.debug("Già diviso, salto %s", item.path.name)
        old = previous.get((item.device_id, item.path.name))
        if old is not None:
            return _entry_from_existing(old, None), False
        return _file_entry(item, item.path.name, item.size, "", ""), False
    dest, skip = _allocate_destination(device_dir, item.path.name, item.path, verify_hash)
    if skip:
        stats.skipped += 1
        LOG.debug("Già presente, salto %s", dest)
        old = previous.get((item.device_id, dest.name))
        if old is not None:
            return _entry_from_existing(old, None if dry_run else dest), False
        if dry_run:
            return _file_entry(item, dest.name, item.size, "", ""), False
        return (
            _file_entry(item, dest.name, dest.stat().st_size, sha256_file(dest), _now()),
            True,
        )
    if dry_run:
        stats.copied += 1
        LOG.info("  copia %s -> %s/%s", item.path, item.device_id, dest.name)
        return _file_entry(item, dest.name, item.size, "", ""), True
    try:
        size, digest = atomic_copy(item.path, dest, verify_hash)
    except OSError:
        partial = dest.with_name(dest.name + ".tmp")
        if partial.exists():
            try:
                partial.unlink()
            except OSError as cleanup_error:
                LOG.error("Impossibile rimuovere %s: %s", partial, cleanup_error)
        raise
    stats.copied += 1
    LOG.info("Copiato %s -> %s (%d byte)", item.path.name, dest, size)
    return _file_entry(item, dest.name, size, digest, _now()), True


def _file_entry(
    item: SensorFile,
    filename: str,
    size: int,
    digest: str,
    copied_at: str,
) -> dict:
    return {
        "filename": filename,
        "size_bytes": size,
        "sha256": digest,
        "source_timestamp": _iso_ms(item.timestamp),
        "copied_at": copied_at,
    }


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _export_unsynced(
    files: Sequence[SensorFile],
    output_dir: Path,
    verify_hash: bool,
    dry_run: bool,
    stats: Stats,
) -> None:
    ordered = sorted(files, key=lambda item: (item.device_id, item.timestamp, item.path.name))
    for item in ordered:
        LOG.warning(
            "Timestamp non sincronizzato (anno %s), cartella %s: %s",
            item.timestamp.year,
            UNSYNCED_DIRNAME,
            item.path.name,
        )
        device_dir = output_dir / UNSYNCED_DIRNAME / item.device_id
        try:
            dest, skip = _allocate_destination(device_dir, item.path.name, item.path, verify_hash)
        except OSError as exc:
            stats.errors += 1
            LOG.error("Destinazione non assegnata per %s: %s", item.path, exc)
            continue
        if skip:
            stats.skipped += 1
            LOG.debug("Già presente, salto %s", dest)
            continue
        if dry_run:
            stats.copied += 1
            stats.unsynced_copied += 1
            LOG.info("  copia %s -> %s/%s/%s", item.path, UNSYNCED_DIRNAME, item.device_id, dest.name)
            continue
        try:
            size, _digest = atomic_copy(item.path, dest, verify_hash)
        except OSError as exc:
            stats.errors += 1
            LOG.error("Copia fallita %s: %s", item.path, exc)
            continue
        stats.copied += 1
        stats.unsynced_copied += 1
        LOG.info("Copiato (orario non sincronizzato) %s -> %s (%d byte)", item.path.name, dest, size)


class _Progress:
    """Righe ``PROGRESS fatti/totale messaggio`` lette dal launcher."""

    def __init__(self, steps: int):
        self.total = max(steps, 1)
        self.n = 0

    def tick(self, message: str) -> None:
        self.n = min(self.n + 1, self.total)
        print(f"PROGRESS {self.n}/{self.total} {message}", flush=True)


def _tick(stats: Stats, message: str) -> None:
    progress = stats.progress
    if progress is not None:
        progress.tick(message)


def brief_summary(stats: Stats) -> str:
    """Poche righe per la finestra del launcher."""
    lines = ["Estrazione completata" if stats.errors == 0 else "Estrazione con errori"]
    if stats.day:
        year, month, day = stats.day.split("-")
        lines.append(f"{int(day)} {_MONTHS[int(month) - 1]} {year}")
    lines.append(f"Chiavette: {stats.usb_mounted}")
    if stats.usb_unmounted:
        lines.append("Non montate: " + ", ".join(stats.unmounted_devices))
    lines.append(f"Registrazioni: {stats.copied + stats.skipped}")
    lines.append(f"Nuove: {stats.copied}")
    lines.append(f"Già presenti: {stats.skipped}")
    lines.append(f"Divise: {stats.split_done}")
    if stats.split_truncated:
        lines.append(f"Code troncate: {stats.split_truncated}")
    lines.append(f"RINEX: {stats.converted}")
    lines.append(f"Errori: {stats.errors}")
    return "\n".join(lines)


def log_summary(stats: Stats, dry_run: bool) -> None:
    if dry_run:
        created_label = "Sessioni da creare"
        updated_label = "Sessioni da aggiornare"
        copied_label = "File da copiare"
        skipped_label = "File già presenti"
        unsynced_label = "Di cui con orario non sincronizzato"
        header = "--- Riepilogo (dry-run, nessun file scritto) ---"
    else:
        created_label = "Sessioni create"
        updated_label = "Sessioni aggiornate"
        copied_label = "File copiati"
        skipped_label = "File saltati"
        unsynced_label = "Di cui con orario non sincronizzato"
        header = "--- Riepilogo ---"
    unmounted = ", ".join(stats.unmounted_devices) if stats.unmounted_devices else "nessuno"
    LOG.info(
        "\n".join(
            [
                header,
                f"USB montati: {stats.usb_mounted}",
                f"USB non montati: {stats.usb_unmounted} ({unmounted})",
                f"{created_label}: {stats.sessions_created}",
                f"{updated_label}: {stats.sessions_updated}",
                f"{copied_label}: {stats.copied}",
                f"{skipped_label}: {stats.skipped}",
                f"{unsynced_label}: {stats.unsynced_copied}",
                f"File ignorati: {stats.ignored}",
                *(
                    [f"Giorno: {stats.day}", f"File di altri giorni: {stats.outside_date}"]
                    if stats.day
                    else []
                ),
                f"File divisi: {stats.split_done}",
                f"Di cui con coda troncata: {stats.split_truncated}",
                f"RINEX creati: {stats.converted}",
                f"Errori: {stats.errors}",
            ]
        )
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose, args.log_file, args.brief)
    if args.output_dir.exists() and not args.output_dir.is_dir():
        LOG.error("--output-dir non è una cartella: %s", args.output_dir)
        return 2
    if args.usb_roots:
        roots = list(args.usb_roots)
        unmounted: list[str] = []
    else:
        roots, unmounted = detect_usb_mounts()
    for device in unmounted:
        LOG.warning("Dispositivo USB collegato ma non montato: %s", device)
    if not roots:
        LOG.warning("Nessuna memoria USB montata da scansionare")
    files, ignored, errors = scan_roots(roots, args.output_dir)
    day = args.date
    files, outside_date = select_day(files, day)
    if day is not None:
        LOG.info(
            "Giorno %s: %d registrazioni, %d di altri giorni",
            day.isoformat(),
            len(files),
            outside_date,
        )
        if not files:
            LOG.warning("Nessuna registrazione per il %s", day.isoformat())
    synced, unsynced = partition_clock(files)
    sessions = cluster_sessions(synced, args.window_seconds)
    stats = Stats(
        usb_mounted=len(roots),
        usb_unmounted=len(unmounted),
        unmounted_devices=unmounted,
        ignored=ignored,
        day="" if day is None else day.isoformat(),
        outside_date=outside_date,
        errors=errors,
        progress=_Progress(len(files) * 3) if args.brief and files else None,
    )
    if args.brief and not files:
        print("PROGRESS 1/1 Nessuna registrazione per questo giorno", flush=True)
    export_sessions(
        sessions,
        unsynced,
        args.output_dir,
        args.window_seconds,
        args.verify_hash,
        args.dry_run,
        stats,
    )
    log_summary(stats, args.dry_run)
    if args.brief:
        print(brief_summary(stats), flush=True)
    return 1 if stats.errors else 0


if __name__ == "__main__":
    sys.exit(main())
