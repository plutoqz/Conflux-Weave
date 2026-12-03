"""Source locations for Python project entry points and direct calls."""

from __future__ import annotations

import ast
import os
import tokenize
import tomllib
from collections import defaultdict, deque
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import Path
from typing import Iterator

from conflux_weave.projects import DEFAULT_IGNORE_DIRS, Project


MAX_SOURCE_FILES = 300
MAX_SOURCE_BYTES = 1_048_576
MAX_RETURNED_CALLS = 600
SUPPORT_DIRECTORIES = {"test", "tests", "scripts", "tools", "examples", "benchmarks"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True, slots=True)
class Location:
    path: str
    line: int
    symbol: str

    def to_dict(self) -> dict[str, str | int]:
        return {"path": self.path, "line": self.line, "symbol": self.symbol}


class ScopeNodes(ast.NodeVisitor):
    def __init__(self, statements: list[ast.stmt]) -> None:
        self.nodes: list[ast.AST] = []
        for statement in statements:
            self.visit(statement)

    def generic_visit(self, node: ast.AST) -> None:
        self.nodes.append(node)
        super().generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.nodes.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef
    visit_Lambda = visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_FunctionDef


def _dotted(expr: ast.AST) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute) and (base := _dotted(expr.value)):
        return f"{base}.{expr.attr}"
    return ""


def _main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    return any(
        isinstance(name, ast.Name) and name.id == "__name__"
        and isinstance(value, ast.Constant) and value.value == "__main__"
        for name, value in ((left, right), (right, left))
    )


def _module_name(path: Path) -> str:
    parts = path.with_suffix("").parts
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts)


def _bindings(
    statements: list[ast.stmt], module: str, package: str, inherited: dict[str, str | None] | None
) -> dict[str, str | None]:
    result = dict(inherited or {})
    direct = set(statements)
    seen: dict[str, list[str | None]] = defaultdict(list)
    for node in ScopeNodes(statements).nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            seen[node.name].append(f"{module}.{node.name}" if node in direct and inherited is None else None)
        elif isinstance(node, ast.Import):
            for item in node.names:
                name = item.asname or item.name.split(".")[0]
                seen[name].append((item.name if item.asname else name) if node in direct else None)
        elif isinstance(node, ast.ImportFrom):
            try:
                origin = resolve_name("." * node.level + (node.module or ""), package)
            except ImportError:
                origin = ""
            for item in node.names:
                if item.name != "*":
                    seen[item.asname or item.name].append(f"{origin}.{item.name}" if origin and node in direct else None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            seen[node.id].append(None)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar, ast.ExceptHandler)) and node.name:
            seen[node.name].append(None)
    result.update({name: values[0] if len(values) == 1 else None for name, values in seen.items()})
    return result


def _scopes(tree: ast.Module) -> Iterator[tuple[str, ast.AST, list[ast.stmt]]]:
    yield "<module>", tree, tree.body
    for node in tree.body:
        if isinstance(node, FUNCTIONS):
            yield node.name, node, node.body
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, FUNCTIONS):
                    yield f"{node.name}.{method.name}", method, method.body


def _scan_files(root: Path) -> tuple[list[Path], int]:
    sources = []
    support = 0
    for directory, names, files in os.walk(root):
        names[:] = [name for name in names if not name.startswith(".") and name not in DEFAULT_IGNORE_DIRS]
        relative = Path(directory).relative_to(root)
        for name in files:
            if not name.endswith(".py"):
                continue
            if SUPPORT_DIRECTORIES.intersection(relative.parts) or name.startswith("test_") or name == "conftest.py":
                support += 1
            else:
                sources.append(relative / name)
    return sorted(sources, key=lambda p: (p.parts[0] != "src", p.as_posix())), support


