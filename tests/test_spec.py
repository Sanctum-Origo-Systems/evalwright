"""SPEC.md is a contract: its schema must apply, and its sections must be citable."""

import re
import sqlite3
from pathlib import Path

SPEC = Path(__file__).resolve().parents[1] / "SPEC.md"


def _sections(text: str) -> dict[str, str]:
    parts = re.split(r"(?m)^## ", text)
    return {part.splitlines()[0].strip(): part for part in parts[1:]}


def _slug(heading: str) -> str:
    # GitHub-style anchors, as `Spec: SPEC.md#<slug>` lines use them.
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", heading.strip().lower()))


def _schema_sql() -> str:
    section = _sections(SPEC.read_text())["Store schema"]
    blocks = re.findall(r"```sql\n(.*?)```", section, re.S)
    assert len(blocks) == 1
    return blocks[0]


def test_store_schema_applies_and_every_table_is_strict():
    db = sqlite3.connect(":memory:")
    db.executescript(_schema_sql())
    tables = db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    assert len(tables) >= 18
    for name, sql in tables:
        assert sql.rstrip().endswith("STRICT"), name


def test_audit_is_append_only():
    db = sqlite3.connect(":memory:")
    db.executescript(_schema_sql())
    db.execute(
        "INSERT INTO audit (seq, at, actor, action, meta, prev_hash, hash) "
        "VALUES (1, 0, 'core', 'queued', '{}', ?, ?)",
        ("0" * 64, "a" * 64),
    )
    for statement in ("UPDATE audit SET action = 'x'", "DELETE FROM audit"):
        try:
            db.execute(statement)
        except sqlite3.IntegrityError as exc:
            assert "append-only" in str(exc)
        else:
            raise AssertionError(f"{statement} was allowed")


def test_states_in_the_schema_match_the_lifecycle():
    text = SPEC.read_text()
    lifecycle = _sections(text)["Task lifecycle"]
    listed = re.search(r"States: (.*?)\. Terminal", lifecycle, re.S).group(1)
    states = re.findall(r"`(\w+)`", listed)
    check = re.search(r"state TEXT NOT NULL CHECK \(state IN\s*\((.*?)\)\)", _schema_sql(), re.S)
    assert states == re.findall(r"'(\w+)'", check.group(1))


def test_section_anchors_are_unique():
    headings = re.findall(r"(?m)^## (.+)$", SPEC.read_text())
    slugs = [_slug(heading) for heading in headings]
    assert len(slugs) == len(set(slugs))


def test_every_section_fits_the_context_budget():
    # AutoLoop passes cited sections to the builder, capped at 16,000 characters in all.
    for heading, body in _sections(SPEC.read_text()).items():
        assert len(body) <= 12_000, heading
