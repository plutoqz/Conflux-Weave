import React, { useEffect, useState } from "react";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useWorkbenchStore } from "@/stores/useWorkbenchStore";
import { api } from "@/services/api";
import type { LibraryDocument } from "@/types/workbench";

export const TaskDialog: React.FC = () => {
  const { isNewTaskOpen, newTaskDocumentIds, setIsNewTaskOpen, refreshRuns, setActiveRunId, setSection, health } =
    useWorkbenchStore();

  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<"single" | "managed">("single");
  const [chapterLimit, setChapterLimit] = useState(4);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [documents, setDocuments] = useState<LibraryDocument[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [limitToSelection, setLimitToSelection] = useState(false);
  const [loadingDocs, setLoadingDocs] = useState(false);
  const [scopeError, setScopeError] = useState(false);
  const [docQuery, setDocQuery] = useState("");
  const chatUnavailable = ["failed", "unconfigured"].includes(health?.model_services?.chat.status ?? "");

  useEffect(() => {
    if (!isNewTaskOpen) return;
    let cancelled = false;
    setSelectedIds(newTaskDocumentIds);
    setLimitToSelection(newTaskDocumentIds.length > 0);
    setDocQuery("");
    setError(null);
    setScopeError(false);
    setLoadingDocs(true);
    void api.getDocuments("active").then((res) => {
      if (!cancelled) setDocuments(res.items.filter((doc) => doc.searchable && doc.document_id));
    }).catch(() => {
      if (!cancelled) {
        setDocuments([]);
        setScopeError(true);
      }
    }).finally(() => {
      if (!cancelled) setLoadingDocs(false);
    });
    return () => { cancelled = true; };
  }, [isNewTaskOpen, newTaskDocumentIds]);

  const unavailableSelection = selectedIds.some((id) => !documents.some((doc) => doc.document_id === id));
  const invalidScope = limitToSelection && (!selectedIds.length || unavailableSelection);
  const filteredDocs = documents.filter((doc) => `${doc.title} ${doc.relative_path ?? ""}`.toLowerCase().includes(docQuery.trim().toLowerCase()));

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!query.trim() || loadingDocs || invalidScope || chatUnavailable || scopeError || !documents.length) return;

    setSubmitting(true);
    setError(null);
    try {
      const result = await api.createVerifiedResearchTask({
        objective: query.trim(),
        mode,
        ...(mode === "managed" ? { max_subquestions: chapterLimit } : {}),
        ...(limitToSelection ? { document_ids: selectedIds } : {}),
      });

      setIsNewTaskOpen(false);
      setQuery("");
      setActiveRunId(result.run_id);
      setSection("research");
      void refreshRuns();
    } catch (err: any) {
      setError(err.message || "创建研究任务失败");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={isNewTaskOpen} onOpenChange={(open) => setIsNewTaskOpen(open)}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>新建研究任务</DialogTitle>
          <DialogDescription>
            研究问题
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="space-y-4 py-2">
          <div className="space-y-1.5">
            <fieldset className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
              <legend className="sr-only">交付形式</legend>
              <label className="flex items-center gap-2">
                <input type="radio" name="research-mode" checked={mode === "single"} onChange={() => setMode("single")} />
                问题研究
              </label>
              <label className="flex items-center gap-2">
                <input type="radio" name="research-mode" checked={mode === "managed"} onChange={() => setMode("managed")} />
                分章综述
              </label>
            </fieldset>
            <textarea
              aria-label="研究问题"
              required
              rows={3}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="例如：不同遥感指标如何估算作物的干旱胁迫？"
              className="w-full text-xs p-2.5 rounded-md border border-input bg-transparent focus:outline-none focus:ring-1 focus:ring-ring"
            />
          </div>

          {mode === "managed" && <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-sm">
            <label className="flex items-center gap-2">
              章节上限
              <select value={chapterLimit} onChange={(event) => setChapterLimit(Number(event.target.value))} className="rounded-md border border-input bg-background p-2">
                {[2, 3, 4, 5, 6].map((count) => <option key={count} value={count}>{count} 章</option>)}
              </select>
            </label>
          </div>}

          <fieldset className="space-y-2">
            <legend className="text-sm font-medium">资料范围</legend>
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <span>{limitToSelection ? `仅检索已选 ${selectedIds.length} 份资料` : "全部在库可检索资料"}</span>
              {limitToSelection && <button type="button" className="text-primary underline" onClick={() => { setLimitToSelection(false); setSelectedIds([]); }}>改用全库</button>}
            </div>
            {loadingDocs ? <p role="status" className="text-xs">正在加载资料…</p>
              : scopeError ? <p role="alert" className="text-xs">无法加载资料范围。请关闭后重试。</p>
              : documents.length === 0 ? <p className="text-xs">没有可检索的原文。请先导入全文。</p>
              : <>
                <Input aria-label="搜索可用资料" value={docQuery} onChange={(e) => setDocQuery(e.target.value)} placeholder="搜索标题或文件名" className="h-8 text-xs" />
                <div className="max-h-36 overflow-y-auto rounded-md border border-border">
                  {filteredDocs.length === 0 && <p className="p-2 text-xs text-muted-foreground">未找到匹配资料。</p>}
                  {filteredDocs.map((doc) => (
                    <label key={doc.document_id} className="flex items-start gap-2 border-b border-border/60 px-2 py-1.5 text-xs last:border-b-0">
                      <input type="checkbox" className="mt-0.5" checked={selectedIds.includes(doc.document_id)}
                        onChange={(e) => {
                          setLimitToSelection(true);
                          const checked = e.target.checked;
                          setSelectedIds((ids) => checked ? [...ids, doc.document_id] : ids.filter((id) => id !== doc.document_id));
                        }} />
                      <span className="min-w-0 break-words">{doc.title}</span>
                    </label>
                  ))}
                </div>
              </>}
            {!loadingDocs && unavailableSelection && <p role="alert" className="text-xs text-rose-700 dark:text-rose-300">部分选中资料已不在可检索范围。请重新选择。</p>}
            {!loadingDocs && limitToSelection && selectedIds.length === 0 && <p role="status" className="text-xs text-muted-foreground">请选择至少一份资料，或改用全库。</p>}
          </fieldset>
          {chatUnavailable && <p role="status" className="text-xs text-amber-800 dark:text-amber-300">生成服务不可用。<button type="button" className="underline" onClick={() => { setIsNewTaskOpen(false); setSection("settings"); }}>前往设置测试连接</button></p>}
          {error && <div className="text-xs text-rose-500 bg-rose-500/10 p-2 rounded-md">{error}</div>}

          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setIsNewTaskOpen(false)}
            >
              取消
            </Button>
            <Button type="submit" size="sm" disabled={submitting || loadingDocs || invalidScope || scopeError || !documents.length || chatUnavailable}>
              {submitting ? "提交中..." : "启动研究"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
};
