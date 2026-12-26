#!/usr/bin/env python3
"""Synchronize catalog.json from plugin source files without executing plugin code.

Usage:
    python scripts/sync_catalog.py          # update catalog.json in place
    python scripts/sync_catalog.py --check  # exit non-zero if catalog.json is out of date
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "catalog.json"
IGNORED_FILES = frozenset({"setup.py", "conftest.py", "__init__.py"})
IGNORED_DIRS = frozenset(
    {"scripts", ".git", ".github", "__pycache__", ".venv", "venv", "node_modules"}
)

# Fallback mapping of PluginScope enum names -> scope strings so the bot runs
# in GitHub Actions without needing bedrock-server-manager installed.
PLUGIN_SCOPE_MAP: dict[str, str] = {
    "SERVERS_READ": "servers:read",
    "SERVERS_CONTROL": "servers:control",
    "SERVERS_CONFIGURE": "servers:configure",
    "SERVERS_CREATE": "servers:create",
    "SERVERS_DELETE": "servers:delete",
    "SERVERS_CONSOLE": "servers:console",
    "BACKUPS_READ": "backups:read",
    "BACKUPS_MANAGE": "backups:manage",
    "WORLDS_READ": "worlds:read",
    "WORLDS_MANAGE": "worlds:manage",
    "ADDONS_READ": "addons:read",
    "ADDONS_MANAGE": "addons:manage",
    "PLAYERS_READ": "players:read",
    "PLAYERS_MANAGE": "players:manage",
    "SETTINGS_READ": "settings:read",
    "SETTINGS_MANAGE": "settings:manage",
    "PLUGINS_READ": "plugins:read",
    "PLUGINS_MANAGE": "plugins:manage",
    "SCHEDULES_READ": "schedules:read",
    "SCHEDULES_MANAGE": "schedules:manage",
    "USERS_READ": "users:read",
    "USERS_MANAGE": "users:manage",
    "AUDIT_READ": "audit:read",
    "DIAGNOSTICS_READ": "diagnostics:read",
    "PATH_SERVERS": "path:servers",
    "PATH_BACKUPS": "path:backups",
    "PATH_CONTENT": "path:content",
    "PATH_CONFIG": "path:config",
    "PATH_LOGS": "path:logs",
    "PATH_DOWNLOADS": "path:downloads",
    "PATH_THEMES": "path:themes",
}

PRESERVED_MANUAL_FIELDS = (
    "min_bsm_version",
    "homepage",
    "repository",
    "license_url",
    "tags",
    "release_notes",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _extract_metadata(py_path: Path) -> dict[str, Any]:
    source = py_path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(py_path))

    module_consts: dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            try:
                val = ast.literal_eval(stmt.value)
            except (ValueError, TypeError):
                continue
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    module_consts[target.id] = val
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            try:
                module_consts[stmt.target.id] = ast.literal_eval(stmt.value)
            except (ValueError, TypeError):
                continue

    def _eval(node: ast.AST) -> Any:
        try:
            return ast.literal_eval(node)
        except (ValueError, TypeError):
            pass
        if isinstance(node, ast.Name):
            return module_consts.get(node.id)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "PluginScope":
                return PLUGIN_SCOPE_MAP.get(node.attr)
            return None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out = []
            for elt in node.elts:
                resolved = _eval(elt)
                if resolved is not None:
                    out.append(resolved)
            return out
        return None

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases = []
        for base in node.bases:
            if isinstance(base, ast.Name):
                bases.append(base.id)
            elif isinstance(base, ast.Attribute):
                bases.append(base.attr)
        if "PluginBase" not in bases:
            continue

        meta: dict[str, Any] = {}
        doc = ast.get_docstring(node)
        if doc:
            meta["description"] = doc.strip()

        detected_categories: set[str] = set()
        if "plugin-json-ui" in source:
            detected_categories.add("custom-ui")

        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    if target.id in {
                        "name",
                        "version",
                        "author",
                        "description",
                        "permissions",
                        "license",
                        "categories",
                    }:
                        val = _eval(stmt.value)
                        if val is not None:
                            meta[target.id] = val
                    if target.id in {"router", "routers"}:
                        detected_categories.add("api-routes")
                    elif target.id == "static_mounts":
                        detected_categories.add("custom-ui")
                    elif target.id in {
                        "settings_model",
                        "global_settings_model",
                        "server_settings_model",
                    }:
                        detected_categories.add("settings")
                    elif target.id == "credentials_model":
                        detected_categories.add("credentials")
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                if stmt.target.id in {
                    "name",
                    "version",
                    "author",
                    "description",
                    "permissions",
                    "license",
                    "categories",
                } and stmt.value is not None:
                    val = _eval(stmt.value)
                    if val is not None:
                        meta[stmt.target.id] = val
                if stmt.target.id in {"router", "routers"}:
                    detected_categories.add("api-routes")
                elif stmt.target.id == "static_mounts":
                    detected_categories.add("custom-ui")
                elif stmt.target.id in {
                    "settings_model",
                    "global_settings_model",
                    "server_settings_model",
                }:
                    detected_categories.add("settings")
                elif stmt.target.id == "credentials_model":
                    detected_categories.add("credentials")
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    dec_name = None
                    if isinstance(dec, ast.Call):
                        if isinstance(dec.func, ast.Name):
                            dec_name = dec.func.id
                        elif isinstance(dec.func, ast.Attribute):
                            dec_name = dec.func.attr
                    elif isinstance(dec, ast.Name):
                        dec_name = dec.id
                    elif isinstance(dec, ast.Attribute):
                        dec_name = dec.attr
                    if dec_name == "scheduled_task":
                        detected_categories.add("scheduled-tasks")
                    elif dec_name == "task_loop":
                        detected_categories.add("background-tasks")
                    elif dec_name == "app_event":
                        detected_categories.add("events")
                    elif dec_name == "diagnostic_provider":
                        detected_categories.add("diagnostics")
                    elif dec_name == "data_provider":
                        detected_categories.add("data-provider")

        explicit_cats = meta.get("categories")
        if isinstance(explicit_cats, list):
            detected_categories.update(str(c) for c in explicit_cats if c)
        meta["categories"] = sorted(detected_categories)
        return meta
    return {}


def build_catalog() -> dict[str, Any]:
    existing_by_id: dict[str, dict[str, Any]] = {}
    if CATALOG_PATH.is_file():
        try:
            existing = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
            for item in existing.get("plugins", []):
                if isinstance(item, dict) and item.get("id"):
                    existing_by_id[str(item["id"])] = item
        except (OSError, ValueError):
            pass

    plugins: list[dict[str, Any]] = []
    for child in sorted(ROOT.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith((".", "_")) or child.name in IGNORED_DIRS:
            continue
        if child.is_file() and child.suffix.lower() == ".py":
            if child.name in IGNORED_FILES:
                continue
            meta = _extract_metadata(child)
            if not meta:
                continue
            plugin_id = child.stem
            entry: dict[str, Any] = {
                "id": plugin_id,
                "name": str(meta.get("name") or plugin_id),
                "version": str(meta.get("version") or "0.0.0"),
                "author": str(meta.get("author") or ""),
                "description": str(meta.get("description") or ""),
                "artifact": child.name,
                "artifact_type": "py",
                "sha256": _sha256_file(child),
                "categories": sorted(
                    {str(c) for c in (meta.get("categories") or [])}
                ),
                "permissions": sorted(
                    {str(p) for p in (meta.get("permissions") or [])}
                ),
            }
            if meta.get("license"):
                entry["license"] = str(meta["license"])
        elif child.is_dir() and (child / "__init__.py").is_file():
            meta = _extract_metadata(child / "__init__.py")
            if not meta:
                continue
            plugin_id = child.name
            entry = {
                "id": plugin_id,
                "name": str(meta.get("name") or plugin_id),
                "version": str(meta.get("version") or "0.0.0"),
                "author": str(meta.get("author") or ""),
                "description": str(meta.get("description") or ""),
                "artifact": child.name,
                "artifact_type": "directory",
                "categories": sorted(
                    {str(c) for c in (meta.get("categories") or [])}
                ),
                "permissions": sorted(
                    {str(p) for p in (meta.get("permissions") or [])}
                ),
            }
            if meta.get("license"):
                entry["license"] = str(meta["license"])
        else:
            continue

        prev = existing_by_id.get(plugin_id, {})
        if "license" not in entry and prev.get("license"):
            entry["license"] = str(prev["license"])
        if "license" not in entry and (ROOT / "LICENSE").is_file():
            first_line = (ROOT / "LICENSE").read_text(encoding="utf-8").splitlines()[0].strip()
            if "MIT License" in first_line:
                entry["license"] = "MIT"
        if isinstance(prev.get("categories"), list):
            entry["categories"] = sorted(
                set(entry["categories"]) | {str(c) for c in prev["categories"] if c}
            )
        for field in PRESERVED_MANUAL_FIELDS:
            if field in prev and prev[field] not in (None, "", []):
                entry[field] = prev[field]
        plugins.append(entry)

    return {"plugins": plugins}


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync catalog.json from plugin files.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify catalog.json is up to date without modifying it.",
    )
    args = parser.parse_args()

    rendered = json.dumps(build_catalog(), indent=2) + "\n"
    current = CATALOG_PATH.read_text(encoding="utf-8") if CATALOG_PATH.is_file() else ""
    if args.check:
        if current != rendered:
            print("catalog.json is out of date. Run: python scripts/sync_catalog.py")
            return 1
        print("catalog.json is up to date.")
        return 0

    if current != rendered:
        CATALOG_PATH.write_text(rendered, encoding="utf-8")
        print(f"Updated {CATALOG_PATH.name}.")
    else:
        print(f"{CATALOG_PATH.name} is already up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
