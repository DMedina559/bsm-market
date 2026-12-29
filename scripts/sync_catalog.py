#!/usr/bin/env python3
"""Synchronize catalog.json from plugin and theme files without executing plugin code.

Usage:
    python scripts/sync_catalog.py          # update catalog.json in place
    python scripts/sync_catalog.py --check  # exit non-zero if catalog.json is out of date
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = ROOT / "catalog.json"
IGNORED_FILES = frozenset({"setup.py", "conftest.py", "__init__.py"})
IGNORED_DIRS = frozenset(
    {
        "scripts",
        "themes",
        ".git",
        ".github",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
    }
)

PLUGIN_SCOPE_MAP: dict[str, str] = {
    "PATH_SERVERS": "path:servers",
    "PATH_BACKUPS": "path:backups",
    "PATH_CONTENT": "path:content",
    "PATH_DOWNLOADS": "path:downloads",
    "PATH_THEMES": "path:themes",
    "HEALTH_READ": "health:read",
    "RUNTIME_METRICS": "runtime:metrics",
    "SERVERS_READ": "servers:read",
    "SERVERS_INSPECT": "servers:inspect",
    "SERVERS_LOGS": "servers:logs",
    "SERVERS_COMMAND": "servers:command",
    "SERVERS_LIFECYCLE": "servers:lifecycle",
    "SERVERS_CONFIGURE": "servers:configure",
    "SERVERS_INSTALL": "servers:install",
    "PROPERTIES_READ": "properties:read",
    "PROPERTIES_MANAGE": "properties:manage",
    "PERMISSIONS_READ": "permissions:read",
    "PERMISSIONS_MANAGE": "permissions:manage",
    "ALLOWLIST_READ": "allowlist:read",
    "ALLOWLIST_MANAGE": "allowlist:manage",
    "BANS_READ": "bans:read",
    "BANS_MANAGE": "bans:manage",
    "PLAYERS_READ": "players:read",
    "PLAYERS_MANAGE": "players:manage",
    "WORLDS_READ": "worlds:read",
    "WORLDS_MANAGE": "worlds:manage",
    "WORLDS_RESET": "worlds:reset",
    "ADDONS_READ": "addons:read",
    "ADDONS_MANAGE": "addons:manage",
    "CONTENT_READ": "content:read",
    "BACKUPS_READ": "backups:read",
    "BACKUPS_CREATE": "backups:create",
    "BACKUPS_RESTORE": "backups:restore",
    "BACKUPS_MANAGE": "backups:manage",
    "BACKUPS_PRUNE": "backups:prune",
    "DOWNLOADS_PRUNE": "downloads:prune",
    "SETTINGS_READ": "settings:read",
    "SETTINGS_MANAGE": "settings:manage",
    "PLUGINS_READ": "plugins:read",
    "SCHEDULER_READ": "scheduler:read",
    "DIAGNOSTICS_READ": "diagnostics:read",
    "WEBSOCKET_SEND": "websocket:send",
}

PRESERVED_MANUAL_FIELDS = (
    "min_bsm_version",
    "homepage",
    "repository",
    "license_url",
    "tags",
    "release_notes",
)
_CSS_COMMENT_RE = re.compile(r"/\*\s*(.*?)\s*\*/", re.S)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]+)\}", re.S)
_CSS_VAR_RE = re.compile(r"(--[a-zA-Z0-9_-]+)\s*:\s*([^;]+);")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_PALETTE_KEYS = ("--bsm-page", "--bsm-surface", "--bsm-surface-raised", "--bsm-accent")


def _extract_theme_palette(text: str) -> dict[str, list[str]]:
    stripped = _CSS_COMMENT_RE.sub("", text)
    palette: dict[str, list[str]] = {}
    for selector, body in _CSS_RULE_RE.findall(stripped):
        sel_lower = selector.lower()
        mode: str | None = None
        if 'data-mode="dark"' in sel_lower or "data-mode='dark'" in sel_lower:
            mode = "dark"
        elif 'data-mode="light"' in sel_lower or "data-mode='light'" in sel_lower:
            mode = "light"
        elif ":root" in sel_lower:
            mode = "default"
        if mode is None:
            continue
        vars_found: dict[str, str] = {}
        for var_name, raw_val in _CSS_VAR_RE.findall(body):
            val = raw_val.strip()
            if _HEX_COLOR_RE.match(val):
                vars_found[var_name.lower()] = val
        colors = [vars_found[k] for k in _PALETTE_KEYS if k in vars_found]
        if len(colors) >= 2 and mode not in palette:
            palette[mode] = colors
    if "dark" in palette or "light" in palette:
        palette.pop("default", None)
    return palette


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _default_repo_license() -> str | None:
    license_file = ROOT / "LICENSE"
    if not license_file.is_file():
        return None
    first_line = license_file.read_text(encoding="utf-8").splitlines()[0].strip()
    if "MIT License" in first_line:
        return "MIT"
    return None


def _extract_plugin_metadata(py_path: Path) -> dict[str, Any]:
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
        if "APIRouter" in source or "create_router(" in source:
            detected_categories.add("api-routes")

        for stmt in node.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        continue
                    if target.id in {
                        "name",
                        "version",
                        "plugin_api_version",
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
                    "plugin_api_version",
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


_THEME_META_LINE_RE = re.compile(
    r"^[ \t*]*(Theme|Description|Author|Version)[ \t]*:[ \t]*(.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _extract_theme_metadata(css_path: Path) -> dict[str, Any]:
    text = css_path.read_text(encoding="utf-8-sig")
    stem = css_path.stem
    default_name = " ".join(part.capitalize() for part in re.split(r"[_-]+", stem) if part)
    description = ""
    version = "1.0.0"
    author = "dmedina559"

    match = _CSS_COMMENT_RE.search(text[:1000])
    if match:
        raw_comment = match.group(1)
        structured = {
            key.lower(): val.strip()
            for key, val in _THEME_META_LINE_RE.findall(raw_comment)
            if val.strip()
        }
        if structured:
            if "theme" in structured:
                default_name = structured["theme"]
            if "description" in structured:
                description = structured["description"]
            if "author" in structured:
                author = structured["author"]
            if "version" in structured:
                version = structured["version"]
        else:
            comment = " ".join(raw_comment.split())
            if "—" in comment:
                left, _, right = comment.partition("—")
                if left.strip():
                    default_name = left.strip()
                description = right.strip()
            else:
                description = comment

    categories: set[str] = {"theme"}
    if 'data-mode="light"' in text or "data-mode='light'" in text:
        categories.add("light-mode")
    if 'data-mode="dark"' in text or "data-mode='dark'" in text:
        categories.add("dark-mode")

    return {
        "name": default_name,
        "version": version,
        "author": author,
        "description": description or f"{default_name} custom theme for BSM.",
        "categories": sorted(categories),
        "preview_colors": _extract_theme_palette(text),
    }


def _scan_plugins(
    plugins_root: Path,
    existing_by_key: dict[tuple[str, str], dict[str, Any]],
    default_license: str | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not plugins_root.is_dir():
        return items
    for child in sorted(plugins_root.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith((".", "_")) or child.name in IGNORED_DIRS:
            continue
        rel_artifact = child.relative_to(ROOT).as_posix()
        if child.is_file() and child.suffix.lower() == ".py":
            if child.name in IGNORED_FILES:
                continue
            meta = _extract_plugin_metadata(child)
            if not meta:
                continue
            plugin_id = child.stem
            entry: dict[str, Any] = {
                "kind": "plugin",
                "id": plugin_id,
                "name": str(meta.get("name") or plugin_id),
                "version": str(meta.get("version") or "0.0.0"),
                "author": str(meta.get("author") or ""),
                "description": str(meta.get("description") or ""),
                "artifact": rel_artifact,
                "artifact_type": "py",
                "sha256": _sha256_file(child),
                "categories": sorted({str(c) for c in (meta.get("categories") or [])}),
                "permissions": sorted(
                    {str(p) for p in (meta.get("permissions") or [])}
                ),
            }
            if meta.get("plugin_api_version"):
                entry["plugin_api_version"] = str(meta["plugin_api_version"])
            if meta.get("license"):
                entry["license"] = str(meta["license"])
        elif child.is_dir() and (child / "__init__.py").is_file():
            meta = _extract_plugin_metadata(child / "__init__.py")
            if not meta:
                continue
            # Also scan sibling .py files inside the package for UI/router capabilities.
            pkg_cats = set(meta.get("categories") or [])
            for sub_py in child.rglob("*.py"):
                try:
                    sub_src = sub_py.read_text(encoding="utf-8-sig")
                except OSError:
                    continue
                if "plugin-json-ui" in sub_src:
                    pkg_cats.add("custom-ui")
                if "APIRouter" in sub_src or "create_router(" in sub_src:
                    pkg_cats.add("api-routes")
            plugin_id = child.name
            entry = {
                "kind": "plugin",
                "id": plugin_id,
                "name": str(meta.get("name") or plugin_id),
                "version": str(meta.get("version") or "0.0.0"),
                "author": str(meta.get("author") or ""),
                "description": str(meta.get("description") or ""),
                "artifact": rel_artifact,
                "artifact_type": "directory",
                "categories": sorted(pkg_cats),
                "permissions": sorted(
                    {str(p) for p in (meta.get("permissions") or [])}
                ),
            }
            if meta.get("plugin_api_version"):
                entry["plugin_api_version"] = str(meta["plugin_api_version"])
            if meta.get("license"):
                entry["license"] = str(meta["license"])
        else:
            continue

        prev = existing_by_key.get(("plugin", plugin_id), {})
        if "license" not in entry and prev.get("license"):
            entry["license"] = str(prev["license"])
        if "license" not in entry and default_license:
            entry["license"] = default_license
        for field in PRESERVED_MANUAL_FIELDS:
            if field in prev and prev[field] not in (None, "", []):
                entry[field] = prev[field]
        items.append(entry)
    return items


def _scan_themes(
    themes_root: Path,
    existing_by_key: dict[tuple[str, str], dict[str, Any]],
    default_license: str | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not themes_root.is_dir():
        return items
    for child in sorted(themes_root.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_file() or child.suffix.lower() != ".css":
            continue
        theme_id = child.stem
        meta = _extract_theme_metadata(child)
        rel_artifact = child.relative_to(ROOT).as_posix()
        prev = existing_by_key.get(("theme", theme_id), {})
        entry: dict[str, Any] = {
            "kind": "theme",
            "id": theme_id,
            "name": str(prev.get("name") or meta["name"]),
            "version": str(prev.get("version") or meta["version"]),
            "author": str(prev.get("author") or meta["author"]),
            "description": str(prev.get("description") or meta["description"]),
            "artifact": rel_artifact,
            "artifact_type": "css",
            "sha256": _sha256_file(child),
            "categories": sorted(
                set(meta["categories"])
                | (
                    {str(c) for c in prev["categories"] if c}
                    if isinstance(prev.get("categories"), list)
                    else set()
                )
            ),
            "permissions": [],
        }
        if meta.get("preview_colors"):
            entry["preview_colors"] = meta["preview_colors"]
        if prev.get("license"):
            entry["license"] = str(prev["license"])
        elif default_license:
            entry["license"] = default_license
        for field in PRESERVED_MANUAL_FIELDS:
            if field in prev and prev[field] not in (None, "", []):
                entry[field] = prev[field]
        items.append(entry)
    return items


def build_catalog() -> dict[str, Any]:
    existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if CATALOG_PATH.is_file():
        try:
            existing = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
            raw_list = existing.get("items") or existing.get("plugins") or []
            for item in raw_list:
                if isinstance(item, dict) and item.get("id"):
                    kind = str(item.get("kind") or "plugin")
                    existing_by_key[(kind, str(item["id"]))] = item
        except (OSError, ValueError):
            pass

    default_license = _default_repo_license()
    plugins_dir = ROOT / "plugins" if (ROOT / "plugins").is_dir() else ROOT
    themes_dir = ROOT / "themes"

    items = _scan_plugins(plugins_dir, existing_by_key, default_license) + _scan_themes(
        themes_dir, existing_by_key, default_license
    )
    return {"items": items}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync catalog.json from plugin and theme files."
    )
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
