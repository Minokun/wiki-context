import type {
  AgentCitation,
  WorkspaceBlock,
  WorkspaceSnapshotInfo,
} from "../types.ts";
import { slugifyHeading } from "./assistantMarkdown.ts";

export type StudioMode =
  | "COLLAPSED"
  | "STUDIO_OPEN"
  | "SELECTION_REWRITE"
  | "DIFF_REVIEW";

export type StudioTab = "preview" | "edit" | "diff" | "office";

export type AskLayoutMode = "drawer" | "tabbed" | "split";

export interface StudioSelection {
  blockId: string;
  quote: string;
}

export interface StudioMachineState {
  mode: StudioMode;
  activeTab: StudioTab;
  selection: StudioSelection | null;
  pendingHunksCount: number;
}

export type StudioAction =
  | { type: "OPEN_STUDIO"; tab?: StudioTab }
  | { type: "CLOSE_STUDIO" }
  | { type: "SET_TAB"; tab: StudioTab }
  | { type: "START_SELECTION_REWRITE"; blockId: string; quote: string }
  | { type: "CANCEL_SELECTION_REWRITE" }
  | { type: "SUBMIT_SELECTION_REWRITE" }
  | { type: "SYNC_PENDING_HUNKS"; count: number; focusDiff?: boolean };

export function createInitialStudioState(pendingHunksCount = 0): StudioMachineState {
  return {
    mode: "COLLAPSED",
    activeTab: pendingHunksCount > 0 ? "diff" : "preview",
    selection: null,
    pendingHunksCount,
  };
}

export function reduceStudioState(
  state: StudioMachineState,
  action: StudioAction,
): StudioMachineState {
  switch (action.type) {
    case "OPEN_STUDIO": {
      const nextTab: StudioTab =
        action.tab ?? (state.pendingHunksCount > 0 ? "diff" : state.activeTab === "diff" && state.pendingHunksCount === 0 ? "preview" : state.activeTab);
      const nextMode: StudioMode =
        nextTab === "diff" && state.pendingHunksCount > 0
          ? "DIFF_REVIEW"
          : state.pendingHunksCount > 0 && action.tab === undefined
            ? "DIFF_REVIEW"
            : "STUDIO_OPEN";
      return {
        ...state,
        mode: nextMode,
        activeTab: nextMode === "DIFF_REVIEW" && action.tab === undefined ? "diff" : nextTab,
        selection: null,
      };
    }
    case "CLOSE_STUDIO":
      return {
        ...state,
        mode: "COLLAPSED",
        selection: null,
      };
    case "SET_TAB": {
      if (state.mode === "COLLAPSED") {
        return {
          ...state,
          mode: action.tab === "diff" && state.pendingHunksCount > 0 ? "DIFF_REVIEW" : "STUDIO_OPEN",
          activeTab: action.tab,
          selection: null,
        };
      }
      const nextMode: StudioMode =
        action.tab === "diff" && state.pendingHunksCount > 0 ? "DIFF_REVIEW" : "STUDIO_OPEN";
      return {
        ...state,
        mode: nextMode,
        activeTab: action.tab,
        selection: null,
      };
    }
    case "START_SELECTION_REWRITE": {
      const quote = action.quote.trim();
      if (!quote) return state;
      return {
        ...state,
        mode: "SELECTION_REWRITE",
        selection: {
          blockId: action.blockId.trim() || "doc",
          quote: quote.slice(0, 1000),
        },
      };
    }
    case "CANCEL_SELECTION_REWRITE":
      return {
        ...state,
        mode: state.pendingHunksCount > 0 && state.activeTab === "diff" ? "DIFF_REVIEW" : "STUDIO_OPEN",
        selection: null,
      };
    case "SUBMIT_SELECTION_REWRITE":
      return {
        ...state,
        mode: "STUDIO_OPEN",
        selection: null,
      };
    case "SYNC_PENDING_HUNKS": {
      const count = Math.max(0, action.count);
      if (state.mode === "COLLAPSED") {
        if (action.focusDiff && count > 0) {
          return {
            ...state,
            mode: "DIFF_REVIEW",
            activeTab: "diff",
            pendingHunksCount: count,
            selection: null,
          };
        }
        return { ...state, pendingHunksCount: count };
      }
      if (count > 0 && (action.focusDiff || state.mode === "DIFF_REVIEW")) {
        return {
          ...state,
          mode: "DIFF_REVIEW",
          activeTab: "diff",
          pendingHunksCount: count,
        };
      }
      if (count === 0 && state.mode === "DIFF_REVIEW") {
        return {
          ...state,
          mode: "STUDIO_OPEN",
          activeTab: state.activeTab === "diff" ? "preview" : state.activeTab,
          pendingHunksCount: 0,
        };
      }
      return {
        ...state,
        pendingHunksCount: count,
      };
    }
    default:
      return state;
  }
}

