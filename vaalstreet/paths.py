"""Where things live on disk. Everything hangs off one data directory."""

from __future__ import annotations

import os
from pathlib import Path

REALMS = ("poe1", "poe2")


def data_dir() -> Path:
    """`VAAL_DATA_DIR` if set; `data/` in a source checkout; otherwise `~/.vaalstreet`."""
    override = os.environ.get("VAAL_DATA_DIR")
    if override:
        return Path(override)
    checkout = Path(__file__).resolve().parent.parent
    return checkout / "data" if (checkout / "pyproject.toml").exists() else Path.home() / ".vaalstreet"


def raw_dir(root: Path) -> Path:
    return root / "raw"


def markets_dir(root: Path) -> Path:
    return root / "parquet" / "markets"


def prices_dir(root: Path) -> Path:
    return root / "parquet" / "prices"


def items_file(root: Path, realm: str) -> Path:
    return root / "items" / f"{realm}.json"


def fees_file(root: Path, realm: str) -> Path:
    """The Gold each item costs on the exchange, read from poedb's page. Rebuildable: one fetch."""
    return root / "fees" / f"{realm}.json"


def fees_page(root: Path, realm: str) -> Path:
    """poedb's page as it was served, gzipped, so the table can be read again without a fetch."""
    return root / "fees" / f"{realm}.html.gz"


def icons_dir(root: Path, realm: str = "poe1") -> Path:
    """Item pictures, kept for good once fetched. PoE 1's are in the folder itself, where they always
    were. PoE 2's are in a folder of their own: the two games draw different pictures under one art
    path, and each game's come from an address of its own (`items.ICON_URLS`)."""
    return root / "icons" if realm == "poe1" else root / "icons" / realm


def ledger_file(root: Path, realm: str = "poe1") -> Path:
    """A game's ledger. PoE 1's keeps the name it always had; every other game has a file of its own,
    so one game's trades, orders and stash never mix with another's."""
    return root / ("desk.sqlite" if realm == "poe1" else f"desk.{realm}.sqlite")


def ninja_file(root: Path) -> Path:
    """poe.ninja responses, cached. Rebuildable: deleting it only costs one fetch per category."""
    return root / "ninja.sqlite"
