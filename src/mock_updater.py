"""
CST-based incremental update module for the mock service.

Uses the LibCST lib for precise code modification:
- removes handlers for deleted endpoints
- adds handlers for new endpoints
- preserves USER_LOGIC_START-USER_LOGIC_END blocks completely intact
"""

from __future__ import annotations

import ast
import re
import shutil

import libcst as cst
from pathlib import Path
from src.diff_analyzer import ApiChange, Operation, ChangeTarget
from src.mock_generator import (
    _path_to_func_name,
    METHOD_TO_DECORATOR,
    DEFAULT_STATUS,
    _openapi_type_to_python,
    _generate_mock_response,
    DEFAULT_USER_LOGIC_COMMENTS,
)


# ─────────────────────────────────────────
# Extracting preserved user logic
# ─────────────────────────────────────────

def extract_user_logic(source_code: str) -> dict[str, list[str]]:
    """
    Finds blocks between USER_LOGIC_START:<func_name> and USER_LOGIC_END:<func_name>
    markers in the source code and returns them as a dictionary: {func_name: [code_lines]}.
    """
    user_logic: dict[str, list[str]] = {}
    lines = source_code.splitlines()
    current_func: str | None = None
    buffer: list[str] = []

    default_placeholders = set(DEFAULT_USER_LOGIC_COMMENTS)

    for line in lines:
        start_match = re.search(r"USER_LOGIC_START:(\w+)", line)
        end_match   = re.search(r"USER_LOGIC_END:(\w+)", line)

        if start_match:
            current_func = start_match.group(1)
            buffer = [line]
        elif end_match and current_func:
            if end_match.group(1) == current_func:
                buffer.append(line)

                inner_lines = buffer[1:-1]
                has_custom_logic = False

                for inner_line in inner_lines:
                    stripped = inner_line.strip()
                    if stripped and stripped not in default_placeholders:
                        has_custom_logic = True
                        break

                # save if custom logic
                if has_custom_logic:
                    user_logic[current_func] = buffer

                current_func = None
                buffer = []
        elif current_func is not None:
            buffer.append(line)

    return user_logic


# ─────────────────────────────────────────
# CST Transformer for removing handlers
# ─────────────────────────────────────────

class EndpointRemover(cst.CSTTransformer):
    """
    CST transformer that removes handler functions
    for endpoints listed in to_remove.
    """

    def __init__(self, to_remove: set[str]) -> None:
        """
        Args:
            to_remove: A set of function names {func_name} to be removed.
        """
        super().__init__()
        self.to_remove = to_remove
        self.removed: list[str] = []

    def leave_FunctionDef(
        self,
        original_node: cst.FunctionDef,
        updated_node: cst.FunctionDef,
    ) -> cst.BaseStatement | cst.RemovalSentinel:
        """"
        Triggered when exiting each function definition.
        If the function name is in to_remove, delete the node from the CST.
        """
        func_name = original_node.name.value
        if func_name in self.to_remove:
            self.removed.append(func_name)
            return cst.RemovalSentinel.REMOVE
        return updated_node


# ─────────────────────────────────────────
# Generating new handlers
# ─────────────────────────────────────────

def _build_new_handler(
    path: str,
    method: str,
    operation: dict,
    user_logic: dict[str, list[str]],
) -> str:
    """
    Builds a code snippet string for a new endpoint handler.
    If preserved logic exists for this function, insert it.
    """
    func_name  = _path_to_func_name(path, method)
    decorator  = METHOD_TO_DECORATOR[method]
    status     = DEFAULT_STATUS.get(method, 200)
    summary    = operation.get("summary", "")
    safe_summary = summary.replace('"""', r'\"\"\"').replace('\\', r'\\')
    mock_resp  = _generate_mock_response(operation, method)

    raw_params = operation.get("parameters", [])
    py_params_list = []

    for p in raw_params:
        if "$ref" in p:
            ref_name = p["$ref"].split("/")[-1]
            py_params_list.append(f"{ref_name}: Any")
        elif p.get("in") == "path":
            py_params_list.append(f"{p['name']}: {_openapi_type_to_python(p)}")

    py_params = ", ".join(py_params_list)

    # restore preserved logic or insert an empty block
    if func_name in user_logic:
        logic_block = "\n".join(user_logic[func_name])
    else:
        logic_block = (
            f"    # USER_LOGIC_START:{func_name}\n"
            f"    {DEFAULT_USER_LOGIC_COMMENTS[0]}\n"
            f"    {DEFAULT_USER_LOGIC_COMMENTS[1]}\n"
            f"    # USER_LOGIC_END:{func_name}"
        )
    return_type = "Response" if status == 204 else "Any"
    safe_path = path.replace('"', r'\"')
    return (
        f'\n@{decorator}("{safe_path}", status_code={status})\n'
        f"async def {func_name}({py_params}) -> {return_type}:\n"
        f'    """{safe_summary or path + " " + method.upper()}"""\n'
        f"{logic_block}\n\n"
        f"{mock_resp}\n"
    )


