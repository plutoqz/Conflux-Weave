"""Bounded real ResearchAgent -> Verifier -> one repair workflow for S1.4."""
from __future__ import annotations

import json
import hashlib
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal

from conflux_weave.core import BudgetLedger, DeliveryDisposition
from conflux_weave.evidence import (
    AnswerBlock, AssessmentVerdict, Citation, Claim, ClaimAssessment,
    EvidenceRef, EvidenceRelation, EvidenceSupportStatus, SourceTrustLevel,
    origin_lane, render_evidence_report, render_report_document,
    require_closed_citations,
    ReportBackground, ReportDocument, ReportParagraph, ReportSection,
)
from conflux_weave.harness import (
    AgentProfile, AgentResult, AgentResultStatus, AgentTask, ContextBundle,
    MessageEnvelope, MessageType, ToolResult, ToolResultStatus, contract_to_dict,
)
from conflux_weave.hybrid_retrieval import HybridRetrievalPipeline, HybridRetrievalRun
from conflux_weave.provider import OpenAICompatibleChatAdapter
from conflux_weave.report_writer import (
    EvidenceCard, WriterOutcome, build_deterministic_document, compose_report_document, distill_evidence_cards,
)
from conflux_weave.runtime import LocalArtifactStore
from conflux_weave.structured_output import safe_json_loads

RESEARCH_TOOL_ID = "hybrid_paper_retrieval"

# W1.5 frozen quality budgets for the single-Agent path.
EVIDENCE_LIMIT = 16
EVIDENCE_QUOTE_CHARS = 3600
MAX_CANDIDATE_CLAIMS = 12
MAX_SEARCH_QUERIES = 4
QUERY_PLAN_TOKENS = 800
REPORTED_RATE = re.compile(
    r"(?<![\d.])([+\-−]?\d+(?:\.\d+)?)\s*(%|％|percentage\s+points?\b|percent\b|个百分点)",
    re.IGNORECASE,
)

QUERY_PLANNER_SYSTEM_PROMPT = (
    "You plan keyword queries for a hybrid BM25 + dense academic paper retrieval "
    "system. Return exactly this JSON object shape: {\"queries\":[\"keyword phrase\"]}. "
    "Provide 1 to max_queries short keyword phrases (each under 200 characters) that "
    "cover the objective from distinct angles: core mechanism, comparisons, "
    "evaluation, representative systems. Prefer the field's dominant corpus language "
    "(English for academic corpora) unless the objective itself is in another "
    "language. No boolean operators, no facts, no answers to the objective."
)


@dataclass(frozen=True, slots=True)
class ResearchPlan:
    objective: str
    subquestions: tuple[str, ...]
    max_retrieval_rounds: int
    max_repair_rounds: int
    stop_condition: str


@dataclass(frozen=True, slots=True)
class CoverageReport:
    evidence_count: int
    candidate_claim_count: int
    accepted_claim_count: int
    rejected_claim_count: int
    repair_rounds: int
    stop_reason: str


@dataclass(frozen=True, slots=True)
class ResearchExecution:
    report_artifact_id: str
    manifest_artifact_id: str
    claims: tuple[Claim, ...]
    evidence: tuple[EvidenceRef, ...]
    citations: tuple[Citation, ...]
    assessments: tuple[ClaimAssessment, ...]
    coverage: CoverageReport
    disposition: DeliveryDisposition = DeliveryDisposition.COMPLETE
    limitations: tuple[str, ...] = ()
    unmet_criteria: tuple[str, ...] = ()


def _reported_rates(text: str) -> set[tuple[Decimal, str]]:
    return {
        (
            Decimal(value.replace("−", "-")),
            "points" if unit.startswith("percentage") or unit == "个百分点" else "percent",
        )
        for value, unit in REPORTED_RATE.findall(text.casefold())
    }


def _parse_verifier_assessments(
    content: str,
    claims: tuple[Claim, ...],
    evidence: tuple[EvidenceRef, ...],
    response_artifact_id: str,
    store: LocalArtifactStore,
    producer_step_id: str,
):
    payload = safe_json_loads(content)
    if not isinstance(payload, dict) or set(payload) != {"assessments"}:
        raise ValueError("Verifier output must contain only assessments")
    raw_assessments = payload["assessments"]
    if not isinstance(raw_assessments, list):
        raise ValueError("Verifier assessments must be a list")

    known_claims = {item.claim_id: item for item in claims}
    known_evidence = {item.evidence_id: item for item in evidence}
    assessments = []
    normalization_warnings = []
    required_fields = {
        "claim_id",
        "evidence_ids",
        "relation",
        "verdict",
        "rationale",
    }
    for item in raw_assessments:
        if not isinstance(item, dict) or set(item) != required_fields:
            raise ValueError("Verifier assessment has an invalid schema")
        claim_id = item["claim_id"]
        if claim_id not in known_claims:
            raise ValueError("Verifier returned an unknown Claim ID")
        relation = EvidenceRelation(item["relation"])
        verdict = AssessmentVerdict(item["verdict"])
        accepted = verdict is AssessmentVerdict.ACCEPTED and relation is EvidenceRelation.SUPPORTS
        raw_evidence_ids = item["evidence_ids"]
        if not isinstance(raw_evidence_ids, list) or any(not isinstance(value, str) for value in raw_evidence_ids):
            raise ValueError("Verifier Evidence IDs must be a list of strings")
        evidence_ids = tuple(
            dict.fromkeys(
                value for value in raw_evidence_ids if value in known_evidence
            )
        )
        if not evidence_ids and accepted:
            raise ValueError("Verifier assessment has no known Evidence ID")
        unknown_evidence_ids = tuple(
            dict.fromkeys(
                value for value in raw_evidence_ids if value not in known_evidence
            )
        )
        if unknown_evidence_ids:
            normalization_warnings.append(
                {
                    "claim_id": claim_id,
                    "ignored_unknown_evidence_ids": list(unknown_evidence_ids),
                }
            )
        rationale = item["rationale"]
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError("Verifier assessment must include a rationale")
        if accepted:
            cited_rates = set().union(*(_reported_rates(known_evidence[key].quote) for key in evidence_ids))
            if _reported_rates(known_claims[claim_id].text) - cited_rates:
                verdict = AssessmentVerdict.UNCERTAIN
                relation = EvidenceRelation.INSUFFICIENT
                rationale = "A reported percentage or percentage-point value could not be verified in the cited excerpts."
        assessments.append(
            ClaimAssessment(
                claim_id,
                evidence_ids,
                relation,
                verdict,
                rationale.strip(),
                response_artifact_id,
            )
        )
    assessed_claims = [item.claim_id for item in assessments]
    if len(assessed_claims) != len(known_claims) or set(assessed_claims) != set(known_claims):
        raise ValueError("Verifier must assess every Claim exactly once")
    assessment_ref = store.put_json(
        {
            "assessments": [asdict(item) for item in assessments],
            "normalization_warnings": normalization_warnings,
        },
        producer_step_id=producer_step_id,
        schema_version="conflux-weave.claim-assessments.v1",
    )
    return tuple(assessments), assessment_ref


