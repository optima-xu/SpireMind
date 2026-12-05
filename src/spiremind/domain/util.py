"""Small shared helpers: bounded LRU cache and sync/async result adapter."""

from __future__ import annotations

import inspect
from collections import OrderedDict
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class LRU(Generic[K, V]):
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.values: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> tuple[bool, V | None]:
        if key not in self.values:
            return False, None
        self.values.move_to_end(key)
        return True, self.values[key]

    def put(self, key: K, value: V) -> None:
        self.values[key] = value
        self.values.move_to_end(key)
        while len(self.values) > self.capacity:
            self.values.popitem(last=False)

    def clear(self) -> None:
        self.values.clear()


async def resolve(value):
    """Allow synchronous offline adapters alongside asynchronous production ports."""
    return await value if inspect.isawaitable(value) else value
