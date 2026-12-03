import React, { useEffect, useState } from "react";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "@/components/ui/dialog";
import { api } from "@/services/api";
import type { LibraryDocument } from "@/types/workbench";

const SourceColumn: React.FC<{ document: LibraryDocument }> = ({ document }) => {
  const [result, setResult] = useState<Awaited<ReturnType<typeof api.getDocumentSegments>> | null>(null);
  const [error, setError] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api.getDocumentSegments(document.document_id).then(
      (data) => { if (!cancelled) setResult(data); },
      () => { if (!cancelled) setError(true); },
    );
    return () => { cancelled = true; };
  }, [document.document_id]);

  return (
    <section aria-label={document.title} className="min-h-0 min-w-0 flex flex-col rounded-md border border-border">
      <h3 className="shrink-0 border-b border-border px-4 py-3 text-sm font-semibold break-words">{document.title}</h3>
      <div tabIndex={0} className="min-h-0 flex-1 space-y-4 overflow-auto p-4 text-sm">
        {error ? <p role="status">无法加载原文。</p> : !result ? <p>正在加载原文…</p> : result.segments.length === 0 ? <p>此资料没有可读正文。</p> : result.segments.map((segment) => (
          <div key={segment.segment_id}>
            <p className="text-xs text-muted-foreground">
              {typeof segment.locator?.page === "number" ? `第 ${segment.locator.page} 页` : `第 ${segment.ordinal} 段`}
            </p>
            <p className="whitespace-pre-wrap break-words">{segment.text}</p>
          </div>
        ))}
      </div>
    </section>
  );
};

export const DocumentComparisonDialog: React.FC<{ documents: LibraryDocument[]; onClose: () => void }> = ({ documents, onClose }) => (
  <Dialog open={documents.length === 2} onOpenChange={(open) => { if (!open) onClose(); }}>
    <DialogContent className="h-[85dvh] w-[94vw] max-w-5xl grid-rows-[auto_minmax(0,1fr)]">
      <DialogHeader>
        <DialogTitle>并排阅读原文</DialogTitle>
        <DialogDescription>两份文档的原文分段与出处</DialogDescription>
      </DialogHeader>
      <div className="grid min-h-0 grid-rows-2 gap-3 sm:grid-cols-2 sm:grid-rows-1">
        {documents.map((document) => <SourceColumn key={document.document_id} document={document} />)}
      </div>
    </DialogContent>
  </Dialog>
);
