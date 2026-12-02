from __future__ import annotations

import ast
import json
import os
import re
import shutil
from pathlib import Path

import libcst as cst

from src.diff_analyzer import HTTP_METHODS, ApiChange, ChangeTarget, Operation, ref_name, ref_of
from src.log import log
from src.mock_generator import (
    ENTRY_POINT_MARKER,
    LOGIC_PLACEHOLDER,
    expected_handlers,
    handler_name,
    is_stateful,
    iter_operations,
    render_handler,
    replace_support,
    stateful_collections,
)
from src.schema_tools import field_name, json_body_schema
from src.verifier import parse_handlers, verify_source


# --------- Reading user logic

class MarkerError(ValueError):
    # unclosed, nested or mismatched USER_LOGIC markers
    pass


def extract_user_logic(source_code: str) -> dict[str, list[str]]:
    """return {handler: zone lines} for non-empty zones"""
    user_logic: dict[str, list[str]] = {}
    current: str | None = None
    buffer: list[str] = []

    for n, line in enumerate(source_code.splitlines(), start=1):
        start = re.search(r"USER_LOGIC_START:(\w+)", line)
        end = re.search(r"USER_LOGIC_END:(\w+)", line)
        if start:
            if current is not None:
                raise MarkerError(f"line {n}: START '{start.group(1)}' inside "
                                  f"unclosed block '{current}'")
            current, buffer = start.group(1), [line]
        elif end:
            if current is None:
                raise MarkerError(f"line {n}: END '{end.group(1)}' without START")
            if end.group(1) != current:
                raise MarkerError(f"line {n}: END '{end.group(1)}' does not match "
                                  f"START '{current}'")
            buffer.append(line)
            if any(x.strip() and x.strip() != LOGIC_PLACEHOLDER for x in buffer[1:-1]):
                user_logic[current] = buffer
            current, buffer = None, []
        elif current is not None:
            buffer.append(line)

    if current is not None:
        raise MarkerError(f"block '{current}' is not closed")
    return user_logic


# --------- Archive of logic from removed handlers

def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _orphans_path(service_path: str) -> Path:
    p = Path(service_path)
    return p.with_name(p.stem + ".orphans.json")


def load_orphans(service_path: str) -> dict[str, list[str]]:
    path = _orphans_path(service_path)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_orphans(service_path: str, orphans: dict[str, list[str]]) -> None:
    path = _orphans_path(service_path)
    if orphans:
        _atomic_write(path, json.dumps(orphans, ensure_ascii=False, indent=2))
    elif path.exists():
        path.unlink()


def _bump_version(source: str, version: str) -> str:
    version = str(version).replace('"', "'")
    head, sep, tail = source.partition("\n@app.")
    head = re.sub(r'^(\s*version=)"[^"]*"',
                  lambda m: f'{m.group(1)}"{version}"', head, flags=re.M)
    head = re.sub(r'^Specification Version: .*$',
                  lambda m: f"Specification Version: {version}", head, flags=re.M)
    return head + sep + tail


# --------- CST helpers

def _is_route_decorator(dec: cst.Decorator) -> bool:
    call = dec.decorator
    return (isinstance(call, cst.Call)
            and isinstance(call.func, cst.Attribute)
            and isinstance(call.func.value, cst.Name)
            and call.func.value.value == "app"
            and call.func.attr.value in HTTP_METHODS)


def _code(node: cst.CSTNode) -> str:
    return cst.Module([]).code_for_node(node)


def _param_names(params: cst.Parameters) -> list[str]:
    return [p.name.value for p in (*params.posonly_params, *params.params, *params.kwonly_params)]


def _marker_index(stmts, marker: str) -> int | None:
    for i, st in enumerate(stmts):
        for line in getattr(st, "leading_lines", ()):
            if line.comment is not None and marker in line.comment.value:
                return i
    return None


def zone_bounds(func: cst.FunctionDef) -> tuple[int, int] | None:
    """return (start, end) of the USER_LOGIC
        body[start:end] is user code, body[end:] is the mock response
    """
    stmts = list(func.body.body)
    start = _marker_index(stmts, "USER_LOGIC_START:")
    end = _marker_index(stmts, "USER_LOGIC_END:")
    if start is None or end is None or end < start:
        return None
    return start, end


