"""Bounded compression for canonical raw Polymarket Gamma JSON payloads."""
from __future__ import annotations

import sqlite3
import zlib
from typing import Any

PAYLOAD_MAGIC = b"GPZ1"
MAX_RAW_JSON_BYTES = 50_000_000
MIN_COMPRESSION_INPUT_BYTES = 2_048
COMPRESSION_LEVEL = 6
# Bound temporary Unicode slices and UTF-8 buffers while measuring hostile
# TEXT values. This is a character count, not a byte limit.
UTF8_LENGTH_CHUNK_CHARS = 64 * 1024


def _exceeds_utf8_byte_limit(value: str, limit: int) -> bool:
    """Measure UTF-8 length without allocating one bytes object for all text."""
    if len(value) > limit:
        # Every Unicode code point needs at least one UTF-8 byte.
        return True
    byte_count = 0
    for start in range(0, len(value), UTF8_LENGTH_CHUNK_CHARS):
        chunk = value[start:start + UTF8_LENGTH_CHUNK_CHARS]
        byte_count += len(chunk.encode("utf-8"))
        if byte_count > limit:
            return True
    return False


def encode_payload(raw_json: str) -> tuple[str, bytes | None]:
    """Return a storage-efficient representation without changing canonical bytes.

    Small or incompressible payloads remain TEXT for compatibility and avoid
    spending CPU on tiny records. Compressed payloads are tagged and bounded
    when decoded; the canonical SHA-256 continues to cover the original UTF-8.
    """
    if type(raw_json) is not str:
        raise TypeError("raw Gamma JSON must be exact text")
    # Measure UTF-8 bytes in bounded chunks: code-point length alone is not
    # sufficient for multibyte text, and a full encode() here would allocate
    # an unbounded temporary before the safety ceiling could reject it.
    if _exceeds_utf8_byte_limit(raw_json, MAX_RAW_JSON_BYTES):
        raise ValueError("raw Gamma JSON exceeds the 50 MB storage safety ceiling")
    raw = raw_json.encode("utf-8")
    if len(raw) > MAX_RAW_JSON_BYTES:
        raise ValueError("raw Gamma JSON exceeds the 50 MB storage safety ceiling")
    if len(raw) < MIN_COMPRESSION_INPUT_BYTES:
        return raw_json, None
    compressed = PAYLOAD_MAGIC + zlib.compress(raw, level=COMPRESSION_LEVEL)
    if len(compressed) >= len(raw):
        return raw_json, None
    return "", compressed


def decode_payload(raw_json: Any, compressed_payload: Any) -> str:
    """Decode legacy TEXT or tagged zlib BLOB, failing closed on malformed data."""
    if compressed_payload is None:
        if type(raw_json) is not str:
            raise ValueError("legacy Gamma raw_json must be exact TEXT")
        # Legacy rows must receive the same pre-allocation UTF-8 bound as new
        # writes. A full .encode() before checking would duplicate hostile TEXT.
        if _exceeds_utf8_byte_limit(raw_json, MAX_RAW_JSON_BYTES):
            raise ValueError("legacy Gamma raw_json exceeds the 50 MB safety ceiling")
        return raw_json
    if type(raw_json) is not str or raw_json != "":
        raise ValueError("compressed Gamma payload must not also contain inline raw_json")
    if not isinstance(compressed_payload, (bytes, bytearray, memoryview)):
        raise ValueError("compressed Gamma payload must be a SQLite BLOB")
    # The writer only stores compressed values when they are strictly smaller
    # than the original UTF-8 payload, which is itself capped at 50,000,000
    # bytes. Reject impossible/hostile BLOB sizes before bytes() can duplicate
    # the allocation or zlib can retain an oversized unused_data tail.
    if memoryview(compressed_payload).nbytes >= MAX_RAW_JSON_BYTES:
        raise ValueError(
            "compressed Gamma payload exceeds the 50 MB encoded-input safety ceiling"
        )
    encoded = bytes(compressed_payload)
    if not encoded.startswith(PAYLOAD_MAGIC) or len(encoded) <= len(PAYLOAD_MAGIC):
        raise ValueError("compressed Gamma payload has an invalid format marker")
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(encoded[len(PAYLOAD_MAGIC):], MAX_RAW_JSON_BYTES + 1)
    except zlib.error as exc:
        raise ValueError("compressed Gamma payload is not valid zlib data") from exc
    if len(raw) > MAX_RAW_JSON_BYTES or decoder.unconsumed_tail:
        raise ValueError("decompressed Gamma payload exceeds the 50 MB safety ceiling")
    if not decoder.eof or decoder.unused_data:
        raise ValueError("compressed Gamma payload is truncated or has trailing data")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("decompressed Gamma payload is not valid UTF-8") from exc


def register_sqlite_raw_json_function(connection: sqlite3.Connection) -> None:
    """Register a read-only SQL scalar that exposes decoded JSON to SQLite JSON1."""
    connection.create_function(
        "gamma_raw_json", 2, decode_payload, deterministic=True
    )
