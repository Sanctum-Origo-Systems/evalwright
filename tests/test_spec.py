"""SPEC.md is a contract: its schema must apply, and its sections must be citable."""

import json
import re
import sqlite3
from pathlib import Path

import pytest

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
    assert blocks, "the Store schema section has no SQL"
    return "\n".join(blocks)


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(_schema_sql())
    return db


def _check_values(column: str, table: str) -> list[str]:
    pattern = rf"CREATE TABLE {table} \((.*?)\) STRICT;"
    body = re.search(pattern, _schema_sql(), re.S)
    assert body, f"table {table} not found in the schema"
    check = re.search(
        rf"\b{column} TEXT[^,]*?CHECK \({column} IN\s*\((.*?)\)\)", body.group(1), re.S
    )
    assert check, f"no CHECK list for {table}.{column}"
    return re.findall(r"'(\w+)'", check.group(1))


TABLES = {
    "schema_version",
    "identities",
    "tasks",
    "labels",
    "attempts",
    "attempt_results",
    "evidence_files",
    "quota_ledger",
    "leases",
    "gates",
    "approvals",
    "artifacts",
    "scores",
    "selftests",
    "audit",
    "eval_runs",
    "grader_results",
    "trajectory_summaries",
}


def test_store_schema_applies_and_every_table_is_strict():
    tables = _db().execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    assert {name for name, _ in tables} == TABLES
    for name, sql in tables:
        assert sql.rstrip().endswith("STRICT"), name


def test_every_foreign_key_names_a_real_table_and_column():
    # SQLite doesn't check REFERENCES targets at CREATE time, so check them here.
    db = _db()
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    info = {t: db.execute(f"PRAGMA table_info({t})").fetchall() for t in tables}
    columns = {t: {row[1] for row in rows} for t, rows in info.items()}
    primary = {
        t: [r[1] for r in sorted(rows, key=lambda r: r[5]) if r[5]] for t, rows in info.items()
    }
    unique = {
        t: [
            [row[2] for row in db.execute(f"PRAGMA index_info({index[1]})")]
            for index in db.execute(f"PRAGMA index_list({t})")
            if index[2] and not index[4]
        ]
        for t in tables
    }
    for table in tables:
        for fk in db.execute(f"PRAGMA foreign_key_list({table})"):
            target, source_col, target_col = fk[2], fk[3], fk[4]
            assert target in columns, f"{table}.{source_col} -> missing table {target}"
            assert source_col in columns[table], f"{table}: no column {source_col}"
            # A bare REFERENCES points at the target's primary key; a named column must be the
            # primary key or unique, or SQLite fails every insert with "foreign key mismatch".
            wanted = [target_col] if target_col else primary[target]
            assert wanted and set(wanted) <= columns[target], f"{table} -> {target}.{target_col}"
            assert wanted == primary[target] or wanted in unique[target], f"{table} -> {target}"


