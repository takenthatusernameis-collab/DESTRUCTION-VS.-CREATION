"""Identity-keyed weak registries for security-sensitive instance state.

Unlike WeakKeyDictionary and WeakSet, these containers never call a key's
__hash__ or __eq__. Entries are indexed by id() and confirmed with a live
weak reference, so post-construction class reassignment cannot alias keys.
"""
from __future__ import annotations

from threading import RLock
from typing import Generic, TypeVar
import weakref

_K = TypeVar("_K")
_V = TypeVar("_V")
_MISSING = object()


class IdentityWeakKeyDictionary(Generic[_K, _V]):
    """A weak-key mapping whose key semantics are strictly object identity."""

    __slots__ = ("_entries", "_lock", "__weakref__")

    def __init__(self) -> None:
        self._entries: dict[int, tuple[weakref.ReferenceType[_K], _V]] = {}
        self._lock = RLock()

    def __setitem__(self, key: _K, value: _V) -> None:
        identity = id(key)
        registry_ref = weakref.ref(self)

        def discard(reference: weakref.ReferenceType[_K]) -> None:
            registry = registry_ref()
            if registry is None:
                return
            with registry._lock:
                current = registry._entries.get(identity)
                if current is not None and current[0] is reference:
                    del registry._entries[identity]

        reference = weakref.ref(key, discard)
        with self._lock:
            current = self._entries.get(identity)
            if current is not None and current[0]() is key:
                reference = current[0]
            self._entries[identity] = (reference, value)

    def __getitem__(self, key: _K) -> _V:
        identity = id(key)
        with self._lock:
            current = self._entries.get(identity)
            if current is None or current[0]() is not key:
                raise KeyError(identity)
            return current[1]

    def __contains__(self, key: object) -> bool:
        with self._lock:
            current = self._entries.get(id(key))
            return current is not None and current[0]() is key

    def pop(self, key: _K, default: object = _MISSING) -> _V:
        identity = id(key)
        with self._lock:
            current = self._entries.get(identity)
            if current is None or current[0]() is not key:
                if default is _MISSING:
                    raise KeyError(identity)
                return default  # type: ignore[return-value]
            del self._entries[identity]
            return current[1]

    def __len__(self) -> int:
        with self._lock:
            dead = [
                identity
                for identity, (reference, _) in self._entries.items()
                if reference() is None
            ]
            for identity in dead:
                del self._entries[identity]
            return len(self._entries)


class IdentityWeakSet(Generic[_K]):
    """A weak set whose membership and mutation use object identity only."""

    def __init__(self) -> None:
        self._entries: IdentityWeakKeyDictionary[_K, bool] = IdentityWeakKeyDictionary()

    def add(self, key: _K) -> None:
        self._entries[key] = True

    def discard(self, key: _K) -> None:
        self._entries.pop(key, None)

    def __contains__(self, key: object) -> bool:
        return key in self._entries

    def __len__(self) -> int:
        return len(self._entries)