def _reconstruct_report_document(d: dict) -> ReportDocument:
    summary = ReportParagraph(
        text=d["summary"]["text"],
        claim_ids=tuple(d["summary"]["claim_ids"]),
        unverified=d["summary"].get("unverified", False),
        web_source_ids=tuple(d["summary"].get("web_source_ids", ())),
    )
    sections = tuple(
        ReportSection(
            heading=sec["heading"],
            paragraphs=tuple(
                ReportParagraph(
                    text=p["text"],
                    claim_ids=tuple(p["claim_ids"]),
                    unverified=p.get("unverified", False),
                    web_source_ids=tuple(p.get("web_source_ids", ())),
                )
                for p in sec.get("paragraphs", ())
            ),
        )
        for sec in d.get("sections", ())
    )
    background = tuple(
        ReportBackground(
            heading=bg.get("heading", ""),
            text=bg.get("text", ""),
        )
        for bg in d.get("background", ())
    )
    return ReportDocument(
        objective=d["objective"],
        summary=summary,
        sections=sections,
        open_questions=tuple(d.get("open_questions", ())),
        background=background,
        unreferenced_claim_ids=tuple(d.get("unreferenced_claim_ids", ())),
        warnings=tuple(d.get("warnings", ())),
    )


def _reconstruct_evidence_cards(d: dict) -> tuple[EvidenceCard, ...]:
    cards = []
    for item in d.get("cards", ()):
        terms = []
        for t in item.get("terms", ()):
            if isinstance(t, dict):
                terms.append((t.get("en", ""), t.get("zh", "")))
            elif isinstance(t, (list, tuple)) and len(t) == 2:
                terms.append((str(t[0]), str(t[1])))
        cards.append(
            EvidenceCard(
                evidence_id=item["evidence_id"],
                zh_summary=item["zh_summary"],
                zh_key_points=tuple(item["zh_key_points"]),
                terms=tuple(terms),
                scope_limits=item["scope_limits"],
                claim_ids=tuple(item.get("claim_ids", ())),
            )
        )
    return tuple(cards)