def _map_zone(func: cst.FunctionDef, bounds: tuple[int, int],
              transformer: cst.CSTTransformer) -> cst.FunctionDef:
    start, end = bounds
    stmts = list(func.body.body)
    new = stmts[:start] + [st.visit(transformer) for st in stmts[start:end]] + stmts[end:]
    return func.with_changes(body=func.body.with_changes(body=new))


# --------- Renames inside user logic

class _NameRenamer(cst.CSTTransformer):
    """renames variables consistently
    attributes, keyword names, strings and comments not changed
    """

    def __init__(self, mapping: dict[str, str]) -> None:
        super().__init__()
        self.mapping = mapping

    def leave_Name(self, original_node, updated_node):
        new = self.mapping.get(updated_node.value)
        return updated_node.with_changes(value=new) if new else updated_node

    def leave_Attribute(self, original_node, updated_node):
        return updated_node.with_changes(attr=original_node.attr)

    def leave_Arg(self, original_node, updated_node):
        if original_node.keyword is not None:
            return updated_node.with_changes(keyword=original_node.keyword)
        return updated_node


class _NameCollector(cst.CSTVisitor):
    def __init__(self) -> None:
        self.names: set[str] = set()

    def visit_Name(self, node) -> None:
        self.names.add(node.value)


def rename_in_zone(func: cst.FunctionDef, mapping: dict[str, str]):
    """returns (function, applied, skipped). skipped if the new name is taken"""
    bounds = zone_bounds(func)
    if not mapping or bounds is None or bounds[0] == bounds[1]:
        return func, {}, {}
    collector = _NameCollector()
    for st in list(func.body.body)[bounds[0]:bounds[1]]:
        st.visit(collector)
    used = {o: n for o, n in mapping.items() if o in collector.names}
    skipped = {o: n for o, n in used.items() if n in collector.names}
    applied = {o: n for o, n in used.items() if o not in skipped}
    if not applied:
        return func, {}, skipped
    return _map_zone(func, bounds, _NameRenamer(applied)), applied, skipped


def _is_body_expr(node) -> bool:
    if isinstance(node, cst.Name):
        return node.value == "body"
    return (isinstance(node, cst.Call) and isinstance(node.func, cst.Name)
            and node.func.value == "_payload" and len(node.args) == 1
            and isinstance(node.args[0].value, cst.Name) and node.args[0].value.value == "body")


def _string_value(node) -> str | None:
    if isinstance(node, cst.SimpleString):
        try:
            return ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            return None
    return None


class _BodyFieldRenamer(cst.CSTTransformer):
    """renames a request body field in user logic
    (body.old, body["old"], body.get("old"), _payload(body))
    """

    def __init__(self, fields: dict[str, str]) -> None:
        super().__init__()
        self.keys = dict(fields)                                      # names from the spec
        self.attrs = {field_name(a): field_name(b) for a, b in fields.items()}  # model fields
        self.count = 0

    def _new_key(self, node):
        old = _string_value(node)
        if old in self.keys:
            self.count += 1
            return cst.SimpleString(repr(self.keys[old]))
        return None

    def leave_Attribute(self, original_node, updated_node):
        if _is_body_expr(original_node.value) and original_node.attr.value in self.attrs:
            self.count += 1
            return updated_node.with_changes(attr=cst.Name(self.attrs[original_node.attr.value]))
        return updated_node

    def leave_Subscript(self, original_node, updated_node):
        if _is_body_expr(original_node.value) and len(updated_node.slice) == 1:
            el = updated_node.slice[0]
            if isinstance(el.slice, cst.Index):
                new = self._new_key(el.slice.value)
                if new is not None:
                    return updated_node.with_changes(
                        slice=[el.with_changes(slice=el.slice.with_changes(value=new))])
        return updated_node

    def leave_Call(self, original_node, updated_node):
        f = original_node.func
        if (isinstance(f, cst.Attribute) and f.attr.value == "get"
                and _is_body_expr(f.value) and updated_node.args):
            new = self._new_key(updated_node.args[0].value)
            if new is not None:
                args = list(updated_node.args)
                args[0] = args[0].with_changes(value=new)
                return updated_node.with_changes(args=args)
        return updated_node


