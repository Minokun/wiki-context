/** Zero-dependency pure TypeScript Markdown parser with strict citation-range filtering. */

export type InlineToken =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "bold"; text: string }
  | { kind: "italic"; text: string }
  | { kind: "strike"; text: string }
  | { kind: "link"; label: string; href: string }
  | { kind: "citation_group"; nums: number[] };

export type TableAlignment = "left" | "center" | "right" | null;

export type MarkdownBlock =
  | { kind: "code"; lang: string; text: string }
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; text: string }
  | { kind: "hr" }
  | { kind: "blockquote"; lines: string[] }
  | { kind: "table"; headers: string[]; alignments: TableAlignment[]; rows: string[][] }
  | { kind: "ul"; items: string[]; indents?: number[] }
  | { kind: "ol"; items: string[]; start: number; indents?: number[] }
  | { kind: "paragraph"; text: string };

const HEADING_RE = /^(#{1,6})\s+(.+?)\s*$/;
const HR_RE = /^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$/;
const UL_RE = /^(\s*)[-*+]\s+(.*)$/;
const OL_RE = /^(\s*)(\d+)\.\s+(.*)$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const FENCE_OPEN_RE = /^\s*```([^\n`]*)$/;
const FENCE_CLOSE_RE = /^\s*```\s*$/;
const INLINE_RE =
  /(`[^`\n]+`|\[[^\]\n]+\]\([^)\s\n]+\)|~~[^~\n]+~~|\*\*[^*\n]+\*\*|__(?!\s)[^_\n]+(?<!\s)__|\*(?!\s)[^*\n]+(?<!\s)\*|\[(?:\d+(?:\s*[,，、]\s*\d+)*)\])/g;

function isSafeHttpUrl(rawHref: string): boolean {
  const s = rawHref.trim();
  if (!/^https?:\/\//i.test(s)) return false;
  try {
    const parsed = new URL(s);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function splitTableCells(line: string): string[] {
  const raw = line.trim();
  const stripped = raw.replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let cur = "";
  for (let i = 0; i < stripped.length; i += 1) {
    const ch = stripped[i];
    if (ch === "\\" && i + 1 < stripped.length && stripped[i + 1] === "|") {
      cur += "|";
      i += 1;
    } else if (ch === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableAlignments(sepLine: string): TableAlignment[] {
  return splitTableCells(sepLine).map((cell) => {
    const trimmed = cell.trim();
    const left = trimmed.startsWith(":");
    const right = trimmed.endsWith(":");
    if (left && right) return "center";
    if (left) return "left";
    if (right) return "right";
    return null;
  });
}

function isTableStart(lines: string[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  const headerLine = lines[idx];
  const sepLine = lines[idx + 1];
  if (!headerLine.includes("|") || !TABLE_SEP_RE.test(sepLine)) return false;
  const headers = splitTableCells(headerLine);
  const aligns = parseTableAlignments(sepLine);
  return headers.length > 0 && headers.length === aligns.length;
}

function padRowCells(cells: string[], targetLen: number): string[] {
  if (cells.length === targetLen) return cells;
  if (cells.length > targetLen) return cells.slice(0, targetLen);
  return [...cells, ...Array.from({ length: targetLen - cells.length }, () => "")];
}

function indentLevel(leadingSpaces: string): number {
  const width = leadingSpaces.replace(/\t/g, "  ").length;
  return Math.floor(width / 2);
}

/** Parse inline formatting (`code`, **bold**, __bold__, *italic*, ~~strike~~, [label](https), [n] citations). */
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
    } else if (tok.startsWith("[") && tok.includes("](") && tok.endsWith(")")) {
      const sepIdx = tok.indexOf("](");
      const label = tok.slice(1, sepIdx);
      const href = tok.slice(sepIdx + 2, -1);
      if (label && isSafeHttpUrl(href)) {
        out.push({ kind: "link", label, href });
      } else {
        pushText(tok);
      }
    } else if (tok.startsWith("~~") && tok.endsWith("~~") && tok.length >= 4) {
      out.push({ kind: "strike", text: tok.slice(2, -2) });
    } else if (
      ((tok.startsWith("**") && tok.endsWith("**")) || (tok.startsWith("__") && tok.endsWith("__"))) &&
      tok.length >= 4
    ) {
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

/** Parse Markdown text into structural blocks (code, headings, hr, tables, lists, blockquotes, paragraphs). */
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
    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const lang = (fenceMatch[1] || "").trim().split(/\s+/)[0] || "";
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !FENCE_CLOSE_RE.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length && FENCE_CLOSE_RE.test(lines[i])) {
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

    // Horizontal Rule (--- / *** / ___) - check before unordered list so `* * *` or `---` parses as hr
    if (HR_RE.test(line)) {
      blocks.push({ kind: "hr" });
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

    // GFM Pipe Table
    if (isTableStart(lines, i)) {
      const headers = splitTableCells(lines[i]);
      const alignments = parseTableAlignments(lines[i + 1]);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.trim() || !cur.includes("|") || FENCE_OPEN_RE.test(cur) || HEADING_RE.test(cur)) {
          break;
        }
        rows.push(padRowCells(splitTableCells(cur), headers.length));
        i += 1;
      }
      blocks.push({ kind: "table", headers, alignments, rows });
      continue;
    }

    // Unordered list (- / * / +)
    if (UL_RE.test(line)) {
      const items: string[] = [];
      const indents: number[] = [];
      while (i < lines.length && !HR_RE.test(lines[i])) {
        const um = lines[i].match(UL_RE);
        if (!um) break;
        indents.push(indentLevel(um[1]));
        items.push(um[2]);
        i += 1;
      }
      if (indents.some((n) => n > 0)) {
        blocks.push({ kind: "ul", items, indents });
      } else {
        blocks.push({ kind: "ul", items });
      }
      continue;
    }

    // Ordered list (1. 2. ...)
    const olFirst = line.match(OL_RE);
    if (olFirst) {
      const start = Math.max(1, Number(olFirst[2]) || 1);
      const items: string[] = [];
      const indents: number[] = [];
      while (i < lines.length) {
        const om = lines[i].match(OL_RE);
        if (!om) break;
        indents.push(indentLevel(om[1]));
        items.push(om[3]);
        i += 1;
      }
      if (indents.some((n) => n > 0)) {
        blocks.push({ kind: "ol", items, start, indents });
      } else {
        blocks.push({ kind: "ol", items, start });
      }
      continue;
    }

    // Paragraph (coalesce contiguous plain lines until blank or structural block start)
    const pLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i];
      if (!cur.trim()) break;
      if (
        FENCE_OPEN_RE.test(cur) ||
        HEADING_RE.test(cur) ||
        HR_RE.test(cur) ||
        QUOTE_RE.test(cur) ||
        isTableStart(lines, i) ||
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