export interface AskLayoutSpec {
  mode: AskLayoutMode;
  collapseLeftRail: boolean;
  showLeftRail: boolean;
  useRightTabs: boolean;
  useDrawer: boolean;
}

/**
 * Three-tier responsive layout policy:
 * - < 1024px: slide-over right drawer (`drawer`)
 * - 1024px – 1367px: collapse left history rail to 48px when studio is open, right side uses tabs (`tabbed`)
 * - >= 1368px: full comfortable multi-column split (`split`)
 */
export function resolveAskLayoutMode(
  viewportWidth: number,
  studioOpen: boolean,
): AskLayoutSpec {
  if (viewportWidth < 1024) {
    return {
      mode: "drawer",
      collapseLeftRail: false,
      showLeftRail: viewportWidth >= 768,
      useRightTabs: true,
      useDrawer: true,
    };
  }
  if (viewportWidth < 1368) {
    return {
      mode: "tabbed",
      collapseLeftRail: studioOpen,
      showLeftRail: true,
      useRightTabs: true,
      useDrawer: false,
    };
  }
  return {
    mode: "split",
    collapseLeftRail: false,
    showLeftRail: true,
    useRightTabs: false,
    useDrawer: false,
  };
}

export interface StudioTocItem {
  blockId: string;
  level: number;
  text: string;
  anchorId: string;
}