def rename_fields_in_zone(func: cst.FunctionDef, fields: dict[str, str]):
    bounds = zone_bounds(func)
    if not fields or bounds is None or bounds[0] == bounds[1]:
        return func, 0
    renamer = _BodyFieldRenamer(fields)
    new_func = _map_zone(func, bounds, renamer)
    return (new_func, renamer.count) if renamer.count else (func, 0)


def _replace_head(func: cst.FunctionDef, tpl: cst.FunctionDef) -> cst.FunctionDef:
    b_func, b_tpl = zone_bounds(func), zone_bounds(tpl)
    if b_func is None or b_tpl is None:
        return func
    stmts, head = list(func.body.body), list(tpl.body.body)[:b_tpl[0]]
    return func.with_changes(body=func.body.with_changes(body=head + stmts[b_func[0]:]))


def _replace_tail(func: cst.FunctionDef, tpl: cst.FunctionDef) -> cst.FunctionDef:
    b_func, b_tpl = zone_bounds(func), zone_bounds(tpl)
    if b_func is None or b_tpl is None:
        return func
    stmts, tail = list(func.body.body), list(tpl.body.body)[b_tpl[1]:]
    e = b_func[1]
    if not tail or e >= len(stmts):
        return func
    tail[0] = tail[0].with_changes(leading_lines=stmts[e].leading_lines)  # keeps the END marker
    return func.with_changes(body=func.body.with_changes(body=stmts[:e] + tail))


# --------- CST transformers for the whole file

class EndpointRemover(cst.CSTTransformer):
    """removes the handlers of deleted operations (in 'to_remove')"""

    def __init__(self, to_remove: set[str]) -> None:
        super().__init__()
        self.to_remove = to_remove
        self.removed: list[str] = []

    # handlers are top-level funcs
    def visit_FunctionDef(self, node) -> bool:
        return False

    def visit_ClassDef(self, node) -> bool:
        return False

    def leave_FunctionDef(self, original_node, updated_node):
        name = original_node.name.value
        if name in self.to_remove:
            self.removed.append(name)
            return cst.RemovalSentinel.REMOVE
        return updated_node


class HandlerReconciler(cst.CSTTransformer):
    """updates decorator, name, signature and mock response"""

    def __init__(self, targets: dict[str, str],
                 param_renames: dict[str, dict[str, str]] | None = None,
                 field_renames: dict[str, dict[str, str]] | None = None) -> None:
        """
            targets: {name_in_file: new handler source rendered from the spec}
            param_renames: {name_in_file: {old_param: new_param}}
            field_renames: {name_in_file: {old_field: new_field}}
        """
        super().__init__()
        self.templates = {old: cst.parse_statement(src) for old, src in targets.items()}
        self.param_renames = param_renames or {}
        self.field_renames = field_renames or {}
        self.reconciled: list[str] = []
        self.warnings: list[str] = []
        self.renamed_in_logic: list[str] = []

    def visit_FunctionDef(self, node) -> bool:
        return False

    def visit_ClassDef(self, node) -> bool:
        return False

    def leave_FunctionDef(self, original_node, updated_node):
        old_name = original_node.name.value
        tpl = self.templates.get(old_name)
        if tpl is None:
            return updated_node
        new_name = tpl.name.value

        result = updated_node.with_changes(
            name=tpl.name, params=tpl.params, returns=tpl.returns,
            decorators=self._decorators(updated_node, tpl))
        result = _replace_head(result, tpl)
        result = _replace_tail(result, tpl)
        result, applied, skipped = rename_in_zone(result, self.param_renames.get(old_name, {}))
        fields = self.field_renames.get(old_name, {})
        result, n_fields = rename_fields_in_zone(result, fields)
        if result.deep_equals(updated_node):
            return updated_node                 # nothing to change: keep the same

        if n_fields:
            self.renamed_in_logic.append(
                f"{new_name}: body fields " + ", ".join(f"'{o}' -> '{n}'" for o, n in fields.items()))
        for o, n in applied.items():
            self.renamed_in_logic.append(f"{new_name}: '{o}' -> '{n}'")
        for o, n in skipped.items():
            self.warnings.append(f"{new_name}: parameter '{o}' was renamed to '{n}', but '{n}' "
                                 f"is already used in the user logic; rename it by hand")
        self._warn_about_removed_params(original_node, tpl, result, applied)
        self.reconciled.append(f"{old_name} -> {new_name}" if old_name != new_name else old_name)
        return result

    @staticmethod
    def _decorators(node: cst.FunctionDef, tpl: cst.FunctionDef) -> list:
        new_dec = next((d for d in tpl.decorators if _is_route_decorator(d)), None)
        if new_dec is None:
            return list(node.decorators)
        out, replaced = [], False
        for d in node.decorators:
            if not replaced and _is_route_decorator(d):
                out.append(new_dec.with_changes(leading_lines=d.leading_lines))
                replaced = True
            else:
                out.append(d)
        return out if replaced else [new_dec, *out]

    def _warn_about_removed_params(self, original, tpl, result, applied) -> None:
        removed = set(_param_names(original.params)) - set(_param_names(tpl.params)) - set(applied)
        if not removed:
            return
        zone = re.search(r"USER_LOGIC_START:.*?USER_LOGIC_END:\w+", _code(result.body), flags=re.S)
        for name in sorted(removed):
            if zone and re.search(rf"\b{re.escape(name)}\b", zone.group(0)):
                self.warnings.append(f"{tpl.name.value}: user logic still uses parameter "
                                     f"'{name}' that no longer exists in the specification")


