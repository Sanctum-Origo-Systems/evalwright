"""The import boundary: ``core`` imports the standard library and itself, nothing else."""

import ast
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
CORE = "evalwright.core"
CORE_FILES = sorted((SRC / "evalwright" / "core").rglob("*.py"))


def _in_core(module: str) -> bool:
    return module == CORE or module.startswith(f"{CORE}.")


def _imported(node: ast.AST, package: str) -> list[str]:
    """The absolute names of the modules an import statement in ``package`` asks for."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    module = node.module or ""
    if node.level:
        parts = package.split(".")
        base = parts[: max(len(parts) - node.level + 1, 0)]
        if not base:
            return ["." * node.level + module]  # climbs out of the package: never allowed
        module = ".".join([*base, module] if module else base)
    if module == "evalwright":
        # `from evalwright import x` asks for evalwright.x, which may or may not be core.
        return [f"{module}.{alias.name}" for alias in node.names]
    return [module]


def forbidden_imports(source: str, package: str = CORE) -> list[str]:
    """Every module that ``source``, a file in ``package``, imports but ``core`` may not."""
    return [
        module
        for node in ast.walk(ast.parse(source))
        for module in _imported(node, package)
        if not _in_core(module) and module.split(".")[0] not in sys.stdlib_module_names
    ]


def test_there_is_at_least_one_core_file():
    assert CORE_FILES


@pytest.mark.parametrize("path", CORE_FILES, ids=lambda p: p.relative_to(SRC).as_posix())
def test_core_imports_only_the_standard_library_and_itself(path):
    package = ".".join(path.parent.relative_to(SRC).parts)
    assert forbidden_imports(path.read_text(encoding="utf-8"), package) == []


@pytest.mark.parametrize(
    "source",
    [
        "import evalwright.cli",
        "from evalwright import cli",
        "from evalwright.cli import main",
        "from .. import cli",
        "import yaml",
        "import evalwright",
        "import evalwright.core_extras",
        "from evalwright import __version__",
        "from evalwright import core, cli",
        "from ..cli import main",
        "from ... import other",
        "from yaml import safe_load",
        "import enum, yaml",
        "def late():\n    import evalwright.cli",
    ],
)
def test_the_checker_rejects(source):
    assert forbidden_imports(source)


@pytest.mark.parametrize(
    "source",
    [
        "import enum",
        "from evalwright.core import errors",
        "from .errors import ErrorCode",
        "import evalwright.core.errors",
        "from . import errors",
        "from collections.abc import Callable",
        "x = 1",
    ],
)
def test_the_checker_accepts(source):
    assert forbidden_imports(source) == []


def test_relative_imports_resolve_from_the_files_own_package():
    assert forbidden_imports("from ..errors import ErrorCode", f"{CORE}.sub") == []
    assert forbidden_imports("from ... import cli", f"{CORE}.sub") == ["evalwright.cli"]
