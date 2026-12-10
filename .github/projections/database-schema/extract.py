"""Extract SQLAlchemy tables, columns, primary/unique constraints, and foreign keys into database/v0."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from projections import request, result


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _bool_const(node: ast.AST | None) -> bool | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    return None


def _extract_column_call(call: ast.Call) -> tuple[str, list[str], bool, bool]:
    """Return (type_str, fk_targets, primary_key, nullable)."""
    col_type = "Any"
    fks: list[str] = []
    primary_key = False
    nullable: bool | None = None

    for arg in call.args:
        if isinstance(arg, ast.Call):
            fn = arg.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name == "ForeignKey":
                target = _str_const(arg.args[0]) if arg.args else None
                if target:
                    fks.append(target)
                continue
        if col_type == "Any":
            col_type = ast.unparse(arg)

    for kw in call.keywords:
        if kw.arg == "primary_key":
            b = _bool_const(kw.value)
            if b is not None:
                primary_key = b
        elif kw.arg == "nullable":
            b = _bool_const(kw.value)
            if b is not None:
                nullable = b

    if nullable is None:
        nullable = not primary_key

    return col_type, fks, primary_key, nullable


def _is_column_call(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
    return name in {"mapped_column", "Column"}


def main() -> None:
    root = Path(request.root)
    rel = "backend/app/models.py"
    if not request.subject_exists(rel):
        result()
        return

    tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)

    entities: dict[str, dict[str, Any]] = {}
    relationships: dict[str, dict[str, Any]] = {}
    pending_fks: list[tuple[str, str, str, str, int]] = []
    known_tables: set[str] = set()

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {ast.unparse(b) for b in node.bases}
        if "Base" not in bases:
            continue

        table_name: str | None = None
        for item in node.body:
            if isinstance(item, ast.Assign):
                for t in item.targets:
                    if isinstance(t, ast.Name) and t.id == "__tablename__":
                        table_name = _str_const(item.value)
        if not table_name:
            continue

        known_tables.add(table_name)
        table_id = f"table:{table_name}"
        entities[table_id] = {
            "kind": "table",
            "label": table_name,
            "data": {"model": node.name},
            "evidence": [{"kind": "file", "source": rel, "location": {"line": node.lineno}}],
        }

        pk_cols: list[str] = []

        for item in node.body:
            col_name: str | None = None
            call_node: ast.AST | None = None
            ann_type: str | None = None
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                col_name = item.target.id
                call_node = item.value
                ann_type = ast.unparse(item.annotation)
            elif isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                col_name = item.targets[0].id
                call_node = item.value

            if col_name and _is_column_call(call_node):
                assert isinstance(call_node, ast.Call)
                col_type, fks, is_pk, is_nullable = _extract_column_call(call_node)
                if col_type == "Any" and ann_type:
                    col_type = ann_type
                if is_pk:
                    pk_cols.append(col_name)

                col_id = f"column:{table_name}.{col_name}"
                entities[col_id] = {
                    "kind": "column",
                    "label": col_name,
                    "data": {
                        "type": col_type,
                        "nullable": is_nullable,
                        "primaryKey": is_pk,
                    },
                    "evidence": [{"kind": "file", "source": rel, "location": {"line": item.lineno}}],
                }
                relationships[f"contains:{table_name}.{col_name}"] = {
                    "kind": "contains",
                    "from": table_id,
                    "to": col_id,
                }
                for fk_target in fks:
                    if "." in fk_target:
                        ref_table, ref_col = fk_target.split(".", 1)
                        pending_fks.append((table_name, col_name, ref_table, ref_col, item.lineno))

            # UniqueConstraint in __table_args__
            if isinstance(item, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == "__table_args__" for t in item.targets):
                    for sub in ast.walk(item.value):
                        if isinstance(sub, ast.Call):
                            fn = sub.func
                            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                            if fn_name == "UniqueConstraint":
                                uq_cols = [c for c in (_str_const(a) for a in sub.args) if c]
                                uq_name = None
                                for kw in sub.keywords:
                                    if kw.arg == "name":
                                        uq_name = _str_const(kw.value)
                                if uq_cols:
                                    cname = uq_name or f"uq_{table_name}_{'_'.join(uq_cols)}"
                                    cid = f"constraint:{table_name}.{cname}"
                                    entities[cid] = {
                                        "kind": "constraint",
                                        "label": cname,
                                        "data": {
                                            "type": "unique",
                                            "table": table_name,
                                            "columns": uq_cols,
                                        },
                                        "evidence": [{"kind": "file", "source": rel, "location": {"line": sub.lineno}}],
                                    }
                                    relationships[f"contains:{table_name}.{cname}"] = {
                                        "kind": "contains",
                                        "from": table_id,
                                        "to": cid,
                                    }

        if pk_cols:
            pk_id = f"pk:{table_name}"
            entities[pk_id] = {
                "kind": "primary-key",
                "label": f"PK({', '.join(pk_cols)})",
                "data": {"table": table_name, "columns": pk_cols},
                "evidence": [{"kind": "file", "source": rel, "location": {"line": node.lineno}}],
            }
            relationships[f"contains:{table_name}.pk"] = {
                "kind": "contains",
                "from": table_id,
                "to": pk_id,
            }

    for src_table, src_col, ref_table, ref_col, lineno in pending_fks:
        if ref_table not in known_tables:
            continue
        fk_id = f"fk:{src_table}.{src_col}->{ref_table}.{ref_col}"
        relationships[fk_id] = {
            "kind": "foreign-key",
            "from": f"table:{src_table}",
            "to": f"table:{ref_table}",
            "data": {
                "columns": [src_col],
                "principalColumns": [ref_col],
            },
            "evidence": [{"kind": "file", "source": rel, "location": {"line": lineno}}],
        }

    result(schema="database/v0", entities=entities, relationships=relationships)


if __name__ == "__main__":
    main()