# --------- Handlers affected by the changes

def _uses_schema(schema, names: set[str], stack: tuple = (), depth: int = 0) -> bool:
    if not isinstance(schema, dict) or depth > 12:
        return False
    ref = ref_of(schema)
    if ref:
        if ref_name(ref) in names:
            return True
        if ref in stack:
            return False
        stack = (*stack, ref)
    subs = list((schema.get("properties") or {}).values())
    subs += [schema[k] for k in ("items", "additionalProperties", "not")
             if isinstance(schema.get(k), dict)]
    for k in ("allOf", "oneOf", "anyOf"):
        if isinstance(schema.get(k), list):
            subs += schema[k]
    return any(_uses_schema(x, names, stack, depth + 1) for x in subs)


def operations_using_schemas(paths: dict, names: set[str]) -> list[tuple[str, str]]:
    """return [(path, method)] of op whose request body or responses use the schemas"""
    out = []
    for path, method, op, _item in iter_operations(paths):
        media = []
        rb = (op or {}).get("requestBody")
        if isinstance(rb, dict):
            media += list((rb.get("content") or {}).values())
        for r in ((op or {}).get("responses") or {}).values():
            if isinstance(r, dict):
                media += list((r.get("content") or {}).values())
        if any(isinstance(m, dict) and _uses_schema(m.get("schema"), names) for m in media):
            out.append((path, method))
    return out


def body_field_renames(changes: list[ApiChange], paths: dict) -> dict[tuple[str, str], dict[str, str]]:
    out: dict[tuple[str, str], dict[str, str]] = {}
    by_schema: dict[str, dict[str, str]] = {}
    for c in changes:
        d = c.details or {}
        if not d.get("renamed_from") or c.operation != Operation.MODIFY:
            continue
        if c.target == ChangeTarget.REQUEST_BODY and d.get("top_level"):
            out.setdefault((c.path, c.method.lower()), {})[d["renamed_from"]] = d["renamed_to"]
        elif c.target == ChangeTarget.SCHEMA and d.get("schema"):
            by_schema.setdefault(d["schema"], {})[d["renamed_from"]] = d["renamed_to"]
    if by_schema:
        for path, method, op, _item in iter_operations(paths):
            found = json_body_schema(op)
            ref = ref_of(found[0]) if found else None
            name = ref_name(ref) if ref else None
            if name in by_schema:
                out.setdefault((path, method), {}).update(by_schema[name])
    return out


