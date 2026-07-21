"""Golden-master run orchestration and proof gating."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .adapters import (
    HomeAssistantAdapter,
    HookRegistry,
    HubitatAdapter,
    SystemAdapter,
)
from .assertions import compare_criteria
from .recording import EvidenceRecorder, redact, utc_now
from .schema import (
    SYSTEMS,
    assertion_is_paired_comparison,
    expand_bindings,
    file_sha256,
    load_json,
    validate_catalog,
    validate_manifest,
)
from .transports import AiohttpTransport, Transport


@dataclass(slots=True)
class RunSummary:
    """Small CLI-facing summary without credential-bearing data."""

    run_id: str
    output_dir: str
    total_catalog_cases: int
    selected_cases: int
    proven: int
    failed: int
    unproven: int
    full_catalog_proven: bool


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _merge_bindings(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_bindings(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


class GoldenMasterRunner:
    """Execute paired cases while enforcing a strict evidence-completeness gate."""

    def __init__(
        self,
        *,
        catalog_path: Path,
        manifest_path: Path,
        output_root: Path,
        transport: Transport | None = None,
        hooks: HookRegistry | None = None,
    ) -> None:
        self.catalog_path = catalog_path.resolve()
        self.manifest_path = manifest_path.resolve()
        self.output_root = output_root.resolve()
        self.catalog = load_json(self.catalog_path)
        self.catalog_by_id = validate_catalog(self.catalog)
        self.catalog_sha256 = file_sha256(self.catalog_path)
        self.manifest = load_json(self.manifest_path)
        validate_manifest(
            self.manifest,
            self.catalog_by_id,
            catalog_sha256=self.catalog_sha256,
        )
        for mapping in self.manifest.get("cases", {}).values():
            bindings = _merge_bindings(
                self.manifest.get("bindings", {}), mapping.get("bindings", {})
            )
            expand_bindings(mapping, bindings)
        self.transport = transport
        self.hooks = hooks or HookRegistry()

    def _selected_cases(
        self,
        case_ids: list[str] | None,
        priorities: list[str] | None,
    ) -> list[dict[str, Any]]:
        requested = set(case_ids or [])
        unknown = requested - set(self.catalog_by_id)
        if unknown:
            raise ValueError(f"Unknown case ids: {', '.join(sorted(unknown))}")
        priority_set = set(priorities or [])
        result = [
            case
            for case in self.catalog["cases"]
            if (not requested or case["id"] in requested)
            and (not priority_set or case.get("priority") in priority_set)
        ]
        if not result:
            raise ValueError("Case selection matched no catalog cases")
        return result

    def _build_adapters(self, transport: Transport) -> dict[str, SystemAdapter]:
        systems = self.manifest["systems"]
        common = {
            "manifest_dir": self.manifest_path.parent,
            "transport": transport,
            "hooks": self.hooks,
        }
        return {
            "home_assistant": HomeAssistantAdapter(
                "home_assistant", systems["home_assistant"], **common
            ),
            "hubitat": HubitatAdapter("hubitat", systems["hubitat"], **common),
        }

    async def run(
        self,
        *,
        case_ids: list[str] | None = None,
        priorities: list[str] | None = None,
    ) -> RunSummary:
        """Run selected cases and retain a complete, redacted evidence bundle."""
        selected = self._selected_cases(case_ids, priorities)
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid4().hex[:8]
        run_dir = self.output_root / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        _write_json(run_dir / "catalog.snapshot.json", self.catalog)
        _write_json(run_dir / "manifest.redacted.json", redact(self.manifest))
        (run_dir / "catalog.sha256").write_text(
            self.catalog_sha256 + "\n", encoding="ascii"
        )
        transport = self.transport or AiohttpTransport()
        adapters = self._build_adapters(transport)
        started_at = utc_now()
        case_results: list[dict[str, Any]] = []
        try:
            for catalog_case in selected:
                result = await self._run_case(
                    catalog_case, adapters, run_dir=run_dir, run_id=run_id
                )
                case_results.append(result)
                _write_json(run_dir / "cases" / f"{catalog_case['id']}.json", result)
        finally:
            try:
                await asyncio.gather(
                    *(adapter.stop_capture() for adapter in adapters.values()),
                    return_exceptions=True,
                )
            finally:
                await transport.close()

        status_counts = {
            status: sum(item["status"] == status for item in case_results)
            for status in ("proven", "failed", "unproven")
        }
        selected_ids = {item["case_id"] for item in case_results}
        full_catalog_proven = len(selected_ids) == len(
            self.catalog_by_id
        ) and status_counts["proven"] == len(self.catalog_by_id)
        report = {
            "schema_version": 1,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": utc_now(),
            "catalog_path": str(self.catalog_path),
            "catalog_sha256": self.catalog_sha256,
            "manifest_sha256": file_sha256(self.manifest_path),
            "coverage": {
                "total_catalog_cases": len(self.catalog_by_id),
                "selected_cases": len(case_results),
                "unselected_cases": sorted(set(self.catalog_by_id) - selected_ids),
                **status_counts,
                "full_catalog_proven": full_catalog_proven,
                "proof_rule": (
                    "true only when this run selected every catalog case and every "
                    "case passed complete paired execution plus all declared criteria"
                ),
            },
            "cases": [
                {
                    "case_id": item["case_id"],
                    "priority": item["priority"],
                    "status": item["status"],
                    "execution_complete": item["execution"]["complete"],
                    "reason": item["reason"],
                    "evidence_file": f"cases/{item['case_id']}.json",
                    "evidence_sha256": file_sha256(
                        run_dir / "cases" / f"{item['case_id']}.json"
                    ),
                    "raw_file": f"raw/{item['case_id']}.jsonl",
                    "raw_sha256": file_sha256(
                        run_dir / "raw" / f"{item['case_id']}.jsonl"
                    ),
                }
                for item in case_results
            ],
        }
        _write_json(run_dir / "report.json", report)
        return RunSummary(
            run_id=run_id,
            output_dir=str(run_dir),
            total_catalog_cases=len(self.catalog_by_id),
            selected_cases=len(case_results),
            proven=status_counts["proven"],
            failed=status_counts["failed"],
            unproven=status_counts["unproven"],
            full_catalog_proven=full_catalog_proven,
        )

    async def _run_case(
        self,
        catalog_case: dict[str, Any],
        adapters: dict[str, SystemAdapter],
        *,
        run_dir: Path,
        run_id: str,
    ) -> dict[str, Any]:
        case_id = catalog_case["id"]
        recorder = EvidenceRecorder(case_id, run_dir / "raw" / f"{case_id}.jsonl")
        mapping = self.manifest.get("cases", {}).get(case_id)
        base = {
            "schema_version": 1,
            "run_id": run_id,
            "case_id": case_id,
            "title": catalog_case["title"],
            "priority": catalog_case.get("priority"),
            "catalog_criteria": catalog_case["comparison_criteria"],
        }
        if mapping is None or mapping.get("enabled", True) is False:
            reason = "No enabled private run-manifest mapping exists for this case."
            recorder.record("case_unproven", payload={"reason": reason})
            return {
                **base,
                "status": "unproven",
                "reason": reason,
                "execution": {"complete": False, "checks": {}},
                "comparison": {
                    "criteria": [
                        {
                            "index": index,
                            "text": text,
                            "covered": False,
                            "passed": False,
                            "assertions": [],
                        }
                        for index, text in enumerate(
                            catalog_case["comparison_criteria"]
                        )
                    ],
                    "all_assertions_evaluated": False,
                    "all_criteria_covered": False,
                    "all_criteria_passed": False,
                },
                "evidence": {"records": recorder.records, "systems": {}},
            }

        bindings = _merge_bindings(
            self.manifest.get("bindings", {}), mapping.get("bindings", {})
        )
        expanded = expand_bindings(mapping, bindings)
        systems_evidence: dict[str, Any] = {
            name: {
                "setup": {},
                "stimuli": {},
                "observations": {},
                "cleanup": {},
            }
            for name in SYSTEMS
        }
        capture_ok = {name: False for name in SYSTEMS}
        actions_started = False
        try:
            capture_results = await asyncio.gather(
                *(adapters[name].start_capture(recorder) for name in SYSTEMS),
                return_exceptions=True,
            )
            for name, result in zip(SYSTEMS, capture_results, strict=True):
                capture_ok[name] = not isinstance(result, BaseException)
                if isinstance(result, BaseException):
                    recorder.record(
                        "capture_error",
                        system=name,
                        payload={"type": type(result).__name__, "message": str(result)},
                    )
            await asyncio.sleep(float(self.manifest.get("capture_lead_ms", 0)) / 1000)
            if all(capture_ok.values()):
                actions_started = True
                await self._execute_system_phase(
                    "setup",
                    expanded.get("setup", {}),
                    adapters,
                    recorder,
                    systems_evidence,
                )
                for stimulus in expanded.get("stimuli", []):
                    await self._execute_stimulus(
                        stimulus, adapters, recorder, systems_evidence
                    )
                await self._execute_system_phase(
                    "observations",
                    expanded.get("observations", {}),
                    adapters,
                    recorder,
                    systems_evidence,
                )
        finally:
            if actions_started:
                await self._execute_system_phase(
                    "cleanup",
                    expanded.get("cleanup", {}),
                    adapters,
                    recorder,
                    systems_evidence,
                )
            await asyncio.sleep(float(self.manifest.get("capture_tail_ms", 0)) / 1000)
            for name in SYSTEMS:
                try:
                    await adapters[name].stop_capture()
                except Exception as err:  # retain teardown evidence
                    capture_ok[name] = False
                    recorder.record(
                        "capture_stop_error",
                        system=name,
                        payload={"type": type(err).__name__, "message": str(err)},
                    )

        checks, stimulus_timing = self._execution_checks(
            expanded,
            systems_evidence,
            capture_ok,
            criterion_count=len(catalog_case["comparison_criteria"]),
        )
        execution_complete = all(checks.values())
        context = {
            "systems": systems_evidence,
            "records": recorder.records,
            "execution": {
                "complete": execution_complete,
                "checks": checks,
                "stimulus_timing": stimulus_timing,
            },
        }
        comparison = compare_criteria(
            catalog_case,
            expanded,
            context,
            {
                str(key): str(value)
                for key, value in self.manifest.get("aliases", {}).items()
            },
        )
        if not execution_complete:
            status = "unproven"
            failed_checks = ", ".join(key for key, value in checks.items() if not value)
            reason = f"Paired live execution is incomplete: {failed_checks}."
        elif not comparison["all_assertions_evaluated"]:
            status = "unproven"
            reason = "One or more evidence assertions could not be evaluated."
        elif comparison["all_criteria_passed"]:
            status = "proven"
            reason = "Paired execution is complete and every declared criterion passed."
        else:
            status = "failed"
            reason = "Paired execution completed, but one or more criteria failed."
        recorder.record(
            f"case_{status}",
            payload={"reason": reason, "execution_complete": execution_complete},
        )
        context["records"] = recorder.records
        return {
            **base,
            "status": status,
            "reason": reason,
            "execution": context["execution"],
            "comparison": comparison,
            "evidence": {
                "systems": systems_evidence,
                "records": recorder.records,
            },
        }

    async def _execute_system_phase(
        self,
        phase: str,
        configured: dict[str, list[dict[str, Any]]],
        adapters: dict[str, SystemAdapter],
        recorder: EvidenceRecorder,
        evidence: dict[str, Any],
    ) -> None:
        async def execute_one(system: str) -> None:
            for step in configured.get(system, []):
                result = await adapters[system].execute(
                    step, recorder=recorder, phase=phase
                )
                evidence[system][phase][step["id"]] = result

        await asyncio.gather(*(execute_one(system) for system in SYSTEMS))

    async def _execute_stimulus(
        self,
        stimulus: dict[str, Any],
        adapters: dict[str, SystemAdapter],
        recorder: EvidenceRecorder,
        evidence: dict[str, Any],
    ) -> None:
        stimulus_id = stimulus["id"]

        async def execute_one(system: str) -> None:
            target: dict[str, Any] = {}
            evidence[system]["stimuli"][stimulus_id] = target
            for step in stimulus.get("actions", {}).get(system, []):
                result = await adapters[system].execute(
                    step, recorder=recorder, phase=f"stimulus:{stimulus_id}"
                )
                target[step["id"]] = result

        await asyncio.gather(*(execute_one(system) for system in SYSTEMS))
        await asyncio.sleep(float(stimulus.get("settle_ms", 0)) / 1000)

    def _execution_checks(
        self,
        mapping: dict[str, Any],
        evidence: dict[str, Any],
        capture_ok: dict[str, bool],
        *,
        criterion_count: int,
    ) -> tuple[dict[str, bool], dict[str, Any]]:
        setup_ok = True
        observations_ok = True
        stimuli_ok = bool(mapping.get("stimuli"))
        skew_ok = True
        stimulus_timing: dict[str, Any] = {}
        for system in SYSTEMS:
            setup_results = evidence[system]["setup"].values()
            setup_ok = setup_ok and all(item.get("ok") for item in setup_results)
            observation_results = list(evidence[system]["observations"].values())
            observations_ok = (
                observations_ok
                and bool(observation_results)
                and all(item.get("ok") for item in observation_results)
                and any(not item.get("waited") for item in observation_results)
            )
        for stimulus in mapping.get("stimuli", []):
            first_times: dict[str, float] = {}
            for system in SYSTEMS:
                results = list(
                    evidence[system]["stimuli"].get(stimulus["id"], {}).values()
                )
                meaningful = [item for item in results if item.get("meaningful")]
                stimuli_ok = (
                    stimuli_ok
                    and bool(meaningful)
                    and all(item.get("ok") for item in results)
                )
                if meaningful:
                    first_times[system] = float(meaningful[0]["started_relative_ms"])
            if stimulus.get("synchronized", True) and len(first_times) == len(SYSTEMS):
                maximum = float(
                    stimulus.get(
                        "max_skew_ms",
                        self.manifest.get("max_stimulus_skew_ms", 100),
                    )
                )
                skew = max(first_times.values()) - min(first_times.values())
                within_limit = skew <= maximum
                skew_ok = skew_ok and within_limit
                stimulus_timing[stimulus["id"]] = {
                    "first_action_relative_ms": first_times,
                    "observed_skew_ms": round(skew, 3),
                    "maximum_skew_ms": maximum,
                    "within_limit": within_limit,
                }
            else:
                stimulus_timing[stimulus["id"]] = {
                    "first_action_relative_ms": first_times,
                    "synchronized": bool(stimulus.get("synchronized", True)),
                    "within_limit": len(first_times) == len(SYSTEMS),
                }
        assertion_coverage = {
            item["criterion"] for item in mapping.get("assertions", [])
        } == set(range(criterion_count))
        paired_criteria = {
            assertion["criterion"]
            for assertion in mapping.get("assertions", [])
            if assertion_is_paired_comparison(assertion)
        }
        paired_assertions = paired_criteria == set(range(criterion_count))
        return (
            {
                "capture_started_for_both_systems": all(capture_ok.values()),
                "setup_steps_succeeded": setup_ok,
                "both_systems_received_every_stimulus": stimuli_ok,
                "both_systems_were_observed": observations_ok,
                "synchronized_stimulus_skew_within_limit": skew_ok,
                "every_declared_criterion_has_assertions": assertion_coverage,
                "every_criterion_has_paired_comparison": paired_assertions,
            },
            stimulus_timing,
        )


def summary_as_dict(summary: RunSummary) -> dict[str, Any]:
    return asdict(summary)
