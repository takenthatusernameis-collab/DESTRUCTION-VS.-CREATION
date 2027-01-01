"""Serialized, read-only coordination of persistent project selection.

The coordinator binds every selection to the exact SQLite registry version
from which it was derived. It never writes lifecycle state or launches work.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

from .project_registry import select_next_project
from .project_registry_store import ProjectRegistryStore


_COORDINATOR_LOCK = Lock()


@dataclass(frozen=True)
class SelectedProject:
    """Immutable view of the selected project's dispatch-relevant fields."""

    project_id: str
    title: str
    status: str
    priority: str
    action: str


@dataclass(frozen=True)
class CoordinatedSelection:
    """A selection (or no selection) bound to one exact registry version."""

    registry_version: str
    selected_project: SelectedProject | None


def select_persisted_next_project(
    store: ProjectRegistryStore,
    *,
    max_active_projects: int = 4,
) -> CoordinatedSelection:
    """Load and select under one process-wide serialized coordinator.

    The store must already be initialized: this read-only boundary deliberately
    supplies no seed and therefore cannot initialize or replace registry state.
    ProjectRegistryStore.load() validates the durable receipt chain and registry
    before returning. The selector then operates only on that immutable loaded
    snapshot; a concurrent later write cannot change the version being reported.
    """
    if type(store) is not ProjectRegistryStore:
        raise TypeError("store must be an exact ProjectRegistryStore instance")

    with _COORDINATOR_LOCK:
        snapshot = store.load()
        selected = select_next_project(
            snapshot.registry,
            max_active_projects=max_active_projects,
        )
        project = None if selected is None else SelectedProject(**selected)
        return CoordinatedSelection(
            registry_version=snapshot.version,
            selected_project=project,
        )
