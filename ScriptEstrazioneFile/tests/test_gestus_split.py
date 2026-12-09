"""Split: coda troncata → warning + dati precedenti salvati."""

from __future__ import annotations

import io
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gestus_split import PREAMBLE, TYPE_GNSS, crc16_ccitt, split_gestus_file  # noqa: E402


def _header(info_len: int = 0) -> bytes:
    tag = b"GESTUS DATA FILE".ljust(24, b"\x00")
    ver = b"V1.00".ljust(8, b"\x00")
    return tag + ver + struct.pack(">H", info_len)


def _record(payload: bytes) -> bytes:
    data_info = ((TYPE_GNSS & 0x0F) << 12) | (len(payload) & 0x0FFF)
    return PREAMBLE + struct.pack(">H", data_info) + payload + struct.pack(">H", crc16_ccitt(payload))


class TruncatedTailSplitTests(unittest.TestCase):
    def test_keeps_prior_records_and_flags_truncation(self) -> None:
        good = b"GNSS-OK-PAYLOAD-0123456789"
        # Ultimo record: dichiara 100 byte, ne restano 8 → Incomplete payload
        bad_info = ((TYPE_GNSS & 0x0F) << 12) | 100
        blob = _header() + _record(good) + PREAMBLE + struct.pack(">H", bad_info) + b"SHORTEND"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "SGS1A26110001_REC_20261209110103651.dat"
            src.write_bytes(blob)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                split_gestus_file(src, output_dir=root)
            warn = err.getvalue()
            self.assertIn("Warning: truncated file", warn)
            self.assertIn("Incomplete payload", warn)
            header = (root / f"{src.stem}_header.txt").read_text(encoding="utf-8")
            self.assertIn("Truncated tail     : yes", header)
            self.assertIn("Incomplete payload", header)
            gnss = root / f"{src.stem}_gnss.bin"
            self.assertEqual(gnss.read_bytes(), good)
            self.assertTrue((root / f"{src.stem}_imu.bin").is_file())


if __name__ == "__main__":
    unittest.main()
