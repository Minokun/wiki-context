import React, { useMemo } from "react";
import katex from "katex";
import "katex/dist/katex.min.css";

export interface LazyMathBlockProps {
  tex: string;
  displayMode?: boolean;
}

export const LazyMathBlock: React.FC<LazyMathBlockProps> = ({ tex, displayMode = false }) => {
  const rendered = useMemo(() => {
    try {
      const html = katex.renderToString(tex, {
        displayMode,
        trust: false,
        strict: "warn",
        throwOnError: false,
        output: "htmlAndMathml",
      });
      return { ok: true as const, html };
    } catch {
      return { ok: false as const, html: "" };
    }
  }, [tex, displayMode]);

  if (!rendered.ok) {
    return displayMode ? (
      <pre className="overflow-x-auto rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5 font-mono text-[12px] text-[var(--ink-primary)]">
        <code>{`$$\n${tex}\n$$`}</code>
      </pre>
    ) : (
      <code className="rounded bg-[var(--bg-muted)] px-1 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]">
        {`$${tex}$`}
      </code>
    );
  }

  if (displayMode) {
    return (
      <div
        className="overflow-x-auto rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)]/70 px-3 py-2 text-center text-[var(--ink-primary)]"
        // KaTeX renderToString with trust:false produces safe escaped HTML + MathML
        dangerouslySetInnerHTML={{ __html: rendered.html }}
      />
    );
  }

  return (
    <span
      className="inline-block max-w-full overflow-x-auto align-middle text-[var(--ink-primary)]"
      dangerouslySetInnerHTML={{ __html: rendered.html }}
    />
  );
};

export default LazyMathBlock;
