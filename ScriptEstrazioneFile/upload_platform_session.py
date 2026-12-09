#!/usr/bin/env python3
"""Upload cartella sessione pp_sw su MinIO (recording già creata).

1. prepare_platform_session → REC_*/upload_staging/ ({segment}.obs/.bin + metadata)
2. Path da GET /api/v1/recording/insights/{id} → parent di outputPrefix
3. PUT di tutti i file staging (metadata.json incluso; tipico trigger webhook)

base.obs: TODO. Richiede .platform_session.json e MINIO_* in platform.env.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import mimetypes
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import create_platform_session as cps  # noqa: E402
import prepare_platform_session as prep  # noqa: E402

LOG = logging.getLogger("upload_platform_session")

UPLOAD_MARKER = ".platform_upload.json"
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}


def require_minio(env: dict[str, str]) -> tuple[str, str, str, str]:
    endpoint = (env.get("MINIO_ENDPOINT") or "").rstrip("/")
    access = (env.get("MINIO_ACCESS_KEY") or "").strip()
    secret = (env.get("MINIO_SECRET_KEY") or "").strip()
    bucket = (env.get("MINIO_BUCKET") or "recordings").strip()
    missing = [
        name
        for name, val in (
            ("MINIO_ENDPOINT", endpoint),
            ("MINIO_ACCESS_KEY", access),
            ("MINIO_SECRET_KEY", secret),
        )
        if not val
    ]
    if missing:
        raise SystemExit(f"Mancano in platform.env: {', '.join(missing)}")
    return endpoint, access, secret, bucket


class MinioS3:
    """Client S3 minimo (path-style) per MinIO, solo stdlib."""

    def __init__(self, endpoint: str, access: str, secret: str, bucket: str):
        self.endpoint = endpoint.rstrip("/")
        self.access = access
        self.secret = secret
        self.bucket = bucket
        self.host = self.endpoint.split("://", 1)[1]
        self.region = "us-east-1"

    def _sign(
        self,
        method: str,
        path: str,
        query: list[tuple[str, str]],
        body: bytes,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> tuple[str, dict[str, str]]:
        payload_hash = hashlib.sha256(body).hexdigest()
        amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        date_stamp = amz_date[:8]
        pairs = [
            (
                urllib.parse.quote(k, safe="-_.~"),
                urllib.parse.quote(str(v), safe="-_.~"),
            )
            for k, v in query
        ]
        pairs.sort()
        canonical_qs = "&".join(f"{k}={v}" for k, v in pairs)

        headers = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v
        signed = ";".join(sorted(headers))
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
        canonical_request = "\n".join(
            [method, path, canonical_qs, canonical_headers, signed, payload_hash]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _hmac(("AWS4" + self.secret).encode("utf-8"), date_stamp)
        k_region = _hmac(k_date, self.region)
        k_service = _hmac(k_region, "s3")
        k_signing = _hmac(k_service, "aws4_request")
        signature = hmac.new(
            k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        authorization = (
            f"AWS4-HMAC-SHA256 Credential={self.access}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}"
        )
        url = self.endpoint + path + (("?" + canonical_qs) if canonical_qs else "")
        req_headers = {
            "Host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": authorization,
        }
        if extra_headers:
            req_headers.update(extra_headers)
        return url, req_headers

    @staticmethod
    def _object_path(bucket: str, key: str) -> str:
        parts = [urllib.parse.quote(bucket, safe="-_.~")]
        for seg in key.split("/"):
            parts.append(urllib.parse.quote(seg, safe="-_.~"))
        return "/" + "/".join(parts)

    def head_size(self, key: str) -> Optional[int]:
        path = self._object_path(self.bucket, key)
        url, headers = self._sign("HEAD", path, [], b"")
        req = urllib.request.Request(url, headers=headers, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                cl = resp.headers.get("Content-Length")
                return int(cl) if cl is not None else 0
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise RuntimeError(f"HEAD {key} -> HTTP {exc.code}") from exc

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        path = self._object_path(self.bucket, key)
        url, headers = self._sign(
            "PUT",
            path,
            [],
            data,
            extra_headers={"Content-Type": content_type},
        )
        headers["Content-Length"] = str(len(data))
        req = urllib.request.Request(url, data=data, headers=headers, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                if resp.status not in (200, 201):
                    raise RuntimeError(f"PUT {key} -> HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"PUT {key} -> HTTP {exc.code}: {detail[:500]}") from exc

    def put_file(self, key: str, local: Path) -> None:
        ctype = mimetypes.guess_type(local.name)[0] or "application/octet-stream"
        self.put_bytes(key, local.read_bytes(), ctype)

    def list_prefix(self, prefix: str) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        token: Optional[str] = None
        while True:
            query: list[tuple[str, str]] = [
                ("list-type", "2"),
                ("prefix", prefix),
                ("max-keys", "1000"),
            ]
            if token:
                query.append(("continuation-token", token))
            path = self._object_path(self.bucket, "")
            # ListObjects is on bucket root: /bucket
            path = "/" + urllib.parse.quote(self.bucket, safe="-_.~")
            url, headers = self._sign("GET", path, query, b"")
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=60) as resp:
                root = ET.fromstring(resp.read())
            for node in root.findall("s3:Contents", S3_NS):
                key = node.findtext("s3:Key", default="", namespaces=S3_NS)
                size = int(node.findtext("s3:Size", default="0", namespaces=S3_NS))
                if key:
                    out.append((key, size))
            truncated = root.findtext("s3:IsTruncated", default="false", namespaces=S3_NS)
            if truncated.lower() != "true":
                break
            token = root.findtext(
                "s3:NextContinuationToken", default="", namespaces=S3_NS
            )
            if not token:
                break
        return out


def recording_prefix_from_insights(insights: dict[str, Any]) -> tuple[str, str]:
    """Da insights.outputPrefix → (recording_prefix, output_prefix).

    outputPrefix tipico: ``user/Subject/152/output/``
    recording_prefix:     ``user/Subject/152/``
    """
    output_prefix = (insights.get("outputPrefix") or "").strip()
    if not output_prefix:
        raise RuntimeError(f"insights senza outputPrefix: {insights!r}")
    if not output_prefix.endswith("/"):
        output_prefix += "/"
    if output_prefix.endswith("output/"):
        recording_prefix = output_prefix[: -len("output/")]
    else:
        # fallback: usa così com'è
        recording_prefix = output_prefix
    return recording_prefix, output_prefix


def fetch_recording_insights(base: str, token: str, recording_id: int) -> dict[str, Any]:
    data = cps.http_json(
        "GET", f"{base}/api/v1/recording/insights/{recording_id}", token=token
    )
    if not isinstance(data, dict):
        raise RuntimeError(f"insights/{recording_id} risposta non oggetto: {data!r}")
    return data


def resolve_subject_key(
    base: str, token: str, marker: dict[str, Any], rec_meta: dict[str, Any]
) -> str:
    """Keycloak del subject (campo metadata.subject); fallback al nome."""
    sid = rec_meta.get("subjectId") or marker.get("subjectId")
    if sid is not None:
        sub = cps.http_json("GET", f"{base}/api/v1/subject/{sid}", token=token)
        if isinstance(sub, dict):
            key = (sub.get("keycloak") or "").strip()
            if key:
                return key
            name = (sub.get("name") or "").strip()
            if name:
                return name
    name = (rec_meta.get("subjectName") or marker.get("subjectName") or "").strip()
    if name:
        return name
    raise SystemExit("Impossibile determinare metadata.subject (keycloak/nome)")


def load_marker(session_dir: Path) -> dict[str, Any]:
    path = session_dir / cps.MARKER_NAME
    if not path.is_file():
        raise SystemExit(
            f"Manca {cps.MARKER_NAME}: esegui prima create_platform_session.py"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _put_one(
    s3: MinioS3,
    key: str,
    *,
    local: Path,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    payload = local.read_bytes()
    size = local.stat().st_size
    src = str(local)
    ctype = mimetypes.guess_type(local.name)[0] or "application/octet-stream"

    remote_size = None if force else s3.head_size(key)
    if remote_size is not None and remote_size == size and not force:
        LOG.info("SKIP (già presente, size=%s) %s", size, key)
        return {"key": key, "local": src, "bytes": size, "status": "skipped"}
    if dry_run:
        LOG.info("DRY-RUN PUT %s (%s bytes)", key, size)
        return {"key": key, "local": src, "bytes": size, "status": "dry-run"}
    LOG.info("PUT %s (%s bytes) ...", key, size)
    s3.put_bytes(key, payload, ctype)
    LOG.info("OK %s", key)
    return {"key": key, "local": src, "bytes": size, "status": "uploaded"}


def run(session_dir: Path, env_path: Path, dry_run: bool, force: bool) -> int:
    env = cps.load_env(env_path)
    endpoint, access, secret, bucket = require_minio(env)
    marker = load_marker(session_dir)
    recording_id = marker.get("recordingId")
    if recording_id is None:
        raise SystemExit(
            f"Marker senza recordingId: {session_dir / cps.MARKER_NAME}"
        )

    base = env["PLATFORM_BASE_URL"].rstrip("/")
    LOG.info("Login + insights recordingId=%s ...", recording_id)
    token = cps.login(base, env["PLATFORM_USERNAME"], env["PLATFORM_PASSWORD"])
    insights = fetch_recording_insights(base, token, int(recording_id))
    prefix, output_prefix = recording_prefix_from_insights(insights)
    rec_meta = insights.get("recording") or {}
    username = rec_meta.get("username") or marker.get("username")
    subject_name = rec_meta.get("subjectName") or marker.get("subjectName")
    subject_key = resolve_subject_key(base, token, marker, rec_meta)
    sid = rec_meta.get("subjectId") or marker.get("subjectId")
    extra = prep.subject_extra_from_api(
        base, token, int(sid) if sid is not None else None
    )

    LOG.info("Prepare staging (contratto pp_sw, senza base.obs)...")
    staging, metadata = prep.prepare_staging(session_dir, subject_key, extra)

    # metadata.json per ultimo (trigger webhook tipico)
    files = sorted(
        (p for p in staging.iterdir() if p.is_file() and p.name != "metadata.json"),
        key=lambda p: p.name,
    )
    meta_path = staging / "metadata.json"
    if not meta_path.is_file():
        raise SystemExit(f"Manca metadata.json in {staging}")

    s3 = MinioS3(endpoint, access, secret, bucket)
    results: list[dict[str, Any]] = []
    LOG.info(
        "Upload -> s3://%s/%s (outputPrefix API=%s, %d file)",
        bucket,
        prefix,
        output_prefix,
        len(files) + 1,
    )

    for local in files:
        results.append(
            _put_one(
                s3,
                prefix + local.name,
                local=local,
                dry_run=dry_run,
                force=force,
            )
        )
    results.append(
        _put_one(
            s3,
            prefix + "metadata.json",
            local=meta_path,
            dry_run=dry_run,
            force=True,
        )
    )

    report = {
        "session_id": marker.get("session_id") or session_dir.name,
        "recordingId": int(recording_id),
        "subjectName": subject_name,
        "subjectKeycloak": subject_key,
        "username": username,
        "bucket": bucket,
        "prefix": prefix,
        "outputPrefix": output_prefix,
        "endpoint": endpoint,
        "staging": str(staging),
        "metadata": metadata,
        "uploadedAt": datetime.now(timezone.utc).isoformat(),
        "files": results,
    }
    out = session_dir / UPLOAD_MARKER
    if not dry_run:
        out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        LOG.info("Marker upload -> %s", out)
    print(json.dumps(report, indent=2))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--session-dir",
        type=Path,
        required=True,
        help="Cartella REC_* con .platform_session.json",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=cps.DEFAULT_ENV,
        help=f"Credenziali (default {cps.DEFAULT_ENV})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Elenca i PUT senza caricare",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ricarica anche se l'oggetto remoto ha già la stessa size",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    session_dir = args.session_dir.expanduser().resolve()
    if not session_dir.is_dir():
        raise SystemExit(f"session-dir non trovata: {session_dir}")
    return run(session_dir, args.env_file.expanduser(), args.dry_run, args.force)


if __name__ == "__main__":
    raise SystemExit(main())
