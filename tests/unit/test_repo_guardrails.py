"""Guardrails that must hold from day one, before any workflow code exists.

They encode three product rules: held-out evaluation data never reaches retrieval, prompts or agent
tools; the agent can only write test files inside the target checkout; and no secret is ever
committed in a template.
"""

import importlib
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]  # repository root = the assistant project root


def load(name: str) -> dict:
    return yaml.safe_load((REPO / "configs" / name).read_text())


def covers(prefix: str, path: str) -> bool:
    """True when `path` is `prefix` itself or lies below it."""
    prefix = prefix.rstrip("/")
    path = path.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def overlaps(a: str, b: str) -> bool:
    return covers(a, b) or covers(b, a)


@pytest.fixture(scope="module")
def retrieval() -> dict:
    return load("retrieval_sources.yml")


@pytest.fixture(scope="module")
def tools() -> dict:
    return load("agent_tools.yml")


@pytest.fixture(scope="module")
def target_root(tools) -> Path:
    return REPO / tools["target_root"]


def test_held_out_paths_exist(retrieval):
    assert retrieval["held_out"], "held_out must not be empty"
    for path in retrieval["held_out"]:
        assert (REPO / path).exists(), f"held-out path does not exist: {path}"


def test_held_out_is_never_indexed_or_read_as_input(retrieval):
    readable = retrieval["index"] + retrieval["structured_inputs"]
    for held in retrieval["held_out"]:
        for source in readable:
            assert not overlaps(held, source), f"{source} overlaps held-out {held}"


def test_indexed_and_structured_sources_exist(retrieval):
    for source in retrieval["index"] + retrieval["structured_inputs"]:
        assert (REPO / source).is_file(), f"missing source: {source}"


def test_target_checkout_exists(target_root):
    assert target_root.is_dir()


def test_held_out_lies_outside_the_target_checkout(retrieval, target_root):
    """The agent works inside target_root only, so held-out data is unreachable by construction."""
    for held in retrieval["held_out"]:
        resolved = (REPO / held).resolve()
        assert not resolved.is_relative_to(target_root.resolve()), f"{held} is inside the target"
        assert not target_root.resolve().is_relative_to(resolved), f"target is inside {held}"


def test_agent_scope_stays_inside_the_target(tools, target_root):
    for allowed in tools["read_allow"] + tools["write_allow"]:
        assert ".." not in Path(allowed).parts, f"{allowed} escapes the target"
        assert not Path(allowed).is_absolute(), f"{allowed} must be relative to target_root"
        assert (target_root / allowed).exists(), f"{allowed} does not exist in the target"


def test_agent_writes_test_files_only(tools):
    assert tools["write_allow"], "write_allow must be explicit"
    assert all(covers("tests", p) for p in tools["write_allow"])
    assert tools["write_filename_glob"].startswith("test_")


def test_agent_never_reads_secrets_or_ci_config(tools):
    for protected in (".env", ".git/", ".github/"):
        assert any(covers(deny, protected) for deny in tools["read_deny"]), protected


def test_commands_are_argv_lists_without_a_shell(tools):
    assert tools["commands"], "command allowlist must not be empty"
    forbidden = {"sh", "bash", "zsh", "-c", "curl", "wget", "git"}
    for command in tools["commands"]:
        argv = command["argv"]
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert not forbidden & set(argv), f"{command['id']} uses a forbidden token"


def test_executor_is_isolated(tools):
    executor = tools["executor"]
    assert executor["network"] is False
    assert executor["env_passthrough"] == []
    assert executor["timeout_seconds"] > 0


SECRET_PATTERNS = [
    r"xox[abprs]-[0-9A-Za-z-]{10,}",  # Slack tokens
    r"gh[pousr]_[0-9A-Za-z]{20,}",  # GitHub tokens
    r"github_pat_[0-9A-Za-z_]{20,}",
    r"\bsk-[0-9A-Za-z_-]{20,}",  # provider API keys
    r"\bgsk_[0-9A-Za-z]{20,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
]


@pytest.mark.parametrize(
    "path",
    [REPO / ".env.example", REPO / "configs" / "assistant.example.yml"],
    ids=lambda p: p.name,
)
def test_templates_contain_placeholders_only(path):
    text = path.read_text()
    for pattern in SECRET_PATTERNS:
        assert not re.search(pattern, text), f"{path.name} looks like it contains a secret"


def test_env_example_defaults_to_simulated_mode():
    assert "ASSISTANT_MODE=simulated" in (REPO / ".env.example").read_text()


def test_prompts_do_not_embed_held_out_reference_cases():
    for prompt in (REPO / "prompts").rglob("*.md"):
        cited = re.search(r"\bREF-\d{3}\b", prompt.read_text())
        assert not cited, f"{prompt} cites a reference case"


SUBPACKAGES = [
    "domain",
    "workflow",
    "rag",
    "agent",
    "adapters",
    "adapters.github",
    "adapters.slack",
    "adapters.llm",
    "sandbox",
    "store",
    "api",
    "observability",
]


@pytest.mark.parametrize("name", SUBPACKAGES)
def test_subpackages_import(name):
    importlib.import_module(f"qa_assistant.{name}")