export function extractTocFromBlocks(blocks: WorkspaceBlock[]): StudioTocItem[] {
  const toc: StudioTocItem[] = [];
  const seen = new Map<string, number>();

  const nextAnchor = (text: string): string => {
    const base = slugifyHeading(text);
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return n === 0 ? base : `${base}-${n + 1}`;
  };

  for (const blk of blocks || []) {
    const btype = String(blk.type || "").toLowerCase();
    const rawText = String(blk.text || "");
    if (btype === "heading") {
      const clean = rawText.replace(/^#{1,6}\s+/, "").trim();
      if (!clean) continue;
      const lvl = Math.min(6, Math.max(1, Number(blk.level || 2)));
      toc.push({
        blockId: blk.block_id,
        level: lvl,
        text: clean,
        anchorId: nextAnchor(clean),
      });
      continue;
    }
    // Also detect markdown headings inside paragraph/markdown blocks
    const lines = rawText.replace(/\r\n?/g, "\n").split("\n");
    for (const ln of lines) {
      const m = ln.match(/^(#{1,6})\s+(.+?)\s*$/);
      if (m) {
        const clean = m[2].trim();
        toc.push({
          blockId: blk.block_id,
          level: m[1].length,
          text: clean,
          anchorId: nextAnchor(clean),
        });
      }
    }
  }
  return toc;
}

function tableBlockToMarkdown(blk: WorkspaceBlock): string {
  const rows = Array.isArray(blk.rows) ? blk.rows : [];
  if (rows.length === 0) return String(blk.text || "");
  const header = rows[0].map((c) => String(c ?? "").replace(/\|/g, "\\|"));
  const sep = header.map(() => "---");
  const body = rows.slice(1).map((r) =>
    header.map((_, idx) => String(r[idx] ?? "").replace(/\|/g, "\\|")),
  );
  return [
    `| ${header.join(" | ")} |`,
    `| ${sep.join(" | ")} |`,
    ...body.map((r) => `| ${r.join(" | ")} |`),
  ].join("\n");
}

export function blocksToMarkdown(blocks: WorkspaceBlock[]): string {
  if (!Array.isArray(blocks) || blocks.length === 0) return "";
  const parts: string[] = [];
  for (const blk of blocks) {
    const t = String(blk.type || "paragraph").toLowerCase();
    const txt = String(blk.text || "").trimEnd();
    if (t === "heading") {
      const lvl = Math.min(6, Math.max(1, Number(blk.level || 2)));
      const clean = txt.replace(/^#{1,6}\s+/, "").trim();
      if (clean) parts.push(`${"#".repeat(lvl)} ${clean}`);
    } else if (t === "code" || t === "mermaid" || t === "chart" || t === "echarts") {
      const lang = String(blk.meta?.lang || (t === "code" ? "" : t)).trim();
      if (txt.startsWith("```")) {
        parts.push(txt);
      } else {
        parts.push(`\`\`\`${lang}\n${txt}\n\`\`\``);
      }
    } else if (t === "table") {
      const tbl = tableBlockToMarkdown(blk);
      if (tbl.trim()) parts.push(tbl);
    } else if (t === "blockquote") {
      const quoted = txt
        .split("\n")
        .map((ln) => (ln.startsWith(">") ? ln : `> ${ln}`))
        .join("\n");
      if (quoted.trim()) parts.push(quoted);
    } else if (t === "hr") {
      parts.push("---");
    } else if (txt.trim()) {
      parts.push(txt);
    }
  }
  return parts.join("\n\n");
}

/**
 * Split markdown back into WorkspaceBlock items while reusing existing block_id
 * values when block structure/content matches.
 */
export function markdownToBlocks(
  markdown: string,
  existingBlocks: WorkspaceBlock[] = [],
): WorkspaceBlock[] {
  const src = String(markdown || "").replace(/\r\n?/g, "\n").trim();
  if (!src) return [];

  const chunks: { type: string; text: string; level?: number; meta?: Record<string, unknown> }[] = [];
  const lines = src.split("\n");
  let i = 0;

  while (i < lines.length) {
    const ln = lines[i];
    if (!ln.trim()) {
      i += 1;
      continue;
    }
    const fence = ln.match(/^\s*```([^\n`]*)$/);
    if (fence) {
      const lang = fence[1].trim();
      const buf: string[] = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      chunks.push({
        type: lang === "mermaid" || lang === "chart" || lang === "echarts" ? lang : "code",
        text: buf.join("\n"),
        ...(lang ? { meta: { lang } } : {}),
      });
      continue;
    }
    const hMatch = ln.match(/^(#{1,6})\s+(.+?)\s*$/);
    if (hMatch) {
      chunks.push({
        type: "heading",
        level: hMatch[1].length,
        text: hMatch[2].trim(),
      });
      i += 1;
      continue;
    }
    if (/^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$/.test(ln)) {
      chunks.push({ type: "hr", text: "---" });
      i += 1;
      continue;
    }
    const buf: string[] = [ln];
    i += 1;
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^\s*```/.test(lines[i]) &&
      !/^(#{1,6})\s+/.test(lines[i])
    ) {
      buf.push(lines[i]);
      i += 1;
    }
    const blockText = buf.join("\n");
    const isList = buf.every((x) => /^\s*(?:[-*+]|\d+\.)\s+/.test(x));
    const isQuote = buf.every((x) => /^\s*>/.test(x));
    const isTable = buf.length >= 2 && buf[0].includes("|") && /^\s*\|?\s*:?-{3,}/.test(buf[1]);
    chunks.push({
      type: isTable ? "table" : isList ? "list" : isQuote ? "blockquote" : "paragraph",
      text: blockText,
    });
  }

  const usedIds = new Set<string>();
  return chunks.map((ch, idx) => {
    let matchedId = "";
    const exact = existingBlocks.find(
      (b) => !usedIds.has(b.block_id) && b.type === ch.type && b.text.trim() === ch.text.trim(),
    );
    if (exact) {
      matchedId = exact.block_id;
    } else if (
      idx < existingBlocks.length &&
      !usedIds.has(existingBlocks[idx].block_id) &&
      existingBlocks[idx].type === ch.type
    ) {
      matchedId = existingBlocks[idx].block_id;
    } else {
      matchedId = `blk_local_${idx + 1}`;
      while (usedIds.has(matchedId)) {
        matchedId = `${matchedId}_x`;
      }
    }
    usedIds.add(matchedId);
    return {
      block_id: matchedId,
      type: ch.type,
      text: ch.text,
      ...(ch.level !== undefined ? { level: ch.level } : {}),
      ...(ch.meta ? { meta: ch.meta } : {}),
    };
  });
}

export function normalizeSnapshots(
  snapshots: (WorkspaceSnapshotInfo | number)[] | undefined,
): WorkspaceSnapshotInfo[] {
  if (!Array.isArray(snapshots)) return [];
  const out: WorkspaceSnapshotInfo[] = [];
  const seen = new Set<number>();
  for (const item of snapshots) {
    const rev = typeof item === "number" ? item : Number(item?.rev);
    if (!Number.isInteger(rev) || rev < 0 || seen.has(rev)) continue;
    seen.add(rev);
    if (typeof item === "number") {
      out.push({ rev });
    } else {
      out.push({
        rev,
        title: item.title,
        updated_at: item.updated_at,
        restored_from_rev: item.restored_from_rev,
      });
    }
  }
  return out.sort((a, b) => b.rev - a.rev);
}

export function formatBlockDiffText(block: WorkspaceBlock | null | undefined): string {
  if (!block) return "";
  if (block.type === "table" && Array.isArray(block.rows) && block.rows.length > 0) {
    return tableBlockToMarkdown(block);
  }
  if (block.type === "heading") {
    const lvl = Math.min(6, Math.max(1, Number(block.level || 2)));
    const clean = String(block.text || "").replace(/^#{1,6}\s+/, "").trim();
    return `${"#".repeat(lvl)} ${clean}`;
  }
  return String(block.text || "");
}

export function shouldOfferStudioHydration(turn: {
  streaming?: boolean;
  answer?: string;
  mode?: string;
  retrieval_mode?: string;
}): boolean {
  if (turn.streaming) return false;
  const answerLen = (turn.answer || "").trim().length;
  if (answerLen === 0) return false;
  if (turn.mode === "deep_research" || turn.retrieval_mode === "deep_research") return true;
  return answerLen >= 280;
}

export function isSparsePdfCitation(
  cit: Pick<AgentCitation, "source" | "layer" | "snippet" | "page_num" | "visual_assets" | "origin_sources">,
): boolean {
  if (cit.layer === "memory") return false;
  const srcLower = String(cit.source || "").toLowerCase();
  const hasPdfOrigin =
    Array.isArray(cit.origin_sources) &&
    cit.origin_sources.some((s) => String(s || "").toLowerCase().endsWith(".pdf"));
  const isPdf = srcLower.endsWith(".pdf") || hasPdfOrigin;
  if (!isPdf) return false;
  const snippetLen = String(cit.snippet || "").trim().length;
  const hasVisualAssets = Array.isArray(cit.visual_assets) && cit.visual_assets.length > 0;
  return snippetLen < 160 || hasVisualAssets || cit.page_num !== null && cit.page_num !== undefined;
}

export function buildSelectionRewritePrompt(req: {
  block_id: string;
  quote: string;
  instruction: string;
}): string {
  const cleanQuote = req.quote.trim().slice(0, 600);
  const cleanInst = req.instruction.trim();
  return [
    `请针对工作台文档块 \`${req.block_id}\` 中的选区内容进行局部改写（使用 doc_patch 保持其余内容不变）：`,
    `> 原文选区：${cleanQuote}`,
    `改写要求：${cleanInst}`,
  ].join("\n");
}
