"""Bounded compression for canonical raw Polymarket Gamma JSON payloads."""
from __future__ import annotations

import sqlite3
import zlib
from typing import Any

PAYLOAD_MAGIC = b"GPZ1"
MAX_RAW_JSON_BYTES = 50_000_000
MIN_COMPRESSION_INPUT_BYTES = 2_048
COMPRESSION_LEVEL = 6


def encode_payload(raw_json: str) -> tuple[str, bytes | None]:
    """Return a storage-efficient representation without changing canonical bytes.

    Small or incompressible payloads remain TEXT for compatibility and avoid
    spending CPU on tiny records. Compressed payloads are tagged and bounded
    when decoded; the canonical SHA-256 continues to cover the original UTF-8.
    """
    if type(raw_json) is not str:
        raise TypeError("raw Gamma JSON must be exact text")
    # Every Unicode code point occupies at least one UTF-8 byte. Reject
    # oversized text before encode() can allocate a proportional byte copy.
    if len(raw_json) > MAX_RAW_JSON_BYTES:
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
        if len(raw_json.encode("utf-8")) > MAX_RAW_JSON_BYTES:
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
