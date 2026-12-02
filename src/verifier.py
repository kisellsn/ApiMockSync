"""
Consistency verification: does the mock service file match the specification?

Compares the set of handlers H found in the generated file with the set H*
that the specification requires, and reports every discrepancy.
Consistency CR = |H ∩ H*| / |H ∪ H*|.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from src.mock_generator import HTTP_METHODS, HandlerSpec, expected_handlers, is_stateful


@dataclass
class Issue:
    kind:   str        # MISSING / EXTRA / ROUTE / NAME / STATUS / SIGNATURE / DUPLICATE
    method: str
    route:  str
    detail: str

    def __str__(self) -> str:
        return f"[{self.kind:<9}] {self.method.upper():<7} {self.route:<30} — {self.detail}"


@dataclass
class FoundHandler:
    name:   str
    method: str
    route:  str
    status: int
    params: tuple
    lineno: int

    @property
    def identity(self) -> tuple:
        return (self.method, self.route, self.name, self.status, self.params)


@dataclass
class VerifyReport:
    issues:   list[Issue] = field(default_factory=list)
    found:    list[FoundHandler] = field(default_factory=list)
    expected: list[HandlerSpec] = field(default_factory=list)

    @property
    def _h(self) -> set:
        return {f.identity for f in self.found}

    @property
    def _h_star(self) -> set:
        return {e.identity for e in self.expected}

    @property
    def matched(self) -> set:
        return self._h & self._h_star

    @property
    def union(self) -> set:
        return self._h | self._h_star

    @property
    def consistency(self) -> float:
        return len(self.matched) / len(self.union) if self.union else 1.0

    @property
    def ok(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "consistency": round(self.consistency, 4),
            "handlers_in_file": len(self._h),
            "handlers_in_spec": len(self._h_star),
            "issues": [vars(i) for i in self.issues],
        }


# ─────────────────────────────────────────
# Parsing the service file
# ─────────────────────────────────────────

def _route_decorator(func: ast.AsyncFunctionDef | ast.FunctionDef):
    """Returns (method, route, status) of the `@app.<method>(...)` decorator."""
    for dec in func.decorator_list:
        if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "app"
                and dec.func.attr in HTTP_METHODS
                and dec.args and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
                and not dec.args[0].value.startswith("/__mock/")):
            status = 200
            for kw in dec.keywords:
                if kw.arg == "status_code" and isinstance(kw.value, ast.Constant):
                    status = kw.value.value
            return dec.func.attr, dec.args[0].value, status
    return None


def _signature(func) -> tuple:
    a = func.args
    positional = [*a.posonlyargs, *a.args]
    n_def = len(a.defaults)
    firsts = len(positional) - n_def
    out = []
    for i, arg in enumerate(positional):
        ann = ast.unparse(arg.annotation) if arg.annotation else ""
        out.append((arg.arg, ann, i >= firsts))
    for arg, default in zip(a.kwonlyargs, a.kw_defaults):
        ann = ast.unparse(arg.annotation) if arg.annotation else ""
        out.append((arg.arg, ann, default is not None))
    return tuple(out)


def parse_handlers(source: str) -> list[FoundHandler]:
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            deco = _route_decorator(node)
            if deco:
                method, route, status = deco
                found.append(FoundHandler(node.name, method, route, status,
                                          _signature(node), node.lineno))
    return sorted(found, key=lambda h: h.lineno)


# ─────────────────────────────────────────
# Verification
# ─────────────────────────────────────────

def verify_source(source: str, spec: dict) -> VerifyReport:
    found = parse_handlers(source)
    expected = expected_handlers(spec, stateful=is_stateful(source))
    report = VerifyReport(found=found, expected=expected)
    add = report.issues.append

    # duplicates in the file
    seen_keys: dict[tuple, int] = {}
    seen_names: dict[str, int] = {}
    for h in found:
        seen_keys[(h.method, h.route)] = seen_keys.get((h.method, h.route), 0) + 1
        seen_names[h.name] = seen_names.get(h.name, 0) + 1
    for (method, route), n in seen_keys.items():
        if n > 1:
            add(Issue("DUPLICATE", method, route, f"route defined {n} times"))
    for name, n in seen_names.items():
        if n > 1:
            h = next(x for x in found if x.name == name)
            add(Issue("DUPLICATE", h.method, h.route,
                      f"function '{name}' defined {n} times"))

    by_key = {}
    for h in found:
        by_key.setdefault((h.method, h.route), h)
    unmatched_found = {k: h for k, h in by_key.items()}

    for e in expected:
        key = (e.method, e.route)
        h = unmatched_found.pop(key, None)
        if h is None:
            # same function present under another route?
            alt = next((x for k, x in unmatched_found.items()
                        if x.name == e.name and x.method == e.method), None)
            if alt is not None:
                unmatched_found.pop((alt.method, alt.route))
                add(Issue("ROUTE", e.method, e.route,
                          f"handler '{e.name}' is mounted at '{alt.route}'"))
            else:
                add(Issue("MISSING", e.method, e.route,
                          f"no handler for the specified operation (expected '{e.name}')"))
            continue
        if h.name != e.name:
            add(Issue("NAME", e.method, e.route,
                      f"function is '{h.name}', expected '{e.name}'"))
        if h.status != e.status:
            add(Issue("STATUS", e.method, e.route,
                      f"status_code is {h.status}, expected {e.status}"))
        if h.params != e.signature:
            add(Issue("SIGNATURE", e.method, e.route,
                      f"parameters {_fmt(h.params)} differ from expected {_fmt(e.signature)}"))

    for (method, route), h in unmatched_found.items():
        add(Issue("EXTRA", method, route,
                  f"handler '{h.name}' is not described in the specification"))
    return report


def _fmt(params: tuple) -> str:
    return "(" + ", ".join(
        f"{n}: {t}" + (" = ..." if d else "") for n, t, d in params) + ")"


def verify_service(spec: dict, service_path: str) -> VerifyReport:
    return verify_source(Path(service_path).read_text(encoding="utf-8"), spec)


def print_verify_report(report: VerifyReport) -> None:
    print("=" * 60)
    print("  MOCK SERVICE vs SPECIFICATION")
    print("=" * 60)
    print(f"\n  Handlers in file:          {len(report._h)}")
    print(f"  Operations in spec:        {len(report._h_star)}")
    print(f"  Consistency (Jaccard):     {report.consistency:.1%}")
    if report.ok:
        print("\n✅  The service is consistent with the specification.\n")
        return
    print(f"\n🔴  DISCREPANCIES ({len(report.issues)}):")
    print("-" * 60)
    for i in report.issues:
        print(f"  {i}")
    print()
