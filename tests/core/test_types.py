"""The value types match SPEC.md: the store's rows column by column, then the driver results."""

import dataclasses
import re
from pathlib import Path
from types import NoneType
from typing import get_args, get_type_hints

import pytest

from evalwright.core.types import (
    TERMINAL_STATES,
    TERMINAL_TO_ATTEMPT_STATE,
    ApprovalKind,
    Attempt,
    AttemptState,
    AuditEvent,
    Check,
    Decision,
    DecisionKind,
    FetchResult,
    Gate,
    GateStatus,
    Identity,
    IdentityKind,
    Label,
    LabelReason,
    Lease,
    Task,
    TaskLabel,
    TaskState,
    TerminalReason,
)

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"

TABLES = {
    Task: "tasks",
    Attempt: "attempts",
    Lease: "leases",
    Gate: "gates",
    Decision: "approvals",
    Label: "labels",
    Identity: "identities",
    AuditEvent: "audit",
}
ENUMS = {
    TaskState: ("tasks", "state"),
    TaskLabel: ("tasks", "label"),
    AttemptState: ("attempts", "state"),
    TerminalReason: ("attempts", "terminal_reason"),
    GateStatus: ("gates", "status"),
    DecisionKind: ("approvals", "decision"),
    ApprovalKind: ("approvals", "kind"),
    IdentityKind: ("identities", "kind"),
    LabelReason: ("labels", "reason"),
}
ENUM_FIELDS = {
    (Task, "label"): TaskLabel,
    (Task, "state"): TaskState,
    (Label, "from_label"): TaskLabel | None,
    (Label, "to_label"): TaskLabel,
    (Label, "reason"): LabelReason,
    (Attempt, "state"): AttemptState,
    (Attempt, "terminal_reason"): TerminalReason | None,
    (Gate, "status"): GateStatus,
    (Decision, "kind"): ApprovalKind,
    (Decision, "decision"): DecisionKind | None,
    (Identity, "kind"): IdentityKind,
}
SQL_TYPES = {"INTEGER": int, "REAL": float, "TEXT": str}
CONSTRAINTS = {"CHECK", "CONSTRAINT", "FOREIGN", "PRIMARY", "UNIQUE"}

each_dataclass = pytest.mark.parametrize("cls", TABLES, ids=lambda cls: cls.__name__)


def _table_body(table: str) -> str:
    """What is between the outer parentheses of a table's CREATE TABLE, without comments."""
    text = SPEC.read_text(encoding="utf-8")
    body = re.search(rf"^CREATE TABLE {table} \((.*?)^\) STRICT;", text, re.M | re.S)
    assert body, f"table {table} not found in SPEC.md"
    return re.sub(r"--.*", "", body.group(1))


def _check_values(table: str, column: str) -> list[str]:
    check = re.search(rf"CHECK\s*\(\s*{column}\s+IN\s*\(([^)]*)\)\s*\)", _table_body(table))
    assert check, f"no CHECK list for {table}.{column}"
    return re.findall(r"'([^']*)'", check.group(1))


def _added_columns(table: str) -> list[str]:
    """The definitions of the columns that later migrations add, which SPEC.md has in sentences."""
    text = SPEC.read_text(encoding="utf-8")
    return re.findall(rf"^Migration `\d{{4}}` adds the column `{table}\.([^`]+)`", text, re.M)


def _columns(table: str) -> dict[str, str]:
    """Each column's name and the rest of its definition, in order, without table constraints."""
    definitions, depth = [""], 0
    for char in _table_body(table):
        depth += (char == "(") - (char == ")")
        if char == "," and depth == 0:
            definitions.append("")
        else:
            definitions[-1] += char
    definitions += _added_columns(table)
    pairs = (definition.split(maxsplit=1) for definition in definitions)
    return {name: rest for name, rest in pairs if name not in CONSTRAINTS}


def _field_name(cls: type, column: str) -> str:
    return "class_" if (cls, column) == (Task, "class") else column


def _nullable(definition: str) -> bool:
    return "NOT NULL" not in definition and "PRIMARY KEY" not in definition


@pytest.mark.parametrize("enum", ENUMS, ids=lambda enum: enum.__name__)
def test_enum_values_match_the_check_list(enum):
    # __members__ includes aliases, which iterating the enum would hide.
    values = [member.value for member in enum.__members__.values()]
    assert values == _check_values(*ENUMS[enum])


def test_the_columns_of_later_migrations_are_found():
    assert _added_columns("attempts") == ["selftest_id INTEGER REFERENCES selftests(id)"]


@each_dataclass
def test_fields_are_the_table_columns_in_order(cls):
    fields = [field.name for field in dataclasses.fields(cls)]
    assert fields == [_field_name(cls, column) for column in _columns(TABLES[cls])]


@each_dataclass
def test_a_field_is_optional_exactly_when_its_column_is_nullable(cls):
    hints = get_type_hints(cls)
    optional = {name: NoneType in get_args(hint) for name, hint in hints.items()}
    assert optional == {
        _field_name(cls, column): _nullable(definition)
        for column, definition in _columns(TABLES[cls]).items()
    }


@each_dataclass
def test_fields_without_an_enum_have_the_python_type_of_their_column(cls):
    hints = get_type_hints(cls)
    for column, definition in _columns(TABLES[cls]).items():
        name = _field_name(cls, column)
        if (cls, name) not in ENUM_FIELDS:
            base = SQL_TYPES[definition.split()[0]]
            assert hints[name] == (base | None if _nullable(definition) else base), name


@pytest.mark.parametrize(
    ("cls", "name", "expected"),
    [(cls, name, hint) for (cls, name), hint in ENUM_FIELDS.items()]
    + [(Attempt, "uid", str), (Attempt, "cost_usd", float | None)],
)
def test_field_type(cls, name, expected):
    assert get_type_hints(cls)[name] == expected


@each_dataclass
def test_instances_are_frozen(cls):
    names = [field.name for field in dataclasses.fields(cls)]
    row = cls(**dict.fromkeys(names))
    for name in names:
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(row, name, 1)


@pytest.mark.parametrize(
    ("cls", "expected"),
    [
        (Check, {"ok": bool, "name": str, "hint": str}),
        (FetchResult, {"meta": Path, "diff": Path, "files": Path}),
    ],
)
def test_driver_results_have_the_spec_fields_in_order_and_are_frozen(cls, expected):
    assert list(get_type_hints(cls).items()) == list(expected.items())
    result = cls(**dict.fromkeys(expected))
    for name in expected:
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(result, name, 1)


def test_terminal_states():
    assert isinstance(TERMINAL_STATES, frozenset)
    assert TERMINAL_STATES == frozenset({"done", "failed", "cancelled", "graded"})
    assert all(isinstance(state, TaskState) for state in TERMINAL_STATES)


def test_every_terminal_reason_maps_to_an_attempt_state():
    assert set(TERMINAL_TO_ATTEMPT_STATE) == set(TerminalReason)
    assert TERMINAL_TO_ATTEMPT_STATE == {
        "ok": "ok",
        "error": "error",
        "timeout": "killed",
        "cancelled": "cancelled",
        "worker_lost": "worker_lost",
        "lease_lost": "worker_lost",
    }
    # A StrEnum member equals its string, so check the types too.
    assert all(isinstance(reason, TerminalReason) for reason in TERMINAL_TO_ATTEMPT_STATE)
    assert all(isinstance(state, AttemptState) for state in TERMINAL_TO_ATTEMPT_STATE.values())
