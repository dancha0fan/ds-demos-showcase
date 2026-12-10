"""Extract FastAPI backend routes, HTTP methods, and auth/scope boundaries via AST."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from projections import request, result

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head"}

AUTH_TIERS: dict[str, dict[str, str]] = {
    "require_admin": {"id": "auth:require_admin", "label": "Admin Only (require_admin)", "level": "admin"},
    "current_user": {"id": "auth:current_user", "label": "Authenticated User (current_user)", "level": "authenticated"},
    "optional_user": {"id": "auth:optional_user", "label": "Optional Auth (optional_user)", "level": "optional"},
    "public": {"id": "auth:public", "label": "Public (Unauthenticated)", "level": "public"},
}


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _extract_depends_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            is_depends = (isinstance(fn, ast.Name) and fn.id == "Depends") or (
                isinstance(fn, ast.Attribute) and fn.attr == "Depends"
            )
            if is_depends and sub.args:
                arg0 = sub.args[0]
                if isinstance(arg0, ast.Name):
                    names.add(arg0.id)
                elif isinstance(arg0, ast.Attribute):
                    names.add(arg0.attr)
    return names


def _normalize_path(*parts: str) -> str:
    segs: list[str] = []
    for p in parts:
        if not p:
            continue
        cleaned = p.strip("/")
        if cleaned:
            segs.append(cleaned)
    return "/" + "/".join(segs) if segs else "/"


def _parse_main_api_prefix(main_path: Path) -> tuple[str, set[str]]:
    api_prefix = "/api"
    included: set[str] = set()
    if not main_path.is_file():
        return api_prefix, included
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == "API_PREFIX":
                    val = _str_const(node.value)
                    if val is not None:
                        api_prefix = val
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "include_router" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Attribute) and isinstance(arg0.value, ast.Name):
                    included.add(arg0.value.id)
    return api_prefix, included


def _classify_auth(dep_names: set[str]) -> str:
    if "require_admin" in dep_names:
        return "require_admin"
    if "current_user" in dep_names:
        return "current_user"
    if "optional_user" in dep_names:
        return "optional_user"
    return "public"


def main() -> None:
    root = Path(request.root)
    if not request.subject_exists("backend/app/main.py"):
        result()
        return

    files = sorted(request.files())
    router_files = [
        f for f in files if f.startswith("backend/app/routers/") and f.endswith(".py") and not f.endswith("/__init__.py")
    ]
    if not router_files:
        result()
        return

    api_prefix, included_routers = _parse_main_api_prefix(root / "backend/app/main.py")

    entities: dict[str, dict[str, Any]] = {}
    relationships: dict[str, dict[str, Any]] = {}

    used_auth_tiers: set[str] = set()
    uses_scope = False

    for rel in router_files:
        stem = Path(rel).stem
        if included_routers and stem not in included_routers:
            continue

        tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)

        # Find APIRouter(...) prefix & router-level dependencies
        router_prefix = ""
        router_deps: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                fn = node.value.func
                if (isinstance(fn, ast.Name) and fn.id == "APIRouter") or (
                    isinstance(fn, ast.Attribute) and fn.attr == "APIRouter"
                ):
                    for kw in node.value.keywords:
                        if kw.arg == "prefix":
                            val = _str_const(kw.value)
                            if val is not None:
                                router_prefix = val
                        elif kw.arg == "dependencies":
                            router_deps.update(_extract_depends_names(kw.value))

        router_id = f"router:{stem}"
        routes_in_file: list[tuple[str, str, dict[str, Any], int, str, bool]] = []

        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                method = dec.func.attr.lower()
                if method not in HTTP_METHODS:
                    continue
                route_path = _str_const(dec.args[0]) if dec.args else ""
                if route_path is None:
                    route_path = ""
                full_path = _normalize_path(api_prefix, router_prefix, route_path)

                dep_names = set(router_deps)
                response_model: str | None = None
                for kw in dec.keywords:
                    if kw.arg == "dependencies":
                        dep_names.update(_extract_depends_names(kw.value))
                    elif kw.arg == "response_model":
                        response_model = ast.unparse(kw.value)
                for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    dep_names.update(_extract_depends_names(default))

                auth_key = _classify_auth(dep_names)
                scoped = "get_scope" in dep_names
                used_auth_tiers.add(auth_key)
                if scoped:
                    uses_scope = True

                ep_data: dict[str, Any] = {
                    "method": method.upper(),
                    "path": full_path,
                    "router": stem,
                    "handler": node.name,
                    "auth": AUTH_TIERS[auth_key]["level"],
                    "scoped": scoped,
                }
                if response_model:
                    ep_data["response_model"] = response_model

                routes_in_file.append((method.upper(), full_path, ep_data, node.lineno, auth_key, scoped))

        if not routes_in_file:
            continue

        entities[router_id] = {
            "kind": "router",
            "label": f"{stem} ({router_prefix or '/'})",
            "data": {"module": rel, "prefix": _normalize_path(api_prefix, router_prefix)},
            "evidence": [{"kind": "file", "source": rel}],
        }

        for method_u, full_path, ep_data, lineno, auth_key, scoped in routes_in_file:
            ep_id = f"route:{method_u} {full_path}"
            if ep_id in entities:
                ep_id = f"route:{method_u} {full_path}@{ep_data['handler']}"
            entities[ep_id] = {
                "kind": "endpoint",
                "label": f"{method_u} {full_path}",
                "data": ep_data,
                "evidence": [{"kind": "file", "source": rel, "location": {"line": lineno}}],
            }
            relationships[f"exposes:{router_id}->{ep_id}"] = {
                "kind": "exposes",
                "from": router_id,
                "to": ep_id,
            }
            auth_id = AUTH_TIERS[auth_key]["id"]
            relationships[f"auth:{ep_id}->{auth_id}"] = {
                "kind": "requires_auth",
                "from": ep_id,
                "to": auth_id,
            }
            if scoped:
                relationships[f"scope:{ep_id}->scope:get_scope"] = {
                    "kind": "enforces_scope",
                    "from": ep_id,
                    "to": "scope:get_scope",
                }

    for tier_key in sorted(used_auth_tiers):
        cfg = AUTH_TIERS[tier_key]
        entities[cfg["id"]] = {
            "kind": "auth-tier",
            "label": cfg["label"],
            "data": {"level": cfg["level"]},
            "evidence": [{"kind": "file", "source": "backend/app/deps.py"}],
        }

    if uses_scope:
        entities["scope:get_scope"] = {
            "kind": "scope-guard",
            "label": "Site Scope Gate (get_scope)",
            "data": {"module": "backend/app/services/scope.py"},
            "evidence": [{"kind": "file", "source": "backend/app/services/scope.py"}],
        }

    result(entities=entities, relationships=relationships)


if __name__ == "__main__":
    main()
