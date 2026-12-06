import React, { useMemo } from "react";
import type { AgentCitation } from "../types";
import { parseInlineTokens, parseMarkdownBlocks, type InlineToken } from "../utils/assistantMarkdown";

interface SafeMarkdownViewProps {
  text: string;
  citations: AgentCitation[];
  suppressCitations?: boolean;
  onClickCitation: (citation: AgentCitation) => void;
}

export const SafeMarkdownView: React.FC<SafeMarkdownViewProps> = ({
  text,
  citations,
  suppressCitations = false,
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

  const renderInline = (segment: string, keyPrefix: string): React.ReactNode => {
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
            className="rounded bg-[var(--bg-muted)] px-1 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]"
          >
            {tok.text}
          </code>
        );
      }
      if (tok.kind === "bold") {
        return (
          <strong key={k} className="font-semibold text-[var(--ink-primary)]">
            {tok.text}
          </strong>
        );
      }
      if (tok.kind === "italic") {
        return (
          <em key={k} className="italic">
            {tok.text}
          </em>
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

  if (blocks.length === 0) {
    return null;
  }

  return (
    <div className="space-y-2 text-[13px] leading-relaxed text-[var(--ink-primary)]">
      {blocks.map((blk, i) => {
        if (blk.kind === "code") {
          return (
            <pre
              key={`blk-${i}`}
              className="overflow-x-auto rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]"
            >
              <code>{blk.text}</code>
            </pre>
          );
        }
        if (blk.kind === "heading") {
          const cls =
            blk.level === 1
              ? "text-[15px] font-bold"
              : blk.level === 2
                ? "text-[14px] font-bold"
                : "text-[13px] font-semibold";
          return (
            <div key={`blk-${i}`} className={`${cls} pt-1 text-[var(--ink-primary)]`}>
              {renderInline(blk.text, `h-${i}`)}
            </div>
          );
        }
        if (blk.kind === "blockquote") {
          return (
            <blockquote
              key={`blk-${i}`}
              className="border-l-2 border-[var(--accent)]/60 bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--ink-secondary)]"
            >
              {blk.lines.map((ln, lIdx) => (
                <div key={`q-${i}-${lIdx}`} className="whitespace-pre-wrap break-words">
                  {renderInline(ln, `q-${i}-${lIdx}`)}
                </div>
              ))}
            </blockquote>
          );
        }
        if (blk.kind === "ul") {
          return (
            <ul key={`blk-${i}`} className="list-disc space-y-1 pl-5">
              {blk.items.map((item, idx) => (
                <li key={`ul-${i}-${idx}`} className="break-words">
                  {renderInline(item, `ul-${i}-${idx}`)}
                </li>
              ))}
            </ul>
          );
        }
        if (blk.kind === "ol") {
          return (
            <ol key={`blk-${i}`} start={blk.start} className="list-decimal space-y-1 pl-5">
              {blk.items.map((item, idx) => (
                <li key={`ol-${i}-${idx}`} className="break-words">
                  {renderInline(item, `ol-${i}-${idx}`)}
                </li>
              ))}
            </ol>
          );
        }
        return (
          <p key={`blk-${i}`} className="whitespace-pre-wrap break-words">
            {renderInline(blk.text, `p-${i}`)}
          </p>
        );
      })}
    </div>
  );
};
