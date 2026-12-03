import type {
  HealthReady,
  RunSummary,
  RunDetail,
  StepRecord,
  ChatMessage,
  ConversationSummary,
  LibraryDocument,
  LibraryOverview,
  PaperItem,
  ProjectSummary,
  DocumentNote,
  SkillSummary,
  SkillDetail,
  SkillExecuteResult,
  MCPServer,
  DAGExecutionPlan,
  AgentEvent,
  ProjectMessage,
  CodingVerifyResult,
  CodingRevertResult,
  TopicRecord,
  TopicDetail,
  TopicListResponse,
  TopicLinkPayload,
  RunOrganizationRecord,
  ProjectRunGroupingResponse,
  ResearchTaskTemplate,
  ContinuationProposal,
  ContinueResearchResponse,
  ProviderHealthItem,
  ProviderHealthResponse,
  ResetCircuitResponse,
  StructuredRepairRequest,
  StructuredRepairResponse,
  SkillVersion,
  SchemaCompatibilityReport,
  MCPProbeResult,
  MCPDriftResult,
  ComputeSandboxStatus,
  SkillBudget,
  LongHorizonSurveySubmitRequest,
  LongHorizonSurveyOutlineResponse,
  LongHorizonSurveyReportResponse,
  PaperClassifyRequest,
  PaperClassifyResponse,
  PaperCitationGraphRequest,
  PaperCitationGraphResponse,
  CrossPaperCompareRequest,
  CrossPaperCompareResponse,
  PaperReadingV2SubmitRequest,
  PaperReadingV2ReportResponse,
  ProjectTutorDissectRequest,
  ProjectTutorDissectResponse,
  ProjectHygieneAuditRequest,
  ProjectHygieneAuditResponse,
} from "@/types/workbench";

const API_BASE = "";

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: {
      "Content-Type": "application/json",
      ...(options?.headers || {}),
    },
    ...options,
  });
  if (!res.ok) {
    let errorMsg = `HTTP ${res.status} ${res.statusText}`;
    let payload: any = null;
    try {
      const errJson = await res.json();
      payload = errJson;
      if (errJson.message) errorMsg = errJson.message;
      else if (errJson.detail) errorMsg = typeof errJson.detail === "string" ? errJson.detail : JSON.stringify(errJson.detail);
    } catch {
      // ignore
    }
    // A5：携带状态码与原始错误体，调用方可识别 409 冲突等结构化响应。
    const err = new Error(errorMsg) as Error & { status?: number; payload?: any };
    err.status = res.status;
    err.payload = payload;
    throw err;
  }
  return res.json();
}

async function download(path: string, fallbackName: string): Promise<string> {
  const res = await fetch(`${API_BASE}${path}`);
  if (!res.ok) {
    let errorMsg = `HTTP ${res.status} ${res.statusText}`;
    try {
      const errJson = await res.json();
      if (errJson.message) errorMsg = errJson.message;
    } catch {
      // ignore
    }
    throw new Error(errorMsg);
  }
  const disposition = res.headers.get("Content-Disposition") || "";
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i);
  const plainMatch = disposition.match(/filename="?([^";]+)"?/i);
  const filename = utf8Match ? decodeURIComponent(utf8Match[1]) : plainMatch ? plainMatch[1] : fallbackName;
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  return filename;
}

