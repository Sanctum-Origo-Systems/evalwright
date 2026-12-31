"""What left the house: one line each in ``ledger.txt``."""

from pathlib import Path

from src.jars import Jar


class Ledger:
    def __init__(self, home: Path, today: str) -> None:
        self._path = home / "ledger.txt"
        self._today = today

    def write(self, jar: Jar, grams: int, to: str, keeper: str) -> None:
        line = f"{self._today}  jar {jar.number}  {jar.variety}  {grams} g  to {to}  by {keeper}\n"
        with self._path.open("a", encoding="utf-8") as ledger:
            ledger.write(line)

    def lines(self) -> list[str]:
        return self._path.read_text(encoding="utf-8").splitlines() if self._path.exists() else []
