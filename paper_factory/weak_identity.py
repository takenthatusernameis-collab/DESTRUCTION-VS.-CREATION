"""Weak identity registry that never hashes or compares its referents.

The integer object ID is the dictionary key. A weak reference stored as the
value proves that the ID still belongs to the exact same object, even if its
class or its __hash__/__eq__ implementations change after registration.
"""
from __future__ import annotations

from threading import Lock
from typing import Generic, TypeVar
import weakref


T = TypeVar("T")


class WeakIdentityRegistry(Generic[T]):
    """Associate weakly held objects with values using identity, not equality."""

    def __init__(self) -> None:
        self._entries: dict[int, tuple[weakref.ReferenceType[object], T]] = {}
        self._initializing: set[int] = set()
        self._lock = Lock()

    def reserve(self, instance: object) -> bool:
        """Reserve one object's identity before caller-controlled initialization."""
        key = id(instance)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                referent = entry[0]()
                if referent is instance:
                    return False
                if referent is None:
                    self._entries.pop(key, None)
                else:
                    # An ID collision with a live different object is impossible;
                    # fail closed if the registry is ever inconsistent.
                    return False
            if key in self._initializing:
                return False
            self._initializing.add(key)
            return True

    def set(self, instance: object, value: T) -> None:
        """Bind a reserved object's identity to its immutable constructor value."""
        key = id(instance)

        def cleanup(reference: weakref.ReferenceType[object]) -> None:
            with self._lock:
                current = self._entries.get(key)
                if current is not None and current[0] is reference:
                    self._entries.pop(key, None)

        with self._lock:
            if key not in self._initializing:
                raise RuntimeError("weak identity registration was not reserved")
            current = self._entries.get(key)
            if current is not None:
                referent = current[0]()
                if referent is instance:
                    raise RuntimeError("weak identity is already registered")
                if referent is None:
                    self._entries.pop(key, None)
                else:
                    raise RuntimeError("weak identity registry ID collision")
            self._entries[key] = (weakref.ref(instance, cleanup), value)

    def get(self, instance: object) -> T:
        """Return the value only when the weak reference identifies this object."""
        key = id(instance)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                raise KeyError(key)
            referent = entry[0]()
            if referent is not instance:
                if referent is None:
                    self._entries.pop(key, None)
                raise KeyError(key)
            return entry[1]

    def discard(self, instance: object) -> None:
        """Remove a failed initialization without disturbing a reused object ID."""
        key = id(instance)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0]() is instance:
                self._entries.pop(key, None)
            self._initializing.discard(key)

    def finish(self, instance: object) -> None:
        """Release the initialization reservation while retaining the identity."""
        with self._lock:
            self._initializing.discard(id(instance))
