# Checks a mock service against the spec. CR = |H ∩ H*| / |H ∪ H*|

from __future__ import annotations

import ast
import importlib.util
import re
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from src.diff_analyzer import HTTP_METHODS, effective_parameters
from src.mock_generator import HandlerSpec, expected_handlers, is_stateful, iter_operations
from src.schema_tools import sample_value


class IssueKind(Enum):
    MISSING = "MISSING"         # the spec has an operation, the file has no handler for it
    EXTRA = "EXTRA"             # the file has a handler the spec does not describe
    ROUTE = "ROUTE"             # the handler exists but is mounted at another route
    NAME = "NAME"               # right route, wrong func name
    STATUS = "STATUS"           # wrong status_code
    SIGNATURE = "SIGNATURE"     # wrong params
    DUPLICATE = "DUPLICATE"     # the same route or funct name appears twice


@dataclass
class Issue:
    kind: IssueKind
    method: str
    route: str
    detail: str

    def __str__(self) -> str:
        return f"[{self.kind.value:<9}] {self.method.upper():<7} {self.route:<30} — {self.detail}"

    def to_dict(self) -> dict:
        return {"kind": self.kind.value, "method": self.method,
                "route": self.route, "detail": self.detail}


@dataclass
class FoundHandler:
    name: str
    method: str
    route: str
    status: int
    params: tuple
    lineno: int

    @property
    def identity(self) -> tuple:
        return (self.method, self.route, self.name, self.status, self.params)


@dataclass
class VerifyReport:
    issues: list[Issue] = field(default_factory=list)
    found: list[FoundHandler] = field(default_factory=list)
    expected: list[HandlerSpec] = field(default_factory=list)

    @property
    def handlers_in_file(self) -> set:
        # H
        return {f.identity for f in self.found}

    @property
    def handlers_in_spec(self) -> set:
        # H*
        return {e.identity for e in self.expected}

    @property
    def matched(self) -> set:
        return self.handlers_in_file & self.handlers_in_spec

    @property
    def union(self) -> set:
        return self.handlers_in_file | self.handlers_in_spec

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
            "handlers_in_file": len(self.handlers_in_file),
            "handlers_in_spec": len(self.handlers_in_spec),
            "issues": [i.to_dict() for i in self.issues],
        }


# --------- Reading handlers from the file

def _route_decorator(func: ast.AsyncFunctionDef | ast.FunctionDef):
    """(method, route, status)"""
    for dec in func.decorator_list:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name) and dec.func.value.id == "app"
                and dec.func.attr in HTTP_METHODS
                and dec.args and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)):
            continue
        route = dec.args[0].value
        if route.startswith("/__mock/"):        # service routes of the mock itself
            return None
        status = next((kw.value.value for kw in dec.keywords
                       if kw.arg == "status_code" and isinstance(kw.value, ast.Constant)), 200)
        return dec.func.attr, route, status
    return None


def _signature(func) -> tuple:
    a = func.args
    positional = [*a.posonlyargs, *a.args]
    first_default = len(positional) - len(a.defaults)
    out = []
    for i, arg in enumerate(positional):
        ann = ast.unparse(arg.annotation) if arg.annotation else ""
        out.append((arg.arg, ann, i >= first_default))
    for arg, default in zip(a.kwonlyargs, a.kw_defaults, strict=True):
        ann = ast.unparse(arg.annotation) if arg.annotation else ""
        out.append((arg.arg, ann, default is not None))
    return tuple(out)


def parse_handlers(source: str) -> list[FoundHandler]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            deco = _route_decorator(node)
            if deco:
                method, route, status = deco
                found.append(FoundHandler(node.name, method, route, status,
                                          _signature(node), node.lineno))
    return sorted(found, key=lambda h: h.lineno)


# --------- Comparing the file with the spec