def test_audit_is_append_only():
    db = _db()
    db.execute(
        "INSERT INTO audit (seq, at, actor, action, meta, prev_hash, hash) "
        "VALUES (1, 0, 'core', 'queued', '{}', ?, ?)",
        ("0" * 64, "a" * 64),
    )
    for statement in ("UPDATE audit SET action = 'x'", "DELETE FROM audit"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(statement)


def test_task_states_in_the_schema_match_the_lifecycle():
    lifecycle = _sections(SPEC.read_text())["Task lifecycle"]
    listed = re.search(r"States: (.*?)\. Terminal", lifecycle, re.S)
    assert listed, "the lifecycle section no longer lists its states"
    assert re.findall(r"`(\w+)`", listed.group(1)) == _check_values("state", "tasks")


def test_terminal_reasons_match_the_finish_outcomes():
    finish = _sections(SPEC.read_text())["worker.finish"]
    sent = re.search(
        r"for every outcome: (.*?)\. `worker_lost` and `lease_lost` are set", finish, re.S
    )
    assert sent, "the finish section no longer lists its outcomes"
    outcomes = re.findall(r"`(\w+)`", sent.group(1)) + ["worker_lost", "lease_lost"]
    assert outcomes == _check_values("terminal_reason", "attempts")


def test_terminal_reasons_map_to_attempt_states():
    leases = _sections(SPEC.read_text())["Leases, retries and caps"]
    rows = re.findall(r"^\| `(\w+)` \| `(\w+)` \|$", leases, re.M)
    assert [reason for reason, _ in rows] == _check_values("terminal_reason", "attempts")
    states = set(_check_values("state", "attempts"))
    assert {state for _, state in rows} <= states


def test_gate_statuses_match_the_lifecycle():
    lifecycle = _sections(SPEC.read_text())["Task lifecycle"]
    listed = re.search(r"Gate statuses: (.*?)\.\n", lifecycle)
    assert listed, "the lifecycle no longer lists the gate statuses"
    assert re.findall(r"`(\w+)`", listed.group(1)) == _check_values("status", "gates")


def test_decisions_match_the_lifecycle():
    lifecycle = _sections(SPEC.read_text())["Task lifecycle"]
    named = re.search(r"A gate decision is (.*?)\. All three are", lifecycle, re.S)
    assert named, "the lifecycle no longer names the gate decisions"
    decisions = re.findall(r"`(accepted|edited|rejected)`", named.group(1))
    assert decisions == _check_values("decision", "approvals")


def test_auth_paths_agree():
    config = _sections(SPEC.read_text())["Config"]
    named = re.search(r"An endpoint's `auth` is (.*?);", config, re.S)
    assert named, "the Config section no longer names the auth values"
    names = set(re.findall(r"`(\w+)` \(", named.group(1)))
    assert names == set(_check_values("auth_path", "selftests"))
    assert set(re.findall(r"auth: (\w+)", config)) <= names


def test_internal_links_resolve():
    text = SPEC.read_text()
    slugs = {_slug(heading) for heading in re.findall(r"(?m)^##+ (.+)$", text)}
    links = re.findall(r"\]\(#([\w-]+)\)", text)
    assert links
    for link in links:
        assert link in slugs, link


def test_signed_payload_example_is_canonical():
    signed = _sections(SPEC.read_text())["Signed actions"]
    block = re.search(r"```json\n(.*?)```", signed, re.S)
    assert block, "the Signed actions section has no payload example"
    example = block.group(1)
    payload = json.loads(example)
    one_line = "".join(line.strip() for line in example.splitlines())
    assert one_line == json.dumps(payload, sort_keys=True, separators=(",", ":"))


def test_socket_path_limits_add_up():
    config = _sections(SPEC.read_text())["Config"]
    rule = re.search(
        r"at most (\d+)\s+bytes on macOS and (\d+) on Linux.*?plus `(/[^`]+)` \((\d+) bytes\)"
        r".*?up to\s+(\d+) bytes on macOS and (\d+) on Linux",
        config,
        re.S,
    )
    assert rule, "the Config section no longer states the socket path limits"
    mac, linux, suffix, suffix_len, mac_home, linux_home = rule.groups()
    assert (int(mac), int(linux)) == (103, 107)  # sun_path is 104 and 108, with the NUL
    assert len(suffix.encode()) == int(suffix_len)
    assert int(mac_home) == int(mac) - int(suffix_len)
    assert int(linux_home) == int(linux) - int(suffix_len)


def test_section_anchors_are_unique():
    headings = re.findall(r"(?m)^##+ (.+)$", SPEC.read_text())
    slugs = [_slug(heading) for heading in headings]
    assert len(slugs) == len(set(slugs))


def test_every_section_fits_the_context_budget():
    # AutoLoop passes an issue's cited sections to the builder, capped at 16,000 characters in
    # all. No single section may use most of that; each issue keeps its own citations under
    # the cap when it's written.
    text = SPEC.read_text()
    for heading, body in _sections(text).items():
        if heading != "Store schema":  # cited by its subsections instead
            assert len(body) <= 6_000, heading
    for part in re.split(r"(?m)^### ", _sections(text)["Store schema"])[1:]:
        assert len(part) <= 4_500, part.splitlines()[0]


def _words(text: str) -> list[str]:
    # SPEC.md's keyword match: runs of letters, digits and underscores, ignoring case.
    return re.findall(r"\w+", text.casefold())


def _fixture_examples() -> dict[str, dict]:
    section = _sections(SPEC.read_text())["Fixtures and graders"]
    blocks = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", section, re.S)]
    schemas = [block["schema"] for block in blocks]
    assert len(schemas) == len(set(schemas)), "one example per schema"
    return dict(zip(schemas, blocks, strict=True))


def test_fixture_and_grader_examples_parse_and_agree():
    examples = _fixture_examples()
    assert set(examples) == {"meta.v1", "review.v1", "expected.v1"}
    review, expected = examples["review.v1"], examples["expected.v1"]
    assert set(review) == {"schema", "source", "comments"}
    assert set(examples["meta.v1"]) == {
        "schema",
        "source",
        "title",
        "body",
        "base",
        "head",
        "changed",
    }
    severities = {"blocker", "major", "minor", "nit"}
    for comment in review["comments"]:
        assert set(comment) == {"file", "line", "severity", "comment", "evidence"}
        assert comment["severity"] in severities
        assert isinstance(comment["line"], int) and comment["line"] >= 1
    assert set(expected) == {"schema", "fixture", "planted", "nits", "distractors"}
    for item in expected["planted"]:
        assert set(item) == {"id", "file", "lines", "keywords", "severity"}
        assert item["severity"] in severities - {"nit"}
    for group in ("nits", "distractors"):
        for item in expected[group]:
            assert set(item) == {"id", "file", "lines"}
    for group in ("planted", "nits", "distractors"):
        for item in expected[group]:
            first, last = item["lines"]
            assert 1 <= first <= last
    # The worked example is consistent: the review comment finds the planted issue.
    planted, comment = expected["planted"][0], review["comments"][0]
    assert comment["file"] == planted["file"]
    assert planted["lines"][0] <= comment["line"] <= planted["lines"][1]
    said = _words(comment["comment"])
    phrases = [_words(keyword) for keyword in planted["keywords"]]
    assert phrases and all(phrases), "every keyword has at least one word"
    assert any(
        said[start : start + len(phrase)] == phrase
        for phrase in phrases
        for start in range(len(said))
    ), "the example comment must contain a keyword; severity never counts"
    assert examples["meta.v1"]["source"] == review["source"]


def test_trajectory_examples_follow_their_own_byte_rules():
    keys: dict[str, list[str]] = {}
    count = 0
    for heading in ("Trajectory format", "Trajectory lines"):
        section = _sections(SPEC.read_text())[heading]
        for line in re.search(r"```json\n(.*?)```", section, re.S)[1].splitlines():
            entry = json.loads(line)
            assert line == json.dumps(entry, separators=(",", ":"), ensure_ascii=False)
            names = list(entry)
            assert names[:4] == ["v", "seq", "t_ms", "type"], line
            if names[-1] == "unmatched":
                assert names.pop() and entry["unmatched"] is True
            assert keys.setdefault(entry["type"], names) == names, line
            count += 1
    assert count == 15
    types = {"turn_start", "turn_end", "tool_call", "tool_result", "refusal", "retry"}
    assert set(keys) == types | {"subagent", "cap_hit", "result", "unknown"}
    assert keys["subagent"] == keys["tool_call"]


def test_the_trajectory_lines_example_is_one_consistent_run():
    section = _sections(SPEC.read_text())["Trajectory lines"]
    block = re.search(r"```json\n(.*?)```", section, re.S)[1]
    run = [json.loads(line) for line in block.splitlines()]
    assert [e["seq"] for e in run] == list(range(run[0]["seq"], run[0]["seq"] + len(run)))
    assert [e["t_ms"] for e in run] == sorted(e["t_ms"] for e in run)
    results = {e["call_id"] for e in run if e["type"] == "tool_result"}
    calls = [e for e in run if e["type"] in ("tool_call", "subagent")]
    for call in calls:
        assert (call["call_id"] in results) != ("unmatched" in call), call
    ids = [c["call_id"] for c in calls]
    assert all(c["parent"] is None or c["parent"] in ids[: ids.index(c["call_id"])] for c in calls)
    types = [e["type"] for e in run]
    assert run[types.index("retry") + 1]["call_id"] == run[types.index("retry")]["call_id"]
    assert types[-3:] == ["turn_end", "cap_hit", "result"]
