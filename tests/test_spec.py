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


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(_schema_sql())
    return db


def test_store_schema_applies_and_every_table_is_strict():
    tables = _db().execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    assert len(tables) >= 18
    for name, sql in tables:
        assert sql.rstrip().endswith("STRICT"), name


def test_every_foreign_key_names_a_real_table_and_column():
    # SQLite doesn't check REFERENCES targets at CREATE time, so check them here.
    db = _db()
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    columns = {t: {row[1] for row in db.execute(f"PRAGMA table_info({t})")} for t in tables}
    for table in tables:
        for fk in db.execute(f"PRAGMA foreign_key_list({table})"):
            target, source_col, target_col = fk[2], fk[3], fk[4]
            assert target in columns, f"{table}.{source_col} -> missing table {target}"
            assert source_col in columns[table], f"{table}: no column {source_col}"
            assert (target_col or "id") in columns[target], f"{table} -> {target}.{target_col}"


def _check_values(column: str, table: str) -> list[str]:
    pattern = rf"CREATE TABLE {table} \((.*?)\) STRICT;"
    body = re.search(pattern, _schema_sql(), re.S)
    assert body, f"table {table} not found in the schema"
    check = re.search(
        rf"\b{column} TEXT[^,]*?CHECK \({column} IN\s*\((.*?)\)\)", body.group(1), re.S
    )
    assert check, f"no CHECK list for {table}.{column}"
    return re.findall(r"'(\w+)'", check.group(1))


def test_audit_is_append_only():
    db = _db()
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


def test_task_states_in_the_schema_match_the_lifecycle():
    lifecycle = _sections(SPEC.read_text())["Task lifecycle"]
    listed = re.search(r"States: (.*?)\. Terminal", lifecycle, re.S)
    assert listed, "the lifecycle section no longer lists its states"
    assert re.findall(r"`(\w+)`", listed.group(1)) == _check_values("state", "tasks")


def test_terminal_reasons_match_the_finish_outcomes():
    finish = _sections(SPEC.read_text())["worker.finish and finalize"]
    sent = re.search(
        r"for every outcome: (.*?)\. `worker_lost` and `lease_lost` are set", finish, re.S
    )
    assert sent, "the finish section no longer lists its outcomes"
    outcomes = re.findall(r"`(\w+)`", sent.group(1)) + ["worker_lost", "lease_lost"]
    assert outcomes == _check_values("terminal_reason", "attempts")


def test_section_anchors_are_unique():
    headings = re.findall(r"(?m)^## (.+)$", SPEC.read_text())
    slugs = [_slug(heading) for heading in headings]
    assert len(slugs) == len(set(slugs))


def test_every_section_fits_the_context_budget():
    # AutoLoop passes an issue's cited sections to the builder, capped at 16,000 characters in
    # all. No single section may use most of that; each issue keeps its own citations under
    # the cap when it's written.
    for heading, body in _sections(SPEC.read_text()).items():
        assert len(body) <= 12_000, heading