_RECONCILE_TARGETS = (ChangeTarget.PARAMETER, ChangeTarget.REQUEST_BODY, ChangeTarget.RESPONSE)


def _handlers_to_reconcile(changes: list[ApiChange]) -> dict[tuple[str, str], str | None]:
    """return {(path, method): old_path / None} for endpoints that exist
    but route, params, request body or responses changed
    """
    targets: dict[tuple[str, str], str | None] = {}
    for c in changes:
        if c.target == ChangeTarget.SCHEMA:
            continue
        key = (c.path, c.method.lower())
        if c.target in _RECONCILE_TARGETS:
            targets.setdefault(key, None)
        elif (c.target == ChangeTarget.ENDPOINT and c.operation == Operation.MODIFY
              and c.details.get("old_path")):
            targets[key] = c.details["old_path"]
    return targets


def _param_renames(changes: list[ApiChange]) -> dict[tuple[str, str], dict[str, str]]:
    """{(path, method): {old_param: new_param}}"""
    out: dict[tuple[str, str], dict[str, str]] = {}
    for c in changes:
        if (c.target == ChangeTarget.PARAMETER and c.operation == Operation.MODIFY
                and c.details.get("renamed_from")):
            out.setdefault((c.path, c.method.lower()), {})[
                c.details["renamed_from"]] = c.details["renamed_to"]
    return out


def _endpoint_keys(changes: list[ApiChange], op: Operation) -> set[tuple[str, str]]:
    return {(c.path, c.method.lower()) for c in changes
            if c.target == ChangeTarget.ENDPOINT and c.operation == op}


# --------- Update

def _follow_moved_handlers(source: str, reconcile: dict) -> tuple[str, dict[str, str]]:
    """returns (source, {old_name: new_name})"""
    renames: dict[str, str] = {}
    for (path, method), old_path in reconcile.items():
        if not old_path:
            continue
        old_name, new_name = handler_name(old_path, method), handler_name(path, method)
        if old_name == new_name or f"def {old_name}(" not in source:
            continue
        if f"def {new_name}(" in source:
            log.info(f"[UPDATER] Cannot rename {old_name} -> {new_name}: "
                     f"target already exists, skipped")
            continue
        renames[old_name] = new_name
    for old_name, new_name in renames.items():
        source = re.sub(rf"(USER_LOGIC_(?:START|END)):{old_name}\b", rf"\1:{new_name}", source)
    return source, renames


def _add_repairs(reconcile: dict, source: str, changes: list[ApiChange], spec: dict,
                 stateful: bool, renamed: set[str]) -> None:
    in_code = {(h.method, h.route): h for h in parse_handlers(source)}
    for e in expected_handlers(spec, stateful=stateful):
        h = in_code.get((e.method, e.route))
        if (h is not None and (e.route, e.method) not in reconcile
                and h.name not in renamed and h.identity != e.identity):
            reconcile[(e.route, e.method)] = None

    changed = {ref_name(c.path) for c in changes
               if c.target == ChangeTarget.SCHEMA and c.path.startswith("#/components/schemas/")}
    if changed:
        for path, method in operations_using_schemas(spec.get("paths", {}), changed):
            h = in_code.get((method, path))
            if h is not None and h.name not in renamed:
                reconcile.setdefault((path, method), None)