export const api = {
  // Health & Config
  getHealthReady: () => request<HealthReady>("/api/v1/health/ready"),
  getConfig: () => request<any>("/api/v1/config"),
  // A1 全局搜索：跨类型 FTS5 检索与原文定位
  globalSearch: (
    q: string,
    opts?: { types?: string; limit?: number; includeArchived?: boolean },
  ) => {
    const params = new URLSearchParams({ q });
    if (opts?.types) params.set("types", opts.types);
    if (opts?.limit) params.set("limit", String(opts.limit));
    if (opts?.includeArchived) params.set("include_archived", "true");
    return request<{
      query: string;
      total: number;
      items: Array<{
        result_id: string;
        object_type: string;
        object_id: string;
        type_label: string;
        title: string;
        snippet: string;
        match_reason: string;
        updated_at: string;
        locator: Record<string, any>;
        deep_link: string;
        score: number;
      }>;
    }>(`/api/v1/search?${params.toString()}`);
  },
  searchLocate: (resultId: string) =>
    request<{
      result_id: string;
      object_type: string;
      object_id: string;
      type_label: string;
      locator: Record<string, any>;
      deep_link: string;
    }>(`/api/v1/search/${encodeURIComponent(resultId)}/locate`),
  // A5：后端合同为 PUT /api/v1/config/provider（字段与 ProviderConfigUpdateRequest 对齐，
  // extra="forbid"，不得携带多余字段）。
  updateProviderConfig: (data: {
    base_url: string;
    api_key?: string;
    model: string;
    embedding_model?: string;
    reranker_model?: string;
    engine_model?: string;
  }) =>
    request<{ requires_restart: boolean; message: string; provider: any }>("/api/v1/config/provider", {
      method: "PUT",
      body: JSON.stringify(data),
    }),
  testProviderConfig: (data: { base_url?: string; api_key?: string; model?: string; embedding_model?: string }) =>
    request<{
      ok: boolean;
      message: string;
      latency_ms?: number | null;
      embedding?: {
        attempted: boolean;
        ok?: boolean | null;
        message: string;
        latency_ms?: number | null;
        dimensions?: number | null;
        input_tokens?: number | null;
      } | null;
    }>("/api/v1/config/provider/test", { method: "POST", body: JSON.stringify(data) }),

  // Overview Stats
  getOverviewStats: () =>
    request<{
      runs: {
        total: number;
        complete: number;
        partial: number;
        working: number;
        failed: number;
        cancelled: number;
        success_rate: number | null;
      };
      corpus: {
        total_documents: number;
        arxiv_papers: number;
        local_pdf: number;
        local_md: number;
        indexed_documents: number;
        visual_assets: number;
      };
      corpus_scope: string;
      provider_ok: boolean;
    }>("/api/v1/overview/stats"),

  // Runs / Research
  getRuns: (limit = 50, lifecycle = "active") =>
    request<{ items: RunSummary[] }>(`/api/v1/runs?limit=${limit}&lifecycle=${encodeURIComponent(lifecycle)}`),
  setRunLifecycle: (runId: string, action: "archive" | "delete" | "restore") =>
    request<{ run_id: string; lifecycle: string }>(`/api/v1/runs/${runId}/lifecycle`, {
      method: "POST",
      body: JSON.stringify({ action }),
    }),
  getRunDetail: (runId: string) => request<RunDetail>(`/api/v1/runs/${runId}`),
  getArtifactContent: (runId: string, artifactId: string) =>
    request<{ artifact: any; content: string }>(`/api/v1/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}/content`),
  getEvidence: (evidenceId: string, runId?: string) =>
    request<any>(
      `/api/v1/evidence/${encodeURIComponent(evidenceId)}${
        runId ? `?run_id=${encodeURIComponent(runId)}` : ""
      }`
    ),
  createResearchTask: (data: { query: string; topics?: string[]; max_results?: number }) =>
    request<{ task_id: string; run_id: string }>("/api/v1/tasks/research", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  createVerifiedResearchTask: (data: {
    objective: string;
    mode?: "single" | "managed";
    max_subquestions?: number;
    document_ids?: string[];
  }) =>
    request<{ task_id: string; run_id: string; state: string }>("/api/v1/tasks/verified-research", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  createFixtureTask: (data: { objective: string; idempotency_key?: string }) =>
    request<{ task_id: string; run_id: string }>("/api/v1/tasks/research-fixture", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  retryRun: (runId: string) =>
    request<RunDetail>(`/api/v1/runs/${encodeURIComponent(runId)}/resume`, {
      method: "POST",
      body: JSON.stringify({ decision: "retry_unknown_external" }),
    }),
  failRun: (runId: string) =>
    request<RunDetail>(`/api/v1/runs/${encodeURIComponent(runId)}/resume`, {
      method: "POST",
      body: JSON.stringify({ decision: "fail_unknown_external" }),
    }),
  cancelRun: (runId: string) =>
    request<RunDetail>(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
      method: "POST",
    }),
  getRunSteps: (runId: string) =>
    request<{ run_id: string; items: StepRecord[]; count: number }>(`/api/v1/runs/${encodeURIComponent(runId)}/steps`),
  rerunRun: (runId: string) => request<{ run_id: string }>(`/api/v1/runs/${encodeURIComponent(runId)}/rerun`, { method: "POST" }),
  followUpRun: (runId: string, query: string) =>
    request(`/api/v1/runs/${encodeURIComponent(runId)}/follow-up`, {
      method: "POST",
      body: JSON.stringify({ question: query, query }),
    }),

  // Export (P6-A1)
  exportRun: (runId: string, format: "markdown" | "bibtex" | "json" | "zip") =>
    download(
      `/api/v1/runs/${encodeURIComponent(runId)}/export?format=${format}`,
      `${runId}.${format === "markdown" ? "md" : format === "bibtex" ? "bib" : format}`
    ),
  exportRunEvidence: (runId: string, evidenceId: string, format: "markdown" | "json") =>
    download(
      `/api/v1/runs/${encodeURIComponent(runId)}/evidence/${encodeURIComponent(evidenceId)}/export?format=${format}`,
      `${evidenceId}.${format === "markdown" ? "md" : "json"}`
    ),
  exportChatAnswer: (messageId: string, format: "markdown" | "json") =>
    download(
      `/api/v1/chat/messages/${encodeURIComponent(messageId)}/export?format=${format}`,
      `${messageId}.${format === "markdown" ? "md" : "json"}`
    ),
  exportNote: (noteId: string, format: "markdown" | "json") =>
    download(
      `/api/v1/notes/${encodeURIComponent(noteId)}/export?format=${format}`,
      `${noteId}.${format === "markdown" ? "md" : "json"}`
    ),

  // Run events SSE (P6-A3): cursor-tracked subscription with replay on reconnect.
  // The server replays every event after `after` from persistent run_events, so a
  // reconnect with the last seen cursor neither misses nor duplicates key events.
  subscribeRunEvents: (
    runId: string,
    handlers: {
      onEvent?: (event: { cursor: number; kind: string; state?: string; message?: string; created_at?: string }) => void;
      onTerminal?: (state?: string) => void;
      onOpen?: () => void;
    }
  ): (() => void) => {
    let cursor = 0;
    let source: EventSource | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let closed = false;

    const open = () => {
      if (closed) return;
      source = new EventSource(
        `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${cursor}`
      );
      source.onopen = () => handlers.onOpen?.();
      const handleRaw = (raw: MessageEvent) => {
        try {
          const data = JSON.parse(raw.data);
          if (typeof data.cursor === "number" && data.cursor > cursor) cursor = data.cursor;
          handlers.onEvent?.(data);
          if (["complete", "partial", "failed", "cancelled", "expired"].includes(data.state)) {
            handlers.onTerminal?.(data.state);
            closed = true;
            source?.close();
          }
        } catch {
          // ignore malformed frames
        }
      };
      source.onmessage = handleRaw;
      for (const kind of ["progress", "status", "recovery"]) {
        source.addEventListener(kind, handleRaw as EventListener);
      }
      source.onerror = () => {
        source?.close();
        if (!closed) {
          // 断线重连：带最后游标重开，服务端从 run_events 表补发
          reconnectTimer = setTimeout(open, 2000);
        }
      };
    };
    open();
    return () => {
      closed = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      source?.close();
    };
  },

  // Chat & Conversations
  getConversations: (status = "active") =>
    request<{ items: ConversationSummary[] }>(`/api/v1/conversations?status=${encodeURIComponent(status)}`),
  renameConversation: (convId: string, title: string) =>
    request<{ conversation_id: string; title: string; updated_at: string }>(
      `/api/v1/conversations/${encodeURIComponent(convId)}`,
      { method: "PATCH", body: JSON.stringify({ title }) }
    ),
  deleteConversation: (convId: string) =>
    request<{ conversation_id: string; lifecycle: string }>(`/api/v1/conversations/${encodeURIComponent(convId)}`, { method: "DELETE" }),
  restoreConversation: (convId: string) =>
    request<{ conversation_id: string; lifecycle: string }>(`/api/v1/conversations/${encodeURIComponent(convId)}/restore`, { method: "POST" }),
  setConversationLifecycle: (convId: string, action: "archive" | "delete" | "restore") =>
    request<{ conversation_id: string; lifecycle: string }>(
      action === "delete"
        ? `/api/v1/conversations/${encodeURIComponent(convId)}`
        : `/api/v1/conversations/${encodeURIComponent(convId)}/${action}`,
      { method: action === "delete" ? "DELETE" : "POST" }
    ),
  getConversationDetail: (convId: string) =>
    request<{
      conversation_id: string;
      title: string;
      active_mode: string;
      updated_at: string;
      messages: ChatMessage[];
    }>(`/api/v1/conversations/${encodeURIComponent(convId)}`),
  sendChat: (data: {
    question: string;
    conversation_id?: string;
    mode?: string;
    web_search?: boolean;
    thinking_depth?: "quick" | "deep" | "rigorous";
    document_ids?: string[];
  }) =>
    request<any>("/api/v1/chat", { method: "POST", body: JSON.stringify(data) }),

  // Memory
  getMemories: (params?: { scope?: string; target_id?: string; category?: string; status?: string; limit?: number }) => {
    const search = new URLSearchParams();
    if (params?.scope) search.set("scope", params.scope);
    if (params?.target_id) search.set("target_id", params.target_id);
    if (params?.category) search.set("category", params.category);
    if (params?.status) search.set("status", params.status);
    if (params?.limit) search.set("limit", String(params.limit));
    const query = search.toString();
    return request<{ items: any[]; total: number }>(`/api/v1/memories${query ? `?${query}` : ""}`);
  },
  recallMemories: (query: string, projectId?: string, limit?: number) =>
    request<{ query: string; items: any[]; semantic_available: boolean; index_error?: string | null }>(
      `/api/v1/memories/recall?query=${encodeURIComponent(query)}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ""}${limit ? `&limit=${limit}` : ""}`
    ),
  actOnMemoryCandidate: (candidateId: string, action: "approve" | "reject") =>
    request<{ ok: boolean; action: string; memory_id?: string; memory?: any; candidate_id?: string }>(
      `/api/v1/memories/candidates/${encodeURIComponent(candidateId)}/action`,
      { method: "POST", body: JSON.stringify({ action }) }
    ),
  deleteMemory: (memoryId: string) =>
    request<{ ok: boolean; memory_id: string }>(`/api/v1/memories/${encodeURIComponent(memoryId)}`, { method: "DELETE" }),
  pinMemory: (memoryId: string, isPinned = true) =>
    request<any>(`/api/v1/memories/${encodeURIComponent(memoryId)}/pin`, {
      method: "POST",
      body: JSON.stringify({ is_pinned: isPinned }),
    }),
  feedbackMemory: (memoryId: string, feedback: -1 | 0 | 1) =>
    request<any>(`/api/v1/memories/${encodeURIComponent(memoryId)}/feedback`, {
      method: "POST",
      body: JSON.stringify({ user_feedback: feedback }),
    }),
  expireMemory: (memoryId: string, expiresAt: string | null) =>
    request<any>(`/api/v1/memories/${encodeURIComponent(memoryId)}/expire`, {
      method: "POST",
      body: JSON.stringify({ expires_at: expiresAt }),
    }),
  vacuumMemories: () =>
    request<{ purged_vectors_count: number; active_memories_count: number }>("/api/v1/memories/vacuum", {
      method: "POST",
    }),
  extractProceduralMemory: (data: { run_id: string; project_id?: string; user_id?: string; user_marked_useful?: boolean; category?: string }) =>
    request<{ eligible: boolean; run_id: string; candidates: any[]; reason: string; missing_criteria?: string[] }>(
      "/api/v1/memories/procedural/extract",
      {
        method: "POST",
        body: JSON.stringify(data),
      }
    ),
  evaluateMemories: () =>
    request<{
      passed: boolean;
      total_cases: number;
      passed_cases: number;
      recall_at_1: number;
      recall_at_3: number;
      recall_at_5: number;
      mrr: number;
      unrelated_injection_rate: number;
      cross_project_leak_rate: number;
      expired_recall_rate: number;
      conflict_detection_rate: number;
      mean_injected_chars: number;
      estimated_injected_tokens: number;
      mean_latency_ms: number;
      p95_latency_ms: number;
      provider_calls_count: number;
      case_results: Array<{
        case_id: string;
        dimension: string;
        query: string;
        passed: boolean;
        recalled_ids: string[];
        score: number;
        reason: string;
      }>;
    }>("/api/v1/memories/evaluate", { method: "POST" }),

  // Library
  getDocuments: (status = "active") =>
    request<LibraryOverview>(`/api/v1/library?status=${encodeURIComponent(status)}`),
  setDocumentLifecycle: (documentId: string, action: "archive" | "delete" | "restore") =>
    request<{ document_id: string; lifecycle: string }>(
      `/api/v1/library/documents/${encodeURIComponent(documentId)}/lifecycle`,
      { method: "POST", body: JSON.stringify({ action }) }
    ),
  uploadLibraryDocument: (file: File) =>
    request<{ status: string; document_id: string }>(`/api/v1/library/documents?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      headers: {
        "Content-Type": file.type || "application/octet-stream",
      },
      body: file,
    }),
  reindexLibraryDocument: (documentId: string) =>
    request<{ status: string; document_id?: string; added_count?: number }>(
      `/api/v1/library/documents/${encodeURIComponent(documentId)}/index`,
      { method: "POST" }
    ),
  batchLibraryDocuments: (documentIds: string[], action: "index" | "remove") =>
    request<{
      status: string;
      action: string;
      document_count: number;
      indexed_count?: number;
      deleted_count?: number;
      failures?: Array<{ document_id: string; error: string }>;
    }>("/api/v1/library/documents/batch", {
      method: "POST",
      body: JSON.stringify({ document_ids: documentIds, action }),
    }),
  searchPapers: (params: Record<string, string>) => {
    const qs = new URLSearchParams(params).toString();
    return request<{ items: any[]; total?: number; deduplicated_count?: number; sources?: any[] }>(
      `/api/v1/library/papers/search?${qs}`,
      { method: "POST" }
    ).then((res) => {
      const items: PaperItem[] = (res.items || []).map((p: any) => ({
        id: p.paper_id || p.id,
        title: p.title || "未命名论文",
        authors: p.authors || [],
        doi: p.doi,
        arxiv_id: p.arxiv_id,
        abstract: p.summary || p.abstract || "",
        url: (p.landing_urls && p.landing_urls[0]) || (p.pdf_candidates && p.pdf_candidates[0]?.url) || p.url || "",
        published_year: p.year || (p.published ? parseInt(p.published.slice(0, 4)) : undefined),
        source: Array.isArray(p.sources) ? p.sources.join(", ") : (p.source || "arXiv/OpenAlex"),
        raw_paper: p,
      }));
      return {
        items,
        total: res.deduplicated_count ?? res.total ?? items.length,
        sources: res.sources,
      };
    });
  },
  importPaper: (paper: any, action: "fulltext" | "metadata" = "fulltext") =>
    request<{ status: string; paper_id?: string; document_id?: string; message?: string }>(
      "/api/v1/library/papers",
      {
        method: "POST",
        body: JSON.stringify({ action, paper: paper.raw_paper || paper }),
      }
    ),

  // Document Notes
  listNotes: () => request<{ items: any[]; total: number }>("/api/v1/notes"),
  getDocumentNote: (noteId: string) => request<DocumentNote>(`/api/v1/notes/${encodeURIComponent(noteId)}`),
  getLatestDocumentNote: (docId: string) => request<DocumentNote>(`/api/v1/documents/${encodeURIComponent(docId)}/note`),
  getDocumentNoteRevisions: (noteId: string) => request<{ note_id: string; revisions: any[] }>(`/api/v1/notes/${encodeURIComponent(noteId)}/revisions`),
  analyzeDocument: (docId: string, options?: { path?: string; focus?: string; title?: string }) =>
    request<DocumentNote>("/api/v1/documents/analyze", {
      method: "POST",
      body: JSON.stringify({ document_id: docId, ...options }),
    }),
  // A5 修复：后端 NotePatchRequest 契约字段是 instruction（此前发 patch_prompt
  // 会被 extra="forbid" 契约 422 拒绝，UI 修订从未成功过）。
  patchDocumentNote: (noteId: string, instruction: string, targetVersion = 1, quoteAnchor?: {
    document_id: string;
    quote: string;
    page?: number;
    segment_id?: string;
    asset_id?: string;
    unanchored?: boolean;
  }) =>
    request<DocumentNote>(`/api/v1/notes/${encodeURIComponent(noteId)}/patch`, {
      method: "POST",
      body: JSON.stringify({ instruction, target_version: targetVersion, quote_anchor: quoteAnchor ?? null }),
    }),
  // A2 研读联动：文档分段（含页码定位），供阅读窗格与选择引用锚点使用
  getDocumentSegments: (docId: string) =>
    request<{ document_id: string; metadata?: LibraryDocument; segments: Array<{ segment_id: string; ordinal: number; text: string; locator: Record<string, any> }> }>(
      `/api/v1/library/documents/${encodeURIComponent(docId)}`
    ),
  saveNoteToResearch: (noteId: string) =>
    request<{ task_id: string; run_id: string; status: string; report_artifact_id: string; title: string; message: string }>(
      `/api/v1/notes/${encodeURIComponent(noteId)}/save-to-research`,
      { method: "POST" }
    ),
  createNoteFromChat: (data: {
    conversation_id?: string;
    message_id?: string;
    document_id?: string;
    title?: string;
    content: string;
    citations?: any[];
    topic_id?: string;
  }) =>
    request<DocumentNote>("/api/v1/notes/from-chat", {
      method: "POST",
      body: JSON.stringify(data),
    }),

  // Multimodal RAG & Visual Assets
  searchLibraryMultimodal: (query: string, topK = 10, imageK = 5) =>
    request<{
      query: string;
      text_hits_count: number;
      image_hits_count: number;
      fusion_strategy: string;
      fused_hits: Array<{
        hit_id: string;
        score: number;
        rank: number;
        modality: "text" | "image";
        source_snapshot_id: string;
        locator: Record<string, any>;
        text: string;
        asset_id?: string;
        artifact_ref?: string;
        thumbnail_artifact_ref?: string;
        page?: number;
        bbox?: number[];
        parent_chunk_ids?: string[];
      }>;
    }>(`/api/v1/library/search?query=${encodeURIComponent(query)}&top_k=${topK}&image_k=${imageK}`, {
      method: "POST",
    }),
  getLibraryAssets: (params?: { documentId?: string; assetType?: string; limit?: number }) => {
    const sp = new URLSearchParams();
    if (params?.documentId) sp.append("document_id", params.documentId);
    if (params?.assetType) sp.append("asset_type", params.assetType);
    if (params?.limit) sp.append("limit", params.limit.toString());
    const qs = sp.toString();
    return request<{ total: number; items: any[] }>(`/api/v1/library/assets${qs ? `?${qs}` : ""}`);
  },
  getDocumentAssets: (documentId: string) =>
    request<{ document_id: string; asset_count: number; items: any[] }>(
      `/api/v1/library/documents/${encodeURIComponent(documentId)}/assets`
    ),

  // Projects
  getProjects: () => request<ProjectSummary[]>("/api/v1/projects"),
  createProject: (data: { name: string; root_path?: string; root_paths?: string[]; description?: string }) =>
    request<any>("/api/v1/projects", { method: "POST", body: JSON.stringify(data) }),
  browseFolder: (initialDir?: string) =>
    request<{ path: string | null }>(
      `/api/v1/projects/browse-folder${initialDir ? `?initial_dir=${encodeURIComponent(initialDir)}` : ""}`,
      { method: "POST" }
    ),
  getProjectDetail: (projectId: string) => request<any>(`/api/v1/projects/${projectId}`),
  getProjectTree: (projectId: string) => request<any>(`/api/v1/projects/${projectId}/tree`),
  getProjectSourceGuide: (projectId: string) =>
    request<import("@/types/workbench").ProjectSourceGuide>(`/api/v1/projects/${encodeURIComponent(projectId)}/source-guide`),
  getProjectFile: (projectId: string, filePath: string) =>
    request<any>(`/api/v1/projects/${projectId}/file?path=${encodeURIComponent(filePath)}`),
  getFsDrives: () => request<{ drives: string[]; quick_roots: string[] }>("/api/v1/projects/fs-drives"),
  getFsDirs: (path: string) =>
    request<{ path: string; parent?: string | null; exists: boolean; error?: string; dirs: Array<{ name: string; path: string }> }>(
      `/api/v1/projects/fs-dirs?path=${encodeURIComponent(path)}`
    ),
  getProjectSemanticDiff: (projectId: string, compareBranch?: string) =>
    request<any>(
      `/api/v1/projects/${projectId}/git/semantic-diff${compareBranch ? `?compare_branch=${encodeURIComponent(compareBranch)}` : ""}`
    ),
  proposeProjectCoding: (projectId: string, prompt: string, targetFile?: string) =>
    request<any>(`/api/v1/projects/${projectId}/coding/propose`, {
      method: "POST",
      body: JSON.stringify({
        prompt,
        instruction: prompt,
        target_file: targetFile || "",
      }),
    }),
  applyProjectCoding: (projectId: string, proposalOrId: string | any) => {
    const payload =
      typeof proposalOrId === "string"
        ? { proposal_id: proposalOrId }
        : {
            proposal_id: proposalOrId.proposal_id,
            target_file: proposalOrId.target_file,
            expected_hash: proposalOrId.original_hash,
            proposed_content: proposalOrId.proposed_content,
          };
    return request<any>(`/api/v1/projects/${projectId}/coding/apply`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  verifyProjectCoding: (projectId: string, proposalId: string, command?: string) =>
    request<CodingVerifyResult>(`/api/v1/projects/${encodeURIComponent(projectId)}/coding/verify`, {
      method: "POST",
      body: JSON.stringify({ proposal_id: proposalId, command }),
    }),
  revertProjectCoding: (projectId: string, proposalId: string) =>
    request<CodingRevertResult>(`/api/v1/projects/${encodeURIComponent(projectId)}/coding/revert`, {
      method: "POST",
      body: JSON.stringify({ proposal_id: proposalId }),
    }),
  getProjectMessages: (projectId: string) =>
    request<{ project_id: string; items: ProjectMessage[] }>(
      `/api/v1/projects/${encodeURIComponent(projectId)}/messages`
    ),
  saveProjectMessage: (projectId: string, message: Partial<ProjectMessage>) =>
    request<ProjectMessage>(`/api/v1/projects/${encodeURIComponent(projectId)}/messages`, {
      method: "POST",
      body: JSON.stringify(message),
    }),
  getProjectWalkthrough: (projectId: string) =>
    request<{
      project_id: string;
      overview: string;
      components: Array<{
        name: string;
        layer: string;
        files: string[];
        responsibilities: string;
        dependencies: string[];
      }>;
      mermaid_topology: string;
      data_flow_description: string;
      theory_mappings: Array<{
        concept: string;
        paper_reference: string;
        code_symbol: string;
        file_path: string;
        line_number: number;
        description: string;
        design_rationale: string;
      }>;
      dependencies_analysis: Record<string, any>;
    }>(`/api/v1/projects/${encodeURIComponent(projectId)}/walkthrough`),
  getProjectAudit: (projectId: string) =>
    request<{
      report_id: string;
      project_id: string;
      summary: string;
      implementation_score: number;
      health_score: number;
      status_counts: Record<string, number>;
      findings: Array<{
        finding_id: string;
        category: string;
        severity: "critical" | "high" | "medium" | "low" | "info";
        title: string;
        description: string;
        target_file: string;
        line_number: number;
        snippet: string;
        recommendation: string;
        implementation_status: string;
      }>;
    }>(`/api/v1/projects/${encodeURIComponent(projectId)}/audit`),
  askProject: (
    projectId: string,
    question: string,
    context?: { current_file?: string; selected_snippet?: string; source_version?: string }
  ) =>
    request<{
      project_id: string;
      answer_markdown: string;
      cited_files: string[];
      git_evidence: any;
      risks_and_recommendations: string[];
    }>(`/api/v1/projects/${encodeURIComponent(projectId)}/ask`, {
      method: "POST",
      body: JSON.stringify({
        question,
        current_file: context?.current_file,
        selected_snippet: context?.selected_snippet,
        source_version: context?.source_version,
      }),
    }),
  getProjectLearningGuide: (projectId: string) =>
    request<{
      project_id: string;
      project_name: string;
      project_type: string;
      framework: string;
      primary_language: string;
      total_files: number;
      total_lines: number;
      mental_model: string;
      design_philosophy: string;
      onboarding_roadmap: Array<{
        step_number: number;
        title: string;
        description: string;
        target_files: string[];
        reading_focus: string;
        estimated_minutes: number;
      }>;
      lexicon: Array<{
        name: string;
        kind: string;
        file_path: string;
        line: number;
        summary: string;
      }>;
      vibe_coding_tips: string[];
      architecture_overview: string[];
      entrypoints: string[];
    }>(`/api/v1/projects/${encodeURIComponent(projectId)}/learning-guide`),

  askProjectLearning: (projectId: string, question: string) =>
    request<{
      project_id: string;
      question: string;
      answer: string;
    }>(`/api/v1/projects/${encodeURIComponent(projectId)}/ask-learning`, {
      method: "POST",
      body: JSON.stringify({ question }),
    }),

  // Skills Studio (P5.1 + Gate D1)
  getSkills: () => request<{ items: SkillSummary[]; count: number }>("/api/v1/skills"),
  getSkill: (skillId: string) => request<SkillDetail>(`/api/v1/skills/${encodeURIComponent(skillId)}`),
  getSkillVersions: (skillId: string) =>
    request<{ items: SkillVersion[]; total: number }>(`/api/v1/skills/${encodeURIComponent(skillId)}/versions`),
  rollbackSkill: (skillId: string, targetVersion: string) =>
    request<SkillDetail>(`/api/v1/skills/${encodeURIComponent(skillId)}/rollback`, {
      method: "POST",
      body: JSON.stringify({ target_version: targetVersion }),
    }),
  updateSkillSchema: (
    skillId: string,
    payload: { new_schema: Record<string, any>; new_version?: string; change_summary?: string }
  ) =>
    request<{ skill: SkillDetail; compatible: boolean; breaking_changes: string[]; warnings: string[] }>(
      `/api/v1/skills/${encodeURIComponent(skillId)}/schema`,
      {
        method: "PUT",
        body: JSON.stringify(payload),
      }
    ),
  updateSkillBudget: (
    skillId: string,
    payload: { budget: Partial<SkillBudget>; change_summary?: string }
  ) =>
    request<SkillDetail>(`/api/v1/skills/${encodeURIComponent(skillId)}/budget`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  importSkillMarkdown: (content: string) =>
    request<SkillDetail>("/api/v1/skills/import-markdown", {
      method: "POST",
      body: JSON.stringify({ content }),
    }),
  createSkill: (data: Record<string, any>) =>
    request<SkillDetail>("/api/v1/skills", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  executeSkill: (skillId: string, inputs: Record<string, any>) =>
    request<SkillExecuteResult>(`/api/v1/skills/${encodeURIComponent(skillId)}/execute`, {
      method: "POST",
      body: JSON.stringify({ inputs }),
    }),

  // MCP Gateway (P5.2 / P5.3 + Gate D1)
  getMcpServers: () => request<{ items: MCPServer[]; count: number }>("/api/v1/mcp/servers"),
  registerMcpServer: (data: Partial<MCPServer>) =>
    request<MCPServer>("/api/v1/mcp/servers", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  deleteMcpServer: (serverId: string) =>
    request<any>(`/api/v1/mcp/servers/${encodeURIComponent(serverId)}`, { method: "DELETE" }),
  syncMcpServer: (serverId: string) =>
    request<MCPServer>(`/api/v1/mcp/servers/${encodeURIComponent(serverId)}/sync`, { method: "POST" }),
  probeMcpServer: (serverId: string) =>
    request<MCPProbeResult>(`/api/v1/mcp/servers/${encodeURIComponent(serverId)}/probe`, { method: "POST" }),
  checkMcpServerDrift: (serverId: string) =>
    request<MCPDriftResult>(`/api/v1/mcp/servers/${encodeURIComponent(serverId)}/drift`),

  // Compute Sandbox Status (Gate D1)
  getComputeSandboxStatus: () => request<ComputeSandboxStatus>("/api/v1/tools/compute/sandbox-status"),

  // DAG & Multi-Agent Orchestration (P5.4 + Gate C3)
  validateDagPlan: (data: { objective: string; tasks: any[] }) =>
    request<{ valid: boolean; execution_order: string[][]; errors: string[] }>("/api/v1/dag/plans/validate", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  executeDagPlan: (data: { objective: string; tasks: any[]; run_id?: string; max_concurrency?: number }) =>
    request<DAGExecutionPlan>("/api/v1/dag/plans/execute", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  pauseDagPlan: (planId: string) =>
    request<{ plan_id: string; status: string; is_paused: boolean }>(`/api/v1/dag/plans/${encodeURIComponent(planId)}/pause`, {
      method: "POST",
    }),
  resumeDagPlan: (planId: string, maxConcurrency = 3) =>
    request<DAGExecutionPlan>(`/api/v1/dag/plans/${encodeURIComponent(planId)}/resume`, {
      method: "POST",
      body: JSON.stringify({ max_concurrency: maxConcurrency }),
    }),
  appendDagNodes: (planId: string, nodes: any[]) =>
    request<{ plan_id: string; appended_node_ids: string[] }>(`/api/v1/dag/plans/${encodeURIComponent(planId)}/append-nodes`, {
      method: "POST",
      body: JSON.stringify({ nodes }),
    }),
  approveDagNode: (
    planId: string,
    nodeId: string,
    decision: "approved" | "rejected",
    approvedBy = "user",
    comment = ""
  ) =>
    request<{ plan_id: string; node_id: string; decision: string; approved: boolean }>(
      `/api/v1/dag/plans/${encodeURIComponent(planId)}/nodes/${encodeURIComponent(nodeId)}/approve`,
      {
        method: "POST",
        body: JSON.stringify({ decision, approved_by: approvedBy, comment }),
      }
    ),
  getDagPlanStatus: (planId: string) =>
    request<any>(`/api/v1/dag/plans/${encodeURIComponent(planId)}/status`),
  getAgentEvents: (runId: string) =>
    request<{ items: AgentEvent[]; count: number }>(`/api/v1/runs/${encodeURIComponent(runId)}/agent-events`),

  // Research Topics (Gate 5 U21)
  getTopics: () => request<TopicListResponse>("/api/v1/topics"),
  getTopic: (topicId: string) => request<TopicDetail>(`/api/v1/topics/${encodeURIComponent(topicId)}`),
  createTopic: (payload: {
    name: string;
    objective?: string;
    description?: string;
    tags?: string[];
    document_ids?: string[];
    note_ids?: string[];
    run_ids?: string[];
    project_ids?: string[];
    conversation_ids?: string[];
  }) => request<TopicDetail>("/api/v1/topics", { method: "POST", body: JSON.stringify(payload) }),
  updateTopic: (topicId: string, payload: {
    name?: string;
    objective?: string;
    description?: string;
    tags?: string[];
  }) => request<TopicRecord>(`/api/v1/topics/${encodeURIComponent(topicId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  }),
  deleteTopic: (topicId: string) =>
    request<{ deleted: boolean; topic_id: string; message: string }>(
      `/api/v1/topics/${encodeURIComponent(topicId)}`,
      { method: "DELETE" }
    ),
  linkTopicObject: (topicId: string, payload: TopicLinkPayload) =>
    request<TopicDetail>(`/api/v1/topics/${encodeURIComponent(topicId)}/link`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateTopicLocation: (topicId: string, location: { section: string; object_id?: string; label?: string }) =>
    request<TopicRecord>(`/api/v1/topics/${encodeURIComponent(topicId)}/location`, {
      method: "POST",
      body: JSON.stringify(location),
    }),

  // Research Task Organization (P7-A4)
  getRunOrganization: (runId: string) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/organization`),
  setRunFavorite: (runId: string, isFavorite?: boolean) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/favorite`, {
      method: "POST",
      body: JSON.stringify(isFavorite !== undefined ? { is_favorite: isFavorite } : {}),
    }),
  updateRunTags: (runId: string, payload: { tags?: string[]; action?: "set" | "add" | "remove"; tag?: string }) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/tags`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  touchRun: (runId: string) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/touch`, {
      method: "POST",
    }),
  assignRunProject: (runId: string, projectId: string | null) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/project`, {
      method: "POST",
      body: JSON.stringify({ project_id: projectId }),
    }),
  linkRunNote: (runId: string, payload: { note_id: string; action: "link" | "unlink" }) =>
    request<RunOrganizationRecord>(`/api/v1/research/runs/${encodeURIComponent(runId)}/link-note`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getRunsByProject: () =>
    request<ProjectRunGroupingResponse>("/api/v1/research/runs/by-project"),
  getRecentRuns: (limit: number = 20) =>
    request<{ items: RunDetail[]; count: number }>(`/api/v1/research/runs/recent?limit=${limit}`),
  getFavoriteRuns: () =>
    request<{ items: RunDetail[]; count: number }>("/api/v1/research/runs/favorites"),

  // Research Task Templates (P7-A4)
  getResearchTemplates: (category?: string) => {
    const qs = category && category !== "all" ? `?category=${encodeURIComponent(category)}` : "";
    return request<{ items: ResearchTaskTemplate[]; count: number }>(`/api/v1/research/templates${qs}`);
  },
  getResearchTemplate: (templateId: string) =>
    request<ResearchTaskTemplate>(`/api/v1/research/templates/${encodeURIComponent(templateId)}`),
  createResearchTemplate: (payload: {
    name: string;
    description?: string;
    task_family?: string;
    category?: string;
    default_query: string;
    tags?: string[];
    suggested_budgets?: Record<string, any>;
    variables_schema?: Array<{ name: string; label: string; placeholder?: string; required?: boolean }>;
  }) =>
    request<ResearchTaskTemplate>("/api/v1/research/templates", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteResearchTemplate: (templateId: string) =>
    request<{ deleted: boolean; template_id: string }>(`/api/v1/research/templates/${encodeURIComponent(templateId)}`, {
      method: "DELETE",
    }),
  instantiateResearchTemplate: (
    templateId: string,
    payload: { variables?: Record<string, string>; project_id?: string; tags?: string[]; is_favorite?: boolean },
  ) =>
    request<{ task_id: string; run_id: string; created: string; state: string }>(
      `/api/v1/research/templates/${encodeURIComponent(templateId)}/instantiate`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
    ),

  // Continue Previous Research (P7-A4)
  getContinuationProposal: (runId: string, focus?: string) => {
    const qs = focus ? `?focus=${encodeURIComponent(focus)}` : "";
    return request<ContinuationProposal>(`/api/v1/research/runs/${encodeURIComponent(runId)}/continuation-proposal${qs}`);
  },
  continueResearch: (runId: string, payload?: { question?: string; additional_tags?: string[] }) =>
    request<ContinueResearchResponse>(`/api/v1/research/runs/${encodeURIComponent(runId)}/continue`, {
      method: "POST",
      body: JSON.stringify(payload || {}),
    }),

  // Provider Resilience & Structured Output (P7-C2)
  getProviderHealth: () => request<ProviderHealthResponse>("/api/v1/provider/health"),
  resetProviderCircuit: (endpointId: string) =>
    request<ResetCircuitResponse>(`/api/v1/provider/${encodeURIComponent(endpointId)}/reset-circuit`, {
      method: "POST",
    }),
  repairStructuredOutput: (payload: StructuredRepairRequest) =>
    request<StructuredRepairResponse>("/api/v1/provider/structured/repair", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // Deep Research V2 Long-Horizon Survey
  planSurveyOutline: (payload: LongHorizonSurveySubmitRequest) =>
    request<LongHorizonSurveyOutlineResponse>("/api/v1/research/survey/plan-outline", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  executeSurvey: (payload: LongHorizonSurveySubmitRequest) =>
    request<LongHorizonSurveyReportResponse>("/api/v1/research/survey/execute", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // Paper Reading V2 (Phase 2)
  classifyPaperParadigm: (payload: PaperClassifyRequest) =>
    request<PaperClassifyResponse>("/api/v1/paper-reading/classify", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getPaperCitationGraph: (payload: PaperCitationGraphRequest) =>
    request<PaperCitationGraphResponse>("/api/v1/paper-reading/citation-graph", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  compareCrossPapers: (payload: CrossPaperCompareRequest) =>
    request<CrossPaperCompareResponse>("/api/v1/paper-reading/cross-compare", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  executePaperReadingV2: (payload: PaperReadingV2SubmitRequest) =>
    request<PaperReadingV2ReportResponse>("/api/v1/paper-reading/read", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // Project Tutor V2 & AI Hygiene Auditor (Phase 3)
  dissectProjectTutor: (payload: ProjectTutorDissectRequest) =>
    request<ProjectTutorDissectResponse>("/api/v1/projects/tutor/dissect", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  auditProjectHygiene: (payload: ProjectHygieneAuditRequest) =>
    request<ProjectHygieneAuditResponse>("/api/v1/projects/tutor/hygiene-audit", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};
