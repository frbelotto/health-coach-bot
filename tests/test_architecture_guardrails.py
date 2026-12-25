"""Automated AST and boundary guardrails protecting repository architecture."""

import ast
import subprocess
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent / "app"


def _module_name_for(path: Path) -> str:
    rel = path.relative_to(APP_ROOT.parent).with_suffix("").parts
    return ".".join(rel[:-1] if rel[-1] == "__init__" else rel)


def _collect_runtime_app_imports(path: Path) -> set[str]:
    """Collect all top-level and function-local runtime `app.*` imports, skipping TYPE_CHECKING."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    edges: set[str] = set()

    def visit(node: ast.AST) -> None:
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("app."):
                    edges.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app"):
            edges.add(node.module)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return edges


def test_no_runtime_import_cycles_in_app() -> None:
    """Assert the runtime import graph under `app/` is strictly acyclic (top-level + local)."""
    graph: dict[str, set[str]] = {}
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        graph[_module_name_for(py_file)] = _collect_runtime_app_imports(py_file)

    cycles: set[tuple[str, ...]] = set()
    for start in sorted(graph):
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            cur, path = stack.pop()
            for nxt in graph.get(cur, ()):
                if nxt == start and len(path) >= 2:
                    min_idx = min(range(len(path)), key=lambda i: path[i])
                    cycles.add(tuple(path[min_idx:] + path[:min_idx]))
                elif nxt in graph and nxt not in path and len(path) < 10:
                    stack.append((nxt, [*path, nxt]))

    assert not cycles, f"Detected runtime import cycles in app/: {sorted(cycles)}"


def test_app_db_does_not_import_pydantic_ai() -> None:
    """Importing `app.db` in a clean interpreter must not pull in `pydantic_ai`."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, app.db; "
                "leaked = [m for m in sys.modules if m == 'pydantic_ai' or m.startswith('pydantic_ai.')]; "
                "assert not leaked, f'pydantic_ai leaked into app.db: {leaked}'"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_app_db_does_not_import_app_ai() -> None:
    """Importing `app.db` in a clean interpreter must not pull in `app.ai`."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, app.db; "
                "leaked = [m for m in sys.modules if m == 'app.ai' or m.startswith('app.ai.')]; "
                "assert not leaked, f'app.ai leaked into app.db: {leaked}'"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_oauth_server_has_no_private_http_access_or_slf001() -> None:
    """`app/oauth_server.py` must use public `gh_client.http_client` without `SLF001`."""
    source = (APP_ROOT / "oauth_server.py").read_text(encoding="utf-8")
    assert "SLF001" not in source
    assert "._http" not in source


def test_invite_guide_has_no_private_imports_from_i18n_service() -> None:
    """`app/i18n/invite_guide.py` must import shared helpers from `_common`, not private symbols from `service`."""
    tree = ast.parse((APP_ROOT / "i18n" / "invite_guide.py").read_text(encoding="utf-8"))
    bad_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "app.i18n.service":
            for alias in node.names:
                if alias.name.startswith("_"):
                    bad_imports.append(alias.name)
    assert not bad_imports, f"Private imports from app.i18n.service: {bad_imports}"


def _collect_all_imports(path: Path) -> set[str]:
    """Collect all imported module names (top-level, local, and TYPE_CHECKING)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def _matches_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def test_six_layer_import_boundaries() -> None:
    """Enforce the 6-layer DAG import boundaries across `app/`."""
    rules: list[tuple[tuple[str, ...], set[str]]] = [
        (
            ("app.observability",),
            {
                "pydantic_ai",
                "logfire",
                "app.db",
                "app.google_health",
                "app.ai",
                "app.i18n",
                "app.barcode",
                "app.telegram",
            },
        ),
        (("app.db",), {"pydantic_ai", "app.ai", "app.i18n", "app.barcode", "app.telegram"}),
        (("app.google_health",), {"app.ai", "app.i18n", "app.barcode", "app.telegram"}),
        (("app.ai",), {"app.i18n", "app.barcode", "app.telegram"}),
        (("app.barcode.decoder", "app.barcode.client"), {"app.ai", "app.i18n", "app.telegram"}),
        (("app.barcode.adapter",), {"app.telegram"}),
    ]
    violations: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        mod = _module_name_for(py_file)
        imports = _collect_all_imports(py_file)
        for src_prefixes, forbidden in rules:
            if not any(_matches_prefix(mod, src) for src in src_prefixes):
                continue
            for imp in sorted(imports):
                for bad in sorted(forbidden):
                    if _matches_prefix(imp, bad):
                        violations.append(f"{mod} imports forbidden {imp} (rule: {bad})")
    assert not violations, "Six-layer import boundary violations:\n" + "\n".join(violations)


