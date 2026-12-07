import React, { useMemo, useState } from "react";
import { Check, Copy, ExternalLink } from "lucide-react";
import { copyToClipboard } from "../platform/adapter";
import type { AgentCitation } from "../types";
import { parseInlineTokens, parseMarkdownBlocks, type InlineToken } from "../utils/assistantMarkdown";

interface SafeMarkdownViewProps {
  text: string;
  citations: AgentCitation[];
  suppressCitations?: boolean;
  streaming?: boolean;
  onClickCitation: (citation: AgentCitation) => void;
}

const TASK_RE = /^\[( |x|X)\]\s+(.*)$/;

const CodeBlockView: React.FC<{ lang: string; text: string }> = ({ lang, text }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    void copyToClipboard(text).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  return (
    <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]">
      <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 px-3 py-1 text-[10.5px] text-[var(--ink-muted)]">
        <span className="font-mono font-medium uppercase tracking-wide">{lang || "code"}</span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
        >
          {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
          <span>{copied ? "已复制" : "复制"}</span>
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
        <code>{text}</code>
      </pre>
    </div>
  );
};

export const SafeMarkdownView: React.FC<SafeMarkdownViewProps> = ({
  text,
  citations,
  suppressCitations = false,
  streaming = false,
  onClickCitation,
}) => {
  const citeMap = useMemo(() => {
    const m = new Map<number, AgentCitation>();
    if (!suppressCitations) {
      for (const c of citations) {
        if (Number.isInteger(c.n) && c.n > 0) {
          m.set(c.n, c);
        }
      }
    }
    return m;
  }, [citations, suppressCitations]);

  const validNums = useMemo(() => new Set<number>(citeMap.keys()), [citeMap]);
  const blocks = useMemo(() => parseMarkdownBlocks(text), [text]);

  const renderInline = (segment: string, keyPrefix: string, depth = 0): React.ReactNode => {
    if (depth >= 3) return segment;
    const tokens: InlineToken[] = parseInlineTokens(segment, validNums);
    return tokens.map((tok, idx) => {
      const k = `${keyPrefix}-${idx}`;
      if (tok.kind === "text") {
        return <React.Fragment key={k}>{tok.text}</React.Fragment>;
      }
      if (tok.kind === "code") {
        return (
          <code
            key={k}
            className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]"
          >
            {tok.text}
          </code>
        );
      }
      if (tok.kind === "bold") {
        return (
          <strong key={k} className="font-semibold text-[var(--ink-primary)]">
            {renderInline(tok.text, `${k}-b`, depth + 1)}
          </strong>
        );
      }
      if (tok.kind === "italic") {
        return (
          <em key={k} className="italic">
            {renderInline(tok.text, `${k}-i`, depth + 1)}
          </em>
        );
      }
      if (tok.kind === "strike") {
        return (
          <del key={k} className="text-[var(--ink-muted)] line-through">
            {renderInline(tok.text, `${k}-s`, depth + 1)}
          </del>
        );
      }
      if (tok.kind === "link") {
        return (
          <a
            key={k}
            href={tok.href}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-0.5 font-medium text-[var(--accent)] underline decoration-[var(--accent)]/40 underline-offset-2 hover:decoration-[var(--accent)]"
          >
            <span>{renderInline(tok.label, `${k}-a`, depth + 1)}</span>
            <ExternalLink className="h-3 w-3 shrink-0" />
          </a>
        );
      }
      return (
        <span key={k} className="inline-flex items-center gap-0.5 align-baseline">
          {tok.nums.map((num, nIdx) => {
            const cit = citeMap.get(num);
            if (!cit) return null;
            return (
              <button
                key={`${k}-c-${nIdx}`}
                type="button"
                title={`定位引用 [${num}]：${cit.vault_name ? `${cit.vault_name} · ` : ""}${cit.source}`}
                onClick={() => onClickCitation(cit)}
                className="mx-0.5 inline-flex items-center rounded bg-[var(--accent-soft)] px-1.5 py-0.2 font-mono text-[11px] font-semibold text-[var(--accent)] hover:underline"
              >
                [{num}]
              </button>
            );
          })}
        </span>
      );
    });
  };

  const renderListItemContent = (item: string, keyPrefix: string) => {
    const taskMatch = item.match(TASK_RE);
    if (taskMatch) {
      const checked = taskMatch[1].toLowerCase() === "x";
      return (
        <span className="inline-flex items-start gap-1.5">
          <span
            aria-hidden="true"
            className={`mt-1 inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded border text-[9px] font-bold ${
              checked
                ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-transparent"
            }`}
          >
            ✓
          </span>
          <span className={checked ? "text-[var(--ink-secondary)] line-through decoration-[var(--ink-muted)]/60" : ""}>
            {renderInline(taskMatch[2], keyPrefix)}
          </span>
        </span>
      );
    }
    return renderInline(item, keyPrefix);
  };

  if (blocks.length === 0) {
    return null;
  }

  const cursorEl = streaming ? (
    <span
      aria-hidden="true"
      className="ml-1 inline-block h-3.5 w-1.5 translate-y-0.5 animate-pulse rounded-xs bg-[var(--accent)]"
    />
  ) : null;

  return (
    <div className="space-y-2.5 text-[13px] leading-relaxed text-[var(--ink-primary)]">
      {blocks.map((blk, i) => {
        const isLast = i === blocks.length - 1;
        if (blk.kind === "code") {
          return <CodeBlockView key={`blk-${i}`} lang={blk.lang} text={blk.text} />;
        }
        if (blk.kind === "hr") {
          return <hr key={`blk-${i}`} className="my-3 border-t border-[var(--border-default)]" />;
        }
        if (blk.kind === "heading") {
          const cls =
            blk.level === 1
              ? "border-b border-[var(--border-subtle)] pb-1 pt-1.5 text-[16px] font-bold"
              : blk.level === 2
                ? "pt-1.5 text-[15px] font-bold"
                : blk.level === 3
                  ? "pt-1 text-[14px] font-semibold"
                  : "pt-0.5 text-[13px] font-semibold";
          return (
            <div key={`blk-${i}`} className={`${cls} text-[var(--ink-primary)]`}>
              {renderInline(blk.text, `h-${i}`)}
              {isLast && cursorEl}
            </div>
          );
        }
        if (blk.kind === "blockquote") {
          return (
            <blockquote
              key={`blk-${i}`}
              className="rounded-r-lg border-l-3 border-[var(--accent)]/60 bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--ink-secondary)]"
            >
              {blk.lines.map((ln, lIdx) => (
                <div key={`q-${i}-${lIdx}`} className="whitespace-pre-wrap break-words">
                  {renderInline(ln, `q-${i}-${lIdx}`)}
                </div>
              ))}
            </blockquote>
          );
        }
        if (blk.kind === "table") {
          const alignClass = (a: "left" | "center" | "right" | null) =>
            a === "center" ? "text-center" : a === "right" ? "text-right" : "text-left";
          return (
            <div
              key={`blk-${i}`}
              className="overflow-x-auto rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]"
            >
              <table className="w-full border-collapse text-xs">
                <thead className="bg-[var(--bg-muted)]/70">
                  <tr>
                    {blk.headers.map((h, hIdx) => (
                      <th
                        key={`th-${i}-${hIdx}`}
                        className={`border-b border-[var(--border-default)] px-3 py-2 font-semibold text-[var(--ink-primary)] ${alignClass(
                          blk.alignments[hIdx] ?? null,
                        )}`}
                      >
                        {renderInline(h, `th-${i}-${hIdx}`)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border-subtle)]">
                  {blk.rows.map((row, rIdx) => (
                    <tr key={`tr-${i}-${rIdx}`} className={rIdx % 2 === 1 ? "bg-[var(--bg-subtle)]/45" : ""}>
                      {row.map((cell, cIdx) => (
                        <td
                          key={`td-${i}-${rIdx}-${cIdx}`}
                          className={`px-3 py-1.5 align-top break-words text-[var(--ink-secondary)] ${alignClass(
                            blk.alignments[cIdx] ?? null,
                          )}`}
                        >
                          {renderInline(cell, `td-${i}-${rIdx}-${cIdx}`)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        if (blk.kind === "ul") {
          return (
            <ul key={`blk-${i}`} className="list-disc space-y-1 pl-5">
              {blk.items.map((item, idx) => {
                const indent = blk.indents?.[idx] ?? 0;
                const isLastItem = isLast && idx === blk.items.length - 1;
                return (
                  <li
                    key={`ul-${i}-${idx}`}
                    style={indent > 0 ? { marginLeft: `${indent * 16}px` } : undefined}
                    className="break-words"
                  >
                    {renderListItemContent(item, `ul-${i}-${idx}`)}
                    {isLastItem && cursorEl}
                  </li>
                );
              })}
            </ul>
          );
        }
        if (blk.kind === "ol") {
          return (
            <ol key={`blk-${i}`} start={blk.start} className="list-decimal space-y-1 pl-5">
              {blk.items.map((item, idx) => {
                const indent = blk.indents?.[idx] ?? 0;
                const isLastItem = isLast && idx === blk.items.length - 1;
                return (
                  <li
                    key={`ol-${i}-${idx}`}
                    style={indent > 0 ? { marginLeft: `${indent * 16}px` } : undefined}
                    className="break-words"
                  >
                    {renderListItemContent(item, `ol-${i}-${idx}`)}
                    {isLastItem && cursorEl}
                  </li>
                );
              })}
            </ol>
          );
        }
        return (
          <p key={`blk-${i}`} className="whitespace-pre-wrap break-words">
            {renderInline(blk.text, `p-${i}`)}
            {isLast && cursorEl}
          </p>
        );
      })}
    </div>
  );
};
