"""The valves, which listen on a serial line."""

from pathlib import Path

LINE = Path("/dev/ttyUSB0")


def open_valve(valve: int, seconds: int) -> None:
    with LINE.open("w", encoding="ascii") as line:
        line.write(f"OPEN {valve} {seconds}\n")
