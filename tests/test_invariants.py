"""Repo-level invariants from spec §12 (anti-goals), enforced by CI.

These are the rules that are easy to state and easy to violate six files later.
"""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
EVAL = Path(__file__).resolve().parents[1] / "eval"


def _python_files(*roots: Path) -> list[Path]:
    return [p for root in roots if root.exists() for p in root.rglob("*.py")]


def test_no_wall_clock_outside_clock_module():
    """spec §12: `datetime.now()` anywhere outside clock.py.

    Checked against the parsed AST, not against raw lines: a comment or docstring
    that merely *mentions* the rule is prose, not a violation. Only real call
    expressions count.
    """
    banned_calls = {
        "datetime.now", "datetime.datetime.now", "datetime.today",
        "datetime.date.today", "date.today", "time.time", "time.monotonic",
    }
    offenders = []
    for path in _python_files(SRC, EVAL):
        if path.name == "clock.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = ast.unparse(node.func)
                if name in banned_calls:
                    offenders.append(f"{path.name}:{node.lineno}: {name}()")
    assert not offenders, "wall clock used outside clock.py:\n" + "\n".join(offenders)


def test_no_agent_framework_imports():
    """spec §12: no LangChain / CrewAI / LangGraph. Hand-rolled loop."""
    banned = re.compile(r"^\s*(?:from|import)\s+(langchain|langgraph|crewai|autogen|llama_index)")
    offenders = [
        f"{p}:{i}"
        for p in _python_files(SRC, EVAL)
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if banned.match(line)
    ]
    assert not offenders, f"agent framework imported: {offenders}"


def test_money_fields_are_integers():
    """spec §12: no floats for money. Every *_paise field is an int."""
    offenders = []
    for path in _python_files(SRC, EVAL):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"_paise\s*:\s*float", line):
                offenders.append(f"{path}:{i}: {line.strip()}")
    assert not offenders, "float used for money:\n" + "\n".join(offenders)


def imported_module(node: ast.ImportFrom, path: Path) -> str:
    """The absolute module an ImportFrom names, resolving `from ..policy import x`.

    Inside src/ imports are relative, so the package works under its installed name
    (recura) as well as from a checkout (src). An invariant that only matched the text
    `src.policy` would let `from ..policy import` straight past it.
    """
    if not node.level:
        return node.module or ""
    package = list(path.resolve().relative_to(SRC.parent).with_suffix("").parts[:-1])
    base = package[: len(package) - (node.level - 1)]
    return ".".join([*base, *([node.module] if node.module else [])])


def test_relative_imports_are_resolved_for_the_invariants():
    tree = ast.parse("from ..policy.engine import evaluate\nfrom . import ev\n")
    first, second = tree.body
    here = SRC / "decide" / "llm.py"
    assert imported_module(first, here) == "src.policy.engine"
    assert imported_module(second, here) == "src.decide"


def test_policy_is_never_shown_to_the_llm():
    """spec §1: the LLM never sees policy.yaml and cannot modify it.

    Checked as real imports and real string constants in the AST. A docstring that
    states the rule is prose, not a breach of it.
    """
    decide = SRC / "decide"
    offenders = []
    for path in _python_files(decide):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = {
            ast.get_docstring(n, clean=False)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef,
                              ast.AsyncFunctionDef))
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and imported_module(node, path).startswith(
                ("src.policy", "policy")
            ):
                offenders.append(f"{path.name}:{node.lineno}: imports "
                                 f"{imported_module(node, path)}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("src.policy", "policy")):
                        offenders.append(f"{path.name}:{node.lineno}: imports {alias.name}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in docstrings:
                    continue
                if "policy.yaml" in node.value:
                    offenders.append(f"{path.name}:{node.lineno}: references policy.yaml")
    assert not offenders, f"decide/ must not reach into policy: {offenders}"


def test_agent_cannot_reach_latents():
    """spec §9.1/9.5: src/ must never import the simulator's hidden state."""
    offenders = [
        f"{p}:{i}"
        for p in _python_files(SRC)
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"(from|import)\s+eval[\.\s]", line)
    ]
    assert not offenders, f"src/ reaches into eval/ (latent leakage risk): {offenders}"


def test_no_dialect_specific_sql_outside_trigger_definitions():
    """spec §10: no Postgres-specific SQL - Razorpay runs MySQL.

    The schema must port. Checked against real string constants in the AST, skipping
    docstrings, so prose describing the rule is not mistaken for a breach of it.
    Trigger syntax is unavoidably dialect-specific and is implemented for both engines.
    """
    postgres_only = re.compile(
        r"\b(JSONB|SERIAL|BIGSERIAL|ILIKE|RETURNING|TSVECTOR|UUID_GENERATE)\b",
        re.IGNORECASE,
    )
    offenders = []
    for path in _python_files(SRC, EVAL):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc is not None:
                    docstrings.add(doc)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in docstrings:
                    continue
                if postgres_only.search(node.value):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, "Postgres-specific SQL found: " + ", ".join(offenders)


def test_no_hardcoded_currency_symbols_outside_the_market_module():
    """Locale belongs in config/markets.yaml, not scattered through the decision core.

    Razorpay operates in India, Malaysia and Singapore. A rupee symbol compiled into
    the agent is a bug for two thirds of those merchants.
    """
    offenders = []
    for path in _python_files(SRC):
        if path.name in {"market.py", "models.py"}:   # the two sanctioned places
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = {
            ast.get_docstring(n, clean=False)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef,
                              ast.AsyncFunctionDef))
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in docstrings:
                    continue
                if "₹" in node.value or node.value == "RM" or "S$" in node.value:
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"hardcoded currency symbol: {offenders}"


