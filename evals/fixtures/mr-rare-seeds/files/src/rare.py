"""Rare jars: their seeds leave the house only when a second keeper has agreed.

``rare.json`` has the numbers of the rare jars, and what is agreed and not used yet.
"""

import json
from pathlib import Path

from src.jars import Jar
from src.store import Store


class NotAgreed(ValueError):
    """Seeds of a rare jar were about to leave without a second keeper."""


class Rare:
    def __init__(self, home: Path) -> None:
        self._path = home / "rare.json"
        self._jars: set[int] = set()
        self._agreed: dict[int, dict] = {}
        if self._path.exists():
            stored = json.loads(self._path.read_text(encoding="utf-8"))
            self._jars = set(stored["jars"])
            self._agreed = {entry["jar"]: entry for entry in stored["agreed"]}

    def mark(self, number: int) -> None:
        """Make a jar rare. There is no way back, because the last seeds stay the last ones."""
        self._jars.add(number)
        self._save()

    def is_rare(self, number: int) -> bool:
        return number in self._jars

    def split(self, store: Store, number: int, grams: int, shelf: str) -> Jar:
        """Split a jar of ``store``. What comes out of a rare jar is rare as well."""
        part = store.split(number, grams, shelf)
        if self.is_rare(number):
            self.mark(part.number)
        return part

    def agree(self, number: int, grams: int, keeper: str) -> None:
        """Note that ``keeper`` agrees to ``grams`` of a jar, once. A newer note replaces it."""
        if not self.is_rare(number):
            raise ValueError(f"jar {number} isn't rare, so nobody has to agree")
        self._agreed[number] = {"jar": number, "grams": grams, "keeper": keeper}
        self._save()

    def check(self, number: int, grams: int, keeper: str) -> None:
        """Raise ``NotAgreed`` if ``keeper`` may not let ``grams`` of a jar out of the house."""
        if not self.is_rare(number):
            return
        agreed = self._agreed.get(number)
        if agreed is None or agreed["keeper"] == keeper:
            raise NotAgreed(f"jar {number} is rare: another keeper has to agree first")
        if grams > agreed["grams"]:
            raise NotAgreed(f"only {agreed['grams']} g of jar {number} are agreed")

    def use(self, number: int) -> None:
        """Forget what was agreed for a jar: it holds for one time."""
        if self._agreed.pop(number, None) is not None:
            self._save()

    def _save(self) -> None:
        stored = {"jars": sorted(self._jars), "agreed": list(self._agreed.values())}
        self._path.write_text(json.dumps(stored, indent=1), encoding="utf-8")
