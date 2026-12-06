/** Zero-dependency pure TypeScript Markdown parser with strict citation-range filtering. */

export type InlineToken =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "bold"; text: string }
  | { kind: "italic"; text: string }
  | { kind: "citation_group"; nums: number[] };

export type MarkdownBlock =
  | { kind: "code"; lang: string; text: string }
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; text: string }
  | { kind: "blockquote"; lines: string[] }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; items: string[]; start: number }
  | { kind: "paragraph"; text: string };

const HEADING_RE = /^(#{1,6})\s+(.+?)\s*$/;
const UL_RE = /^\s*[-*+]\s+(.*)$/;
const OL_RE = /^\s*(\d+)\.\s+(.*)$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const INLINE_RE =
  /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*(?!\s)[^*\n]+(?<!\s)\*|\[(?:\d+(?:\s*[,，、]\s*\d+)*)\])/g;

/** Parse inline formatting (`code`, **bold**, *italic*) and in-range [n] citations cleanly. */
export function parseInlineTokens(
  segment: string,
  validCitations: ReadonlySet<number>,
): InlineToken[] {
  if (!segment) return [];
  const out: InlineToken[] = [];
  const re = new RegExp(INLINE_RE.source, "g");
  let last = 0;
  let m: RegExpExecArray | null;

  const pushText = (txt: string) => {
    if (!txt) return;
    const prev = out[out.length - 1];
    if (prev && prev.kind === "text") {
      prev.text += txt;
    } else {
      out.push({ kind: "text", text: txt });
    }
  };

  while ((m = re.exec(segment)) !== null) {
    if (m.index > last) {
      pushText(segment.slice(last, m.index));
    }
    const tok = m[0];
    if (tok.startsWith("`") && tok.endsWith("`") && tok.length >= 2) {
      out.push({ kind: "code", text: tok.slice(1, -1) });
    } else if (tok.startsWith("**") && tok.endsWith("**") && tok.length >= 4) {
      out.push({ kind: "bold", text: tok.slice(2, -2) });
    } else if (tok.startsWith("*") && tok.endsWith("*") && tok.length >= 2) {
      out.push({ kind: "italic", text: tok.slice(1, -1) });
    } else if (tok.startsWith("[") && tok.endsWith("]")) {
      const nums = tok
        .slice(1, -1)
        .split(/[,，、]/)
        .map((s) => Number(s.trim()))
        .filter((n) => Number.isInteger(n) && n > 0 && validCitations.has(n));
      if (nums.length === 0) {
        // Out-of-range or suppressed citation marker -> keep as literal plain text
        pushText(tok);
      } else {
        out.push({ kind: "citation_group", nums: Array.from(new Set(nums)) });
      }
    } else {
      pushText(tok);
    }
    last = re.lastIndex;
  }

  if (last < segment.length) {
    pushText(segment.slice(last));
  }
  return out;
}

/** Parse Markdown text into structural blocks (fenced code, headings, lists, blockquotes, paragraphs). */
export function parseMarkdownBlocks(rawText: string): MarkdownBlock[] {
  const src = String(rawText || "").replace(/\r\n?/g, "\n");
  if (!src.trim()) return [];

  const blocks: MarkdownBlock[] = [];
  const lines = src.split("\n");
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Blank line separator
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Fenced code block ```lang ... ```
    const fenceMatch = line.match(/^\s*```([a-zA-Z0-9_+-]*)\s*$/);
    if (fenceMatch) {
      const lang = fenceMatch[1] || "";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length && /^\s*```\s*$/.test(lines[i])) {
        i += 1;
      }
      blocks.push({ kind: "code", lang, text: codeLines.join("\n") });
      continue;
    }

    // ATX Heading (# ... ######)
    const hMatch = line.match(HEADING_RE);
    if (hMatch) {
      const level = Math.min(6, Math.max(1, hMatch[1].length)) as 1 | 2 | 3 | 4 | 5 | 6;
      blocks.push({ kind: "heading", level, text: hMatch[2].trim() });
      i += 1;
      continue;
    }

    // Blockquote (> ...)
    if (QUOTE_RE.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length) {
        const qm = lines[i].match(QUOTE_RE);
        if (!qm) break;
        qLines.push(qm[1]);
        i += 1;
      }
      blocks.push({ kind: "blockquote", lines: qLines });
      continue;
    }

    // Unordered list (- / * / +)
    if (UL_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const um = lines[i].match(UL_RE);
        if (!um) break;
        items.push(um[1]);
        i += 1;
      }
      blocks.push({ kind: "ul", items });
      continue;
    }

    // Ordered list (1. 2. ...)
    const olFirst = line.match(OL_RE);
    if (olFirst) {
      const start = Math.max(1, Number(olFirst[1]) || 1);
      const items: string[] = [];
      while (i < lines.length) {
        const om = lines[i].match(OL_RE);
        if (!om) break;
        items.push(om[2]);
        i += 1;
      }
      blocks.push({ kind: "ol", items, start });
      continue;
    }

    // Paragraph (coalesce contiguous plain lines until blank or structural block start)
    const pLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i];
      if (!cur.trim()) break;
      if (
        /^\s*```/.test(cur) ||
        HEADING_RE.test(cur) ||
        QUOTE_RE.test(cur) ||
        UL_RE.test(cur) ||
        OL_RE.test(cur)
      ) {
        break;
      }
      pLines.push(cur);
      i += 1;
    }
    if (pLines.length > 0) {
      blocks.push({ kind: "paragraph", text: pLines.join("\n") });
    } else {
      i += 1;
    }
  }

  return blocks;
}