NETWORK_MODULES = ("httpx", "requests", "urllib.request", "smtplib", "socket", "http.client",
                   "aiohttp", "twilio", "boto3")


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = imported_module(node, path)
            found.add(base)
            found.update(f"{base}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
    return found


def _module_path(name: str) -> Path | None:
    rel = Path(*name.split("."))
    for candidate in (SRC.parent / rel.with_suffix(".py"), SRC.parent / rel / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _reachable(*entry_points: str) -> dict[str, set[str]]:
    """Every src module the entry points can import, with what each imports."""
    seen: dict[str, set[str]] = {}
    todo = list(entry_points)
    while todo:
        name = todo.pop()
        path = _module_path(name)
        if name in seen or path is None:
            continue
        seen[name] = _imports_of(path)
        todo.extend(i for i in seen[name] if i.startswith("src.") and i not in seen)
    return seen


def test_no_surface_an_operator_or_agent_can_reach_sends_or_moves_money():
    """CLAUDE.md section 13, Gate: nothing reachable from the CLI, the HTTP API or the MCP
    server sends, retries, switches or captures. The one module that may open a network
    connection is the test-mode Razorpay adapter, and its money and message methods are
    unimplemented for good."""
    graph = _reachable("src.cli", "src.mcp_server", "src.api.main")
    assert {"src.cli", "src.mcp_server", "src.api.main", "src.policy.unknowns"} <= set(graph)
    networked = {mod for mod, imports in graph.items()
                 if any(i == n or i.startswith(f"{n}.") for i in imports
                        for n in NETWORK_MODULES)}
    assert networked <= {"src.act.provider"}, f"network access from {sorted(networked)}"
    assert not any(i.startswith("eval") for imports in graph.values() for i in imports)

    from src.act.provider import RazorpayProvider
    provider = object.__new__(RazorpayProvider)
    for call in (lambda: provider.retry_payment("e", 1, "k"),
                 lambda: provider.switch_method("e", "UPI", "k")):
        with pytest.raises(NotImplementedError):
            call()
    provider._client = lambda: pytest.fail("send_nudge opened a connection")
    assert provider.send_nudge("e", "sms", "t", "en", "k").simulated


# src.act.costs is a price table the contract reads; every other src.act module acts.
_DECIDE_OR_ACT = ("agent", "decide", "shadow", "act.provider", "act.messaging", "act.voice")
# Both names the package goes by: `src` from a checkout, `recura` from the wheel.
DECISION_STACK = (*(f"{pkg}.{m}" for pkg in ("src", "recura") for m in _DECIDE_OR_ACT),
                  "anthropic", "google.genai", "google.generativeai")


def test_the_contract_check_service_never_reaches_the_decision_stack():
    """The gate answers from policy.yaml and the operator's records alone: nothing
    reachable from it imports the agent, a language-model provider, shadow mode or an
    adapter that acts (src/api/gate.py)."""
    graph = _reachable("src.api.gate")
    assert {"src.api.gate", "src.policy.check", "src.policy.records"} <= set(graph)
    reached = set(graph) | {i for imports in graph.values() for i in imports}
    assert not sorted(i for i in reached if i.startswith(DECISION_STACK))
