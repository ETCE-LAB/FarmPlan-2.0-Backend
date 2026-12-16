"""Registered dataset adapters. Add new formats here."""
from .base import DatasetAdapter
from .trefle import TrefleAdapter
from .treeline import TreelineAdapter

ADAPTERS: dict[str, type[DatasetAdapter]] = {TrefleAdapter.name: TrefleAdapter, TreelineAdapter.name: TreelineAdapter}


def get_adapter(name: str) -> DatasetAdapter:
    try:
        return ADAPTERS[name]()
    except KeyError:
        raise ValueError(f"unknown dataset adapter: {name}") from None