def verify_source(source: str, spec: dict) -> VerifyReport:
    found = parse_handlers(source)
    expected = expected_handlers(spec, stateful=is_stateful(source))
    report = VerifyReport(found=found, expected=expected)
    add = report.issues.append

    for (method, route), n in Counter((h.method, h.route) for h in found).items():
        if n > 1:
            add(Issue(IssueKind.DUPLICATE, method, route, f"route defined {n} times"))
    for name, n in Counter(h.name for h in found).items():
        if n > 1:
            first = next(x for x in found if x.name == name)
            add(Issue(IssueKind.DUPLICATE, first.method, first.route,
                      f"function '{name}' defined {n} times"))

    # handlers not matched yet, by (method, route); the first one wins for duplicates
    unmatched: dict[tuple, FoundHandler] = {}
    for handler in found:
        unmatched.setdefault((handler.method, handler.route), handler)

    for e in expected:
        h = unmatched.pop((e.method, e.route)) if (e.method, e.route) in unmatched else None
        if h is None:
            # the same func may be mounted at another route
            alt = next((x for x in unmatched.values()
                        if x.name == e.name and x.method == e.method), None)
            if alt is not None:
                unmatched.pop((alt.method, alt.route))
                add(Issue(IssueKind.ROUTE, e.method, e.route,
                          f"handler '{e.name}' is mounted at '{alt.route}'"))
            else:
                add(Issue(IssueKind.MISSING, e.method, e.route,
                          f"no handler for the specified operation (expected '{e.name}')"))
            continue
        if h.name != e.name:
            add(Issue(IssueKind.NAME, e.method, e.route,
                      f"function is '{h.name}', expected '{e.name}'"))
        if h.status != e.status:
            add(Issue(IssueKind.STATUS, e.method, e.route,
                      f"status_code is {h.status}, expected {e.status}"))
        if h.params != e.signature:
            add(Issue(IssueKind.SIGNATURE, e.method, e.route,
                      f"parameters {_fmt(h.params)} differ from expected {_fmt(e.signature)}"))

    for (method, route), extra in unmatched.items():
        add(Issue(IssueKind.EXTRA, method, route,
                  f"handler '{extra.name}' is not described in the specification"))
    return report


def _fmt(params: tuple) -> str:
    return "(" + ", ".join(f"{n}: {t}" + (" = ..." if d else "") for n, t, d in params) + ")"


def verify_service(spec: dict, service_path: str) -> VerifyReport:
    return verify_source(Path(service_path).read_text(encoding="utf-8"), spec)


def print_verify_report(report: VerifyReport) -> None:
    print("=" * 60)
    print("  MOCK SERVICE vs SPECIFICATION")
    print("=" * 60)
    print(f"\n  Handlers in file:          {len(report.handlers_in_file)}")
    print(f"  Operations in spec:        {len(report.handlers_in_spec)}")
    print(f"  Consistency (Jaccard):     {report.consistency:.1%}")
    if report.ok:
        print("\n✅  The service is consistent with the specification.\n")
        return
    print(f"\n🔴  DISCREPANCIES ({len(report.issues)}):")
    print("-" * 60)
    for i in report.issues:
        print(f"  {i}")
    print()


# --------- Probing the running service (verify --probe)

@dataclass
class ProbeResult:
    method: str
    url: str
    status: int | None          # None if the call raised an exception
    problem: str = ""           # schema mismatch or server error, empty if none

    def __str__(self) -> str:
        s = "ERR" if self.status is None else str(self.status)
        tail = f" — {self.problem}" if self.problem else ""
        return f"[{s:>3}] {self.method.upper():<7} {self.url}{tail}"


def _sample_param(p: dict):
    v = sample_value(p.get("schema") or {"type": "string"})
    return "1" if v is None or isinstance(v, (dict, list)) else v


def _load_app(service_path: str):
    spec = importlib.util.spec_from_file_location("probed_mock_service", service_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import the service file: {service_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if hasattr(mod, "_MOCK_CONFIG"):            # set by the generated support region
        mod._MOCK_CONFIG.update(check_responses=True, error_rate=0.0, delay_ms=0.0)
    return mod.app


def probe_service(spec: dict, service_path: str) -> list[ProbeResult]:
    """imports the service and call every GET op with example params"""
    from fastapi.testclient import TestClient     # needs httpx

    client = TestClient(_load_app(service_path), raise_server_exceptions=False)
    results = []
    for path, method, op, item in iter_operations(spec.get("paths", {})):
        if method != "get":
            continue
        params = effective_parameters(item, op)
        url = path
        for p in params:
            if p.get("in") == "path":
                url = url.replace("{" + str(p.get("name")) + "}", str(_sample_param(p)))
        url = re.sub(r"\{[^}]+\}", "1", url)
        query = {p["name"]: _sample_param(p) for p in params
                 if p.get("in") == "query" and p.get("required")}
        try:
            r = client.get(url, params=query)
        except Exception as exc:
            results.append(ProbeResult(method, url, None, f"{type(exc).__name__}: {exc}"))
            continue
        problem = r.headers.get("x-mock-schema-violation", "")
        if problem:
            problem = "response does not match the schema: " + problem
        elif r.status_code >= 500:
            problem = f"server error: {r.text[:120]}"
        results.append(ProbeResult(method, url, r.status_code, problem))
    return results


def print_probe_report(results: list[ProbeResult]) -> None:
    bad = [r for r in results if r.problem]
    print("=" * 60)
    print("  PROBE: GET operations called with example parameters")
    print("=" * 60)
    print(f"\n  Calls: {len(results)}, with problems: {len(bad)}\n")
    for r in results:
        print(f"  {r}")
    print()
