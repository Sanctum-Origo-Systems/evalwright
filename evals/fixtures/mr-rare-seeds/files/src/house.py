"""Everything that a command needs, for one folder and one keeper."""

from dataclasses import dataclass
from pathlib import Path

from src.ledger import Ledger
from src.rare import Rare
from src.store import Store


@dataclass(frozen=True)
class House:
    store: Store
    ledger: Ledger
    rare: Rare
    keeper: str


def open_house(home: Path, keeper: str, today: str) -> House:
    return House(Store(home), Ledger(home, today), Rare(home), keeper)