class VerifiedResearchWorkflow:
    def __init__(self, store: LocalArtifactStore, retrieval: Any, chat: OpenAICompatibleChatAdapter, *, corpus_scope: str = "configured paper corpus") -> None:
        if not corpus_scope.strip():
            raise ValueError("corpus_scope must not be empty")
        self.store, self.retrieval, self.chat = store, retrieval, chat
        self.corpus_scope = corpus_scope.strip()
        self.research_profile = AgentProfile("research_agent", "v1", "Evidence-bound paper ResearchAgent", ("verified_paper_research",), (RESEARCH_TOOL_ID,), BudgetLedger(180, 30000, 5000, "provider-price-not-frozen", 3, 1, 1))
        self.verifier_profile = AgentProfile("verifier", "v1", "Independent Claim/Evidence verifier", ("verify_research_claims",), (), BudgetLedger(120, 30000, 4000, "provider-price-not-frozen", 2, 0, 1))

    def execute(
        self,
        objective: str,
        *,
        enable_writer: bool = True,
        max_queries: int = 1,
        document_ids: tuple[str, ...] | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        attempt: int = 1,
        repository: Any = None,
    ) -> ResearchExecution:
        if not objective.strip():
            raise ValueError("objective must not be empty")
        if not 1 <= max_queries <= MAX_SEARCH_QUERIES:
            raise ValueError(f"max_queries must be between 1 and {MAX_SEARCH_QUERIES}")

        doc_key = ",".join(sorted(document_ids or ()))

        # ---------------- Phase 1: plan ----------------
        plan_input_digest = hashlib.sha256(
            f"plan:{objective.strip()}:{max_queries}:{doc_key}".encode()
        ).hexdigest()
        plan_chk = (
            repository.reuse_step_checkpoint(run_id, "plan", plan_input_digest)
            if (repository and run_id)
            else None
        )
        if plan_chk is not None:
            plan_chk_data = json.loads(self.store.read_bytes(plan_chk["output_artifact_id"]))
            plan_artifact_id = plan_chk_data["plan_artifact_id"]
            queries = tuple(plan_chk_data["queries"])
            query_refs = list(plan_chk_data.get("query_refs", []))
            query_warning = plan_chk_data.get("query_warning")
        else:
            plan = ResearchPlan(
                objective.strip(),
                (objective.strip(),),
                max_queries,
                1,
                "all delivered claims accepted by Verifier",
            )
            plan_ref = self.store.put_json(
                asdict(plan),
                producer_step_id="s1-research-plan",
                schema_version="conflux-weave.research-plan.v1",
            )
            plan_artifact_id = plan_ref.artifact_id
            queries, query_refs, query_warning = self._plan_queries(
                objective, max_queries=max_queries
            )
            plan_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-plan-checkpoint.v1",
                    "plan_artifact_id": plan_artifact_id,
                    "queries": list(queries),
                    "query_refs": list(query_refs),
                    "query_warning": query_warning,
                },
                producer_step_id="s1-research-plan",
                schema_version="conflux-weave.research-plan-checkpoint.v1",
            )
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="plan",
                    input_digest=plan_input_digest,
                    output_artifact_id=plan_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        # ---------------- Phase 2: retrieve ----------------
        retrieve_input_digest = hashlib.sha256(
            f"retrieve:{','.join(queries)}:{doc_key}".encode()
        ).hexdigest()
        retrieve_chk = (
            repository.reuse_step_checkpoint(run_id, "retrieve", retrieve_input_digest)
            if (repository and run_id)
            else None
        )
        if retrieve_chk is not None:
            retrieve_checkpoint_id = retrieve_chk["output_artifact_id"]
            retrieve_chk_data = json.loads(
                self.store.read_bytes(retrieve_checkpoint_id)
            )
            retrieval_artifact_id = retrieve_chk_data["retrieval_artifact_id"]
            evidence = tuple(
                EvidenceRef(**item) for item in retrieve_chk_data["evidence"]
            )
        else:
            runs = tuple(
                (
                    self.retrieval.search(query, document_ids=document_ids)
                    if document_ids
                    else self.retrieval.search(query)
                )
                for query in queries
            )
            merged_hits = self._merge_hits(runs)
            evidence = self._evidence(merged_hits)
            retrieval_ref = self.store.put_json(
                self._retrieval_payload(queries, runs, merged_hits),
                producer_step_id="s1-research-retrieval",
                schema_version="conflux-weave.retrieval-tool-result.v2",
            )
            retrieval_artifact_id = retrieval_ref.artifact_id
            retrieve_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-retrieve-checkpoint.v1",
                    "retrieval_artifact_id": retrieval_artifact_id,
                    "evidence": [asdict(item) for item in evidence],
                },
                producer_step_id="s1-research-retrieval",
                schema_version="conflux-weave.research-retrieve-checkpoint.v1",
            )
            retrieve_checkpoint_id = retrieve_chk_artifact.artifact_id
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="retrieve",
                    input_digest=retrieve_input_digest,
                    output_artifact_id=retrieve_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        retrieval_ref_obj = type("_Ref", (), {"artifact_id": retrieval_artifact_id})()

        # ---------------- Phase 3: claim ----------------
        claim_input_digest = hashlib.sha256(
            f"claim:{objective.strip()}:{retrieve_checkpoint_id}".encode()
        ).hexdigest()
        claim_chk = (
            repository.reuse_step_checkpoint(run_id, "claim", claim_input_digest)
            if (repository and run_id)
            else None
        )
        if claim_chk is not None:
            claim_checkpoint_id = claim_chk["output_artifact_id"]
            claim_chk_data = json.loads(
                self.store.read_bytes(claim_checkpoint_id)
            )
            claims = tuple(Claim(**item) for item in claim_chk_data["claims"])
            research_refs = list(claim_chk_data.get("research_refs", []))
        else:
            claims, research_refs = self._draft(objective, evidence, repair=False)
            claim_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-claim-checkpoint.v1",
                    "claims": [asdict(item) for item in claims],
                    "research_refs": list(research_refs),
                },
                producer_step_id="s1-research-draft",
                schema_version="conflux-weave.research-claim-checkpoint.v1",
            )
            claim_checkpoint_id = claim_chk_artifact.artifact_id
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="claim",
                    input_digest=claim_input_digest,
                    output_artifact_id=claim_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        if not claims:
            return self._no_answer(
                objective,
                plan_artifact_id,
                retrieval_ref_obj,
                evidence,
                research_refs,
                candidate_claim_count=0,
                repair_rounds=0,
            )

        # ---------------- Phase 4: verify ----------------
        # Claim and Evidence numbering restarts for every subquestion.
        verify_input_digest = hashlib.sha256(
            f"verify:{claim_checkpoint_id}:{retrieve_checkpoint_id}".encode()
        ).hexdigest()
        verify_chk = (
            repository.reuse_step_checkpoint(run_id, "verify", verify_input_digest)
            if (repository and run_id)
            else None
        )
        if verify_chk is not None:
            verify_checkpoint_id = verify_chk["output_artifact_id"]
            verify_chk_data = json.loads(
                self.store.read_bytes(verify_checkpoint_id)
            )
            claims = tuple(Claim(**item) for item in verify_chk_data["claims"])
            assessments = tuple(
                ClaimAssessment(
                    item["claim_id"],
                    tuple(item["evidence_ids"]),
                    EvidenceRelation(item["relation"]),
                    AssessmentVerdict(item["verdict"]),
                    item["rationale"],
                    item.get("evaluator_ref") or item.get("response_artifact_id", ""),
                )
                for item in verify_chk_data["assessments"]
            )
            research_refs = list(verify_chk_data.get("research_refs", research_refs))
            verify_refs = list(verify_chk_data.get("verify_refs", []))
            repair_rounds = int(verify_chk_data.get("repair_rounds", 0))
        else:
            assessments, verify_refs = self._verify(claims, evidence, round_number=0)
            repair_rounds = 0
            if any(item.verdict is not AssessmentVerdict.ACCEPTED for item in assessments):
                repair_rounds = 1
                claims, repair_refs = self._draft(
                    objective, evidence, repair=True, prior_claims=claims, assessments=assessments
                )
                assessments, second_verify_refs = self._verify(
                    claims, evidence, round_number=1
                )
                research_refs += repair_refs
                verify_refs += second_verify_refs

            verify_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-verify-checkpoint.v1",
                    "claims": [asdict(item) for item in claims],
                    "assessments": [
                        {
                            "claim_id": item.claim_id,
                            "evidence_ids": list(item.evidence_ids),
                            "relation": item.relation.value,
                            "verdict": item.verdict.value,
                            "rationale": item.rationale,
                            "evaluator_ref": item.evaluator_ref,
                        }
                        for item in assessments
                    ],
                    "research_refs": list(research_refs),
                    "verify_refs": list(verify_refs),
                    "repair_rounds": repair_rounds,
                },
                producer_step_id="s1-research-verify",
                schema_version="conflux-weave.research-verify-checkpoint.v1",
            )
            verify_checkpoint_id = verify_chk_artifact.artifact_id
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="verify",
                    input_digest=verify_input_digest,
                    output_artifact_id=verify_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        accepted_ids = {
            item.claim_id
            for item in assessments
            if item.verdict is AssessmentVerdict.ACCEPTED
            and item.relation is EvidenceRelation.SUPPORTS
        }
        accepted_claims = tuple(claim for claim in claims if claim.claim_id in accepted_ids)
        accepted_assessments = tuple(item for item in assessments if item.claim_id in accepted_ids)
        if not accepted_claims:
            return self._no_answer(
                objective,
                plan_artifact_id,
                retrieval_ref_obj,
                evidence,
                research_refs + verify_refs,
                candidate_claim_count=len(claims),
                repair_rounds=repair_rounds,
            )

        allowed_evidence = {
            evidence_id for item in accepted_assessments for evidence_id in item.evidence_ids
        }
        accepted_evidence = tuple(
            item for item in evidence if item.evidence_id in allowed_evidence
        )
        citations = tuple(
            Citation(f"citation-{index:04d}", claim.claim_id, evidence_id, index)
            for index, (claim, evidence_id) in enumerate(
                (
                    (claim, evidence_id)
                    for claim in accepted_claims
                    for evidence_id in next(
                        item.evidence_ids
                        for item in accepted_assessments
                        if item.claim_id == claim.claim_id
                    )
                ),
                1,
            )
        )
        require_closed_citations(accepted_claims, accepted_evidence, citations)

        # ---------------- Phase 5: synthesize ----------------
        synth_input_digest = hashlib.sha256(
            f"synthesize:{verify_checkpoint_id}:{retrieve_checkpoint_id}:{enable_writer}".encode()
        ).hexdigest()
        synth_chk = (
            repository.reuse_step_checkpoint(run_id, "synthesize", synth_input_digest)
            if (repository and run_id)
            else None
        )
        if synth_chk is not None:
            synth_chk_data = json.loads(
                self.store.read_bytes(synth_chk["output_artifact_id"])
            )
            distill_status = synth_chk_data.get("distill_status", "skipped")
            cards_artifact_id = synth_chk_data.get("cards_artifact_id")
            from conflux_weave.report_writer import DistillOutcome
            if distill_status == "ok" and cards_artifact_id:
                cards_data = json.loads(self.store.read_bytes(cards_artifact_id))
                cards = _reconstruct_evidence_cards(cards_data)
                distill = DistillOutcome(
                    cards=cards,
                    status="ok",
                    reason=None,
                    cards_artifact_id=cards_artifact_id,
                    request_artifact_id=synth_chk_data.get("request_artifact_id"),
                    response_artifact_id=synth_chk_data.get("response_artifact_id"),
                )
            else:
                distill = DistillOutcome(
                    cards=(),
                    status=distill_status,
                    reason=synth_chk_data.get("distill_reason"),
                    cards_artifact_id=None,
                    request_artifact_id=synth_chk_data.get("request_artifact_id"),
                    response_artifact_id=synth_chk_data.get("response_artifact_id"),
                ) if enable_writer else None
        else:
            distill = (
                distill_evidence_cards(
                    self.store, self.chat, accepted_claims, accepted_evidence, citations
                )
                if enable_writer
                else None
            )
            synth_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-synthesize-checkpoint.v1",
                    "distill_status": distill.status if distill is not None else "skipped",
                    "cards_artifact_id": distill.cards_artifact_id if (distill is not None and distill.status == "ok") else None,
                    "distill_reason": distill.reason if distill is not None else None,
                    "request_artifact_id": distill.request_artifact_id if distill is not None else None,
                    "response_artifact_id": distill.response_artifact_id if distill is not None else None,
                },
                producer_step_id="s1-research-synthesize",
                schema_version="conflux-weave.research-synthesize-checkpoint.v1",
            )
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="synthesize",
                    input_digest=synth_input_digest,
                    output_artifact_id=synth_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        # ---------------- Phase 6: write ----------------
        cards_key = (
            distill.cards_artifact_id
            if (distill is not None and distill.status == "ok" and distill.cards_artifact_id)
            else ""
        )
        write_input_digest = hashlib.sha256(
            f"write:{objective.strip()}:{synth_input_digest}:{cards_key}".encode()
        ).hexdigest()
        write_chk = (
            repository.reuse_step_checkpoint(run_id, "write", write_input_digest)
            if (repository and run_id)
            else None
        )
        if write_chk is not None:
            write_chk_data = json.loads(
                self.store.read_bytes(write_chk["output_artifact_id"])
            )
            writer_status = write_chk_data.get("writer_status", "deterministic")
            writer_doc_id = write_chk_data.get("document_artifact_id")
            from conflux_weave.report_writer import WriterOutcome
            if writer_doc_id:
                doc_data = json.loads(self.store.read_bytes(writer_doc_id))
                doc = _reconstruct_report_document(doc_data)
                writer = WriterOutcome(
                    document=doc,
                    status=writer_status,
                    reason=write_chk_data.get("writer_reason"),
                    warnings=tuple(write_chk_data.get("writer_warnings", ())),
                    document_artifact_id=writer_doc_id,
                    audit_artifact_id=write_chk_data.get("audit_artifact_id"),
                    writer_request_artifact_id=write_chk_data.get("writer_request_artifact_id"),
                    writer_response_artifact_id=write_chk_data.get("writer_response_artifact_id"),
                    audit_request_artifact_id=write_chk_data.get("audit_request_artifact_id"),
                    audit_response_artifact_id=write_chk_data.get("audit_response_artifact_id"),
                )
            else:
                writer = WriterOutcome(
                    document=None,
                    status=writer_status,
                    reason=write_chk_data.get("writer_reason"),
                    document_artifact_id=None,
                ) if enable_writer else None
        else:
            writer: WriterOutcome | None = (
                compose_report_document(
                    self.store,
                    self.chat,
                    objective,
                    accepted_claims,
                    accepted_evidence,
                    citations,
                    cards=distill.cards if distill is not None and distill.status == "ok" else (),
                )
                if enable_writer
                else None
            )
            write_chk_artifact = self.store.put_json(
                {
                    "schema_version": "conflux-weave.research-write-checkpoint.v1",
                    "writer_status": writer.status if writer is not None else "deterministic",
                    "writer_reason": writer.reason if writer is not None else None,
                    "document_artifact_id": writer.document_artifact_id if writer is not None else None,
                    "audit_artifact_id": writer.audit_artifact_id if writer is not None else None,
                    "writer_request_artifact_id": writer.writer_request_artifact_id if writer is not None else None,
                    "writer_response_artifact_id": writer.writer_response_artifact_id if writer is not None else None,
                    "audit_request_artifact_id": writer.audit_request_artifact_id if writer is not None else None,
                    "audit_response_artifact_id": writer.audit_response_artifact_id if writer is not None else None,
                    "writer_warnings": list(writer.warnings) if writer is not None else [],
                },
                producer_step_id="s1-research-write",
                schema_version="conflux-weave.research-write-checkpoint.v1",
            )
            if repository and run_id and step_id:
                repository.record_step_checkpoint(
                    run_id,
                    step_id,
                    chain_phase="write",
                    input_digest=write_input_digest,
                    output_artifact_id=write_chk_artifact.artifact_id,
                    attempt=attempt,
                    started_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    finished_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    resumable=True,
                )

        limitations = self._limitations()
        # 禁止降级（W2a.2）：模型报告或确定性组装，交付永远是完整 v2 报告。
        if writer is not None and writer.status == "fallback":
            limitations += ("报告正文为确定性组装的已验证 Claim 原文（模型写作未通过校验轮次），已完整覆盖全部核验结论。",)
        document = writer.document if writer is not None and writer.document is not None else build_deterministic_document(objective, accepted_claims)
        report = render_report_document(title=objective, document=document, claims=accepted_claims, evidence=accepted_evidence, citations=citations, evidence_trust={item.evidence_id: SourceTrustLevel.GENERAL_SOURCE for item in accepted_evidence}, limitations=limitations)
        report_ref = self.store.put_bytes(report.encode("utf-8"), media_type="text/markdown; charset=utf-8", producer_step_id="s1-research-deliver", schema_version="conflux-weave.verified-research-report.v2")
        coverage = CoverageReport(len(accepted_evidence), len(claims), len(accepted_claims), len(claims) - len(accepted_claims), repair_rounds, "verified_delivery" if accepted_claims else "no_supported_claim")
        harness_refs = self._harness_trace(objective, plan_artifact_id, retrieval_ref_obj, report_ref, accepted_evidence, coverage)
        writer_status = writer.status if writer is not None else "deterministic"
        manifest = {"schema_version": "conflux-weave.verified-research-manifest.v1", "objective": objective, "corpus_scope": self.corpus_scope, "document_ids": list(document_ids or ()), "disposition": DeliveryDisposition.COMPLETE.value, "profiles": {"research": asdict(self.research_profile), "verifier": asdict(self.verifier_profile)}, "plan_artifact": plan_artifact_id, "retrieval_artifact": retrieval_artifact_id, "model_artifacts": query_refs + research_refs + verify_refs, "harness_artifacts": harness_refs, "report_artifact": report_ref.artifact_id, "coverage": asdict(coverage), "citation_closure": 1.0, "repair_rounds": repair_rounds, "character_count": len(report), "word_count": len(re.findall(r"[\u4e00-\u9fff]|[a-zA-Z0-9_-]+", report)), "search_queries": list(queries), "query_planning_warning": query_warning, "limitations": list(limitations), "report_contract": "v2", "writer_status": writer_status, "writer_degrade_reason": writer.reason if writer is not None else None, "writer_document_artifact": writer.document_artifact_id if writer is not None else None, "writer_audit_artifact": writer.audit_artifact_id if writer_status == "ok" else None, "writer_request_artifact": writer.writer_request_artifact_id if writer is not None else None, "writer_response_artifact": writer.writer_response_artifact_id if writer is not None else None, "writer_audit_request_artifact": writer.audit_request_artifact_id if writer is not None else None, "writer_audit_response_artifact": writer.audit_response_artifact_id if writer is not None else None, "writer_warnings": list(writer.warnings) if writer is not None else [], "unreferenced_claim_ids": list(writer.document.unreferenced_claim_ids) if (writer is not None and writer.document is not None) else [], "distill_status": distill.status if distill is not None else "skipped", "distill_artifact": distill.cards_artifact_id if (distill is not None and distill.status == "ok") else None, "distill_request_artifact": distill.request_artifact_id if distill is not None else None, "distill_response_artifact": distill.response_artifact_id if distill is not None else None, "distill_degrade_reason": distill.reason if distill is not None and distill.status == "failed" else None}
        manifest_ref = self.store.put_json(manifest, producer_step_id="s1-research-deliver", schema_version=manifest["schema_version"])
        return ResearchExecution(report_ref.artifact_id, manifest_ref.artifact_id, accepted_claims, accepted_evidence, citations, assessments, coverage, DeliveryDisposition.COMPLETE, limitations)


    def _no_answer(self, objective, plan_ref, retrieval_ref, retrieved_evidence, model_refs, *, candidate_claim_count, repair_rounds):
        limitations = self._limitations() + (
            "No evidence-supported Claim was found in the retrieved chunks for this objective.",
        )
        coverage = CoverageReport(len(retrieved_evidence), candidate_claim_count, 0, candidate_claim_count, repair_rounds, "no_supported_claim")
        report = render_evidence_report(
            title="Verified paper research",
            intro_lines=(
                f"> Objective: {objective}",
                f"> Plan Artifact: `{plan_ref}`",
                f"> Retrieval Artifact: `{retrieval_ref.artifact_id}`",
            ),
            blocks=(
                AnswerBlock(
                    "No evidence-supported answer",
                    "The configured corpus did not yield a Claim that could be supported by the retrieved page-level chunks.",
                    EvidenceSupportStatus.UNSUPPORTED_CLAIM,
                ),
            ),
            claims=(),
            evidence=(),
            citations=(),
            evidence_trust={},
            limitations=limitations,
        )
        report_ref = self.store.put_bytes(report.encode("utf-8"), media_type="text/markdown; charset=utf-8", producer_step_id="s1-research-deliver", schema_version="conflux-weave.verified-research-report.v1")
        harness_refs = self._harness_no_answer_trace(objective, plan_ref, retrieval_ref, report_ref, coverage)
        manifest = {
            "schema_version": "conflux-weave.verified-research-manifest.v1",
            "objective": objective,
            "corpus_scope": self.corpus_scope,
            "disposition": DeliveryDisposition.NO_ANSWER.value,
            "profiles": {"research": asdict(self.research_profile), "verifier": asdict(self.verifier_profile)},
            "plan_artifact": plan_ref,
            "retrieval_artifact": retrieval_ref.artifact_id,
            "model_artifacts": model_refs,
            "harness_artifacts": harness_refs,
            "report_artifact": report_ref.artifact_id,
            "coverage": asdict(coverage),
            "citation_closure": 1.0,
            "repair_rounds": repair_rounds,
            "limitations": list(limitations),
        }
        manifest_ref = self.store.put_json(manifest, producer_step_id="s1-research-deliver", schema_version=manifest["schema_version"])
        return ResearchExecution(report_ref.artifact_id, manifest_ref.artifact_id, (), (), (), (), coverage, DeliveryDisposition.NO_ANSWER, limitations)

    def _limitations(self) -> tuple[str, ...]:
        return (
            f"Evidence is limited to retrieved page-level PDF chunks from: {self.corpus_scope}.",
            "AcademyHunter metadata is not used as Claim evidence.",
        )

    def _plan_queries(self, objective: str, *, max_queries: int):
        clean_objective = objective
        if "Subquestion:" in objective:
            for line in objective.splitlines():
                if line.strip().startswith("Subquestion:"):
                    extracted = line.replace("Subquestion:", "").strip()
                    if extracted:
                        clean_objective = extracted
                    break
        queries, refs, warning = (clean_objective,), [], None
        if max_queries <= 1:
            return queries, refs, warning
        try:
            completion = self.chat.complete(
                system_prompt=QUERY_PLANNER_SYSTEM_PROMPT,
                user_prompt=json.dumps({"objective": clean_objective, "max_queries": max_queries}, ensure_ascii=False),
                max_output_tokens=QUERY_PLAN_TOKENS,
                temperature=0,
                json_object=True,
                enable_thinking=False,
                producer_step_id="s1-research-plan-queries",
            )
            payload = safe_json_loads(completion.content)
            if not isinstance(payload, dict) or set(payload) != {"queries"} or not isinstance(payload["queries"], list):
                raise ValueError("query planner must return {queries: [...] }")
            planned = []
            for item in payload["queries"]:
                if not isinstance(item, str) or not item.strip() or len(item.strip()) > 200:
                    raise ValueError("planned queries must be bounded non-empty strings")
                planned.append(item.strip())
            merged = [objective]
            for item in planned:
                if len(merged) >= max_queries:
                    break
                if all(item.casefold() != existing.casefold() for existing in merged):
                    merged.append(item)
            queries, refs = tuple(merged), [completion.request_artifact.artifact_id, completion.response_artifact.artifact_id]
        except Exception as exc:  # 检索规划是免费前置，失败回退单查询，不影响交付底线
            warning = f"query planning failed; fell back to the objective-only query: {exc}"
        return queries, refs, warning

    @staticmethod
    def _merge_hits(runs: tuple[Any, ...]):
        merged: dict[str, object] = {}
        for run in runs:
            if hasattr(run, "fused_hits"):
                for hit in run.fused_hits:
                    existing = merged.get(hit.hit_id)
                    if existing is None or hit.score > getattr(existing, "score", 0.0):
                        merged[hit.hit_id] = hit
            else:
                for hit in run.final.hits:
                    existing = merged.get(hit.document_id)
                    if existing is None or hit.score > getattr(existing, "score", 0.0):
                        merged[hit.document_id] = hit
        return tuple(sorted(merged.values(), key=lambda hit: getattr(hit, "score", 0.0), reverse=True))

    def _evidence(self, merged_hits) -> tuple[EvidenceRef, ...]:
        evidence = []
        for index, hit in enumerate(merged_hits[:EVIDENCE_LIMIT], 1):
            if getattr(hit, "modality", "text") == "image":
                evidence.append(
                    EvidenceRef(
                        f"evidence-{index:04d}",
                        hit.source_snapshot_id or "",
                        hit.locator or {},
                        hit.text or "",
                        "multimodal-image-retrieval-v1",
                        modality="image",
                        asset_id=hit.asset_id,
                        artifact_ref=hit.artifact_ref,
                    )
                )
            else:
                doc_id = getattr(hit, "document_id", None) or getattr(hit, "hit_id", "")
                document = self.retrieval.document_by_id.get(doc_id)
                text = document.text[:EVIDENCE_QUOTE_CHARS] if document else (getattr(hit, "text", "") or "")[:EVIDENCE_QUOTE_CHARS]
                evidence.append(
                    EvidenceRef(
                        f"evidence-{index:04d}",
                        hit.source_snapshot_id or "",
                        {**(hit.locator or {}), **({"segment_id": doc_id} if doc_id else {})},
                        text,
                        "hybrid-lancedb-rerank-page-chunk-v2",
                        modality="text",
                    )
                )
        return tuple(evidence)

    def _draft(self, objective: str, evidence: tuple[EvidenceRef, ...], *, repair: bool, prior_claims=(), assessments=(), fix_note=None):
        context = {
            "objective": objective,
            "evidence": [
                {
                    "evidence_id": item.evidence_id,
                    "origin": origin_lane(item),
                    "quote": item.quote,
                    "modality": item.modality,
                    **({"asset_id": item.asset_id} if item.asset_id else {}),
                }
                for item in evidence
            ],
        }
        if repair: context.update({"prior_claims": [asdict(item) for item in prior_claims], "assessments": [asdict(item) for item in assessments]})
        system_prompt = (
            "Return JSON {claims:[{text,evidence_ids}]}. Every claim must be directly "
            "entailed by cited evidence. Do not use model knowledge. Extract every "
            "distinct supportable finding, mechanism, comparison, and example. When "
            "the evidence spans web and local origins, include directly supportable "
            "findings from both origins instead of spending all claim slots on one. "
            "Keep at most 10 claims."
            if not repair
            else "Repair the claims once. Return JSON {claims:[{text,evidence_ids}]}; remove or narrow every rejected/uncertain claim using only supplied evidence."
        )
        system_prompt += (
            " Preserve the level at which an operation or effect was observed: choosing elements inside a group is"
            " not the same as choosing which groups to keep. Separate proposed mechanisms from measured effects."
            " For a measured result, identify the tested configuration and reference condition whenever they"
            " materially change the result. Distinguish the fraction that remains from the fraction removed."
        )
        if fix_note:
            # 一次 schema 修复重试（W3.2.1，深度研究专用）：起草输出契约违规时带上
            # 具体违规反馈再试一次，两次都失败由调用方落入未核验交付。
            system_prompt += (
                f" Your previous output violated the contract: {fix_note}. "
                "Return ONLY the exact JSON object {claims:[{text,evidence_ids}]}; "
                "every evidence_id must be copied verbatim from the supplied evidence list; "
                "keep at most 10 claims."
            )
        completion = self.chat.complete(system_prompt=system_prompt, user_prompt=json.dumps(context, ensure_ascii=False), max_output_tokens=4096, temperature=0, json_object=True, enable_thinking=False, producer_step_id="s1-research-repair" if repair else "s1-research-draft")
        payload = safe_json_loads(completion.content); allowed = {item.evidence_id for item in evidence}; claims=[]
        raw_claims = payload.get("claims", [])
        if not isinstance(raw_claims, list) or len(raw_claims) > MAX_CANDIDATE_CLAIMS:
            raise ValueError(f"ResearchAgent must return at most {MAX_CANDIDATE_CLAIMS} claims")
        for index, item in enumerate(raw_claims, 1):
            ids=item.get("evidence_ids"); text=item.get("text")
            if not isinstance(text,str) or not text.strip() or not isinstance(ids,list) or not ids or any(value not in allowed for value in ids): raise ValueError("ResearchAgent returned invalid Claim/Evidence mapping")
            claims.append(Claim(f"claim-{index:04d}", text.strip(), "research_finding", "primary", "s1-research-repair" if repair else "s1-research-draft"))
        mapping_ref=self.store.put_json({"claims":[{"claim_id":claim.claim_id,"evidence_ids":payload["claims"][i]["evidence_ids"]} for i,claim in enumerate(claims)]},producer_step_id="s1-research-repair" if repair else "s1-research-draft",schema_version="conflux-weave.claim-evidence-map.v1")
        return tuple(claims), [completion.request_artifact.artifact_id, completion.response_artifact.artifact_id, mapping_ref.artifact_id]

    def _verify(self, claims: tuple[Claim, ...], evidence: tuple[EvidenceRef, ...], *, round_number: int):
        prompt={"claims":[asdict(item) for item in claims],"evidence":[asdict(item) for item in evidence],"instruction":"Return assessments for every claim with claim_id,evidence_ids,relation supports|contradicts|context|insufficient,verdict accepted|rejected|uncertain,rationale."}
        def call(step_id: str, extra: str = ""):
            return self.chat.complete(
                system_prompt=(
                    "Verify the claims against the quoted passages. Inspect the subject, action, unit of operation,"
                    " setting, comparison and outcome of each claim separately. Evidence for an effect within a group"
                    " does not support an effect on which groups are selected. Reject a claim that changes the"
                    " granularity, direction, denominator or tested setting, even when the same terms or numbers appear."
                    " Shared topic and plausible inference are not direct support. Include only the evidence IDs"
                    " whose excerpts directly support the statement. In the rationale cite the shortest decisive"
                    " phrase from the evidence or identify the specific element that lacks support. Check for"
                    " conflicting excerpts and accept disagreement only when attributed to the corresponding sources."
                    " If an unsupported claim has no relevant passage, return an empty evidence_ids array;"
                    " an accepted claim must include at least one supporting Evidence ID."
                    " Return JSON {assessments:[...]}. Every evidence_id must match an ID in the input." + extra
                ),
                user_prompt=json.dumps(prompt,ensure_ascii=False), max_output_tokens=4096, temperature=0,
                json_object=True, enable_thinking=False, producer_step_id=step_id,
            )
        def parse(completion, step_id: str):
            return _parse_verifier_assessments(
                completion.content,
                claims,
                evidence,
                completion.response_artifact.artifact_id,
                self.store,
                step_id,
            )
        completion = call(f"s1-verifier-{round_number}")
        try:
            assessments, assessment_ref = parse(completion, f"s1-verifier-{round_number}")
        except ValueError as schema_error:
            # 一次 schema 修复重试（W2a.2）：Claim 预算扩到 10 后验证器输出变长，
            # 首轮实测出现 invalid schema / unknown Claim ID；只规范化格式，fail-closed 不变。
            valid_ids = ", ".join(claim.claim_id for claim in claims)
            completion = call(
                f"s1-verifier-{round_number}-repair",
                f" Your previous output violated the schema: {schema_error}. Return ONLY the exact JSON object. "
                f"Assess every claim exactly once; the ONLY Claim IDs that exist are: {valid_ids}. "
                "Every evidence_id must be copied verbatim from the supplied evidence list.",
            )
            assessments, assessment_ref = parse(completion, f"s1-verifier-{round_number}-repair")
        return tuple(assessments), [completion.request_artifact.artifact_id,completion.response_artifact.artifact_id,assessment_ref.artifact_id]

    @staticmethod
    def _retrieval_payload(queries, runs, merged_hits):
        def rows(result): return [{"chunk_id":hit.document_id,"score":hit.score,"rank":hit.rank,"source_snapshot_id":hit.source_snapshot_id,"locator":hit.locator} for hit in result.hits]
        def run_payload(run):
            if hasattr(run, "fused_hits"):
                return {
                    "query": run.query,
                    "fusion_strategy": run.fusion_strategy,
                    "final": [{"chunk_id": getattr(h, "hit_id", getattr(h, "document_id", "")), "score": h.score, "rank": h.rank, "source_snapshot_id": h.source_snapshot_id, "locator": h.locator} for h in run.final.hits],
                    "fused_hits": [{"hit_id": h.hit_id, "score": h.score, "rank": h.rank, "modality": h.modality, "source_snapshot_id": h.source_snapshot_id, "asset_id": h.asset_id, "page": h.page, "locator": h.locator} for h in run.fused_hits],
                    "text_run": run_payload(run.text_run) if run.text_run is not None else None,
                }
            return {"query":run.query,"rerank_status":run.rerank_status,"dense_unavailable_reason":run.dense_unavailable_reason,"bm25":rows(run.bm25),"dense":rows(run.dense),"hybrid":rows(run.hybrid),"final":rows(run.final),"embedding_request":run.embedding_request_artifact,"embedding_response":run.embedding_response_artifact,"rerank_request":run.rerank_request_artifact,"rerank_response":run.rerank_response_artifact}
        merged_rows = [{"chunk_id":getattr(hit, "document_id", getattr(hit, "hit_id", "")),"score":hit.score,"rank":getattr(hit, "rank", idx),"source_snapshot_id":hit.source_snapshot_id,"locator":hit.locator,"modality":getattr(hit, "modality", "text")} for idx, hit in enumerate(merged_hits, 1)]
        return {"queries":list(queries),"runs":[run_payload(run) for run in runs],"final":merged_rows}

    def _harness_trace(self, objective, plan_ref, retrieval_ref, report_ref, evidence, coverage):
        digest = hashlib.sha256(objective.encode()).hexdigest()[:16]; run_id=f"research-run-{digest}"; created_at=datetime.now(UTC).isoformat().replace("+00:00","Z"); refs=[]
        research_task_id=f"{run_id}:research"; research_context=ContextBundle(f"context:{research_task_id}",research_task_id,"research_agent@v1",objective,{"run_id":run_id,"phase":"research","retrieval_rounds":1},(plan_ref,),(),(),(RESEARCH_TOOL_ID,),("use retrieved Evidence only","do not bypass citation verification"),("submit evidence-bound candidate claims",),created_at)
        research_context_ref=self.store.put_json(contract_to_dict(research_context),producer_step_id="s1-harness-research",schema_version=research_context.schema_version); refs.append(research_context_ref.artifact_id)
        research_task=AgentTask(research_task_id,run_id,"s1-research","verified_paper_research",objective,research_context.completion_criteria,research_context_ref.artifact_id,(plan_ref,),(RESEARCH_TOOL_ID,),self.research_profile.default_budget,f"agent-task:{research_task_id}")
        research_task_ref=self.store.put_json(contract_to_dict(research_task),producer_step_id="s1-harness-research",schema_version=research_task.schema_version); refs.append(research_task_ref.artifact_id)
        tool=ToolResult(f"tool-call:{research_task_id}",RESEARCH_TOOL_ID,research_task_id,ToolResultStatus.SUCCEEDED,(retrieval_ref.artifact_id,),tuple(item.evidence_id for item in evidence),None,created_at,created_at)
        tool_ref=self.store.put_json(contract_to_dict(tool),producer_step_id="s1-harness-research",schema_version=tool.schema_version); refs.append(tool_ref.artifact_id)
        research_result=AgentResult(research_task_id,AgentResultStatus.COMPLETED,"ResearchAgent submitted evidence-bound claims.",(retrieval_ref.artifact_id,),tuple(item.evidence_id for item in evidence))
        research_result_ref=self.store.put_json(contract_to_dict(research_result),producer_step_id="s1-harness-research",schema_version=research_result.schema_version); refs.append(research_result_ref.artifact_id)
        verifier_task_id=f"{run_id}:verifier"; verifier_context=ContextBundle(f"context:{verifier_task_id}",verifier_task_id,"verifier@v1","Verify every candidate Claim against quoted Evidence.",{"run_id":run_id,"phase":"verify","repair_rounds":coverage.repair_rounds},(research_result_ref.artifact_id,),tuple(item.evidence_id for item in evidence),(),(),("independent verification","accept direct support only"),("assess every claim exactly once",),created_at)
        verifier_context_ref=self.store.put_json(contract_to_dict(verifier_context),producer_step_id="s1-harness-verifier",schema_version=verifier_context.schema_version); refs.append(verifier_context_ref.artifact_id)
        verifier_task=AgentTask(verifier_task_id,run_id,"s1-verify","verify_research_claims",verifier_context.objective,verifier_context.completion_criteria,verifier_context_ref.artifact_id,(research_result_ref.artifact_id,),(),self.verifier_profile.default_budget,f"agent-task:{verifier_task_id}")
        verifier_task_ref=self.store.put_json(contract_to_dict(verifier_task),producer_step_id="s1-harness-verifier",schema_version=verifier_task.schema_version); refs.append(verifier_task_ref.artifact_id)
        verifier_result=AgentResult(verifier_task_id,AgentResultStatus.COMPLETED,"Verifier completed claim-level assessment and bounded repair.",(report_ref.artifact_id,),tuple(item.evidence_id for item in evidence))
        verifier_result_ref=self.store.put_json(contract_to_dict(verifier_result),producer_step_id="s1-harness-verifier",schema_version=verifier_result.schema_version); refs.append(verifier_result_ref.artifact_id)
        messages=(MessageEnvelope(f"message:{research_task_id}:assigned",run_id,research_task_id,"orchestrator","research_agent@v1",MessageType.TASK_ASSIGNED,None,run_id,research_task_ref.artifact_id,f"message:{research_task_id}:assigned",created_at),MessageEnvelope(f"message:{research_task_id}:result",run_id,research_task_id,"research_agent@v1","verifier@v1",MessageType.RESULT_SUBMITTED,f"message:{research_task_id}:assigned",run_id,research_result_ref.artifact_id,f"message:{research_task_id}:result",created_at),MessageEnvelope(f"message:{verifier_task_id}:result",run_id,verifier_task_id,"verifier@v1","orchestrator",MessageType.RESULT_SUBMITTED,f"message:{research_task_id}:result",run_id,verifier_result_ref.artifact_id,f"message:{verifier_task_id}:result",created_at))
        for message in messages:
            ref=self.store.put_json(contract_to_dict(message),producer_step_id="s1-harness-messages",schema_version=message.schema_version); refs.append(ref.artifact_id)
        return refs

    def _harness_no_answer_trace(self, objective, plan_ref, retrieval_ref, report_ref, coverage):
        digest = hashlib.sha256(objective.encode()).hexdigest()[:16]
        run_id = f"research-run-{digest}"
        created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        research_task_id = f"{run_id}:research"
        context = ContextBundle(f"context:{research_task_id}", research_task_id, "research_agent@v1", objective, {"run_id": run_id, "phase": "research", "retrieval_rounds": 1}, (plan_ref,), (), (), (RESEARCH_TOOL_ID,), ("use retrieved Evidence only", "return no claims when Evidence does not support an answer"), ("submit supported claims or an explicit no-answer result",), created_at)
        context_ref = self.store.put_json(contract_to_dict(context), producer_step_id="s1-harness-research", schema_version=context.schema_version)
        task = AgentTask(research_task_id, run_id, "s1-research", "verified_paper_research", objective, context.completion_criteria, context_ref.artifact_id, (plan_ref,), (RESEARCH_TOOL_ID,), self.research_profile.default_budget, f"agent-task:{research_task_id}")
        task_ref = self.store.put_json(contract_to_dict(task), producer_step_id="s1-harness-research", schema_version=task.schema_version)
        tool = ToolResult(f"tool-call:{research_task_id}", RESEARCH_TOOL_ID, research_task_id, ToolResultStatus.SUCCEEDED, (retrieval_ref.artifact_id,), (), None, created_at, created_at)
        tool_ref = self.store.put_json(contract_to_dict(tool), producer_step_id="s1-harness-research", schema_version=tool.schema_version)
        result = AgentResult(research_task_id, AgentResultStatus.COMPLETED, "ResearchAgent returned no evidence-supported claims.", (retrieval_ref.artifact_id, report_ref.artifact_id), ())
        result_ref = self.store.put_json(contract_to_dict(result), producer_step_id="s1-harness-research", schema_version=result.schema_version)
        message = MessageEnvelope(f"message:{research_task_id}:result", run_id, research_task_id, "research_agent@v1", "orchestrator", MessageType.RESULT_SUBMITTED, None, run_id, result_ref.artifact_id, f"message:{research_task_id}:result", created_at)
        message_ref = self.store.put_json(contract_to_dict(message), producer_step_id="s1-harness-messages", schema_version=message.schema_version)
        coverage_ref = self.store.put_json(asdict(coverage), producer_step_id="s1-harness-research", schema_version="conflux-weave.coverage-report.v1")
        return [context_ref.artifact_id, task_ref.artifact_id, tool_ref.artifact_id, result_ref.artifact_id, message_ref.artifact_id, coverage_ref.artifact_id]