# ─────────────────────────────────────────
# Main update func
# ─────────────────────────────────────────

def update_mock_service(
    service_path: str,
    changes: list[ApiChange],
    spec_v2: dict,
    dry_run: bool = False,
) -> None:
    """
    Performs an incremental update of the mock service:
    1. Extracts preserved user logic
    2. Removes deleted endpoint handlers via CST
    3. Adds new endpoint handlers (restoring preserved logic)
    4. Saves the updated file

    User code between USER_LOGIC_START/END markers is preserved.
    """

    source = Path(service_path).read_text(encoding="utf-8")

    # ── 1. Saving logic ──
    user_logic = extract_user_logic(source)
    print(f"\n[UPDATER] Found saved logic blocks: {len(user_logic)}")
    for name in user_logic:
        print(f"          ✓ {name}")

    # ── 2. Determining what to remove/add ──
    to_remove: set[str] = set()
    to_add:    list[ApiChange] = []

    for change in changes:
        if change.target != ChangeTarget.ENDPOINT:
            continue

        func_name = _path_to_func_name(change.path, change.method.lower())

        if change.operation == Operation.REMOVE:
            to_remove.add(func_name)
        elif change.operation == Operation.ADD:
            to_add.append(change)

    print(f"\n[UPDATER] Update operations:")
    print(f"          Remove handlers: {len(to_remove)}")
    print(f"          Add handlers:    {len(to_add)}")
    # ── 3. Removal via CST ──
    if to_remove:
        tree    = cst.parse_module(source)
        remover = EndpointRemover(to_remove)
        tree    = tree.visit(remover)
        source  = tree.code
        print(f"\n[UPDATER] Removed functions: {remover.removed}")

    # ── 4. Adding new handlers ──
    if to_add:
        paths_v2 = spec_v2.get("paths", {})
        new_code_blocks: list[str] = []

        for change in to_add:
            path      = change.path
            method    = change.method.lower()
            func_name = _path_to_func_name(path, method)

            if f"def {func_name}(" in source:
                print(f"[UPDATER] Handler already exists, skipping: {func_name}")
                continue

            operation = paths_v2.get(path, {}).get(method, {})
            block = _build_new_handler(path, method, operation, user_logic)
            new_code_blocks.append(block)
            print(f"[UPDATER] Added handler: {func_name}")

        # insert before the entry point
        insert_marker = 'if __name__ == "__main__":'
        if insert_marker in source:
            source = source.replace(
                insert_marker,
                "\n".join(new_code_blocks) + "\n\n" + insert_marker,
            )
        else:
            source += "\n" + "\n".join(new_code_blocks)

    orphan_logic_blocks = []
    for func_name, lines in user_logic.items():
        if func_name in to_remove:
            orphan_logic_blocks.append(f"# ORPHANED LOGIC: {func_name}\n" + "\n".join(f"# {line}" for line in lines))

    if orphan_logic_blocks:
        source += "\n\n# --- SAVED ORPHANED LOGIC ---\n" + "\n\n".join(orphan_logic_blocks) + "\n"

    new_version = spec_v2.get("info", {}).get("version", "1.0.0")
    source = re.sub(r'version="[^"]+"', f'version="{new_version}"', source)
    source = re.sub(r'Specification Version: .*', f'Specification Version: {new_version}', source)

    # ── 5. Saving ──
    # validate using AST
    try:
        ast.parse(source)
    except SyntaxError as e:
        print(f"\n[CRITICAL ERROR] Generated code contains a syntax error: {e}")
        print("[CRITICAL ERROR] The file was not updated to prevent breaking the service.")
        return

    if dry_run:
        print(
            f"\n[DRY RUN] Successful. "
            f"The file {service_path} would be updated without syntax errors."
        )
        return

    service_file = Path(service_path)
    service_file.parent.mkdir(parents=True, exist_ok=True)

    # create a backup if the file already exists
    if service_file.exists():
        backup_path = f"{service_path}.bak"
        shutil.copy(service_path, backup_path)
        print(f"[UPDATER] Backup created: {backup_path}")

    service_file.write_text(source, encoding="utf-8")

    print(f"\n[UPDATER] File updated: {service_path}")

    if user_logic:
        print(f"[UPDATER] User logic saved in {len(user_logic)} blocks")
