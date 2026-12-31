"""The jars on the shelves, kept in ``jars.json``."""

import json
from dataclasses import asdict, replace
from pathlib import Path

from src.jars import Jar, take


class Store:
    def __init__(self, home: Path) -> None:
        self._path = home / "jars.json"
        self._jars: dict[int, Jar] = {}
        if self._path.exists():
            for entry in json.loads(self._path.read_text(encoding="utf-8")):
                self._jars[entry["number"]] = Jar(**entry)

    def jars(self) -> list[Jar]:
        return [self._jars[number] for number in sorted(self._jars)]

    def jar(self, number: int) -> Jar:
        if number not in self._jars:
            raise LookupError(f"there is no jar {number}")
        return self._jars[number]

    def put(self, jar: Jar) -> None:
        """Keep ``jar`` in place of the one with the same number."""
        self._jars[jar.number] = jar

    def add(self, jar: Jar) -> Jar:
        """Keep ``jar`` under the next free number. An empty jar stays, so no number comes back."""
        added = replace(jar, number=max(self._jars, default=0) + 1)
        self._jars[added.number] = added
        return added

    def split(self, number: int, grams: int, shelf: str) -> Jar:
        """Move ``grams`` of a jar into one of its own on ``shelf``, and return that one."""
        jar = self.jar(number)
        self.put(take(jar, grams))
        return self.add(replace(jar, grams=grams, shelf=shelf))

    def save(self) -> None:
        entries = [asdict(jar) for jar in self.jars()]
        self._path.write_text(json.dumps(entries, indent=1), encoding="utf-8")