def update_mock_service(service_path: str, changes: list[ApiChange], spec_v2: dict,
                        dry_run: bool = False) -> None:
    source = Path(service_path).read_text(encoding="utf-8")
    paths = spec_v2.get("paths", {})
    stateful = is_stateful(source)
    colls = stateful_collections(paths)
    source = replace_support(source, spec_v2, stateful)

    # ------- 1. moved handlers, user logic
    reconcile = _handlers_to_reconcile(changes)
    source, renames = _follow_moved_handlers(source, reconcile)
    user_logic = extract_user_logic(source)
    orphans = load_orphans(service_path)
    log.info(f"\n[UPDATER] Found saved logic blocks: {len(user_logic)}")
    for name in user_logic:
        log.info(f"          ✓ {name}")

    # ------- 2. plan
    added = _endpoint_keys(changes, Operation.ADD)
    removed = _endpoint_keys(changes, Operation.REMOVE)
    to_remove = {handler_name(p, m) for p, m in removed}
    to_add = [c for c in changes if c.target == ChangeTarget.ENDPOINT and c.operation == Operation.ADD]
    _add_repairs(reconcile, source, changes, spec_v2, stateful, set(renames.values()))

    param_renames = _param_renames(changes)
    field_renames = body_field_renames(changes, paths)
    reconcile_src: dict[str, str] = {}
    params_by_code: dict[str, dict[str, str]] = {}
    fields_by_code: dict[str, dict[str, str]] = {}
    for (path, method), old_path in reconcile.items():
        operation = paths.get(path, {}).get(method)
        if (path, method) in added or (path, method) in removed or operation is None:
            continue
        code_name = handler_name(old_path or path, method)   # the name still in the file
        if (path, method) in param_renames:
            params_by_code[code_name] = param_renames[(path, method)]
        if (path, method) in field_renames:
            fields_by_code[code_name] = field_renames[(path, method)]
        reconcile_src[code_name] = render_handler(path, method, operation, paths.get(path),
                                                  stateful=stateful, collections=colls)

    log.info("\n[UPDATER] Update operations:")
    log.info(f"          Remove handlers: {len(to_remove)}")
    log.info(f"          Modify handlers: {len(reconcile_src)}")
    log.info(f"          Add handlers:    {len(to_add)}")
    orphans_before = dict(orphans)
    for name in sorted(to_remove & user_logic.keys()):
        orphans[name] = user_logic[name]
        log.info(f"[UPDATER] Logic of removed handler archived: {name}")

    # ------- 3. remove and change (CST)
    if to_remove or reconcile_src:
        tree = cst.parse_module(source)
        if to_remove:
            remover = EndpointRemover(to_remove)
            tree = tree.visit(remover)
            log.info(f"\n[UPDATER] Removed functions: {remover.removed}")
        if reconcile_src:
            reconciler = HandlerReconciler(reconcile_src, params_by_code, fields_by_code)
            tree = tree.visit(reconciler)
            for item in reconciler.reconciled:
                log.info(f"[UPDATER] Handler reconciled with the spec: {item}")
            for item in reconciler.renamed_in_logic:
                log.info(f"[UPDATER] Renamed in user logic: {item}")
            for w in reconciler.warnings:
                log.warning(f"[UPDATER] WARNING: {w}")
        source = tree.code

    # ------- 4. add new handlers
    restorable = {**orphans, **user_logic}
    blocks: list[str] = []
    for change in to_add:
        path, method = change.path, change.method.lower()
        func_name = handler_name(path, method)
        if f"def {func_name}(" in source:
            log.info(f"[UPDATER] Handler already exists, skipping: {func_name}")
            continue
        logic = "\n".join(restorable[func_name]) if func_name in restorable else None
        blocks.append(render_handler(path, method, paths.get(path, {}).get(method, {}),
                                     paths.get(path), logic, stateful, colls))
        if orphans.pop(func_name, None) is not None:
            log.info(f"[UPDATER] Archived logic restored: {func_name}")
        log.info(f"[UPDATER] Added handler: {func_name}")
    if blocks:
        text = "".join(b + "\n\n\n" for b in blocks)
        if ENTRY_POINT_MARKER in source:
            source = source.replace(ENTRY_POINT_MARKER, text + ENTRY_POINT_MARKER, 1)
        else:
            source = source.rstrip("\n") + "\n\n\n" + text.rstrip("\n") + "\n"

    source = _bump_version(source, spec_v2.get("info", {}).get("version", "1.0.0"))

    # ------- 5. check and save
    try:
        ast.parse(source)
    except SyntaxError as e:
        raise RuntimeError(f"Updated code has a syntax error ({e}); file left unchanged") from e
    report = verify_source(source, spec_v2)
    log.info(f"[UPDATER] Consistency with the specification: "
             f"{report.consistency:.1%} ({len(report.matched)}/{len(report.union)} handlers)")
    if dry_run:
        log.info(f"\n[DRY RUN] Successful. The file {service_path} "
                 f"would be updated without syntax errors.")
        return

    if orphans != orphans_before:
        save_orphans(service_path, orphans)
    write_service(service_path, source)
    log.info(f"\n[UPDATER] File updated: {service_path}")
    if user_logic:
        log.info(f"[UPDATER] User logic saved in {len(user_logic)} blocks")