def build_source_guide(project: Project) -> dict:
    roots = [Path(path).resolve() for path in (project.root_paths or [project.root_path])]
    entries = []
    calls = []
    unreadable = []
    unresolved_entries = []
    source_files = parsed_files = support_files = 0

    for index, root in enumerate(roots):
        prefix = f"{index}:{root.name or f'folder-{index}'}/" if len(roots) > 1 else ""
        files, support = _scan_files(root)
        source_files += len(files)
        support_files += support
        modules = []
        definitions: dict[str, list[Location]] = defaultdict(list)
        for relative in files[:MAX_SOURCE_FILES]:
            path = root / relative
            display_path = prefix + relative.as_posix()
            try:
                if not path.resolve().is_relative_to(root) or path.stat().st_size > MAX_SOURCE_BYTES:
                    raise ValueError("source size")
                with tokenize.open(path) as file:
                    tree = ast.parse(file.read(), filename=display_path)
            except (OSError, SyntaxError, UnicodeError, ValueError):
                unreadable.append(display_path)
                continue
            parsed_files += 1
            module = _module_name(relative)
            package = module if relative.name == "__init__.py" else module.rpartition(".")[0]
            modules.append((display_path, module, package, tree))
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    definitions[f"{module}.{node.name}"].append(Location(display_path, node.lineno, node.name))
            for name, node, _ in _scopes(tree):
                if name != "<module>":
                    definitions[f"{module}.{name}"].append(Location(display_path, node.lineno, name))
            if relative.name == "__main__.py":
                entries.append({"label": f"python -m {module.rpartition('.')[0] or module}", "location": Location(display_path, 1, "<module>")})
            else:
                for guard in filter(_main_guard, tree.body):
                    entries.append({"label": f"{module} (__main__)", "location": Location(display_path, guard.lineno, "<module>")})

        try:
            metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        except FileNotFoundError:
            metadata = {}
        except (OSError, ValueError):
            metadata = {}
            unreadable.append(prefix + "pyproject.toml")
        for command, target in metadata.get("project", {}).get("scripts", {}).items():
            locations = definitions.get(target.replace(":", "."), ()) if isinstance(target, str) else ()
            if len(locations) == 1:
                entries.append({"label": command, "location": locations[0]})
            else:
                unresolved_entries.append(f"{command}: {target}")

        for display_path, module, package, tree in modules:
            top = _bindings(tree.body, module, package, None)
            for symbol, node, body in _scopes(tree):
                if symbol == "<module>":
                    bindings = top
                else:
                    bindings = _bindings(body, module, package, top)
                    args = node.args
                    for arg in args.posonlyargs + args.args + args.kwonlyargs + [a for a in (args.vararg, args.kwarg) if a]:
                        bindings[arg.arg] = None
                for call in ScopeNodes(body).nodes:
                    if not isinstance(call, ast.Call):
                        continue
                    head, dot, rest = _dotted(call.func).partition(".")
                    if not (base := bindings.get(head)):
                        continue
                    locations = definitions.get(base + dot + rest, ())
                    if len(locations) == 1:
                        calls.append((Location(display_path, call.lineno, symbol), locations[0]))

    by_caller = defaultdict(list)
    for call in calls:
        by_caller[(call[0].path, call[0].symbol)].append(call)
    pending = deque((entry["location"].path, entry["location"].symbol) for entry in entries)
    visited = set()
    ordered = {}
    while pending:
        key = pending.popleft()
        if key in visited:
            continue
        visited.add(key)
        for call in by_caller[key]:
            ordered[call] = True
            pending.append((call[1].path, call[1].symbol))
    for call in calls:
        ordered.setdefault(call, False)
    return {
        "source_files": source_files,
        "parsed_files": parsed_files,
        "support_files": support_files,
        "unscanned_files": source_files - parsed_files - sum(path.endswith(".py") for path in unreadable),
        "unreadable": unreadable,
        "unresolved_entries": unresolved_entries,
        "entries": [{"label": item["label"], "location": item["location"].to_dict()} for item in entries],
        "call_count": len(ordered),
        "calls": [
            {"caller": caller.to_dict(), "target": target.to_dict(), "reachable": reachable}
            for (caller, target), reachable in list(ordered.items())[:MAX_RETURNED_CALLS]
        ],
    }
