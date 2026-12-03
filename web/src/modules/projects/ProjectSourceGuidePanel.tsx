import React, { useEffect, useState } from "react";
import { ArrowRight, RotateCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { api } from "@/services/api";
import type { ProjectSourceGuide, SourceLocation } from "@/types/workbench";

interface Props {
  projectId: string;
  onOpenLocation: (location: SourceLocation) => void;
}

export const ProjectSourceGuidePanel: React.FC<Props> = ({ projectId, onOpenLocation }) => {
  const [guide, setGuide] = useState<ProjectSourceGuide | null>(null);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [query, setQuery] = useState("");
  const [visible, setVisible] = useState(30);

  useEffect(() => {
    let active = true;
    setGuide(null);
    setError("");
    api.getProjectSourceGuide(projectId).then(
      (data) => { if (active) setGuide(data); },
      (err) => { if (active) setError(err?.message || "无法读取项目源码。"); },
    );
    return () => { active = false; };
  }, [projectId, refresh]);

  const place = (location: SourceLocation, label = location.symbol) => (
    <button type="button" onClick={() => onOpenLocation(location)} className="min-w-0 space-y-0.5 rounded-sm text-left hover:text-primary focus-visible:ring-2 focus-visible:ring-ring">
      <span className="block break-words text-sm font-medium">{label}</span>
      <span className="block break-all font-mono text-xs text-muted-foreground">{location.path}:{location.line}</span>
    </button>
  );
  const needle = query.trim().toLowerCase();
  const calls = guide?.calls.filter(({ caller, target }) =>
    `${caller.path} ${caller.symbol} ${target.path} ${target.symbol}`.toLowerCase().includes(needle)
  ) || [];
  const limited = guide && guide.calls.length < guide.call_count;

  return (
    <div className="mx-auto max-w-5xl space-y-6 p-4 sm:p-6">
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-border pb-4">
        <div>
          <h2 className="text-xl font-semibold">源码导读</h2>
          {guide && <p className="mt-1 text-sm text-muted-foreground">
            Python 源码 {guide.parsed_files}/{guide.source_files} 份 · 测试和辅助脚本另计 {guide.support_files} 份
          </p>}
        </div>
        <Button size="icon" variant="outline" disabled={!guide && !error} onClick={() => setRefresh((value) => value + 1)} title="重新扫描源码" aria-label="重新扫描源码">
          <RotateCw />
        </Button>
      </div>

      {error ? <p role="status" className="text-sm text-destructive">{error}</p> : !guide ? <p role="status" className="text-sm text-muted-foreground">正在读取 Python 源码…</p> : <>
        <section aria-label="启动入口" className="space-y-2">
          <h3 className="text-sm font-semibold">启动入口</h3>
          {guide.entries.length === 0 && <p className="text-sm text-muted-foreground">未找到可定位的 Python 启动入口。</p>}
          <ul className="divide-y divide-border">
            {guide.entries.map(({ label, location }) => (
              <li key={`${label}:${location.path}:${location.line}`} className="py-2.5">{place(location, label)}</li>
            ))}
          </ul>
        </section>

        <section aria-label="直接调用" className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">直接调用 ({guide.call_count})</h3>
            <Input aria-label="筛选调用" placeholder="筛选文件或符号" value={query} onChange={(event) => { setQuery(event.target.value); setVisible(30); }} className="w-full sm:w-56" />
          </div>
          {calls.length === 0 && <p className="text-sm text-muted-foreground">{needle ? "未找到匹配调用。" : "没有可定位的项目内直接调用。"}</p>}
          <ul className="divide-y divide-border">
            {calls.slice(0, visible).map(({ caller, target }) => (
              <li key={`${caller.path}:${caller.line}:${target.path}:${target.line}`} className="grid items-start gap-2 py-2.5 sm:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
                {place(caller, caller.symbol === "<module>" ? "模块级调用" : caller.symbol)}
                <ArrowRight className="hidden h-4 w-4 self-center text-muted-foreground sm:block" aria-hidden />
                {place(target, `转到 ${target.symbol}`)}
              </li>
            ))}
          </ul>
          {calls.length > visible && <Button size="sm" variant="outline" onClick={() => setVisible((value) => value + 30)}>显示更多调用</Button>}
        </section>

        <details className="border-t border-border pt-3 text-sm text-muted-foreground">
          <summary className="cursor-pointer">扫描范围与未解析项</summary>
          <p className="my-2">分析 Python 源码中的直接调用。动态分派、插件和外部依赖不在此视图中。</p>
          {limited && <p>按入口关联优先显示前 {guide.calls.length} 条调用。</p>}
          {guide.unscanned_files > 0 && <p>{guide.unscanned_files} 份文件超出本次扫描范围。</p>}
          {guide.unreadable.map((file) => <p key={file} className="break-all">无法解析：{file}</p>)}
          {guide.unresolved_entries.map((entry) => <p key={entry} className="break-all">入口已声明，定义未定位：{entry}</p>)}
        </details>
      </>}
    </div>
  );
};