def write_service(service_path: str, source: str) -> None:
    # .bak copy, then atomic write
    service_file = Path(service_path)
    service_file.parent.mkdir(parents=True, exist_ok=True)
    if service_file.exists():
        backup_path = f"{service_path}.bak"
        shutil.copy(service_path, backup_path)
        log.info(f"[UPDATER] Backup created: {backup_path}")
    _atomic_write(service_file, source)


# --------- cmd orphans (viewing and restoring archived logic)

def list_orphans(service_path: str) -> list[dict]:
    """[{name, lines, preview}]"""
    out = []
    for name, block in sorted(load_orphans(service_path).items()):
        code = [x for x in block[1:-1] if x.strip() and x.strip() != LOGIC_PLACEHOLDER]
        out.append({"name": name, "lines": len(code), "preview": code[0].strip() if code else ""})
    return out


def show_orphan(service_path: str, name: str) -> str:
    orphans = load_orphans(service_path)
    if name not in orphans:
        raise ValueError(f"no archived logic named '{name}'")
    return "\n".join(orphans[name])


def _replace_zone(source: str, target: str, block: list[str]) -> str:
    lines = source.split("\n")
    start = next((i for i, line in enumerate(lines)
                  if re.search(rf"USER_LOGIC_START:{re.escape(target)}\b", line)), None)
    end = next((i for i, line in enumerate(lines)
                if re.search(rf"USER_LOGIC_END:{re.escape(target)}\b", line)), None)
    if start is None or end is None or end < start:
        raise MarkerError(f"handler '{target}' has no USER_LOGIC zone")
    return "\n".join(lines[:start] + block + lines[end + 1:])


def restore_orphan(service_path: str, name: str, target: str | None = None,
                   force: bool = False, dry_run: bool = False) -> str:
    """target zone must be empty, with force=True its logic is archived"""
    target = target or name
    orphans = load_orphans(service_path)
    if name not in orphans:
        raise ValueError(f"no archived logic named '{name}'")
    source = Path(service_path).read_text(encoding="utf-8")
    if not re.search(rf"\bdef {re.escape(target)}\(", source):
        raise ValueError(f"handler '{target}' not found in {service_path}; "
                         f"restore needs an existing handler (use --to)")
    zones = extract_user_logic(source)
    if target in zones:
        if not force:
            raise ValueError(f"handler '{target}' already has user logic; "
                             f"use --force to archive it and restore '{name}'")
        if target in orphans and target != name:
            raise ValueError(f"the archive already holds logic named '{target}'")

    block = list(orphans[name])
    block[0] = block[0].replace(f"USER_LOGIC_START:{name}", f"USER_LOGIC_START:{target}")
    block[-1] = block[-1].replace(f"USER_LOGIC_END:{name}", f"USER_LOGIC_END:{target}")
    new_source = _replace_zone(source, target, block)
    try:
        ast.parse(new_source)
    except SyntaxError as e:
        raise RuntimeError(f"restored code has a syntax error ({e}); file left unchanged") from e

    del orphans[name]
    if target in zones:
        orphans[target] = zones[target]
    if dry_run:
        log.info(f"[ORPHANS] DRY RUN: '{name}' would be restored into '{target}'")
        return target
    write_service(service_path, new_source)
    save_orphans(service_path, orphans)
    log.info(f"[ORPHANS] Restored '{name}' into handler '{target}'")
    return target


def drop_orphan(service_path: str, name: str) -> None:
    orphans = load_orphans(service_path)
    if name not in orphans:
        raise ValueError(f"no archived logic named '{name}'")
    path = _orphans_path(service_path)
    shutil.copy(path, str(path) + ".bak")
    del orphans[name]
    save_orphans(service_path, orphans)
    log.info(f"[ORPHANS] Dropped '{name}' (backup: {path}.bak)")