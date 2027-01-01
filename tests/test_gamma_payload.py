"""Adversarial tests for versioned, bounded Gamma payload storage."""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
import zlib
from unittest.mock import patch
from pathlib import Path

from paper_factory.gamma_payload import (
    MAX_RAW_JSON_BYTES,
    PAYLOAD_MAGIC,
    decode_payload,
    encode_payload,
)
from paper_factory.gamma_store import GammaDiscoveryStore


class GammaPayloadTests(unittest.TestCase):
    def test_legacy_text_round_trips_without_compression(self):
        raw = '{"id":"small","value":1}'
        stored_text, stored_blob = encode_payload(raw)
        self.assertEqual(stored_text, raw)
        self.assertIsNone(stored_blob)
        self.assertEqual(decode_payload(stored_text, stored_blob), raw)

    def test_oversized_raw_text_is_rejected_before_utf8_allocation(self):
        import tracemalloc

        raw = "x" * (16 * 1024 * 1024)
        with patch("paper_factory.gamma_payload.MAX_RAW_JSON_BYTES", 64):
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    ValueError, "raw Gamma JSON exceeds the 50 MB storage safety ceiling"
                ):
                    encode_payload(raw)
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_oversized_multibyte_text_is_rejected_with_bounded_writer_allocation(self):
        import tracemalloc

        # 8 MiB of UTF-8 data whose Python character count is below the
        # patched 64-byte limit; a whole-string encode would allocate 8 MiB.
        raw = "💥" * (2 * 1024 * 1024)
        with patch("paper_factory.gamma_payload.MAX_RAW_JSON_BYTES", 64):
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    ValueError, "raw Gamma JSON exceeds the 50 MB storage safety ceiling"
                ):
                    encode_payload(raw)
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_oversized_multibyte_legacy_text_is_rejected_with_bounded_allocation(self):
        import tracemalloc

        # Exercise the historical TEXT read path independently of new writes.
        raw = "💥" * (2 * 1024 * 1024)
        with patch("paper_factory.gamma_payload.MAX_RAW_JSON_BYTES", 64):
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    ValueError, "legacy Gamma raw_json exceeds the 50 MB safety ceiling"
                ):
                    decode_payload(raw, None)
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_multibyte_encode_preflight_bounds_temporary_allocation(self):
        import tracemalloc

        # len(text) is below the byte ceiling, but UTF-8 needs four bytes per
        # code point. A full encode would allocate ~8 MB before rejecting.
        raw = "😀" * 2_000_000
        with patch("paper_factory.gamma_payload.MAX_RAW_JSON_BYTES", 5_000_000):
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    ValueError, "raw Gamma JSON exceeds the 50 MB storage safety ceiling"
                ):
                    encode_payload(raw)
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_legacy_multibyte_decode_preflight_bounds_temporary_allocation(self):
        import tracemalloc

        # Exercise the legacy TEXT read path independently: the same
        # multibyte value must be rejected before a full UTF-8 copy is made.
        raw = "😀" * 2_000_000
        with patch("paper_factory.gamma_payload.MAX_RAW_JSON_BYTES", 5_000_000):
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    ValueError, "legacy Gamma raw_json exceeds the 50 MB safety ceiling"
                ):
                    decode_payload(raw, None)
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_short_and_incompressible_inputs_remain_legacy_text(self):
        short = '{"id":"short"}'
        self.assertEqual(encode_payload(short), (short, None))
        no_gain = "x" * 8_192
        with patch("paper_factory.gamma_payload.zlib.compress",
                   return_value=b"c" * len(no_gain)):
            stored_text, stored_blob = encode_payload(no_gain)
        self.assertEqual(stored_text, no_gain)
        self.assertIsNone(stored_blob)

    def test_compressed_round_trip_preserves_canonical_hash(self):
        raw = '{"payload":"' + ("market-data-" * 8_000) + '"}'
        stored_text, stored_blob = encode_payload(raw)
        self.assertEqual(stored_text, "")
        self.assertIsInstance(stored_blob, bytes)
        self.assertTrue(stored_blob.startswith(PAYLOAD_MAGIC))
        self.assertLess(len(stored_blob), len(raw.encode("utf-8")))
        restored = decode_payload(stored_text, stored_blob)
        self.assertEqual(restored, raw)
        self.assertEqual(
            hashlib.sha256(restored.encode("utf-8")).hexdigest(),
            hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        )

    def test_rejects_bad_magic_and_empty_compressed_stream(self):
        for blob in (b"BAD!" + zlib.compress(b"{}"), PAYLOAD_MAGIC):
            with self.subTest(blob=blob):
                with self.assertRaisesRegex(ValueError, "invalid format marker"):
                    decode_payload("", blob)

    def test_rejects_truncated_zlib_stream(self):
        blob = PAYLOAD_MAGIC + zlib.compress(b'{"value":"x"}')[:-2]
        with self.assertRaisesRegex(ValueError, "truncated or has trailing data"):
            decode_payload("", blob)

    def test_rejects_trailing_bytes_after_zlib_stream(self):
        blob = PAYLOAD_MAGIC + zlib.compress(b"{}") + b"trailing"
        with self.assertRaisesRegex(ValueError, "truncated or has trailing data"):
            decode_payload("", blob)

    def test_rejects_oversized_encoded_blob_before_copy_or_decompression(self):
        # A valid small stream followed by a hostile tail is not a value the
        # writer can produce: valid encoded payloads are strictly below the
        # 50 MB raw-input ceiling. memoryview.nbytes must be checked first.
        blob = memoryview(
            PAYLOAD_MAGIC + zlib.compress(b"{}") + (b"x" * MAX_RAW_JSON_BYTES)
        )
        self.assertGreaterEqual(blob.nbytes, MAX_RAW_JSON_BYTES)
        with self.assertRaisesRegex(ValueError, "encoded-input safety ceiling"):
            decode_payload("", blob)

    def test_rejects_non_utf8_decompressed_payload(self):
        blob = PAYLOAD_MAGIC + zlib.compress(b"\\xff")
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            decode_payload("", blob)

    def test_rejects_decompression_beyond_50mb_ceiling(self):
        oversized = b"x" * (MAX_RAW_JSON_BYTES + 1)
        blob = PAYLOAD_MAGIC + zlib.compress(oversized)
        with self.assertRaisesRegex(ValueError, "exceeds the 50 MB safety ceiling"):
            decode_payload("", blob)

    def test_rejects_conflicting_inline_and_compressed_storage(self):
        with self.assertRaisesRegex(ValueError, "must not also contain inline"):
            decode_payload('{"legacy":true}', PAYLOAD_MAGIC + zlib.compress(b"{}"))

    def test_rejects_non_blob_compressed_values(self):
        with self.assertRaisesRegex(ValueError, "must be a SQLite BLOB"):
            decode_payload("", "not-a-blob")

    def test_store_adds_compression_column_without_changing_legacy_text_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "legacy.sqlite"
            raw = '{"events":[{"id":"legacy-event"}],"next_cursor":null}'
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            with sqlite3.connect(database) as db:
                # Model the pre-codec schema: the old TEXT column exists, but
                # the additive compressed BLOB column does not.
                db.executescript("""
                    CREATE TABLE gamma_pages (
                        scan_id TEXT NOT NULL,
                        page_number INTEGER NOT NULL,
                        request_cursor TEXT,
                        next_cursor TEXT,
                        raw_json TEXT NOT NULL,
                        raw_sha256 TEXT NOT NULL,
                        receipt_json TEXT NOT NULL,
                        retrieved_at TEXT NOT NULL,
                        PRIMARY KEY(scan_id, page_number)
                    );
                """)
                db.execute(
                    """INSERT INTO gamma_pages
                       (scan_id,page_number,request_cursor,next_cursor,raw_json,
                        raw_sha256,receipt_json,retrieved_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    ("events:v1:closed=0:limit=2", 1, None, None, raw, digest,
                     "{}", "2026-12-23T00:00:00+00:00"),
                )

            GammaDiscoveryStore(database)
            with sqlite3.connect(database) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(gamma_pages)")}
                row = db.execute(
                    "SELECT raw_json,raw_json_zlib,raw_sha256 FROM gamma_pages"
                ).fetchone()
            self.assertIn("raw_json_zlib", columns)
            self.assertEqual(row[0], raw)
            self.assertIsNone(row[1])
            self.assertEqual(row[2], digest)
            self.assertEqual(decode_payload(row[0], row[1]), raw)


if __name__ == "__main__":
    unittest.main()
