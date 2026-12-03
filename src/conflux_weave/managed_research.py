"""Manager-planned complex research over verified subquestion executions."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

from conflux_weave.core import BudgetLedger, DeliveryDisposition
from conflux_weave.evidence import (
    AnswerBlock,
    Citation,
    Claim,
    EvidenceRef,
    EvidenceSupportStatus,
    SourceTrustLevel,
    render_evidence_report,
    require_closed_citations,
)
from conflux_weave.harness import AgentProfile
from conflux_weave.provider import OpenAICompatibleChatAdapter
from conflux_weave.research_agents import ResearchExecution, ResearchPlan, VerifiedResearchWorkflow
from conflux_weave.runtime import LocalArtifactStore


MANAGER_PLAN_SCHEMA = (
    '{"coverage_requirements":[{"coverage_id":"coverage-1",'
    '"objective_quote":"exact span copied from objective"}],'
    '"subquestions":[{"question":"evidence-seeking question",'
    '"coverage_ids":["coverage-1"]}]}'
)
MANAGER_COVERAGE_SCHEMA = (
    '{"assessments":[{"coverage_id":"coverage-1","status":"covered|missing",'
    '"claim_ids":["verified-claim-id"],"rationale":"direct coverage rationale"}]}'
)
MANAGER_PLAN_SYSTEM_PROMPT = (
    "You are a research Manager. Return exactly this JSON object shape: "
    f"{MANAGER_PLAN_SCHEMA} "
    "The root must contain only coverage_requirements and subquestions. "
    "Each coverage requirement must contain only coverage_id and objective_quote. "
    "Each subquestion must contain only question and coverage_ids. "
    "Do not use text, subquestion_id, or mapped_coverage_ids as field names. "
    "Each coverage requirement must quote an exact, non-empty span from the objective. "
    "Create 2 to the supplied maximum distinct evidence-seeking subquestions and map every "
    "coverage_id to at least one subquestion. "
    "Do not answer the question, state factual conclusions, or introduce dates, "
    "source requirements, minimum counts, or other constraints absent from the objective."
)
@dataclass(frozen=True, slots=True)
class ManagedResearchExecution:
    plan: ResearchPlan
    subruns: tuple[ResearchExecution, ...]
    report_artifact_id: str
    manifest_artifact_id: str
    claim_count: int
    evidence_count: int
    citation_count: int
    disposition: DeliveryDisposition = DeliveryDisposition.COMPLETE
    limitations: tuple[str, ...] = ()
    unmet_criteria: tuple[str, ...] = ()
    coverage_assessments: tuple["CoverageAssessment", ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()


@dataclass(frozen=True, slots=True)
class CoverageRequirement:
    coverage_id: str
    objective_quote: str


@dataclass(frozen=True, slots=True)
class PlannedSubquestion:
    question: str
    coverage_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CoverageAssessment:
    coverage_id: str
    status: str
    claim_ids: tuple[str, ...]
    rationale: str


class ManagedVerifiedResearchWorkflow:
    def __init__(self, store: LocalArtifactStore, worker: VerifiedResearchWorkflow, manager_chat: OpenAICompatibleChatAdapter) -> None:
        self.store, self.worker, self.manager_chat = store, worker, manager_chat
        self.manager_profile = AgentProfile(
            "research_manager",
            "v3",
            "Plan and audit bounded objective coverage without generating factual conclusions",
            ("managed_verified_research",),
            (),
            BudgetLedger(120, 16000, 2400, "provider-price-not-frozen", 2, 0, 1),
        )

    def execute(
        self,
        objective: str,
        *,
        max_subquestions: int = 4,
        document_ids: tuple[str, ...] | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        attempt: int = 1,
        repository: Any = None,
    ) -> ManagedResearchExecution:
        if not objective.strip():
            raise ValueError("objective must not be empty")
        if not 2 <= max_subquestions <= 6:
            raise ValueError("max_subquestions must be between 2 and 6")

        manager_plan_digest = hashlib.sha256(
            f"manager_plan:{objective.strip()}:{max_subquestions}".encode()
        ).hexdigest()
        plan_chk = (
            repository.reuse_step_checkpoint(run_id, "plan", manager_plan_digest)
            if (repository and run_id)
            else None
        )
        if plan_chk is not None:
            plan_chk_data = json.loads(self.store.read_bytes(plan_chk["output_artifact_id"]))
            plan_ref_id = plan_chk_data["plan_artifact_id"]
            requirements = tuple(CoverageRequirement(**r) for r in plan_chk_data["coverage_requirements"])
            subquestions = tuple(PlannedSubquestion(**sq) for sq in plan_chk_data["subquestions"])
            plan = ResearchPlan(**plan_chk_data["plan"])
            normalized = tuple(item.question for item in subquestions)
            plan_completion_request_id = plan_chk_data.get("request_artifact_id")
            plan_completion_response_id = plan_chk_data.get("response_artifact_id")
        else:
            plan_completion = self.manager_chat.complete(
                system_prompt=MANAGER_PLAN_SYSTEM_PROMPT,
                user_prompt=json.dumps({"objective": objective, "max_subquestions": max_subquestions}, ensure_ascii=False),
                max_output_tokens=800,
                temperature=0,
                json_object=True,
                enable_thinking=False,
                producer_step_id="s1-manager-plan",
            )
            requirements, subquestions = self._parse_plan(
                objective, plan_completion.content, max_subquestions
            )
            normalized = tuple(item.question for item in subquestions)
            self._require_scope_preserved(objective, normalized)
            plan = ResearchPlan(
                objective.strip(),
                normalized,
                1,
                1,
                "every subquestion has at least one Verifier-accepted evidence-supported claim",
            )
            plan_ref = self.store.put_json(
                {
                    **asdict(plan),
                    "coverage_requirements": [asdict(item) for item in requirements],
                    "subquestion_assignments": [asdict(item) for item in subquestions],
                },
                producer_step_id="s1-manager-plan",
                schema_version="conflux-weave.research-plan.v2",
            )
            plan_ref_id = plan_ref.artifact_id
            plan_completion_request_id = plan_completion.request_artifact.artifact_id
            plan_completion_response_id = plan_completion.response_artifact.artifact_id
            plan_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.manager-plan-checkpoint.v1",
                    "plan_artifact_id": plan_ref_id,
                    "plan": asdict(plan),
                    "coverage_requirements": [asdict(item) for item in requirements],
                    "subquestions": [asdict(item) for item in subquestions],
                    "request_artifact_id": plan_completion_request_id,
                    "response_artifact_id": plan_completion_response_id,
                },
                producer_step_id="s1-manager-plan",
                schema_version="conflux-weave.manager-plan-checkpoint.v1",
            )
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="plan",
                    input_digest=manager_plan_digest,
                    output_artifact_id=plan_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        requirement_by_id = {item.coverage_id: item for item in requirements}
        subruns = tuple(
            self.worker.execute(
                self._worker_objective(objective, item, requirement_by_id),
                enable_writer=False,
                max_queries=1,
                document_ids=document_ids,
                run_id=run_id,
                step_id=step_id,
                attempt=attempt,
                repository=repository,
            )
            for item in subquestions
        )
        claims, evidence, citations, blocks, highlights = self._aggregate(normalized, subruns)
        require_closed_citations(claims, evidence, citations)
        answered_subquestions = sum(bool(item.claims) for item in subruns)
        coverage_completion = None
        coverage_assessment_ref = None
        if claims:
            (
                coverage_completion,
                coverage_assessments,
                coverage_assessment_ref,
            ) = self._assess_coverage(objective, requirements, claims)
        else:
            coverage_assessments = tuple(
                CoverageAssessment(
                    item.coverage_id,
                    "missing",
                    (),
                    "No Verifier-accepted Claim was available for coverage assessment.",
                )
                for item in requirements
            )
        missing_requirements = tuple(
            requirement_by_id[item.coverage_id].objective_quote
            for item in coverage_assessments
            if item.status == "missing"
        )
        if answered_subquestions == len(subruns) and not missing_requirements:
            disposition = DeliveryDisposition.COMPLETE
            unmet_criteria = ()
        elif answered_subquestions == 0:
            disposition = DeliveryDisposition.NO_ANSWER
            unmet_criteria = ()
        else:
            disposition = DeliveryDisposition.PARTIAL
            unmet = []
            if answered_subquestions != len(subruns):
                unmet.append(
                    f"{len(subruns) - answered_subquestions} of {len(subruns)} planned subquestions produced no evidence-supported Claim."
                )
            unmet.extend(
                f"Objective coverage was not demonstrated for: {item}"
                for item in missing_requirements
            )
            unmet_criteria = tuple(unmet)
        limitations = ("检索范围为本次任务可访问的知识库。章节和摘要均使用通过核验的声明。",)
        if disposition is DeliveryDisposition.NO_ANSWER:
            limitations += (
                "No planned subquestion produced an evidence-supported Claim in the configured corpus.（在当前语料库中未检索到足以直接支撑该规划子问题的实证论据。）",
            )

        intro_lines = [
            f"> **课题目标**：{objective}",
            f"> **覆盖**：{answered_subquestions}/{len(subruns)} 章有支持证据，共 {len(claims)} 条核验声明。",
            "",
            "## 要点",
            "",
        ]
        intro_lines.extend(highlights or ("在本次检索范围内，未找到足以支撑章节结论的证据。",))
        if missing_requirements:
            intro_lines.extend(("", "待补充范围：" + "；".join(missing_requirements)))

        report = render_evidence_report(
            title=f"分章综述：{objective}",
            intro_lines=tuple(intro_lines),
            blocks=blocks,
            claims=claims,
            evidence=evidence,
            citations=citations,
            evidence_trust={item.evidence_id: SourceTrustLevel.GENERAL_SOURCE for item in evidence},
            limitations=limitations,
        )
        report_ref = self.store.put_bytes(report.encode("utf-8"), media_type="text/markdown; charset=utf-8", producer_step_id="s1-manager-deliver", schema_version="conflux-weave.managed-research-report.v1")
        manifest = {
            "schema_version": "conflux-weave.managed-research-manifest.v1",
            "objective": objective,
            "document_ids": list(document_ids or ()),
            "disposition": disposition.value,
            "manager_profile": asdict(self.manager_profile),
            "manager_plan_artifact": plan_ref_id,
            "manager_request_artifact": plan_completion_request_id,
            "manager_response_artifact": plan_completion_response_id,
            "coverage_requirements": [asdict(item) for item in requirements],
            "coverage_assessments": [asdict(item) for item in coverage_assessments],
            "coverage_request_artifact": (
                coverage_completion.request_artifact.artifact_id
                if coverage_completion is not None
                else None
            ),
            "coverage_response_artifact": (
                coverage_completion.response_artifact.artifact_id
                if coverage_completion is not None
                else None
            ),
            "coverage_assessment_artifact": (
                coverage_assessment_ref.artifact_id
                if coverage_assessment_ref is not None
                else None
            ),
            "subrun_manifest_artifacts": [item.manifest_artifact_id for item in subruns],
            "subrun_report_artifacts": [item.report_artifact_id for item in subruns],
            "report_artifact": report_ref.artifact_id,
            "claim_count": len(claims),
            "evidence_count": len(evidence),
            "citation_count": len(citations),
            "citation_closure": 1.0,
            "stop_reason": (
                "all_subquestions_verified"
                if disposition is DeliveryDisposition.COMPLETE
                else "no_supported_claim"
                if disposition is DeliveryDisposition.NO_ANSWER
                else "partial_subquestion_coverage"
            ),
            "limitations": list(limitations),
            "unmet_criteria": list(unmet_criteria),
        }
        manifest_ref = self.store.put_json(manifest, producer_step_id="s1-manager-deliver", schema_version=manifest["schema_version"])
        return ManagedResearchExecution(plan, subruns, report_ref.artifact_id, manifest_ref.artifact_id, len(claims), len(evidence), len(citations), disposition, limitations, unmet_criteria, coverage_assessments, evidence)

    @classmethod
    def _parse_plan(cls, objective: str, content: str, max_subquestions: int):
        payload = json.loads(content)
        if not isinstance(payload, dict) or set(payload) != {
            "coverage_requirements",
            "subquestions",
        }:
            raise ValueError(
                "Manager plan must contain only coverage_requirements and subquestions"
            )
        raw_requirements = payload["coverage_requirements"]
        if not isinstance(raw_requirements, list) or not 1 <= len(raw_requirements) <= 8:
            raise ValueError("Manager must return between 1 and 8 coverage requirements")
        requirements = []
        for item in raw_requirements:
            if not isinstance(item, dict) or set(item) != {
                "coverage_id",
                "objective_quote",
            }:
                raise ValueError("each coverage requirement has an invalid schema")
            coverage_id = str(item["coverage_id"]).strip()
            objective_quote = str(item["objective_quote"]).strip()
            if not coverage_id or not objective_quote:
                raise ValueError("coverage requirements must not be blank")
            if cls._normalize_text(objective_quote) not in cls._normalize_text(objective):
                raise ValueError("coverage requirement must quote the original objective")
            requirements.append(CoverageRequirement(coverage_id, objective_quote))
        known = {item.coverage_id for item in requirements}
        if len(known) != len(requirements):
            raise ValueError("coverage requirement ids must be unique")

        raw_subquestions = payload["subquestions"]
        if not isinstance(raw_subquestions, list) or not 2 <= len(raw_subquestions) <= max_subquestions:
            raise ValueError("Manager must return 2 to max_subquestions items")
        subquestions = []
        assigned = set()
        for item in raw_subquestions:
            if not isinstance(item, dict) or set(item) != {"question", "coverage_ids"}:
                raise ValueError("each Manager subquestion has an invalid schema")
            question = str(item["question"]).strip()
            coverage_ids = item["coverage_ids"]
            if not question or not isinstance(coverage_ids, list) or not coverage_ids:
                raise ValueError("Manager subquestions require coverage assignments")
            normalized_ids = tuple(str(value).strip() for value in coverage_ids)
            if any(not value for value in normalized_ids) or len(set(normalized_ids)) != len(normalized_ids):
                raise ValueError("subquestion coverage ids must be non-empty and unique")
            if not set(normalized_ids) <= known:
                raise ValueError("subquestion references an unknown coverage id")
            assigned.update(normalized_ids)
            subquestions.append(PlannedSubquestion(question, normalized_ids))
        if len({item.question for item in subquestions}) != len(subquestions):
            raise ValueError("Manager subquestions must be non-empty and unique")
        if assigned != known:
            raise ValueError("every coverage requirement must be assigned to a subquestion")
        return tuple(requirements), tuple(subquestions)

    def _assess_coverage(self, objective, requirements, claims):
        completion = self.manager_chat.complete(
            system_prompt=(
                "Audit objective coverage without adding factual conclusions. Return exactly this "
                f"JSON object shape: {MANAGER_COVERAGE_SCHEMA} "
                "The root must contain only assessments. Each assessment must contain only "
                "coverage_id, status, claim_ids, and rationale. For every coverage_id, use status "
                "covered only when one or more "
                "supplied verified claim_ids directly address the quoted objective requirement; "
                "otherwise use missing and an empty claim_ids list."
            ),
            user_prompt=json.dumps(
                {
                    "objective": objective,
                    "coverage_requirements": [asdict(item) for item in requirements],
                    "verified_claims": [
                        {"claim_id": item.claim_id, "text": item.text} for item in claims
                    ],
                },
                ensure_ascii=False,
            ),
            max_output_tokens=1600,
            temperature=0,
            json_object=True,
            enable_thinking=False,
            producer_step_id="s1-manager-coverage",
        )
        payload = json.loads(completion.content)
        if not isinstance(payload, dict) or set(payload) != {"assessments"}:
            raise ValueError("coverage audit must contain only assessments")
        raw = payload["assessments"]
        if not isinstance(raw, list):
            raise ValueError("coverage assessments must be a list")
        known_coverage = {item.coverage_id for item in requirements}
        known_claims = {item.claim_id for item in claims}
        assessments = []
        for item in raw:
            if not isinstance(item, dict) or set(item) != {
                "coverage_id",
                "status",
                "claim_ids",
                "rationale",
            }:
                raise ValueError("coverage assessment has an invalid schema")
            coverage_id = str(item["coverage_id"])
            status = str(item["status"])
            claim_ids = tuple(str(value) for value in item["claim_ids"])
            rationale = str(item["rationale"]).strip()
            if coverage_id not in known_coverage or status not in {"covered", "missing"}:
                raise ValueError("coverage assessment references an unknown value")
            if not rationale or any(value not in known_claims for value in claim_ids):
                raise ValueError("coverage assessment references an unknown Claim")
            if (status == "covered") != bool(claim_ids):
                raise ValueError("covered requirements need Claim ids; missing requirements do not")
            assessments.append(CoverageAssessment(coverage_id, status, claim_ids, rationale))
        if {item.coverage_id for item in assessments} != known_coverage or len(assessments) != len(known_coverage):
            raise ValueError("coverage audit must assess every requirement exactly once")
        assessment_ref = self.store.put_json(
            {"assessments": [asdict(item) for item in assessments]},
            producer_step_id="s1-manager-coverage",
            schema_version="conflux-weave.objective-coverage-assessments.v1",
        )
        return completion, tuple(assessments), assessment_ref

    @staticmethod
    def _worker_objective(objective, subquestion, requirement_by_id):
        obligations = [
            requirement_by_id[item].objective_quote for item in subquestion.coverage_ids
        ]
        return (
            f"Subquestion: {subquestion.question}\n"
            f"Original objective: {objective}\n"
            "Assigned coverage obligations: " + " | ".join(obligations)
        )

    @staticmethod
    def _normalize_text(value: str) -> str:
        return " ".join(value.casefold().split())

    @staticmethod
    def _require_scope_preserved(objective: str, questions: tuple[str, ...]) -> None:
        objective_years = set(re.findall(r"\b(?:19|20)\d{2}\b", objective))
        introduced_years = set(re.findall(r"\b(?:19|20)\d{2}\b", " ".join(questions))) - objective_years
        if introduced_years:
            raise ValueError(
                "Manager introduced an unauthorized time constraint: "
                + ", ".join(sorted(introduced_years))
            )

    @staticmethod
    def _aggregate(subquestions, subruns):
        claims: list[Claim] = []
        evidence = []
        citations = []
        blocks = []
        highlights = []
        display_index = 1
        for sub_index, (question, run) in enumerate(zip(subquestions, subruns), 1):
            require_closed_citations(run.claims, run.evidence, run.citations)
            supported = {item.evidence_id for item in run.citations}
            claim_map = {item.claim_id: f"sq{sub_index}-{item.claim_id}" for item in run.claims}
            evidence_map = {item.evidence_id: f"sq{sub_index}-{item.evidence_id}" for item in run.evidence if item.evidence_id in supported}
            remapped_claims = tuple(
                replace(item, claim_id=claim_map[item.claim_id])
                for item in run.claims
            )
            claims.extend(remapped_claims)
            evidence.extend(
                replace(item, evidence_id=evidence_map[item.evidence_id])
                for item in run.evidence if item.evidence_id in supported
            )
            links_by_claim: dict[str, list[str]] = {}
            for item in run.citations:
                evidence_id = evidence_map[item.evidence_id]
                citations.append(
                    Citation(f"managed-citation-{display_index:04d}", claim_map[item.claim_id], evidence_id, display_index)
                )
                links_by_claim.setdefault(claim_map[item.claim_id], []).append(f"[证据 {display_index}](#evidence-{evidence_id})")
                display_index += 1
            if remapped_claims:
                statements = [
                    f"{' '.join(claim.text.splitlines())} {' '.join(links_by_claim[claim.claim_id])}"
                    for claim in remapped_claims
                ]
                highlights.append(f"- {statements[0]}")

                blocks.append(
                    AnswerBlock(
                        f"第 {sub_index} 章：{question}",
                        "\n\n".join(statements),
                        EvidenceSupportStatus.CITED,
                        tuple(item.claim_id for item in remapped_claims),
                    )
                )
            else:
                blocks.append(
                    AnswerBlock(
                        f"第 {sub_index} 章：{question}",
                        "在本次检索范围内，未找到足以支持本章结论的证据。",
                        EvidenceSupportStatus.UNSUPPORTED_CLAIM,
                    )
                )
        return tuple(claims), tuple(evidence), tuple(citations), tuple(blocks), tuple(highlights)
