"""Command-line interface for the live golden-master harness."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from .adapters import HookRegistry
from .harness import GoldenMasterRunner, summary_as_dict
from .schema import (
    SYSTEMS,
    ManifestError,
    file_sha256,
    load_json,
    validate_catalog,
    validate_manifest,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CATALOG = REPOSITORY_ROOT / "tests" / "golden_master" / "cases.json"
DEFAULT_MANIFEST = REPOSITORY_ROOT / ".secrets" / "golden-master-manifest.json"
DEFAULT_OUTPUT = REPOSITORY_ROOT / ".secrets" / "golden-master-runs"


def _path(value: str) -> Path:
    return Path(value).expanduser()


def _catalog_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--catalog",
        type=_path,
        default=DEFAULT_CATALOG,
        help=f"catalog JSON (default: {DEFAULT_CATALOG})",
    )


def _load_hook_module(path: Path, registry: HookRegistry) -> ModuleType:
    spec = importlib.util.spec_from_file_location("golden_master_private_hooks", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load hook module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    register = getattr(module, "register_hooks", None)
    if not callable(register):
        raise ValueError("Hook module must expose register_hooks(registry)")
    register(registry)
    return module


def _initial_manifest(
    catalog: dict[str, Any],
    catalog_path: Path,
    *,
    ha_url: str,
    hubitat_url: str,
) -> dict[str, Any]:
    cases: dict[str, Any] = {}
    for case in catalog["cases"]:
        cases[case["id"]] = {
            "enabled": False,
            "bindings": {},
            "setup": {system: [] for system in SYSTEMS},
            "stimuli": [
                {
                    "id": "stimulus_1",
                    "synchronized": True,
                    "settle_ms": 250,
                    "actions": {system: [] for system in SYSTEMS},
                }
            ],
            "observations": {system: [] for system in SYSTEMS},
            "assertions": [],
            "cleanup": {system: [] for system in SYSTEMS},
        }
    return {
        "schema_version": 1,
        "catalog_sha256": file_sha256(catalog_path),
        "max_stimulus_skew_ms": 100,
        "capture_lead_ms": 100,
        "capture_tail_ms": 250,
        "systems": {
            "home_assistant": {
                "adapter": "home_assistant",
                "base_url": ha_url,
                "token_file": "ha_token.txt",
                "verify_tls": True,
                "capture_events": True,
                "event_types": ["state_changed", "call_service"],
            },
            "hubitat": {
                "adapter": "hubitat",
                "base_url": hubitat_url,
                "token_file": "hubitat_token.txt",
                "maker_api_app_id": "REPLACE_WITH_MAKER_API_APP_ID",
                "websocket_url": "ws://REPLACE_WITH_HUB_IP/eventsocket",
            },
        },
        "bindings": {},
        "aliases": {},
        "cases": cases,
    }


def _command_hash(args: argparse.Namespace) -> int:
    print(file_sha256(args.catalog.resolve()))
    return 0


def _command_init(args: argparse.Namespace) -> int:
    catalog_path = args.catalog.resolve()
    catalog = load_json(catalog_path)
    validate_catalog(catalog)
    output = args.output.resolve()
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing manifest: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    value = _initial_manifest(
        catalog,
        catalog_path,
        ha_url=args.ha_url,
        hubitat_url=args.hubitat_url,
    )
    output.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    print(f"Created private run-manifest skeleton for {len(catalog['cases'])} cases")
    print(output)
    print("All rows are disabled and therefore unproven until explicitly mapped.")
    return 0


def _command_validate(args: argparse.Namespace) -> int:
    catalog_path = args.catalog.resolve()
    catalog = load_json(catalog_path)
    by_id = validate_catalog(catalog)
    manifest = load_json(args.manifest.resolve())
    validate_manifest(
        manifest,
        by_id,
        catalog_sha256=file_sha256(catalog_path),
    )
    enabled = sum(
        mapping.get("enabled", True) for mapping in manifest.get("cases", {}).values()
    )
    print(
        json.dumps(
            {
                "valid": True,
                "catalog_cases": len(by_id),
                "manifest_mappings": len(manifest.get("cases", {})),
                "enabled_mappings": enabled,
            },
            indent=2,
        )
    )
    return 0


async def _run_async(args: argparse.Namespace) -> int:
    hooks = HookRegistry()
    for path in args.hook_module:
        _load_hook_module(path.resolve(), hooks)
    runner = GoldenMasterRunner(
        catalog_path=args.catalog,
        manifest_path=args.manifest,
        output_root=args.output,
        hooks=hooks,
    )
    summary = await runner.run(case_ids=args.case, priorities=args.priority)
    print(json.dumps(summary_as_dict(summary), indent=2))
    selected_all_proven = summary.proven == summary.selected_cases
    if args.require_full_catalog:
        return 0 if summary.full_catalog_proven else 2
    return 0 if selected_all_proven else 2


def _command_run(args: argparse.Namespace) -> int:
    return asyncio.run(_run_async(args))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.live_golden_master",
        description=(
            "Run paired Hubitat Room Lighting/Home Assistant experiments and "
            "retain timestamped raw evidence. No case is proven without complete "
            "two-system execution and passing assertions for every catalog criterion."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    hash_parser = commands.add_parser(
        "catalog-hash", help="print the exact catalog SHA-256 bound by a manifest"
    )
    _catalog_argument(hash_parser)
    hash_parser.set_defaults(function=_command_hash)

    init_parser = commands.add_parser(
        "init", help="create a non-overwriting private skeleton for every catalog row"
    )
    _catalog_argument(init_parser)
    init_parser.add_argument(
        "--output",
        type=_path,
        default=DEFAULT_MANIFEST,
        help=f"private output path (default: {DEFAULT_MANIFEST})",
    )
    init_parser.add_argument(
        "--ha-url", default="https://ha.example.invalid", help="Home Assistant base URL"
    )
    init_parser.add_argument(
        "--hubitat-url",
        default="http://hubitat.example.invalid",
        help="Hubitat base URL",
    )
    init_parser.set_defaults(function=_command_init)

    validate_parser = commands.add_parser(
        "validate", help="validate catalog binding, safety, mappings, and assertions"
    )
    _catalog_argument(validate_parser)
    validate_parser.add_argument("--manifest", type=_path, default=DEFAULT_MANIFEST)
    validate_parser.set_defaults(function=_command_validate)

    run_parser = commands.add_parser(
        "run", help="execute cases; exits 2 if any selected row remains unproven/fails"
    )
    _catalog_argument(run_parser)
    run_parser.add_argument(
        "--manifest",
        type=_path,
        default=DEFAULT_MANIFEST,
        help=(
            "private gitignored manifest containing mappings, never inline credentials"
        ),
    )
    run_parser.add_argument(
        "--output",
        type=_path,
        default=DEFAULT_OUTPUT,
        help="private evidence-bundle root",
    )
    run_parser.add_argument(
        "--case", action="append", help="case id to run (repeatable; default: all)"
    )
    run_parser.add_argument(
        "--priority",
        action="append",
        help="priority to run, e.g. P0 or LIVE (repeatable)",
    )
    run_parser.add_argument(
        "--hook-module",
        action="append",
        type=_path,
        default=[],
        help=(
            "explicit private Python module exposing register_hooks(registry); "
            "use for lab-specific command-log or UI instrumentation"
        ),
    )
    run_parser.add_argument(
        "--require-full-catalog",
        action="store_true",
        help="exit successfully only if one run proves every catalog row",
    )
    run_parser.set_defaults(function=_command_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.function(args))
    except (FileExistsError, ManifestError, OSError, RuntimeError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
