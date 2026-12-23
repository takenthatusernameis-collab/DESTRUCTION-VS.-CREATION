"""Resumable orchestration for the complete Polymarket Gamma catalogue scan.

This module only discovers and persists public metadata. It never submits
orders, creates positions, or enables paper exposure.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .gamma_store import GammaDiscoveryStore
from .polymarket import GammaDiscoveryAdapter


@dataclass(frozen=True, slots=True)
class GammaPartitionResult:
    collection: str
    protocol_version: str
    closed: bool
    pages: int
    records_seen: int
    duplicate_records: int
    unique_events: int
    unique_markets: int
    unique_tokens: int
    complete: bool


def run_gamma_partition(
    adapter: GammaDiscoveryAdapter,
    store: GammaDiscoveryStore,
    collection: str,
    protocol_version: str,
    *,
    closed: bool,
) -> GammaPartitionResult:
    """Resume one explicitly-filtered keyset scan, committing each page first.

    The adapter's persistence callback is invoked before it yields a page and
    before it can request the following page. If a request fails, the last
    successfully committed cursor remains the restart point.
    """
    checkpoint = store.load_checkpoint(
        collection, protocol_version, closed=closed,
        page_size=adapter.page_size,
    )
    for _page in adapter.iter_keyset(
        collection, protocol_version, closed=closed,
        checkpoint=checkpoint, on_page=store.save_page,
    ):
        pass

    final = store.load_checkpoint(
        collection, protocol_version, closed=closed,
        page_size=adapter.page_size,
    )
    counts = store.counts(
        collection, protocol_version, closed=closed,
        page_size=adapter.page_size,
    )
    if final is None:
        raise RuntimeError("Gamma scan ended without a durable checkpoint")
    if not final.complete:
        raise RuntimeError("Gamma scan returned before its completion cursor")
    return GammaPartitionResult(
        collection=collection,
        protocol_version=protocol_version,
        closed=closed,
        pages=final.pages_completed,
        records_seen=final.records_seen,
        duplicate_records=final.duplicate_records,
        unique_events=counts["events"],
        unique_markets=counts["markets"],
        unique_tokens=counts["tokens"],
        complete=final.complete,
    )


def run_all_gamma_partitions(
    adapter_factory: Any,
    store: GammaDiscoveryStore,
) -> tuple[GammaPartitionResult, ...]:
    """Run/resume events and markets for v1/v2 and closed=false/true.

    adapter_factory is called once per partition and must return an adapter
    configured for the same page size and the official allowlisted Gamma
    public GET client. A failed partition raises immediately; already
    committed partitions remain resumable on the next invocation.
    """
    results = []
    for collection in ("events", "markets"):
        for version in ("v1", "v2"):
            for closed in (False, True):
                adapter = adapter_factory()
                if not isinstance(adapter, GammaDiscoveryAdapter):
                    raise TypeError("adapter_factory must return GammaDiscoveryAdapter")
                results.append(run_gamma_partition(
                    adapter, store, collection, version, closed=closed,
                ))
    return tuple(results)
