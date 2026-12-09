#!/usr/bin/env python3
"""Crea una Recording sulla piattaforma Gestus a partire da una cartella REC_*.

Fase 1: login Keycloak, ensure Subject/Device, POST /api/v1/recording/create.
Non carica file (RINEX/IMU = fase 2).

Credenziali: ~/.config/gestus/platform.env
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import socket
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

LOG = logging.getLogger("create_platform_session")

DEFAULT_ENV = Path.home() / ".config" / "gestus" / "platform.env"
MARKER_NAME = ".platform_session.json"
JSON_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        raise SystemExit(f"File credenziali mancante: {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        env[key.strip()] = val.strip()
    for required in ("PLATFORM_BASE_URL", "PLATFORM_USERNAME", "PLATFORM_PASSWORD"):
        if not env.get(required):
            raise SystemExit(f"Manca {required} in {path}")
    return env


def http_json(
    method: str,
    url: str,
    token: Optional[str] = None,
    body: Any = None,
    timeout: float = 30.0,
) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail[:800]}") from exc


def login(base: str, username: str, password: str) -> str:
    data = http_json(
        "POST",
        f"{base}/api/v1/auth/login",
        body={"username": username, "password": password},
    )
    token = (data or {}).get("access_token")
    if not token:
        raise RuntimeError(f"Login senza access_token: {data}")
    return token


def primary_ip() -> str:
    """IP preferito: VPN tun0 se presente, altrimenti eth."""
    try:
        import json as _json
        import subprocess

        out = subprocess.check_output(
            ["ip", "-j", "-4", "addr", "show"], text=True, timeout=5
        )
        ifaces = _json.loads(out)
        by_name = {i.get("ifname"): i for i in ifaces}
        for name in ("tun0", "eth0", "en0"):
            iface = by_name.get(name)
            if not iface:
                continue
            for addr in iface.get("addr_info") or []:
                if addr.get("family") == "inet" and addr.get("local"):
                    return addr["local"]
        for iface in ifaces:
            if iface.get("ifname") == "lo":
                continue
            for addr in iface.get("addr_info") or []:
                if addr.get("family") == "inet" and addr.get("local"):
                    return addr["local"]
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def list_all(base: str, token: str, resource: str) -> list[dict]:
    data = http_json("GET", f"{base}/api/v1/{resource}/all", token=token)
    if data is None:
        return []
    if isinstance(data, list):
        return data
    raise RuntimeError(f"Risposta inattesa da {resource}/all: {type(data)}")


def ensure_device(base: str, token: str, name: str, ip: str) -> dict:
    devices = list_all(base, token, "device")
    for dev in devices:
        if (dev.get("name") or "").strip() == name:
            LOG.info("Device esistente id=%s name=%s ip=%s", dev.get("id"), name, dev.get("ip"))
            return dev
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    created = http_json(
        "POST",
        f"{base}/api/v1/device/create",
        token=token,
        body={
            "name": name,
            "description": f"Docking {socket.gethostname()}",
            "date": today,
            "ip": ip,
        },
    )
    if not isinstance(created, dict) or created.get("id") is None:
        # alcuni backend restituiscono solo id o void: rilascia lista
        devices = list_all(base, token, "device")
        for dev in devices:
            if (dev.get("name") or "").strip() == name:
                return dev
        raise RuntimeError(f"device/create senza id utile: {created}")
    LOG.info("Device creato id=%s name=%s", created.get("id"), name)
    return created


def parse_subject_from_headers(session_dir: Path) -> dict[str, Any]:
    """Cerca un JSON soggetto nelle note header; altrimenti name da testo libero."""
    for header in sorted(session_dir.rglob("*_header.txt")):
        text = header.read_text(encoding="utf-8", errors="replace")
        # blocco Recording Information
        m = re.search(
            r"Recording Information\s*-+\s*(.*?)\nCRC:",
            text,
            re.DOTALL | re.IGNORECASE,
        )
        block = m.group(1) if m else text
        for jm in JSON_RE.finditer(block):
            try:
                obj = json.loads(jm.group(0))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and (
                "nome" in obj or "name" in obj or "esperimento" in obj or "id" in obj
            ):
                return obj
        # testo libero dopo device position
        lines = [
            ln.strip()
            for ln in block.splitlines()
            if ln.strip() and not ln.lower().startswith("device position")
        ]
        if lines:
            # prima riga non vuota come nome grezzo (es. "Monica Corsa veloce")
            return {"_free_notes": "\n".join(lines), "_guess_name": lines[0].split()[0]}
    return {}


def _keycloak_token(value: str) -> str:
    """Normalizza un pezzo di username Keycloak: ascii lowercase senza spazi."""
    folded = unicodedata.normalize("NFKD", value.strip().lower())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", folded)


def keycloak_from_nome_cognome(nome: str, cognome: str) -> str:
    """Default Keycloak username: nome.cognome."""
    n = _keycloak_token(nome)
    c = _keycloak_token(cognome)
    if not n or not c:
        raise ValueError("nome e cognome obbligatori per il default keycloak nome.cognome")
    return f"{n}.{c}"


def resolve_subject_identity(
    env: dict[str, str], hint: dict[str, Any]
) -> tuple[str, str, str]:
    """Ritorna (display_name, keycloak, source_note).

    keycloak: PLATFORM_SUBJECT_KEYCLOAK se impostato, altrimenti nome.cognome
    da env/hint (nome+cognome, oppure due parole in name/nome).
    """
    keycloak_env = (env.get("PLATFORM_SUBJECT_KEYCLOAK") or "").strip()
    nome = (env.get("PLATFORM_SUBJECT_NOME") or "").strip()
    cognome = (env.get("PLATFORM_SUBJECT_COGNOME") or "").strip()
    name = (env.get("PLATFORM_SUBJECT_NAME") or "").strip()

    if not nome and hint.get("nome"):
        nome = str(hint["nome"]).strip()
    if not cognome and hint.get("cognome"):
        cognome = str(hint["cognome"]).strip()
    if not cognome and hint.get("surname"):
        cognome = str(hint["surname"]).strip()
    if not cognome and hint.get("lastname"):
        cognome = str(hint["lastname"]).strip()
    if not name and hint.get("name"):
        name = str(hint["name"]).strip()
    if not name and hint.get("_guess_name"):
        name = str(hint["_guess_name"]).strip()

    # "Elena Rossi" / "Elena" in un solo campo
    if name and (not nome or not cognome):
        parts = name.split()
        if not nome and parts:
            nome = parts[0]
        if not cognome and len(parts) >= 2:
            cognome = " ".join(parts[1:])

    display = name or " ".join(p for p in (nome, cognome) if p).strip()

    if keycloak_env:
        return display or keycloak_env, keycloak_env, "PLATFORM_SUBJECT_KEYCLOAK"

    if not nome or not cognome:
        raise SystemExit(
            "Per creare/selezionare il subject serve nome e cognome "
            "(default keycloak = nome.cognome). Imposta "
            "PLATFORM_SUBJECT_NOME + PLATFORM_SUBJECT_COGNOME, oppure "
            "PLATFORM_SUBJECT_NAME=\"Nome Cognome\", oppure "
            "PLATFORM_SUBJECT_KEYCLOAK esplicito in platform.env "
            "(o JSON nome/cognome nelle note header)."
        )

    keycloak = keycloak_from_nome_cognome(nome, cognome)
    if not display:
        display = f"{nome} {cognome}".strip()
    return display, keycloak, "nome.cognome"


def ensure_subject(
    base: str,
    token: str,
    env: dict[str, str],
    hint: dict[str, Any],
) -> dict:
    subjects = list_all(base, token, "subject")
    name, keycloak, kc_source = resolve_subject_identity(env, hint)
    LOG.info("Subject target name=%s keycloak=%s (da %s)", name, keycloak, kc_source)

    for sub in subjects:
        if (sub.get("keycloak") or "").strip() == keycloak:
            LOG.info("Subject esistente id=%s keycloak=%s", sub.get("id"), keycloak)
            return sub
    if name:
        for sub in subjects:
            if (sub.get("name") or "").strip().lower() == name.lower():
                LOG.info("Subject esistente id=%s name=%s", sub.get("id"), sub.get("name"))
                return sub

    sex_map = {"M": "MALE", "F": "FEMALE", "MALE": "MALE", "FEMALE": "FEMALE", "OTHER": "OTHER"}
    sex_raw = str(hint.get("sesso") or hint.get("sex") or "OTHER").upper()
    # ponytail: API subject/create risponde 500 senza height/weight; default neutri finché
    # header/env non li forniscono. Upgrade: validazione esplicita o campi obbligatori in UI.
    height = hint.get("altezza") or hint.get("height") or env.get("PLATFORM_SUBJECT_HEIGHT") or 1.70
    weight = hint.get("peso") or hint.get("weight") or env.get("PLATFORM_SUBJECT_WEIGHT") or 70.0
    try:
        height = float(height)
        weight = float(weight)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"height/weight non numerici: {exc}") from exc

    body = {
        "name": name or keycloak,
        "keycloak": keycloak,
        "height": height,
        "weight": weight,
        "sex": sex_map.get(sex_raw, "OTHER"),
        "notes": hint.get("_free_notes") or hint.get("notes"),
    }
    body = {k: v for k, v in body.items() if v is not None and v != ""}
    created = http_json("POST", f"{base}/api/v1/subject/create", token=token, body=body)
    if isinstance(created, dict) and created.get("id") is not None:
        LOG.info("Subject creato id=%s keycloak=%s", created.get("id"), keycloak)
        return created
    subjects = list_all(base, token, "subject")
    for sub in subjects:
        if (sub.get("keycloak") or "").strip() == keycloak:
            return sub
    raise RuntimeError(f"subject/create senza id utile: {created}")


def load_manifest(session_dir: Path) -> dict:
    path = session_dir / "session_manifest.json"
    if not path.is_file():
        raise SystemExit(f"Manca session_manifest.json in {session_dir}")
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_ts(value: str) -> datetime:
    """Accetta ISO locale o con Z."""
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _rinex_obs_time(line: str) -> Optional[datetime]:
    """Parse ``TIME OF FIRST/LAST OBS`` RINEX 3 (UTC/GPS wall time as UTC)."""
    #  2026    11    25    12    05   40.3000000     GPS         TIME OF FIRST OBS
    m = re.match(
        r"^\s*(\d{4})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2})\s+(\d{1,2}(?:\.\d*)?)",
        line,
    )
    if not m:
        return None
    year, month, day, hour, minute = map(int, m.group(1, 2, 3, 4, 5))
    second = float(m.group(6))
    sec = int(second)
    micro = int(round((second - sec) * 1_000_000))
    if micro == 1_000_000:
        sec += 1
        micro = 0
    return datetime(year, month, day, hour, minute, sec, micro, tzinfo=timezone.utc)


def rinex_span(session_dir: Path) -> tuple[Optional[datetime], Optional[datetime]]:
    """Min FIRST OBS / max LAST OBS su tutti i ``*_gnss.obs`` della sessione."""
    first: Optional[datetime] = None
    last: Optional[datetime] = None
    for obs in session_dir.rglob("*_gnss.obs"):
        try:
            with obs.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    label = line[60:80].strip() if len(line) >= 60 else ""
                    if label == "TIME OF FIRST OBS":
                        dt = _rinex_obs_time(line)
                        if dt and (first is None or dt < first):
                            first = dt
                    elif label == "TIME OF LAST OBS":
                        dt = _rinex_obs_time(line)
                        if dt and (last is None or dt > last):
                            last = dt
                    elif label == "END OF HEADER":
                        break
        except OSError as exc:
            LOG.warning("Lettura RINEX fallita %s: %s", obs, exc)
    return first, last


def recording_times(
    manifest: dict, session_dir: Path
) -> tuple[str, Optional[str], Optional[int]]:
    """Preferisce span RINEX; fallback timestamps filename (trattati come UTC)."""
    rinex_first, rinex_last = rinex_span(session_dir)
    if rinex_first is not None:
        start = rinex_first
        end = rinex_last if rinex_last is not None and rinex_last > rinex_first else None
    else:
        start = _parse_ts(manifest["start_timestamp"])
        end = None
        for sensor in manifest.get("sensors") or []:
            for f in sensor.get("files") or []:
                ts = f.get("source_timestamp")
                if not ts:
                    continue
                dt = _parse_ts(ts)
                if end is None or dt > end:
                    end = dt
        if end is not None and end <= start:
            end = None

    started = _fmt_utc(start)
    ended = _fmt_utc(end) if end is not None else None
    duration = max(0, int((end - start).total_seconds())) if end is not None else None
    return started, ended, duration


def recording_body(
    subject: dict,
    device: dict,
    n_devices: int,
    started_at: str,
    ended_at: Optional[str],
    duration: Optional[int],
) -> dict[str, Any]:
    """RecordingDto completo: senza deviceName/deviceIp la UI mostra Unknown Device."""
    body: dict[str, Any] = {
        "subjectId": int(subject["id"]),
        "subjectName": subject.get("name") or "",
        "deviceId": int(device["id"]),
        "deviceName": device.get("name") or "",
        "deviceIp": device.get("ip") or primary_ip(),
        "numberOfDevices": n_devices,
        "dockingCalibrationIntervals": 0,
        "onBodyCalibrationIntervals": 0,
        "recordingStartedAt": started_at,
    }
    if ended_at is not None:
        body["recordingEndedAt"] = ended_at
    if duration is not None:
        body["durationSeconds"] = duration
    return body


def create_recording(
    base: str,
    token: str,
    subject: dict,
    device: dict,
    n_devices: int,
    started_at: str,
    ended_at: Optional[str],
    duration: Optional[int],
) -> dict:
    body = recording_body(subject, device, n_devices, started_at, ended_at, duration)
    created = http_json("POST", f"{base}/api/v1/recording/create", token=token, body=body)
    if isinstance(created, dict) and created.get("id") is not None:
        return created
    recordings = list_all(base, token, "recording")
    for rec in sorted(recordings, key=lambda r: r.get("id") or 0, reverse=True):
        if (
            rec.get("subjectId") == int(subject["id"])
            and rec.get("deviceId") == int(device["id"])
            and (rec.get("recordingStartedAt") or "").startswith(started_at[:19])
        ):
            return rec
    raise RuntimeError(f"recording/create senza id utile: {created}")


def update_recording(
    base: str,
    token: str,
    recording_id: int,
    subject: dict,
    device: dict,
    n_devices: int,
    started_at: str,
    ended_at: Optional[str],
    duration: Optional[int],
) -> dict:
    body = recording_body(subject, device, n_devices, started_at, ended_at, duration)
    updated = http_json(
        "PUT",
        f"{base}/api/v1/recording/update/{recording_id}",
        token=token,
        body=body,
    )
    if isinstance(updated, dict) and updated.get("id") is not None:
        return updated
    got = http_json("GET", f"{base}/api/v1/recording/{recording_id}", token=token)
    if isinstance(got, dict):
        return got
    raise RuntimeError(f"recording/update/{recording_id} senza risposta utile: {updated}")


def write_marker(session_dir: Path, payload: dict) -> Path:
    path = session_dir / MARKER_NAME
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def run(session_dir: Path, env_path: Path, force: bool, repair: bool) -> int:
    env = load_env(env_path)
    base = env["PLATFORM_BASE_URL"].rstrip("/")
    marker_path = session_dir / MARKER_NAME
    existing_id: Optional[int] = None
    if marker_path.is_file():
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        existing_id = marker.get("recordingId")
        if not force and not repair:
            LOG.info(
                "Sessione già registrata (recordingId=%s). "
                "Usa --repair per aggiornare o --force per crearne un'altra.",
                existing_id,
            )
            print(json.dumps(marker, indent=2))
            return 0

    manifest = load_manifest(session_dir)
    sensors = manifest.get("sensors") or []
    n_devices = len(sensors)
    if n_devices < 1:
        raise SystemExit(f"Nessun sensore in manifest: {session_dir}")

    device_name = (env.get("PLATFORM_DEVICE_NAME") or "DockingStation").strip()
    hint = parse_subject_from_headers(session_dir)

    LOG.info("Login su %s ...", base)
    token = login(base, env["PLATFORM_USERNAME"], env["PLATFORM_PASSWORD"])
    # aggiorna IP del device riusato con IP corrente (VPN)
    device = ensure_device(base, token, device_name, primary_ip())
    if device.get("ip") != primary_ip():
        device = {**device, "ip": primary_ip()}
    subject = ensure_subject(base, token, env, hint)
    started, ended, duration = recording_times(manifest, session_dir)

    if repair and existing_id is not None and not force:
        LOG.info(
            "Aggiorno recordingId=%s subjectId=%s device=%s start=%s end=%s dur=%s",
            existing_id,
            subject["id"],
            device.get("name"),
            started,
            ended,
            duration,
        )
        recording = update_recording(
            base, token, int(existing_id), subject, device, n_devices, started, ended, duration
        )
    else:
        LOG.info(
            "Creo recording subjectId=%s deviceId=%s sensors=%s start=%s end=%s dur=%s",
            subject["id"],
            device["id"],
            n_devices,
            started,
            ended,
            duration,
        )
        recording = create_recording(
            base, token, subject, device, n_devices, started, ended, duration
        )

    marker = {
        "session_id": manifest.get("session_id") or session_dir.name,
        "recordingId": recording.get("id"),
        "subjectId": subject.get("id"),
        "subjectName": subject.get("name"),
        "deviceId": device.get("id"),
        "deviceName": device.get("name"),
        "deviceIp": device.get("ip") or primary_ip(),
        "numberOfDevices": n_devices,
        "recordingStartedAt": started,
        "recordingEndedAt": ended,
        "durationSeconds": duration,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "platformBaseUrl": base,
    }
    write_marker(session_dir, marker)
    LOG.info("OK recordingId=%s -> %s", marker["recordingId"], marker_path)
    print(json.dumps(marker, indent=2))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--session-dir",
        type=Path,
        required=True,
        help="Cartella REC_* con session_manifest.json",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV,
        help=f"Credenziali (default {DEFAULT_ENV})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Crea una nuova recording anche se esiste .platform_session.json",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="Aggiorna la recording già presente nel marker (device/durata/orari)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    session_dir = args.session_dir.expanduser().resolve()
    if not session_dir.is_dir():
        raise SystemExit(f"Cartella sessione inesistente: {session_dir}")
    try:
        return run(session_dir, args.env_file.expanduser(), args.force, args.repair)
    except Exception as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
