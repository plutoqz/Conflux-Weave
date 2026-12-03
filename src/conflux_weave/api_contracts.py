"""Stable W5 API models and read-only Workbench queries."""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from enum import StrEnum
import json
import os
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from conflux_weave.core import RunStatus, StepStatus
from conflux_weave.evidence import ArtifactRef
from conflux_weave.harness.orchestration import TaskRuntimeUnavailable
from conflux_weave.runtime.artifacts import ArtifactIntegrityError
from conflux_weave.runtime.durable_paper_shared import RANK_CHECKPOINT
from conflux_weave.runtime.durable_research import DURABLE_RESEARCH_EVIDENCE_SCHEMA
from conflux_weave.runtime.sqlite import SQLiteRuntimeRepository
from conflux_weave.runtime.sqlite_contracts import (
    IdempotencyConflict,
    PersistenceInvariantError,
    RecordNotFound,
    RecoveryDecisionRequired,
    RunCursor,
    RunEventRecord,
    RunOverviewRecord,
)


class _ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class UserRunState(StrEnum):
    PENDING = "pending"
    WORKING = "working"
    NEEDS_ATTENTION = "needs_attention"
    CANCELLING = "cancelling"
    COMPLETE = "complete"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ResearchTaskRequest(_ApiModel):
    query: str = Field(min_length=1, max_length=4_000)
    topics: tuple[str, ...] = Field(default=(), max_length=12)
    max_results: int = Field(default=15, ge=1, le=50)

    @field_validator("query")
    @classmethod
    def require_nonblank_query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value.strip()

    @field_validator("topics")
    @classmethod
    def normalize_topics(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(" ".join(value.split()) for value in values)
        if any(not value or len(value) > 100 for value in normalized):
            raise ValueError("topics must contain non-empty values up to 100 characters")
        if len({value.casefold() for value in normalized}) != len(normalized):
            raise ValueError("topics must not contain duplicates")
        return normalized


class FixtureResearchTaskRequest(_ApiModel):
    objective: str = Field(min_length=1, max_length=4_000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("objective")
    @classmethod
    def require_nonblank_objective(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("objective must not be blank")
        return value.strip()


class ChatMessageRequest(_ApiModel):
    question: str = Field(min_length=1, max_length=8_000)
    conversation_id: str | None = Field(default=None, max_length=64)
    mode: Literal["auto", "direct", "rag", "deep", "document", "project"] = "direct"
    web_search: bool = False
    thinking_depth: Literal["quick", "deep", "rigorous"] = "deep"
    document_ids: tuple[str, ...] | None = None



class RouterRequest(_ApiModel):
    query: str = Field(min_length=1, max_length=8_000)
    current_mode: str = "auto"
    conversation_id: str | None = Field(default=None, max_length=64)


class RouterResultResponse(_ApiModel):
    target_mode: str
    is_fast_path: bool
    confidence: float
    intent_summary: str
    extracted_entities: dict[str, str] = Field(default_factory=dict)
    suggested_run_kind: str | None = None


class ConversationSummary(_ApiModel):
    conversation_id: str
    title: str
    created_at: str
    updated_at: str
    last_message_preview: str = ""
    message_count: int = 0
    active_mode: str = "direct"
    archived_at: str | None = None
    deleted_at: str | None = None
    lifecycle: Literal["active", "archived", "deleted"] = "active"


class ConversationRenameRequest(_ApiModel):
    title: str = Field(min_length=1, max_length=120)


class ConversationLifecycleRequest(_ApiModel):
    action: Literal["archive", "delete", "restore"]


class RunLifecycleRequest(_ApiModel):
    action: Literal["archive", "delete", "restore"]


class DocumentLifecycleRequest(_ApiModel):
    action: Literal["archive", "delete", "restore"]


class ConversationDetail(ConversationSummary):
    messages: tuple["ChatMessageRecord", ...] = ()


class ConversationListResponse(_ApiModel):
    items: tuple[ConversationSummary, ...] = ()


class ResearchConversationMessageRequest(_ApiModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=100_000)
    run_id: str = Field(min_length=1, max_length=200)
    mode: Literal["deep"] = "deep"


class ChatCitationRecord(_ApiModel):
    index: int
    chunk_id: str
    source_snapshot_id: str
    locator: dict[str, Any]


class ChatAnswerChecks(_ApiModel):
    """模式 B 确定性后检结果（模式 A 无后检，为 null）。"""

    status: Literal["passed", "degraded"]
    violations: tuple[str, ...] = ()


class ChatMessageRecord(_ApiModel):
    message_id: str
    conversation_id: str
    role: str
    mode: str
    content: str
    created_at: str
    run_id: str | None = None


class ChatAnswerResponse(ChatMessageRecord):
    provider_response_id: str = ""
    citations: tuple[ChatCitationRecord, ...] = ()
    # 证据基准标记：direct = 模型知识（无证据），rag = 检索聚合（未经核验），durable-run-dispatched = 慢通道持久化 Run
    verification: Literal["model-knowledge", "unverified-aggregation", "durable-run-dispatched"] = "model-knowledge"
    checks: ChatAnswerChecks | None = None
    # 阶段级耗时（毫秒）；保留在 API 响应中供性能诊断使用。
    timings_ms: dict[str, int] = Field(default_factory=dict)
    routed_mode: str | None = None
    is_fast_path: bool = True
    intent_summary: str | None = None
    run_id: str | None = None
    memory_candidates: tuple[dict[str, Any], ...] = ()
    image_assets: tuple[dict[str, Any], ...] = ()


class ChatHistoryResponse(_ApiModel):
    items: tuple[ChatMessageRecord, ...] = ()


class VerifiedResearchTaskRequest(_ApiModel):
    objective: str = Field(min_length=1, max_length=4_000)
    mode: Literal["single", "managed"] = "single"
    max_subquestions: int = Field(default=4, ge=2, le=6)
    document_ids: tuple[str, ...] | None = Field(default=None, min_length=1)


class DeepResearchTaskRequest(_ApiModel):
    objective: str = Field(min_length=1, max_length=4_000)
    conversation_id: str | None = Field(default=None, max_length=64)
    document_ids: tuple[str, ...] | None = None

    @field_validator("objective")
    @classmethod
    def require_nonblank_objective(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("objective must not be blank")
        return value.strip()


class FollowUpResearchTaskRequest(_ApiModel):
    question: str = Field(default="", max_length=2_000)
    query: str | None = Field(default=None, max_length=2_000)

    @model_validator(mode="before")
    @classmethod
    def resolve_question_or_query(cls, values: Any) -> Any:
        if isinstance(values, dict):
            q = values.get("question") or values.get("query") or ""
            if not str(q).strip():
                raise ValueError("question or query must not be blank")
            values["question"] = str(q).strip()
        return values


class ResearchTaskAcceptedResponse(_ApiModel):
    task_id: str
    run_id: str
    created: bool
    state: UserRunState


class ProgressResponse(_ApiModel):
    completed_steps: int = Field(ge=0)
    total_steps: int = Field(ge=0)
    active: bool
    current_phase: str = ""
    last_event_message: str = ""
    last_event_at: str | None = None
    updated_at: str | None = None


class BudgetResponse(_ApiModel):
    state: str
    input_tokens_used: int = Field(ge=0)
    output_tokens_used: int = Field(ge=0)
    tool_calls_used: int = Field(ge=0)
    retrieval_rounds_used: int = Field(ge=0)
    input_tokens_limit: int = Field(ge=0)
    output_tokens_limit: int = Field(ge=0)
    tool_calls_limit: int = Field(ge=0)
    retrieval_rounds_limit: int = Field(ge=0)
    estimated_cost_limit: str
    cost_enforcement: str
    # P6-B4：预留与余量（页面展示 limit / reserved / actual / remaining）
    tool_calls_reserved: int = Field(ge=0)
    wall_clock_seconds_reserved: int = Field(ge=0)
    tool_calls_remaining: int = Field(ge=0)
    wall_clock_seconds_remaining: int = Field(ge=0)


class ResearchRunContextResponse(_ApiModel):
    conversation_id: str | None = None
    mode: Literal["discovery", "single", "managed", "fixture", "deep"]
    corpus_scope: str
    max_subquestions: int | None = Field(default=None, ge=2, le=6)
    document_ids: tuple[str, ...] = ()
    parent_run_id: str | None = None
    follow_up_question: str | None = None


class DeliveryResponse(_ApiModel):
    disposition: Literal["complete", "partial", "no_answer"]
    artifact_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    limitations: tuple[str, ...]
    unmet_criteria: tuple[str, ...]
    recovery_actions: tuple[str, ...]


class ApiErrorResponse(_ApiModel):
    code: str
    message: str
    recovery_action: str | None = None
    retryable: bool = False


class RunSummaryResponse(_ApiModel):
    run_id: str
    workflow_version: str | None = None
    delivery_disposition: Literal["complete", "partial", "no_answer"] | None = None
    task_id: str
    task_family: str
    query: str
    state: UserRunState
    status_message: str
    is_terminal: bool
    created_at: str
    updated_at: str
    lifecycle: Literal["active", "archived", "deleted"] = "active"
    archived_at: str | None = None
    deleted_at: str | None = None
    is_favorite: bool = False
    tags: tuple[str, ...] = ()
    last_accessed_at: str | None = None
    project_id: str | None = None
    note_ids: tuple[str, ...] = ()



class DocumentAnalyzeRequest(_ApiModel):
    path: str | None = None
    document_id: str | None = None
    title: str | None = None
    focus: str | None = None


class DocumentNoteSectionResponse(_ApiModel):
    section_id: str
    title: str
    level: int
    content: str
    source_segments: tuple[str, ...] = ()
    citations: tuple[str, ...] = ()
    asset_refs: tuple[str, ...] = ()


class DocumentNoteResponse(_ApiModel):
    note_id: str
    document_id: str
    title: str
    version: int
    parent_note_id: str | None = None
    applied_patch_id: str | None = None
    executive_summary: str
    sections: tuple[DocumentNoteSectionResponse, ...] = ()
    key_concepts: tuple[dict[str, str], ...] = ()
    visual_assets: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)
    markdown_content: str
    html_content: str
    created_at: str


class NotePatchRequest(_ApiModel):
    instruction: str = Field(min_length=1, max_length=2_000)
    target_version: int = Field(ge=1)
    operations: tuple[dict[str, Any], ...] = ()
    # A2 研读联动：选中文本的原文锚点，随修订持久化进 note.metadata。
    # {document_id, page?, segment_id?, quote, asset_id?, unanchored?}
    quote_anchor: dict[str, Any] | None = None


class NoteFromChatRequest(_ApiModel):
    conversation_id: str | None = None
    message_id: str | None = None
    document_id: str | None = None
    title: str | None = None
    content: str = Field(min_length=1)
    citations: tuple[dict[str, Any], ...] = ()
    topic_id: str | None = None


class NoteRevisionItem(_ApiModel):
    note_id: str
    version: int
    parent_note_id: str | None = None
    applied_patch_id: str | None = None
    instruction: str = ""
    created_at: str = ""


class NoteRevisionsResponse(_ApiModel):
    note_id: str
    current_version: int
    revisions: tuple[NoteRevisionItem, ...] = ()


class ProjectSummaryResponse(_ApiModel):
    project_id: str
    name: str
    root_path: str
    root_paths: tuple[str, ...] = ()
    description: str = ""
    created_at: str
    updated_at: str


class ProjectDetailResponse(_ApiModel):
    project_id: str
    name: str
    root_path: str
    root_paths: tuple[str, ...] = ()
    description: str = ""
    git_status: dict[str, Any]
    created_at: str
    updated_at: str


class ProjectRegisterRequest(_ApiModel):
    name: str = Field(min_length=1, max_length=100)
    root_path: str = Field(default="", min_length=0)
    root_paths: list[str] = Field(default_factory=list)
    description: str = ""


class ProjectTreeResponse(_ApiModel):
    project_id: str
    items: tuple[dict[str, Any], ...] = ()


class ProjectFileContentResponse(_ApiModel):
    model_config = ConfigDict(str_strip_whitespace=False)

    project_id: str
    path: str
    content: str
    sha256: str
    size_bytes: int


class ProjectAskRequest(_ApiModel):
    question: str = Field(min_length=1, max_length=2_000)
    current_file: str | None = None
    selected_snippet: str | None = None
    source_version: str | None = None
    conversation_id: str | None = None


class ProjectAskResponse(_ApiModel):
    project_id: str
    answer_markdown: str
    cited_files: tuple[str, ...] = ()
    git_evidence: dict[str, Any] = Field(default_factory=dict)
    risks_and_recommendations: tuple[str, ...] = ()


class ProjectMessageRecord(_ApiModel):
    message_id: str
    project_id: str
    role: str
    content: str
    created_at: str
    target_tab: str | None = None
    cited_files: tuple[str, ...] = ()
    selected_snippet: str | None = None


class ProjectMessagesResponse(_ApiModel):
    project_id: str
    items: tuple[ProjectMessageRecord, ...] = ()


class CodingProposalRequest(_ApiModel):
    prompt: str | None = None
    instruction: str | None = None
    target_file: str | None = None
    custom_replacement: str | None = None


class CodingProposalResponse(_ApiModel):
    proposal_id: str
    project_id: str
    title: str
    rationale: str
    risk_level: str
    target_file: str
    original_hash: str
    diff: str
    proposed_content: str
    verification_commands: tuple[str, ...] = ()
    status: str
    created_at: str


class CodingApplyRequest(_ApiModel):
    proposal_id: str
    target_file: str | None = None
    expected_hash: str | None = None
    proposed_content: str | None = None


class CodingApplyResponse(_ApiModel):
    success: bool
    message: str
    proposal_id: str


class CodingVerifyRequest(_ApiModel):
    proposal_id: str
    command: str | None = None


class CodingVerifyResponse(_ApiModel):
    proposal_id: str
    command: str
    success: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float


class CodingRevertRequest(_ApiModel):
    proposal_id: str


class CodingRevertResponse(_ApiModel):
    proposal_id: str
    success: bool
    message: str


class SemanticBranchDiffResponse(_ApiModel):
    current_branch: str
    compare_branch: str
    experiment_intent: str
    changed_areas: tuple[str, ...] = ()
    impact_level: str
    file_diff_summaries: tuple[dict[str, Any], ...] = ()
    total_additions: int = 0
    total_deletions: int = 0
    diff: str = ""


class TheoryMappingItem(_ApiModel):
    concept: str
    paper_reference: str
    code_symbol: str
    file_path: str
    line_number: int
    description: str
    design_rationale: str


class ArchitectureComponentItem(_ApiModel):
    name: str
    layer: str
    files: tuple[str, ...] = ()
    responsibilities: str
    dependencies: tuple[str, ...] = ()


class ArchitectureWalkthroughResponse(_ApiModel):
    project_id: str
    overview: str
    components: tuple[ArchitectureComponentItem, ...] = ()
    mermaid_topology: str
    data_flow_description: str
    theory_mappings: tuple[TheoryMappingItem, ...] = ()
    dependencies_analysis: dict[str, Any] = Field(default_factory=dict)


class AuditFindingItem(_ApiModel):
    finding_id: str
    category: str
    severity: str
    title: str
    description: str
    target_file: str
    line_number: int | None = None
    snippet: str = ""
    recommendation: str = ""
    implementation_status: str = "fully_implemented"


class ProjectAuditReportResponse(_ApiModel):
    report_id: str
    project_id: str
    summary: str
    implementation_score: int
    health_score: int
    status_counts: dict[str, int] = Field(default_factory=dict)
    findings: tuple[AuditFindingItem, ...] = ()
    checked_rules: tuple[str, ...] = ()
    created_at: str


class TopicCreateRequest(_ApiModel):
    name: str = Field(min_length=1, max_length=120)
    objective: str = Field(default="", max_length=2_000)
    description: str = Field(default="", max_length=4_000)
    tags: list[str] = Field(default_factory=list)
    document_ids: list[str] = Field(default_factory=list)
    note_ids: list[str] = Field(default_factory=list)
    run_ids: list[str] = Field(default_factory=list)
    project_ids: list[str] = Field(default_factory=list)
    conversation_ids: list[str] = Field(default_factory=list)


class TopicUpdateRequest(_ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    objective: str | None = Field(default=None, max_length=2_000)
    description: str | None = Field(default=None, max_length=4_000)
    tags: list[str] | None = None


class TopicLinkRequest(_ApiModel):
    object_type: Literal["document", "note", "run", "project", "conversation"]
    object_id: str = Field(min_length=1, max_length=128)
    action: Literal["link", "unlink"] = "link"


class TopicLocationRequest(_ApiModel):
    section: str = Field(min_length=1, max_length=64)
    object_id: str | None = Field(default=None, max_length=128)
    label: str | None = Field(default=None, max_length=200)


class TopicSummaryResponse(_ApiModel):
    topic_id: str
    name: str
    objective: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    document_ids: tuple[str, ...] = ()
    note_ids: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    project_ids: tuple[str, ...] = ()
    conversation_ids: tuple[str, ...] = ()
    recent_location: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class TopicDetailResponse(TopicSummaryResponse):
    documents: tuple[dict[str, Any], ...] = ()
    notes: tuple[dict[str, Any], ...] = ()
    runs: tuple[dict[str, Any], ...] = ()
    projects: tuple[dict[str, Any], ...] = ()
    conversations: tuple[dict[str, Any], ...] = ()


class TopicListResponse(_ApiModel):
    items: tuple[TopicSummaryResponse, ...] = ()
    total: int


class MemoryItemResponse(_ApiModel):
    memory_id: str
    scope: Literal["session", "project", "user"]
    target_id: str
    category: Literal["preference", "fact", "constraint", "decision"]
    statement: str
    confidence: float
    status: Literal["active", "archived"]
    source_type: str
    source_id: str
    created_at: str
    updated_at: str
    is_pinned: bool = False
    user_feedback: int = 0
    expires_at: str | None = None


class MemoryListResponse(_ApiModel):
    items: tuple[MemoryItemResponse, ...] = ()
    total: int = 0


class SearchHitResponse(_ApiModel):
    """A1 全局搜索命中项：带类型、标题、匹配原因与原文定位。"""

    result_id: str
    object_type: Literal[
        "chat_message", "run", "note", "document", "paper", "evidence"
    ]
    object_id: str
    type_label: str
    title: str
    snippet: str
    match_reason: str
    updated_at: str
    locator: dict[str, Any] = Field(default_factory=dict)
    deep_link: str
    score: float = 0.0


class SearchResponse(_ApiModel):
    query: str
    total: int
    items: tuple[SearchHitResponse, ...] = ()


class SearchLocateResponse(_ApiModel):
    result_id: str
    object_type: str
    object_id: str
    type_label: str
    locator: dict[str, Any] = Field(default_factory=dict)
    deep_link: str


class SearchReindexResponse(_ApiModel):
    indexed: dict[str, int] = Field(default_factory=dict)


class MemoryCandidateResponse(_ApiModel):
    candidate_id: str
    scope: Literal["session", "project", "user"]
    target_id: str
    category: Literal["preference", "fact", "constraint", "decision"]
    statement: str
    confidence: float
    conflict_with_memory_id: str | None = None
    status: Literal["pending", "approved", "rejected"]
    source_type: str
    source_id: str
    created_at: str


class MemoryCandidateListResponse(_ApiModel):
    items: tuple[MemoryCandidateResponse, ...] = ()
    total: int = 0


class CreateMemoryRequest(_ApiModel):
    scope: Literal["session", "project", "user"] = "user"
    target_id: str = Field(min_length=1, max_length=120)
    category: Literal["preference", "fact", "constraint", "decision"] = "preference"
    statement: str = Field(min_length=1, max_length=1000)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    is_pinned: bool = False
    user_feedback: int = Field(default=0, ge=-1, le=1)
    expires_at: str | None = None


class PinMemoryRequest(_ApiModel):
    is_pinned: bool = True


class MemoryFeedbackRequest(_ApiModel):
    user_feedback: int = Field(ge=-1, le=1)


class ExpireMemoryRequest(_ApiModel):
    expires_at: str | None = None


class MemoryVacuumResponse(_ApiModel):
    purged_vectors_count: int = 0
    active_memories_count: int = 0


class MemoryCandidateActionRequest(_ApiModel):
    action: Literal["approve", "reject"]


class ProceduralMemoryExtractRequest(_ApiModel):
    run_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(default="user_default", min_length=1, max_length=120)
    project_id: str | None = Field(default=None, max_length=120)
    user_marked_useful: bool = Field(default=True)
    category: Literal["preference", "fact", "constraint", "decision"] = "decision"


class ProceduralMemoryExtractResponse(_ApiModel):
    eligible: bool
    run_id: str
    candidates: tuple[MemoryCandidateResponse, ...] = ()
    reason: str
    missing_criteria: tuple[str, ...] = ()


class MemoryEvaluationCaseResult(_ApiModel):
    case_id: str
    dimension: str
    query: str
    passed: bool
    recalled_ids: tuple[str, ...] = ()
    score: float = 0.0
    reason: str = ""


class MemoryEvaluationResponse(_ApiModel):
    passed: bool
    total_cases: int
    passed_cases: int
    recall_at_1: float
    recall_at_3: float
    recall_at_5: float
    mrr: float
    unrelated_injection_rate: float
    cross_project_leak_rate: float
    expired_recall_rate: float
    conflict_detection_rate: float
    mean_injected_chars: float
    estimated_injected_tokens: float
    mean_latency_ms: float
    p95_latency_ms: float
    provider_calls_count: int
    case_results: tuple[MemoryEvaluationCaseResult, ...] = ()


# --- P7-A4 Research Task Organization Models ---
class RunOrganizationResponse(_ApiModel):
    run_id: str
    is_favorite: bool = False
    tags: tuple[str, ...] = ()
    last_accessed_at: str | None = None
    project_id: str | None = None
    note_ids: tuple[str, ...] = ()
    updated_at: str


class RunFavoriteRequest(_ApiModel):
    is_favorite: bool | None = None


class RunTagsRequest(_ApiModel):
    tags: list[str] | None = None
    action: Literal["set", "add", "remove"] = "set"
    tag: str | None = None


class RunProjectRequest(_ApiModel):
    project_id: str | None = None


class RunLinkNoteRequest(_ApiModel):
    note_id: str = Field(min_length=1, max_length=128)
    action: Literal["link", "unlink"] = "link"


class ProjectRunGroupItem(_ApiModel):
    project_id: str | None = None
    project_name: str
    run_count: int
    runs: tuple[RunSummaryResponse, ...] = ()


class ProjectRunGroupingResponse(_ApiModel):
    groups: tuple[ProjectRunGroupItem, ...] = ()
    total_runs: int


class ResearchTemplateItemResponse(_ApiModel):
    template_id: str
    name: str
    description: str
    task_family: str
    category: str
    default_query: str
    tags: tuple[str, ...] = ()
    suggested_budgets: dict[str, Any] = Field(default_factory=dict)
    variables_schema: tuple[dict[str, Any], ...] = ()
    is_builtin: bool
    created_at: str


class ResearchTemplateListResponse(_ApiModel):
    items: tuple[ResearchTemplateItemResponse, ...] = ()
    count: int


class ResearchTemplateCreateRequest(_ApiModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    task_family: str = Field(default="verified_paper_research", max_length=64)
    category: str = Field(default="custom", max_length=64)
    default_query: str = Field(default="", max_length=4000)
    tags: list[str] = Field(default_factory=list)
    suggested_budgets: dict[str, Any] = Field(default_factory=dict)
    variables_schema: list[dict[str, Any]] = Field(default_factory=list)


class ResearchTemplateInstantiateRequest(_ApiModel):
    variables: dict[str, str] = Field(default_factory=dict)
    project_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    is_favorite: bool = False


class ContinuationProposalResponse(_ApiModel):
    predecessor_run_id: str
    parent_query: str
    recommended_task_family: str
    suggested_query: str
    inherited_project_id: str | None = None
    inherited_tags: tuple[str, ...] = ()
    inherited_note_ids: tuple[str, ...] = ()
    unresolved_limitations: tuple[str, ...] = ()
    unmet_criteria: tuple[str, ...] = ()
    context_summary: str


class ContinueResearchRequest(_ApiModel):
    question: str | None = Field(default=None, max_length=4000)
    additional_tags: list[str] = Field(default_factory=list)


class ContinueResearchResponse(_ApiModel):
    task_id: str
    run_id: str
    predecessor_run_id: str
    inherited_project_id: str | None = None
    tags: tuple[str, ...] = ()
    state: str
    created: bool


# --- P7-C2 Provider Resilience & Structured Output Models ---
class ProviderHealthItem(_ApiModel):
    endpoint_id: str
    name: str
    model: str
    priority: int
    base_url: str
    circuit_state: str
    can_attempt: bool
    failure_count: int
    last_error: str
    last_failure_time: float
    supports_json_object: bool
    supports_thinking_toggle: bool


class ProviderHealthResponse(_ApiModel):
    endpoints: tuple[ProviderHealthItem, ...] = ()
    timestamp: float


class ResetCircuitResponse(_ApiModel):
    endpoint_id: str
    reset: bool
    circuit_state: str


class StructuredRepairRequest(_ApiModel):
    raw_text: str = Field(min_length=1)
    schema_spec: dict[str, Any] | None = Field(default=None, alias="schema")
    fill_defaults: bool = True


class StructuredRepairResponse(_ApiModel):
    success: bool
    parsed_data: Any = None
    warnings: tuple[str, ...] = ()
    error: str | None = None


class SkillBudgetResponse(_ApiModel):
    max_tokens: int = 8000
    max_steps: int = 12
    estimated_time_seconds: float = 60.0


class SkillSummaryResponse(_ApiModel):
    skill_id: str
    version: str
    name: str
    description: str
    category: Literal["research", "governance", "writing", "utility"]
    author: str
    required_tools: tuple[str, ...] = ()
    default_budget: SkillBudgetResponse
    is_builtin: bool = True
    status: Literal["active", "disabled"] = "active"


class SkillDetailResponse(SkillSummaryResponse):
    input_schema: dict[str, Any] = Field(default_factory=dict)
    prompt_template: str
    rules: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""


class SkillListResponse(_ApiModel):
    items: tuple[SkillSummaryResponse, ...] = ()
    total: int = 0


class SkillCreateRequest(_ApiModel):
    skill_id: str
    name: str
    description: str
    category: Literal["research", "governance", "writing", "utility"] = "utility"
    author: str = "custom"
    version: str = "1.0.0"
    required_tools: tuple[str, ...] = ()
    input_schema: dict[str, Any] = Field(default_factory=dict)
    prompt_template: str
    rules: tuple[str, ...] = ()
    default_budget: SkillBudgetResponse = Field(default_factory=SkillBudgetResponse)
    is_builtin: bool = False
    status: Literal["active", "disabled"] = "active"


class SkillExecuteApiRequest(_ApiModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    conversation_id: str | None = None
    project_id: str | None = None


class SkillExecuteApiResponse(_ApiModel):
    skill_id: str
    status: Literal["completed", "failed", "needs_input"]
    summary: str
    content: str
    structured_data: dict[str, Any] = Field(default_factory=dict)
    artifacts: tuple[dict[str, Any], ...] = ()
    tool_traces: tuple[dict[str, Any], ...] = ()
    elapsed_seconds: float = 0.0
    tokens_consumed: int = 0
    error: str | None = None


class SkillVersionResponse(_ApiModel):
    skill_id: str
    version: str
    name: str
    description: str
    category: str
    author: str
    change_summary: str = ""
    created_at: str = ""


class SkillVersionListResponse(_ApiModel):
    items: tuple[SkillVersionResponse, ...] = ()
    total: int = 0


class SkillRollbackRequest(_ApiModel):
    target_version: str


class SkillUpdateSchemaRequest(_ApiModel):
    new_schema: dict[str, Any] = Field(default_factory=dict)
    new_version: str | None = None
    change_summary: str = ""


class SkillUpdateSchemaResponse(_ApiModel):
    skill: SkillDetailResponse
    compatible: bool
    breaking_changes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class SkillUpdateBudgetRequest(_ApiModel):
    budget: SkillBudgetResponse
    change_summary: str = ""


class SkillImportMarkdownRequest(_ApiModel):
    content: str


class MCPToolInfoResponse(_ApiModel):
    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)


class MCPServerResponse(_ApiModel):
    server_id: str
    name: str
    transport_type: Literal["stdio", "sse"]
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    enabled: bool = True
    timeout_seconds: float = 30.0
    tools_cache: tuple[MCPToolInfoResponse, ...] = ()
    last_connected_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


class MCPServerListResponse(_ApiModel):
    items: tuple[MCPServerResponse, ...] = ()
    total: int = 0


class CreateMCPServerRequest(_ApiModel):
    server_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    transport_type: Literal["stdio", "sse"] = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    env_vars: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)


class MCPProbeResponse(_ApiModel):
    server_id: str
    status: Literal["healthy", "unhealthy"]
    latency_ms: float = 0.0
    tool_count: int = 0
    last_probe_at: str = ""
    error: str | None = None


class MCPDriftResponse(_ApiModel):
    server_id: str
    has_drift: bool
    added_tools: tuple[str, ...] = ()
    removed_tools: tuple[str, ...] = ()
    modified_tools: tuple[str, ...] = ()
    checked_at: str = ""


class MCPToolCallApiRequest(_ApiModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class MCPToolCallApiResponse(_ApiModel):
    tool_name: str
    is_error: bool
    content: tuple[dict[str, Any], ...] = ()
    raw_text: str = ""


class ComputeSandboxStatusResponse(_ApiModel):
    platform: str
    os_sandbox_mechanism: str
    os_isolation_enforced: bool
    network_blocked: bool
    max_timeout_seconds: float
    max_memory_bytes: int
    max_output_bytes: int


class DAGTaskNodeApiRequest(_ApiModel):
    node_id: str
    agent_type: str = "research"
    objective: str
    depends_on: tuple[str, ...] = ()
    skill_id: str | None = None
    input_payload: dict[str, Any] = Field(default_factory=dict)
    budget: dict[str, Any] = Field(default_factory=dict)
    condition: dict[str, Any] | str | None = None
    requires_approval: bool = False
    approval_status: str | None = None
    join_policy: str = "all"


class DAGTaskNodeApiResponse(DAGTaskNodeApiRequest):
    status: Literal["pending", "ready", "waiting_approval", "running", "completed", "failed", "skipped", "cancelled", "paused"] = "pending"
    result: dict[str, Any] | None = None
    error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    approval_decision: dict[str, Any] | None = None


class DAGPlanApiRequest(_ApiModel):
    plan_id: str
    run_id: str
    objective: str
    nodes: tuple[DAGTaskNodeApiRequest, ...] = ()
    max_concurrency: int = Field(default=3, ge=1, le=10)


class DAGPlanValidationResponse(_ApiModel):
    valid: bool
    plan_id: str
    node_count: int
    topological_order: tuple[str, ...] = ()
    error: str | None = None


class DAGExecutionResultApiResponse(_ApiModel):
    plan_id: str
    run_id: str
    status: Literal["completed", "failed", "cancelled", "partial", "paused", "waiting_approval"]
    completed_nodes: tuple[str, ...] = ()
    failed_nodes: tuple[str, ...] = ()
    cancelled_nodes: tuple[str, ...] = ()
    skipped_nodes: tuple[str, ...] = ()
    waiting_approval_nodes: tuple[str, ...] = ()
    node_results: dict[str, Any] = Field(default_factory=dict)
    events_count: int = 0
    duration_seconds: float = 0.0
    error: str | None = None
    is_paused: bool = False


class DAGPausePlanResponse(_ApiModel):
    plan_id: str
    status: str
    is_paused: bool


class DAGResumePlanRequest(_ApiModel):
    max_concurrency: int = 3


class DAGAppendNodesRequest(_ApiModel):
    nodes: tuple[DAGTaskNodeApiRequest, ...]


class DAGAppendNodesResponse(_ApiModel):
    plan_id: str
    appended_node_ids: tuple[str, ...]


class DAGNodeApproveRequest(_ApiModel):
    decision: Literal["approved", "rejected"] = "approved"
    approved_by: str = "user"
    comment: str = ""


class DAGNodeApproveResponse(_ApiModel):
    plan_id: str
    node_id: str
    decision: str
    approved: bool



class AgentEventApiResponse(_ApiModel):
    event_id: str
    run_id: str
    agent_id: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    causation_event_id: str | None = None
    created_at: str = ""


class AgentEventListResponse(_ApiModel):
    items: tuple[AgentEventApiResponse, ...] = ()
    total: int = 0


class RunPageResponse(_ApiModel):
    items: tuple[RunSummaryResponse, ...]
    next_cursor: str | None


class StepResponse(_ApiModel):
    step_id: str
    kind: str
    status: str
    attempt: int
    created_at: str | None = None


class RunDetailResponse(RunSummaryResponse):
    progress: ProgressResponse
    budget: BudgetResponse
    delivery: DeliveryResponse | None = None
    error: ApiErrorResponse | None = None
    research_context: ResearchRunContextResponse


class RunEventKind(StrEnum):
    PROGRESS = "progress"
    STATUS = "status"
    RECOVERY = "recovery"


class RunEventResponse(_ApiModel):
    cursor: int = Field(ge=1)
    run_id: str
    kind: RunEventKind
    state: UserRunState
    message: str
    created_at: str


class RunEventPageResponse(_ApiModel):
    items: tuple[RunEventResponse, ...]
    next_after: int = Field(ge=0)


class ArtifactMetadataResponse(_ApiModel):
    artifact_id: str
    media_type: str
    content_hash: str
    schema_version: str


class ArtifactContentResponse(_ApiModel):
    artifact: ArtifactMetadataResponse
    content: str


class EvidenceResponse(_ApiModel):
    evidence_id: str
    source_snapshot_id: str
    locator: dict[str, Any]
    quote: str
    extraction_method: str
    modality: Literal["text", "image"] = "text"
    asset_id: str | None = None
    artifact_ref: str | None = None


class DocumentAssetDetailResponse(_ApiModel):
    schema_version: str = "conflux-weave.document-asset.v1"
    asset_id: str
    document_id: str
    source_snapshot_id: str
    page: int
    asset_kind: str
    artifact_ref: str | None
    thumbnail_artifact_ref: str | None = None
    media_type: str
    content_hash: str | None = None
    width_px: int
    height_px: int
    bbox: dict[str, float] | None = None
    coordinate_space: str = "pdf_page_points_top_left"
    page_width: float
    page_height: float
    page_rotation: int = 0
    caption: str | None = None
    caption_locator: dict[str, Any] | None = None
    parent_segment_ids: tuple[str, ...] = ()
    extraction_method: str
    extraction_status: str
    duplicate_of_asset_id: str | None = None
    warnings: tuple[str, ...] = ()
    content_url: str | None = None
    thumbnail_url: str | None = None


class DocumentAssetsResponse(_ApiModel):
    document_id: str
    assets_artifact_id: str | None = None
    asset_count: int
    unique_content_count: int
    status_counts: dict[str, int]
    items: tuple[DocumentAssetDetailResponse, ...]


class MultimodalRetrievalHitResponse(_ApiModel):
    asset_id: str
    score: float
    rank: int
    modality: str = "image"
    source_snapshot_id: str
    document_id: str
    page: int
    bbox: dict[str, float] | None = None
    coordinate_space: str = "pdf_page_points_top_left"
    parent_chunk_ids: tuple[str, ...] = ()
    caption: str | None = None
    artifact_ref: str
    thumbnail_artifact_ref: str | None = None
    embedding_model: str
    index_version: str
    locator: dict[str, Any] = Field(default_factory=dict)


class MultimodalIndexManifestResponse(_ApiModel):
    schema_version: str = "conflux-weave.multimodal-index-manifest.v1"
    index_type: str = "lancedb_image"
    table_name: str
    database_path: str
    asset_count: int
    dimensions: int
    embedding_model: str
    corpus_hash: str
    status: str
    published_at: str
    index_artifact_id: str | None = None


class MultimodalFusionHitResponse(_ApiModel):
    hit_id: str
    score: float
    rank: int
    modality: Literal["text", "image"]
    source_snapshot_id: str
    locator: dict[str, Any] = Field(default_factory=dict)
    text: str | None = None
    asset_id: str | None = None
    artifact_ref: str | None = None
    thumbnail_artifact_ref: str | None = None
    page: int | None = None
    bbox: dict[str, float] | None = None
    coordinate_space: str | None = None
    parent_chunk_ids: tuple[str, ...] = ()
    embedding_model: str | None = None
    index_version: str | None = None


class MultimodalRetrievalResultResponse(_ApiModel):
    query: str
    text_hits_count: int
    image_hits_count: int
    fusion_strategy: str = "reciprocal_rank_fusion"
    dense_unavailable_reason: str | None = None
    fused_hits: tuple[MultimodalFusionHitResponse, ...] = ()


class ReadinessCheckResponse(_ApiModel):
    name: Literal["database", "artifact_store", "provider"]
    status: Literal["ready", "not_ready"]
    message: str
    recovery_action: str | None = None


class ReadinessResponse(_ApiModel):
    status: Literal["ready", "not_ready"]
    checks: tuple[ReadinessCheckResponse, ...]
    model_services: dict[str, dict[str, str | None]] | None = None


class ProviderConfigResponse(_ApiModel):
    base_url: str
    model: str
    embedding_model: str
    reranker_model: str
    engine_model: str = ""
    image_embedding_model: str = ""
    contact_email: str = ""
    api_key_configured: bool
    api_key_hint: str | None = None


class ProviderConfigUpdateRequest(_ApiModel):
    base_url: str = Field(min_length=1, max_length=2_000)
    api_key: str | None = Field(default=None, min_length=1, max_length=1_000)
    model: str = Field(min_length=1, max_length=200)
    embedding_model: str | None = Field(default=None, max_length=200)
    reranker_model: str | None = Field(default=None, max_length=200)
    engine_model: str | None = Field(default=None, max_length=200)
    image_embedding_model: str | None = Field(default=None, max_length=200)
    contact_email: str | None = Field(default=None, max_length=320)

    @field_validator("base_url")
    @classmethod
    def require_https_base_url(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("base_url must not be blank")
        return value.strip()

    @field_validator("model")
    @classmethod
    def require_nonblank_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("model must not be blank")
        return value.strip()


class ProviderConfigUpdateResponse(_ApiModel):
    provider: ProviderConfigResponse
    requires_restart: bool
    message: str


class ProviderConfigTestRequest(_ApiModel):
    base_url: str | None = Field(default=None, min_length=1, max_length=2_000)
    api_key: str | None = Field(default=None, min_length=1, max_length=1_000)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    embedding_model: str | None = Field(default=None, max_length=200)


class ProviderEmbeddingProbe(_ApiModel):
    """B1 连通性探测的 embedding 子结果；未配置 embedding 模型时 attempted=False。"""

    attempted: bool
    ok: bool | None = None
    message: str = ""
    latency_ms: int | None = None
    dimensions: int | None = None
    input_tokens: int | None = None


class ProviderConfigTestResponse(_ApiModel):
    ok: bool
    message: str
    latency_ms: int | None = None
    embedding: ProviderEmbeddingProbe | None = None


class WorkbenchConfigResponse(_ApiModel):
    provider: ProviderConfigResponse
    provider_active: bool
    paths: dict[str, str]
    # A5：当前进程实际生效的 Provider 配置（启动时装配）；保存 dotenv 后、
    # 重启前，它与 provider（持久值）不同，用于“重启后生效”反馈。
    provider_effective: ProviderConfigResponse | None = None


class _RunCursorPayload(_ApiModel):
    version: Literal[1] = 1
    created_at: str = Field(min_length=1)
    run_id: str = Field(min_length=1)


_STATE_MAP = {
    RunStatus.ACCEPTED: UserRunState.PENDING,
    RunStatus.QUEUED: UserRunState.PENDING,
    RunStatus.RUNNING: UserRunState.WORKING,
    RunStatus.WAITING_FOR_USER: UserRunState.NEEDS_ATTENTION,
    RunStatus.CANCELLING: UserRunState.CANCELLING,
    RunStatus.SUCCEEDED: UserRunState.COMPLETE,
    RunStatus.PARTIAL: UserRunState.PARTIAL,
    RunStatus.FAILED: UserRunState.FAILED,
    RunStatus.CANCELLED: UserRunState.CANCELLED,
    RunStatus.EXPIRED: UserRunState.EXPIRED,
}

_STATE_MESSAGES = {
    UserRunState.PENDING: "任务已保存，正在等待处理。",
    UserRunState.WORKING: "正在检索来源并整理证据。",
    UserRunState.NEEDS_ATTENTION: "任务需要你的恢复决定。",
    UserRunState.CANCELLING: "正在停止任务，不会启动新的外部调用。",
    UserRunState.COMPLETE: "任务已完成。",
    UserRunState.PARTIAL: "已返回可用结果，仍有明确限制。",
    UserRunState.FAILED: "任务未能完成，请查看恢复建议。",
    UserRunState.CANCELLED: "任务已取消。",
    UserRunState.EXPIRED: "任务已过期，请创建新的任务。",
}

_FIXTURE_STATE_MESSAGES = {
    UserRunState.PENDING: "离线验证已保存，正在等待处理。",
    UserRunState.WORKING: "正在执行离线 Harness 验证。",
    UserRunState.PARTIAL: "离线 Harness 闭环已完成，真实研究能力尚未验证。",
    UserRunState.FAILED: "离线 Harness 验证失败，请查看恢复建议。",
}

_VERIFIED_STATE_MESSAGES = {
    UserRunState.PENDING: "研究任务已保存，正在等待处理。",
    UserRunState.WORKING: "正在检索、核验并整理引用闭合的研究结果。",
    UserRunState.NEEDS_ATTENTION: "付费研究批次结果未知，需要你的恢复决定。",
    UserRunState.CANCELLING: "正在停止研究，不会启动新的模型调用。",
    UserRunState.COMPLETE: "引用核验后的研究结果已完成。",
    UserRunState.PARTIAL: "已返回经过核验的部分研究结果。",
    UserRunState.FAILED: "研究任务未完成，请查看错误与恢复建议。",
    UserRunState.CANCELLED: "研究任务已取消。",
    UserRunState.EXPIRED: "研究任务已过期，请创建新的 Run。",
}

_EVENT_MESSAGES: dict[str, tuple[RunEventKind, str]] = {
    "step_claimed": (RunEventKind.PROGRESS, "已开始处理下一阶段。"),
    "step_succeeded": (RunEventKind.PROGRESS, "已完成一个处理阶段。"),
    "step_failed": (RunEventKind.STATUS, "处理阶段失败，请查看恢复建议。"),
    "attempt_fenced": (RunEventKind.RECOVERY, "检测到中断，旧执行已被隔离。"),
    "cancel_requested": (RunEventKind.STATUS, "已收到取消请求。"),
    "attempt_cancelled": (RunEventKind.STATUS, "当前执行已取消。"),
    "recovery_decision": (RunEventKind.RECOVERY, "已记录你的恢复决定。"),
    "agent_task_assigned": (RunEventKind.PROGRESS, "研究任务已分配给 Agent。"),
    "agent_status_update": (RunEventKind.PROGRESS, "Agent 已提交新的状态或工具结果。"),
    "agent_result_submitted": (RunEventKind.PROGRESS, "Agent 已提交结构化结果。"),
    "agent_needs_input": (RunEventKind.STATUS, "Agent 需要补充输入。"),
    "agent_failure_reported": (RunEventKind.STATUS, "Agent 已报告执行失败。"),
    "agent_terminated": (RunEventKind.STATUS, "Agent 已终止。"),
}


def encode_run_cursor(cursor: RunCursor) -> str:
    payload = _RunCursorPayload(
        created_at=cursor.created_at,
        run_id=cursor.run_id,
    ).model_dump_json()
    return urlsafe_b64encode(payload.encode("utf-8")).rstrip(b"=").decode("ascii")


def decode_run_cursor(value: str) -> RunCursor:
    if not value or len(value) > 1_024:
        raise ValueError("Run cursor is invalid")
    try:
        padding = "=" * (-len(value) % 4)
        decoded = urlsafe_b64decode((value + padding).encode("ascii"))
        payload = _RunCursorPayload.model_validate_json(decoded)
    except (Base64Error, UnicodeEncodeError, ValidationError, ValueError) as exc:
        raise ValueError("Run cursor is invalid") from exc
    return RunCursor(created_at=payload.created_at, run_id=payload.run_id)


def map_run_state(status: RunStatus) -> UserRunState:
    return _STATE_MAP[status]


def map_exception(exc: Exception) -> tuple[int, ApiErrorResponse]:
    if isinstance(exc, RecordNotFound):
        return 404, ApiErrorResponse(
            code="not_found",
            message="请求的记录不存在。",
        )
    if isinstance(exc, IdempotencyConflict):
        return 409, ApiErrorResponse(
            code="idempotency_conflict",
            message="该重复请求标识已用于不同的任务输入。",
            recovery_action="使用新的重复请求标识后重新提交。",
        )
    if isinstance(exc, RecoveryDecisionRequired):
        return 409, ApiErrorResponse(
            code="recovery_decision_required",
            message="外部调用结果未知，需要明确选择重试或失败。",
            recovery_action="查看运行详情并选择一个允许的恢复动作。",
        )
    if isinstance(exc, PersistenceInvariantError):
        return 409, ApiErrorResponse(
            code="invalid_run_state",
            message="当前运行状态不允许此操作。",
            recovery_action="刷新运行状态后按页面提供的动作继续。",
        )
    if isinstance(exc, ArtifactIntegrityError):
        return 503, ApiErrorResponse(
            code="artifact_unavailable",
            message="交付文件无法通过完整性检查。",
            recovery_action="保留当前运行并查看技术详情。",
        )
    if isinstance(exc, TaskRuntimeUnavailable):
        task_suffix = f"（任务类型：{exc.task_kind}）" if exc.task_kind else ""
        return 503, ApiErrorResponse(
            code="service_unavailable",
            message=f"研究任务执行引擎当前不可用{task_suffix}：{exc.message}。",
            recovery_action="请在设置中心配置大模型 Provider 或切换为支持的执行模式。",
        )
    if isinstance(exc, ValueError):
        return 422, ApiErrorResponse(
            code="invalid_request",
            message="请求参数无效。",
        )
    return 500, ApiErrorResponse(
        code="internal_error",
        message="服务暂时无法完成请求。",
        recovery_action="保留运行标识并查看本地日志。",
    )


class WorkbenchQueryService:
    """Compile API views from authoritative persisted state without writes."""

    def __init__(self, repository: SQLiteRuntimeRepository, org_store: Any = None) -> None:
        self.repository = repository
        self.org_store = org_store

    def list_runs(
        self,
        *,
        cursor: str | None = None,
        limit: int = 20,
        lifecycle: str = "active",
        project_id: str | None = None,
        is_favorite: bool | None = None,
        tag: str | None = None,
    ) -> RunPageResponse:
        page = self.repository.list_runs(
            cursor=decode_run_cursor(cursor) if cursor is not None else None,
            limit=limit,
            lifecycle=lifecycle,
        )
        lifecycle_map = self.repository.get_run_lifecycle_map(
            [item.run.run_id for item in page.items]
        )
        annotated = []
        for item in page.items:
            org = self.org_store.get(item.run.run_id) if self.org_store is not None else None
            if project_id is not None:
                item_pid = getattr(org, "project_id", None)
                if project_id == "__unassigned__" and item_pid is not None:
                    continue
                elif project_id != "__unassigned__" and item_pid != project_id:
                    continue
            if is_favorite is not None:
                item_fav = getattr(org, "is_favorite", False)
                if item_fav != is_favorite:
                    continue
            if tag is not None:
                item_tags = getattr(org, "tags", ())
                if tag not in item_tags:
                    continue
            annotated.append(
                _summary(
                    item,
                    lifecycle_map.get(
                        item.run.run_id, ("active", None, None)
                    ),
                    org=org,
                )
            )
        return RunPageResponse(
            items=tuple(annotated),
            next_cursor=(
                encode_run_cursor(page.next_cursor) if page.next_cursor is not None else None
            ),
        )

    def get_run(self, run_id: str) -> RunDetailResponse:
        run = self.repository.get_run(run_id)
        task = self.repository.get_task_for_run(run_id)
        overview = RunOverviewRecord(run=run, task_kind=task.kind, task_input=task.input)
        steps = self.repository.get_steps(run_id)
        budget = self.repository.get_budget_status(run_id)
        try:
            delivery_record = self.repository.get_delivery(run_id)
        except RecordNotFound:
            delivery = None
        else:
            delivery = DeliveryResponse(
                disposition=delivery_record.disposition.value,
                artifact_ids=delivery_record.artifact_refs,
                evidence_ids=delivery_record.evidence_refs,
                limitations=delivery_record.limitations,
                unmet_criteria=delivery_record.unmet_criteria,
                recovery_actions=delivery_record.recovery_actions,
            )
        errors = self.repository.get_errors(run_id)
        error = None
        if errors:
            latest = errors[-1].record
            error = ApiErrorResponse(
                code=latest.code,
                message=latest.user_message,
                recovery_action=latest.recovery_action or None,
                retryable=latest.retryable,
            )
        complete_statuses = {
            StepStatus.SUCCEEDED,
            StepStatus.FAILED,
            StepStatus.CANCELLED,
            StepStatus.SKIPPED,
        }
        lifecycle_map = self.repository.get_run_lifecycle_map([run_id])
        org = self.org_store.get(run_id) if self.org_store is not None else None
        summary = _summary(overview, lifecycle_map.get(run_id, ("active", None, None)), org=org)
        running_step = next((step for step in steps if step.status is StepStatus.RUNNING), None)
        pending_step = next((step for step in steps if step.status is StepStatus.PENDING), None)
        current_step = running_step or pending_step
        last_event_record = self.repository.get_latest_run_event(run_id)
        step_responses = tuple(
            StepResponse(
                step_id=step.step_id,
                kind=step.kind,
                status=step.status.value if hasattr(step.status, "value") else str(step.status),
                attempt=step.attempt,
            )
            for step in steps
        )
        return RunDetailResponse(
            **summary.model_dump(exclude={"delivery_disposition"}),
            delivery_disposition=delivery.disposition if delivery is not None else None,
            progress=ProgressResponse(
                completed_steps=sum(step.status in complete_statuses for step in steps),
                total_steps=len(steps),
                active=any(step.status is StepStatus.RUNNING for step in steps),
                current_phase=_phase_label(current_step.kind) if current_step else "",
                last_event_message=_event_message(last_event_record) if last_event_record else "",
                last_event_at=last_event_record.created_at if last_event_record else None,
                updated_at=run.updated_at,
            ),
            budget=self._budget_response(budget),
            delivery=delivery,
            error=error,
            research_context=_research_context(task.kind, task.input),
        )

    def _budget_response(self, budget) -> BudgetResponse:
        tool_usage = self.repository.get_tool_budget_usage(budget.run_id)
        tool_used_total = budget.actual.tool_calls + tool_usage["tool_calls_used"]
        reserved_total = budget.reserved.tool_calls + tool_usage["tool_calls_reserved"]
        wall_used = tool_usage["wall_clock_seconds_used"]
        wall_reserved = tool_usage["wall_clock_seconds_reserved"]
        return BudgetResponse(
            state=budget.state,
            input_tokens_used=budget.actual.input_tokens,
            output_tokens_used=budget.actual.output_tokens,
            tool_calls_used=tool_used_total,
            retrieval_rounds_used=budget.actual.retrieval_rounds,
            input_tokens_limit=budget.limit.input_tokens,
            output_tokens_limit=budget.limit.output_tokens,
            tool_calls_limit=budget.limit.tool_calls,
            retrieval_rounds_limit=budget.limit.retrieval_rounds,
            estimated_cost_limit=budget.estimated_cost_limit,
            cost_enforcement=budget.cost_enforcement,
            tool_calls_reserved=reserved_total,
            wall_clock_seconds_reserved=wall_reserved,
            tool_calls_remaining=max(0, budget.limit.tool_calls - tool_used_total - reserved_total),
            wall_clock_seconds_remaining=max(0, budget.wall_clock_seconds - wall_used - wall_reserved),
        )

    def get_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        limit: int = 100,
    ) -> RunEventPageResponse:
        state = map_run_state(self.repository.get_run(run_id).status)
        records = self.repository.get_run_events(
            run_id,
            after_event_id=after,
            limit=limit,
        )
        items = tuple(_event(record, state) for record in records)
        return RunEventPageResponse(
            items=items,
            next_after=items[-1].cursor if items else after,
        )

    def get_delivery_artifacts(
        self, run_id: str
    ) -> tuple[ArtifactMetadataResponse, ...]:
        return tuple(
            _artifact_metadata(artifact)
            for artifact in self.repository.get_delivery_artifacts(run_id)
        )

    def read_delivery_artifact(
        self, run_id: str, artifact_id: str
    ) -> tuple[ArtifactMetadataResponse, bytes]:
        artifact = next(
            (
                item
                for item in self.repository.get_delivery_artifacts(run_id)
                if item.artifact_id == artifact_id
            ),
            None,
        )
        if artifact is None:
            raise RecordNotFound("Delivery Artifact not found")
        return _artifact_metadata(artifact), self.repository.artifact_store.read_bytes(
            artifact
        )

    def get_evidence(self, run_id: str, evidence_id: str) -> EvidenceResponse:
        delivery = self.repository.get_delivery(run_id)
        if evidence_id not in delivery.evidence_refs:
            raise RecordNotFound("Evidence not found")
        matches: list[EvidenceResponse] = []
        for step in self.repository.get_steps(run_id):
            if step.kind not in {"rank_candidates", "merge_and_rank", "publish_delivery"}:
                continue
            for artifact in self.repository.get_step_artifacts(step.step_id):
                if artifact.schema_version not in {
                    RANK_CHECKPOINT,
                    DURABLE_RESEARCH_EVIDENCE_SCHEMA,
                }:
                    continue
                matches.extend(self._evidence_matches(artifact, evidence_id))
        if not matches:
            raise PersistenceInvariantError(
                "Delivery Evidence is missing from its registered rank checkpoint"
            )
        first = matches[0]
        if any(item != first for item in matches[1:]):
            raise PersistenceInvariantError(
                "Delivery Evidence has conflicting registered definitions"
            )
        return first

    def readiness(self, *, provider_configured: bool, provider_verified: bool = False) -> ReadinessResponse:
        try:
            database_ready = bool(self.repository.migration_records())
        except Exception:
            database_ready = False
        artifact_root = self.repository.artifact_store.root
        existing_parent = artifact_root
        while not existing_parent.exists() and existing_parent != existing_parent.parent:
            existing_parent = existing_parent.parent
        artifact_ready = existing_parent.is_dir() and os.access(existing_parent, os.W_OK)
        checks = (
            _readiness_check(
                "database",
                database_ready,
                "运行数据库已就绪。",
                "运行数据库不可用。",
                "检查数据目录权限和 schema migration。",
            ),
            _readiness_check(
                "artifact_store",
                artifact_ready,
                "交付文件目录已就绪。",
                "交付文件目录不可写。",
                "检查数据目录权限。",
            ),
            _readiness_check(
                "provider",
                provider_configured and provider_verified,
                "生成和向量服务最近均已连通。",
                "模型服务未通过连通性检查。" if provider_configured else "模型服务配置不完整。",
                "在设置中测试当前生效的生成和向量服务。",
            ),
        )
        return ReadinessResponse(
            status="ready" if all(item.status == "ready" for item in checks) else "not_ready",
            checks=checks,
        )

    def _evidence_matches(
        self, artifact: ArtifactRef, evidence_id: str
    ) -> list[EvidenceResponse]:
        try:
            payload = json.loads(
                self.repository.artifact_store.read_bytes(artifact).decode("utf-8")
            )
            if not isinstance(payload, dict):
                raise ValueError("rank checkpoint must be an object")
            if payload.get("schema_version") not in {
                RANK_CHECKPOINT,
                DURABLE_RESEARCH_EVIDENCE_SCHEMA,
            }:
                raise ValueError("Evidence checkpoint schema mismatch")
            evidence = payload.get("evidence")
            if not isinstance(evidence, list):
                raise ValueError("Evidence checkpoint evidence must be a list")
            return [
                EvidenceResponse.model_validate(item)
                for item in evidence
                if isinstance(item, dict) and item.get("evidence_id") == evidence_id
            ]
        except (
            ArtifactIntegrityError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValidationError,
            ValueError,
        ) as exc:
            raise PersistenceInvariantError(
                "registered Evidence checkpoint is invalid"
            ) from exc


def _summary(
    record: RunOverviewRecord,
    lifecycle: tuple[str, str | None, str | None] = ("active", None, None),
    org: Any = None,
) -> RunSummaryResponse:
    state = map_run_state(record.run.status)
    query = record.task_input.get("query", record.task_input.get("objective"))
    if record.task_kind == "research_fixture":
        status_messages = _FIXTURE_STATE_MESSAGES
    elif record.task_kind in {
        "verified_paper_research",
        "managed_verified_research",
    }:
        status_messages = _VERIFIED_STATE_MESSAGES
    else:
        status_messages = _STATE_MESSAGES
    return RunSummaryResponse(
        run_id=record.run.run_id,
        workflow_version=record.run.workflow_version,
        delivery_disposition=record.delivery_disposition,
        task_id=record.run.task_id,
        task_family=record.task_kind,
        query=query if isinstance(query, str) else "",
        state=state,
        status_message=status_messages.get(state, _STATE_MESSAGES[state]),
        is_terminal=record.run.status.is_terminal,
        created_at=record.run.created_at,
        updated_at=record.run.updated_at,
        lifecycle=lifecycle[0],  # type: ignore[arg-type]
        archived_at=lifecycle[1],
        deleted_at=lifecycle[2],
        is_favorite=getattr(org, "is_favorite", False),
        tags=tuple(getattr(org, "tags", ())),
        last_accessed_at=getattr(org, "last_accessed_at", None),
        project_id=getattr(org, "project_id", None),
        note_ids=tuple(getattr(org, "note_ids", ())),
    )


_PHASE_LABELS: dict[str, str] = {
    "plan_objective": "规划研究目标",
    "rank_candidates": "候选排序与核验",
    "merge_and_rank": "合并排序",
    "execute_research": "执行研究",
    "publish_delivery": "发布交付",
    "analyze_document": "文档分析",
    "research_fixture": "固定流程执行",
}


def _phase_label(step_kind: str) -> str:
    return _PHASE_LABELS.get(step_kind, step_kind)


def _event_message(record) -> str:
    detail = record.detail if isinstance(record.detail, dict) else {}
    message = detail.get("message") or detail.get("status_message") or record.event_type
    return str(message)


def _research_context(task_kind: str, task_input: dict[str, Any]) -> ResearchRunContextResponse:
    if task_kind == "verified_paper_research":
        mode = "single"
        corpus_scope = "已发布本地论文语料 / LanceDB Hybrid + Rerank"
    elif task_kind == "managed_verified_research":
        mode = "managed"
        corpus_scope = "已发布本地论文语料 / Manager 分解 / LanceDB Hybrid + Rerank"
    elif task_kind == "research_fixture":
        mode = "fixture"
        corpus_scope = "离线 Harness fixture"
    elif task_kind == "deep_research":
        mode = "deep"
        corpus_scope = "网络 + 本地语料混合深度研究"
    else:
        mode = "discovery"
        corpus_scope = "外部论文发现"
    max_subquestions = task_input.get("max_subquestions")
    return ResearchRunContextResponse(
        conversation_id=(task_input.get("conversation_id") if isinstance(task_input.get("conversation_id"), str) else None),
        mode=mode,
        corpus_scope=corpus_scope,
        max_subquestions=(max_subquestions if isinstance(max_subquestions, int) else None),
        document_ids=tuple(task_input.get("document_ids") or ()),
        parent_run_id=(task_input.get("parent_run_id") if isinstance(task_input.get("parent_run_id"), str) else None),
        follow_up_question=(task_input.get("follow_up_question") if isinstance(task_input.get("follow_up_question"), str) else None),
    )


def _event(record: RunEventRecord, state: UserRunState) -> RunEventResponse:
    kind, message = _EVENT_MESSAGES.get(
        record.event_type,
        (RunEventKind.PROGRESS, "运行状态已更新。"),
    )
    return RunEventResponse(
        cursor=record.event_id,
        run_id=record.run_id,
        kind=kind,
        state=state,
        message=message,
        created_at=record.created_at,
    )


class LongHorizonSurveySubmitRequest(_ApiModel):
    objective: str = Field(min_length=1, max_length=4000)
    background_context: str = Field(default="", max_length=8000)
    max_sources: int = Field(default=80, ge=5, le=200)
    allow_network: bool = True


class LongHorizonSurveyOutlineResponse(_ApiModel):
    outline_id: str
    objective: str
    background_summary: str
    target_word_count_range: tuple[int, int]
    chapters: list[dict[str, Any]]
    total_probes_count: int


class LongHorizonSurveyReportResponse(_ApiModel):
    report_id: str
    run_id: str = ""
    objective: str
    executive_summary: list[str]
    sections: list[dict[str, Any]]
    evolution_timeline_mermaid: str
    comparison_matrix_markdown: str
    total_word_count: int
    total_sources_cited: int
    citations_ledger: list[dict[str, Any]]
    full_markdown: str


class PaperClassifyRequest(_ApiModel):
    title: str = Field(min_length=1, max_length=500)
    abstract: str = Field(default="", max_length=10000)
    section_headings: list[str] = Field(default_factory=list)
    full_text_sample: str = Field(default="", max_length=20000)


class PaperClassifyResponse(_ApiModel):
    paradigm: str
    confidence: float
    rationale: str
    chapters: list[dict[str, Any]]


class PaperCitationGraphRequest(_ApiModel):
    paper_id: str = Field(default="")
    title: str = Field(min_length=1, max_length=500)
    raw_text: str = Field(default="", max_length=50000)
    doi: str | None = None
    allow_network: bool = True


class PaperCitationGraphResponse(_ApiModel):
    seed_paper_title: str
    seed_paper_id: str
    backward_foundations: list[dict[str, Any]]
    forward_derivatives: list[dict[str, Any]]
    local_references: list[dict[str, Any]]
    mermaid_graph: str


class CrossPaperCompareRequest(_ApiModel):
    papers: list[dict[str, Any]] = Field(min_length=2, max_length=10)


class CrossPaperCompareResponse(_ApiModel):
    entities: list[dict[str, Any]]
    dimension_matrix_markdown: str
    lineage_mermaid_timeline: str
    synthesis_narrative: str


class PaperReadingV2SubmitRequest(_ApiModel):
    paper_id: str = Field(default="", max_length=200)
    title: str = Field(min_length=1, max_length=500)
    raw_text: str = Field(default="", max_length=200000)
    pdf_path: str | None = None
    doi: str | None = None
    section_headings: list[str] = Field(default_factory=list)
    allow_network: bool = True


class PaperReadingV2ReportResponse(_ApiModel):
    paper_id: str
    title: str
    paradigm: str
    outline: dict[str, Any]
    markdown_content: str
    visual_slices: list[dict[str, Any]]
    citation_graph: dict[str, Any] | None = None
    metadata: dict[str, Any]
    created_at: str


class ProjectTutorDissectRequest(_ApiModel):
    project_path: str = Field(min_length=1, max_length=500)
    project_name: str = Field(default="", max_length=120)


class ProjectTutorDissectResponse(_ApiModel):
    project_id: str
    project_name: str
    root_path: str
    mental_model_summary: str
    decisions: list[dict[str, Any]]
    topology_mermaid: str
    dataflow_sequence_mermaid: str
    dependency_cards: list[dict[str, Any]]
    walkthrough_stages: list[dict[str, Any]]
    hygiene_score: int
    executive_verdict: str
    findings_count: int
    full_markdown: str


class ProjectHygieneAuditRequest(_ApiModel):
    project_path: str = Field(min_length=1, max_length=500)
    max_files: int = Field(default=100, ge=1, le=500)


class ProjectHygieneAuditResponse(_ApiModel):
    project_path: str
    hygiene_score: int
    total_findings_count: int
    findings_by_category: dict[str, int]
    findings: list[dict[str, Any]]
    executive_verdict: str




def _artifact_metadata(artifact: ArtifactRef) -> ArtifactMetadataResponse:
    return ArtifactMetadataResponse(
        artifact_id=artifact.artifact_id,
        media_type=artifact.media_type,
        content_hash=artifact.content_hash,
        schema_version=artifact.schema_version,
    )


def _readiness_check(
    name: Literal["database", "artifact_store", "provider"],
    ready: bool,
    ready_message: str,
    failure_message: str,
    recovery_action: str,
) -> ReadinessCheckResponse:
    return ReadinessCheckResponse(
        name=name,
        status="ready" if ready else "not_ready",
        message=ready_message if ready else failure_message,
        recovery_action=None if ready else recovery_action,
    )


__all__ = [
    "ApiErrorResponse",
    "ArtifactContentResponse",
    "ArtifactMetadataResponse",
    "BudgetResponse",
    "DeliveryResponse",
    "DocumentAnalyzeRequest",
    "DocumentAssetDetailResponse",
    "DocumentAssetsResponse",
    "DocumentNoteResponse",
    "DocumentNoteSectionResponse",
    "EvidenceResponse",
    "FixtureResearchTaskRequest",
    "FollowUpResearchTaskRequest",
    "NotePatchRequest",
    "NoteRevisionItem",
    "NoteRevisionsResponse",
    "ProgressResponse",
    "ProviderConfigResponse",
    "ProviderConfigTestRequest",
    "ProviderConfigTestResponse",
    "ProviderConfigUpdateRequest",
    "ProviderConfigUpdateResponse",
    "ReadinessCheckResponse",
    "ReadinessResponse",
    "ResearchTaskAcceptedResponse",
    "ResearchRunContextResponse",
    "ResearchTaskRequest",
    "RunDetailResponse",
    "RunEventKind",
    "RunEventPageResponse",
    "RunEventResponse",
    "RunPageResponse",
    "RunSummaryResponse",
    "UserRunState",
    "WorkbenchConfigResponse",
    "WorkbenchQueryService",
    "VerifiedResearchTaskRequest",
    "ChatAnswerChecks",
    "ChatAnswerResponse",
    "ChatHistoryResponse",
    "ConversationSummary",
    "ConversationDetail",
    "ConversationListResponse",
    "ResearchConversationMessageRequest",
    "ChatMessageRecord",
    "ChatMessageRequest",
    "DeepResearchTaskRequest",
    "MultimodalFusionHitResponse",
    "MultimodalIndexManifestResponse",
    "MultimodalRetrievalHitResponse",
    "MultimodalRetrievalResultResponse",
    "ProjectSummaryResponse",
    "ProjectDetailResponse",
    "ProjectRegisterRequest",
    "ProjectTreeResponse",
    "ProjectFileContentResponse",
    "ProjectAskRequest",
    "ProjectAskResponse",
    "CodingProposalRequest",
    "CodingProposalResponse",
    "CodingApplyRequest",
    "CodingApplyResponse",
    "SemanticBranchDiffResponse",
    "TheoryMappingItem",
    "ArchitectureComponentItem",
    "ArchitectureWalkthroughResponse",
    "AuditFindingItem",
    "ProjectAuditReportResponse",
    "MemoryItemResponse",
    "MemoryListResponse",
    "MemoryCandidateResponse",
    "MemoryCandidateListResponse",
    "CreateMemoryRequest",
    "PinMemoryRequest",
    "MemoryFeedbackRequest",
    "ExpireMemoryRequest",
    "MemoryVacuumResponse",
    "MemoryCandidateActionRequest",
    "ProceduralMemoryExtractRequest",
    "ProceduralMemoryExtractResponse",
    "MemoryEvaluationCaseResult",
    "MemoryEvaluationResponse",
    "RunOrganizationResponse",
    "RunFavoriteRequest",
    "RunTagsRequest",
    "RunProjectRequest",
    "RunLinkNoteRequest",
    "ProjectRunGroupItem",
    "ProjectRunGroupingResponse",
    "ResearchTemplateItemResponse",
    "ResearchTemplateListResponse",
    "ResearchTemplateCreateRequest",
    "ResearchTemplateInstantiateRequest",
    "ContinuationProposalResponse",
    "ContinueResearchRequest",
    "ContinueResearchResponse",
    "RouterRequest",
    "RouterResultResponse",
    "SkillBudgetResponse",
    "SkillSummaryResponse",
    "SkillDetailResponse",
    "SkillCreateRequest",
    "SkillListResponse",
    "SkillExecuteApiRequest",
    "SkillExecuteApiResponse",
    "StepResponse",
    "MCPToolInfoResponse",
    "MCPServerResponse",
    "MCPServerListResponse",
    "CreateMCPServerRequest",
    "MCPToolCallApiRequest",
    "MCPToolCallApiResponse",
    "SkillVersionResponse",
    "SkillVersionListResponse",
    "SkillRollbackRequest",
    "SkillUpdateSchemaRequest",
    "SkillUpdateSchemaResponse",
    "SkillUpdateBudgetRequest",
    "SkillImportMarkdownRequest",
    "MCPProbeResponse",
    "MCPDriftResponse",
    "ComputeSandboxStatusResponse",
    "DAGPausePlanResponse",
    "DAGResumePlanRequest",
    "DAGAppendNodesRequest",
    "DAGAppendNodesResponse",
    "DAGNodeApproveRequest",
    "DAGNodeApproveResponse",
    "DAGTaskNodeApiRequest",
    "DAGTaskNodeApiResponse",
    "DAGPlanApiRequest",
    "DAGPlanValidationResponse",
    "DAGExecutionResultApiResponse",
    "AgentEventApiResponse",
    "AgentEventListResponse",
    "TopicCreateRequest",
    "TopicUpdateRequest",
    "TopicLinkRequest",
    "TopicLocationRequest",
    "TopicSummaryResponse",
    "TopicDetailResponse",
    "TopicListResponse",
    "NoteFromChatRequest",
    "LongHorizonSurveySubmitRequest",
    "LongHorizonSurveyOutlineResponse",
    "LongHorizonSurveyReportResponse",
    "PaperClassifyRequest",
    "PaperClassifyResponse",
    "PaperCitationGraphRequest",
    "PaperCitationGraphResponse",
    "CrossPaperCompareRequest",
    "CrossPaperCompareResponse",
    "PaperReadingV2SubmitRequest",
    "PaperReadingV2ReportResponse",
    "ProjectTutorDissectRequest",
    "ProjectTutorDissectResponse",
    "ProjectHygieneAuditRequest",
    "ProjectHygieneAuditResponse",
    "decode_run_cursor",
    "encode_run_cursor",
    "map_exception",
    "map_run_state",
]
