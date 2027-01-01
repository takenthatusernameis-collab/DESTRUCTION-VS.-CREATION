"""Resumable orchestration for the complete Polymarket Gamma catalogue scan.

This module only discovers and persists public metadata. It never submits
orders, creates positions, or enables paper exposure.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from .gamma_store import GammaDiscoveryStore
from .gamma_reconcile import CatalogueReconciliation, reconcile_gamma_catalogue
from .polymarket import GammaDiscoveryAdapter


@dataclass(frozen=True, slots=True)
class GammaPartitionResult:
    collection: str
    protocol_version: str
    closed: bool
    pages: int
    records_seen: int
    duplicate_records: int
    rejected_records: int
    unique_events: int
    unique_markets: int
    unique_tokens: int
    page_hashes: tuple[str, ...]
    ingestion_complete: bool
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
        on_checkpoint=store.save_checkpoint, compact_checkpoint_storage=True,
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
        rejected_records=final.rejected_records,
        unique_events=counts["events"],
        unique_markets=counts["markets"],
        unique_tokens=counts["tokens"],
        page_hashes=final.page_hashes,
        ingestion_complete=final.complete,
        complete=final.complete and final.rejected_records == 0,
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


@dataclass(frozen=True, slots=True)
class GammaCatalogueResult:
    """One deterministic report joining all eight scans to reconciliation."""

    partitions: tuple[GammaPartitionResult, ...]
    reconciliation: CatalogueReconciliation
    legacy_payload_compaction: dict[str, Any] | None = None

    @property
    def ingestion_complete(self) -> bool:
        return (len(self.partitions) == 8
                and all(partition.ingestion_complete for partition in self.partitions))

    @property
    def complete(self) -> bool:
        return (self.ingestion_complete
                and all(partition.complete for partition in self.partitions)
                and self.reconciliation.complete)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-compatible coverage, provenance and conflict evidence."""
        return {
            "ingestion_complete": self.ingestion_complete,
            "complete": self.complete,
            "partitions": [asdict(partition) for partition in self.partitions],
            "reconciliation": self.reconciliation.to_dict(),
            "legacy_payload_compaction": self.legacy_payload_compaction,
            "raw_page_hash_count": sum(
                len(partition.page_hashes) for partition in self.partitions
            ),
        }


def run_gamma_catalogue(
    adapter_factory: Any,
    store: GammaDiscoveryStore,
) -> GammaCatalogueResult:
    """Run/resume all eight partitions, then reconcile the persisted catalogue.

    Reconciliation runs only after every partition has completed successfully.
    Incomplete scans or request/persistence failures raise and remain resumable;
    identity conflicts are retained in the returned report, never suppressed.
    """
    # Reclaim reusable SQLite pages from legacy uncompressed JSON before
    # acquiring any new Gamma pages. The migration is bounded, resumable and
    # in-place, so disk exhaustion cannot force a duplicate database copy.
    payload_compaction = store.compact_legacy_payloads()
    partitions = run_all_gamma_partitions(adapter_factory, store)
    reconciliation = reconcile_gamma_catalogue(store.database_path)
    return GammaCatalogueResult(partitions, reconciliation, payload_compaction)
