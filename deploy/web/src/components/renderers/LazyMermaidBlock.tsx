import React, { useEffect, useId, useState } from "react";
import mermaid from "mermaid";
import { Check, Code2, Copy, Download, Eye, ZoomIn, ZoomOut } from "lucide-react";
import { copyToClipboard } from "../../platform/adapter";
import { sanitizeSvg } from "./svgSanitize";

export interface LazyMermaidBlockProps {
  code: string;
  closed?: boolean;
}

// Serialize mermaid.initialize + mermaid.render calls so concurrent diagrams do not race on global config.
let mermaidQueue: Promise<void> = Promise.resolve();

function isDocumentDark(): boolean {
  if (typeof document === "undefined") return false;
  return document.documentElement.classList.contains("dark");
}

function renderMermaidSafe(id: string, code: string, dark: boolean): Promise<string> {
  const task = mermaidQueue.then(async () => {
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      suppressErrorRendering: true,
      theme: dark ? "dark" : "default",
      flowchart: { htmlLabels: false, useMaxWidth: true },
      sequence: { useMaxWidth: true },
      er: { useMaxWidth: true },
    });
    const { svg } = await mermaid.render(id, code);
    return sanitizeSvg(svg);
  });
  mermaidQueue = task.then(
    () => undefined,
    () => undefined,
  );
  return task;
}

export const LazyMermaidBlock: React.FC<LazyMermaidBlockProps> = ({ code, closed = true }) => {
  const rawId = useId();
  const diagramId = `wctx-mmd-${rawId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const [dark, setDark] = useState<boolean>(isDocumentDark);
  const [svgHtml, setSvgHtml] = useState<string>("");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [showSource, setShowSource] = useState<boolean>(false);
  const [zoom, setZoom] = useState<number>(1);
  const [copied, setCopied] = useState<boolean>(false);

  useEffect(() => {
    if (typeof MutationObserver === "undefined" || typeof document === "undefined") return;
    const observer = new MutationObserver(() => {
      setDark(isDocumentDark());
    });
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["class", "data-theme"],
    });
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!closed || !code.trim()) {
      setSvgHtml("");
      setErrorMsg(null);
      return;
    }
    let cancelled = false;
    void renderMermaidSafe(diagramId, code, dark)
      .then((clean) => {
        if (cancelled) return;
        if (!clean) {
          setErrorMsg("图表渲染输出为空");
          setSvgHtml("");
          return;
        }
        setSvgHtml(clean);
        setErrorMsg(null);
      })
      .catch((err) => {
        if (cancelled) return;
        if (typeof document !== "undefined") {
          document.getElementById(`d${diagramId}`)?.remove();
        }
        setSvgHtml("");
        setErrorMsg(err instanceof Error ? err.message : "Mermaid 语法解析失败");
      });

    return () => {
      cancelled = true;
    };
  }, [code, dark, closed, diagramId]);

  const handleCopy = () => {
    void copyToClipboard(code).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  const handleDownloadSvg = () => {
    if (!svgHtml) return;
    const blob = new Blob([svgHtml], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "diagram.svg";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 px-3 py-1.5 text-[11px] text-[var(--ink-muted)]">
        <span className="font-mono font-semibold uppercase tracking-wide text-[var(--ink-secondary)]">
          Mermaid
        </span>
        <div className="flex items-center gap-1">
          {svgHtml && !showSource && (
            <>
              <button
                type="button"
                title="缩小"
                onClick={() => setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))))}
                className="rounded p-1 text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
              >
                <ZoomOut className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                title="重置缩放"
                onClick={() => setZoom(1)}
                className="rounded px-1.5 py-0.5 font-mono text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
              >
                {Math.round(zoom * 100)}%
              </button>
              <button
                type="button"
                title="放大"
                onClick={() => setZoom((z) => Math.min(2.5, Number((z + 0.25).toFixed(2))))}
                className="rounded p-1 text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
              >
                <ZoomIn className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                title="下载 SVG"
                onClick={handleDownloadSvg}
                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
              >
                <Download className="h-3 w-3" />
                <span>SVG</span>
              </button>
            </>
          )}
          <button
            type="button"
            onClick={() => setShowSource((v) => !v)}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
          >
            {showSource ? <Eye className="h-3 w-3" /> : <Code2 className="h-3 w-3" />}
            <span>{showSource ? "图表" : "源码"}</span>
          </button>
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
          >
            {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
            <span>{copied ? "已复制" : "复制"}</span>
          </button>
        </div>
      </div>

      {!closed ? (
        <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-secondary)]">
          <code>{code}</code>
        </pre>
      ) : showSource ? (
        <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
          <code>{code}</code>
        </pre>
      ) : errorMsg ? (
        <div className="space-y-2 p-3">
          <div className="rounded-lg border border-amber-300/80 bg-amber-50/70 px-2.5 py-1.5 text-[11px] text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/35 dark:text-amber-200">
            图表渲染回退为源码：{errorMsg}
          </div>
          <pre className="overflow-x-auto rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2.5 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
            <code>{code}</code>
          </pre>
        </div>
      ) : svgHtml ? (
        <div className="overflow-x-auto bg-[var(--bg-surface)] p-3">
          <div
            className="mx-auto flex justify-center transition-transform duration-150"
            style={{
              transform: `scale(${zoom})`,
              transformOrigin: "top center",
              minHeight: zoom > 1 ? `${Math.round(zoom * 140)}px` : undefined,
            }}
            // svgHtml has been passed through strict whitelist sanitizer (svgSanitize.ts)
            dangerouslySetInnerHTML={{ __html: svgHtml }}
          />
        </div>
      ) : (
        <div className="px-3 py-4 text-center text-xs text-[var(--ink-muted)]">正在渲染流程图...</div>
      )}
    </div>
  );
};

export default LazyMermaidBlock;
