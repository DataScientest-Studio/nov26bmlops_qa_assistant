"""Helpers for writing tests from a pull request: context limits, excerpts and safety checks."""

import ast
import re
from collections.abc import Sequence

from backend.adapters.github.pulls import PullRequest

TESTS_GENERATING = "Test_Gen_In_Progress"
TESTS_GENERATED = "Test_Gen_Completed"
PATCH_LIMIT = 6000
DIFF_LIMIT = 15000  # the gateway's injection filter scans every character, slowly
SOURCE_TOTAL_LIMIT = 7000
SOURCE_FILE_LIMIT = 7000
SOURCE_FILES = 3
MESSAGE_LIMIT = 1500
PYTHON_PATH = re.compile(r"[\w][\w./-]*\.py\b")
TICKET_ID = re.compile(r"\bTX-\d+\b")

# Generated code is limited to these imports. This is a filter for obvious misuse, not a
# sandbox: the run itself has a read-only token and no secrets.
ALLOWED_IMPORTS = {
    "collections", "conftest", "copy", "dataclasses", "datetime", "decimal", "enum", "fastapi",
    "fractions", "functools", "io", "itertools", "json", "math", "numpy", "pandas", "pyarrow",
    "pydantic", "pytest", "re", "services", "sklearn", "sqlalchemy", "sqlite3", "tests",
    "typing", "unittest", "uuid",
}
FORBIDDEN_BUILTINS = {
    "__builtins__", "__import__", "breakpoint", "compile", "delattr", "eval", "exec", "getattr",
    "globals", "input", "locals", "open", "setattr", "vars",
}
# Reaching one of these through a module or object is refused.
FORBIDDEN_MEMBERS = {
    "Popen", "builtins", "environ", "getenv", "import_module", "importlib", "importorskip",
    "open", "os", "popen", "shutil", "skip", "skipif", "socket", "subprocess", "sys", "system",
    "urlopen", "xfail",
}
NETWORK_MODULES = {"httpx", "requests", "urllib", "urllib3"}
# A plain "import requests" is accepted so a test can replace it; see _replaced_network_uses.
PATCHABLE_IMPORTS = {"httpx", "requests"}
EXCEPTION_SUFFIXES = ("Error", "Exception", "Timeout")


class WorkflowError(Exception):
    """A problem a person can fix; the message is shown on the card."""


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def pull_payload(pull: PullRequest, limit: int = DIFF_LIMIT) -> dict:
    files, used = [], 0
    for item in pull.files:
        patch = item.patch[:PATCH_LIMIT]
        room = max(limit - used, 0)
        patch = patch[:room]
        used += len(patch)
        files.append({"path": item.path, "status": item.status, "patch": patch,
                      "truncated": len(patch) < len(item.patch)})
    return {"title": pull.title, "description": pull.body[:2000], "head_sha": pull.head_sha,
            "files": files}


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    return "tests" in parts[:-1] or parts[-1].startswith("test_") or parts[-1] == "conftest.py"


def source_paths(passages: Sequence[dict], pull: PullRequest) -> list[str]:
    """Files the specification names first, then the non-test Python files the change touches."""
    named = [path for passage in passages for path in PYTHON_PATH.findall(passage.get("text", ""))]
    changed = [item.path for item in pull.files if item.status != "removed"]
    ordered = [path for path in dict.fromkeys([*named, *changed])
               if path.endswith(".py") and not _is_test_path(path)]
    return ordered[:SOURCE_FILES * 2]


def excerpt(source: str, limit: int, hints: str) -> str:
    """The file when it fits; otherwise signatures, with the bodies of functions named in `hints`."""
    if len(source) <= limit:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source[:limit]
    lines = source.splitlines()
    parts = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        end = node.end_lineno or node.lineno
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        if node.name in hints:
            parts.append("\n".join(lines[start - 1:end]))
        else:
            doc = (ast.get_docstring(node) or "").splitlines()[:1]
            parts.append("\n".join(lines[start - 1:node.lineno])
                         + (f'\n    """{doc[0]}"""' if doc else "") + "\n    ...")
    return "\n\n".join(parts)[:limit]


def _bound_names(tree: ast.AST) -> set[str]:
    """Names a piece of code creates: imports, definitions, parameters, assignments."""
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound.add(node.id)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            bound.update((a.asname or a.name).split(".")[0] for a in node.names)
    return bound


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _replaced_network_uses(tree: ast.AST) -> set[int]:
    """Nodes where naming a network module cannot send anything.

    That is the target of monkeypatch.setattr, which replaces it, and the path to one of
    its exception classes, which a fake raises.
    """
    allowed: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call) and node.args
            and isinstance(node.func, ast.Attribute) and node.func.attr == "setattr"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "monkeypatch"
        ):
            allowed.update(id(part) for part in ast.walk(node.args[0]))
        elif isinstance(node, ast.Attribute) and node.attr.endswith(EXCEPTION_SUFFIXES):
            allowed.update(id(part) for part in ast.walk(node))
    return allowed


def unsafe_use(tree: ast.AST) -> str | None:
    """The first thing in the code that generated tests may not use, or None."""
    replaced = _replaced_network_uses(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                patchable = alias.name in PATCHABLE_IMPORTS and alias.asname is None
                if root not in ALLOWED_IMPORTS and not patchable:
                    return alias.name
                if alias.name in FORBIDDEN_MEMBERS or _is_dunder(alias.name):
                    return alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or "."
            if module.split(".")[0] not in ALLOWED_IMPORTS:
                return module
            for alias in node.names:
                if alias.name in FORBIDDEN_MEMBERS | NETWORK_MODULES or _is_dunder(alias.name):
                    return alias.name
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_BUILTINS or _is_dunder(node.id):
                return node.id
            if node.id in NETWORK_MODULES and id(node) not in replaced:
                return node.id
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_MEMBERS or _is_dunder(node.attr):
                return node.attr
            if node.attr in NETWORK_MODULES and id(node) not in replaced:
                return node.attr
    return None
