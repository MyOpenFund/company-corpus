"""The ``entity_observations`` contract with or without its ``sic`` column (open-data-store 0.6.0
adds it, 1.1.0), whatever version is installed: a test says which one it is about."""
from __future__ import annotations

import dataclasses

import pyarrow as pa


def set_sic_contract(monkeypatch, module, *, present: bool) -> None:
    """``module.contracts_api`` then gives the contract with ``sic`` (``present``) or without."""
    from open_data_store.contracts.base import Column

    real = module.contracts_api

    def api(**kw):
        mod = real(**kw)
        eo = mod.ENTITY_OBSERVATIONS
        columns = [c for c in eo.columns if c.name != "sic"]
        if (len(columns) == len(eo.columns)) != present:
            return mod  # the installed contract is the one asked for
        if present:
            eo = dataclasses.replace(eo, version="1.1.0",
                                     columns=(*columns, Column("sic", pa.string(), doc="SEC SIC code")))
        else:
            checks = tuple(c for c in eo.checks if not c.startswith("sic"))
            eo = dataclasses.replace(eo, version="1.0.0", columns=tuple(columns), checks=checks)
        mod.ENTITY_OBSERVATIONS = eo
        return mod

    monkeypatch.setattr(module, "contracts_api", api)