def _has_private_segment(dotted: str) -> bool:
    return any(
        part.startswith("_") and not (part.startswith("__") and part.endswith("__"))
        for part in dotted.split(".")
    )


def test_no_private_cross_module_imports() -> None:
    """Forbid importing private symbols or `_private` module segments across `app/`."""
    violations: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        mod = _module_name_for(py_file)
        package_parts = mod.split(".")[:-1] if py_file.name != "__init__.py" else mod.split(".")
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if not _matches_prefix(alias.name, "app"):
                        continue
                    if alias.name == "app.i18n._common" and _matches_prefix(mod, "app.i18n"):
                        continue
                    if _has_private_segment(alias.name):
                        violations.append(f"{mod}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base_parts = package_parts[: len(package_parts) - (node.level - 1)]
                    target = (
                        ".".join([*base_parts, node.module])
                        if node.module
                        else ".".join(base_parts)
                    )
                elif node.module:
                    target = node.module
                else:
                    continue
                if not _matches_prefix(target, "app"):
                    continue
                if target == "app.i18n._common" and _matches_prefix(mod, "app.i18n"):
                    continue
                for alias in node.names:
                    full_target = f"{target}.{alias.name}"
                    if _has_private_segment(full_target):
                        violations.append(f"{mod}: from {target} import {alias.name}")
    assert not violations, "Private cross-module imports found:\n" + "\n".join(violations)


def test_all_app_modules_within_max_loc() -> None:
    """Every Python file under `app/` must stay strictly <= 450 LOC."""
    max_loc = 450
    oversized: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        line_count = len(py_file.read_text(encoding="utf-8").splitlines())
        if line_count > max_loc:
            rel = py_file.relative_to(APP_ROOT.parent)
            oversized.append(f"{rel}: {line_count} LOC (max {max_loc})")
    assert not oversized, "Oversized modules under app/:\n" + "\n".join(oversized)


def test_ai_factory_lazy_imports_provider_sdks() -> None:
    """Importing `app.ai.factory` must not eagerly load provider SDKs or model modules."""
    script = (
        "import sys; "
        "import app.ai.factory as factory; "
        "sdk_prefixes = ('anthropic', 'openai', 'groq', 'mistralai'); "
        "model_modules = ("
        "    'pydantic_ai.models.anthropic', "
        "    'pydantic_ai.models.openai', "
        "    'pydantic_ai.models.groq', "
        "    'pydantic_ai.models.mistral', "
        "    'pydantic_ai.models.openrouter', "
        "    'pydantic_ai.models.google', "
        "); "
        "leaked_before = ["
        "    m for m in sys.modules "
        "    if any(m == p or m.startswith(p + '.') for p in sdk_prefixes) "
        "    or m in model_modules"
        "]; "
        "assert not leaked_before, f'Eagerly imported LLM modules: {sorted(leaked_before)}'; "
        "from pydantic_ai.models.fallback import FallbackModel; "
        "from tests.conftest import TEST_LLM_CONFIG; "
        "model = factory.build_model(TEST_LLM_CONFIG); "
        "assert isinstance(model, FallbackModel), f'Expected FallbackModel, got {type(model)}'; "
        "non_google_models = model_modules[:-1]; "
        "leaked_after = ["
        "    m for m in sys.modules "
        "    if any(m == p or m.startswith(p + '.') for p in sdk_prefixes) "
        "    or m in non_google_models"
        "]; "
        "assert not leaked_after, f'Unexpected non-Google LLM modules loaded: {sorted(leaked_after)}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_no_future_annotations_or_production_asserts_in_app() -> None:
    """Forbid `from __future__ import annotations` (PEP 649) and `assert` statements under `app/`."""
    future_violations: list[str] = []
    assert_violations: list[str] = []
    for py_file in sorted(APP_ROOT.rglob("*.py")):
        rel = py_file.relative_to(APP_ROOT.parent)
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
            ):
                future_violations.append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.Assert):
                assert_violations.append(f"{rel}:{node.lineno}")
    assert not future_violations, (
        "Found `from __future__ import annotations` under app/:\n" + "\n".join(future_violations)
    )
    assert not assert_violations, "Found production `assert` statements under app/:\n" + "\n".join(
        assert_violations
    )
