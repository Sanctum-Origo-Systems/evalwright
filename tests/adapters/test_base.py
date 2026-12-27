"""The harness types match the code blocks in SPEC.md#harness-adapter-contract."""

import ast
import dataclasses
import re
from pathlib import Path

import pytest

from evalwright.adapters import base

SPEC = Path(__file__).resolve().parents[2] / "SPEC.md"
DATACLASSES = (
    base.RunSpec,
    base.Usage,
    base.RunResult,
    base.RunHandle,
    base.RunStatus,
    base.Trajectory,
    base.SelfTestReport,
)


def _member(node: ast.stmt) -> str:
    if isinstance(node, ast.FunctionDef):
        return f"{node.name}({ast.unparse(node.args)}) -> {ast.unparse(node.returns)}"
    return ast.unparse(node)


def _members(source: str) -> dict[str, list[str]]:
    """Each class's fields and method signatures, in order."""
    return {
        cls.name: [
            _member(node) for node in cls.body if isinstance(node, ast.AnnAssign | ast.FunctionDef)
        ]
        for cls in ast.parse(source).body
        if isinstance(cls, ast.ClassDef)
    }


def _spec_members() -> dict[str, list[str]]:
    text = SPEC.read_text(encoding="utf-8")
    section = re.search(r"^## Harness adapter contract\n(.*?)^## ", text, re.M | re.S)
    assert section, "section not found in SPEC.md"
    return _members("\n".join(re.findall(r"^```python\n(.*?)^```", section[1], re.M | re.S)))


@pytest.mark.parametrize("name", ["Harness", "RunSpec", "Usage", "RunResult"])
def test_members_are_the_ones_in_the_spec(name):
    source = Path(base.__file__).read_text(encoding="utf-8")
    assert _members(source)[name] == _spec_members()[name]


@pytest.mark.parametrize("cls", DATACLASSES, ids=lambda cls: cls.__name__)
def test_instances_are_frozen(cls):
    names = [field.name for field in dataclasses.fields(cls)]
    value = cls(**dict.fromkeys(names))
    for name in names:
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, name, 1)
