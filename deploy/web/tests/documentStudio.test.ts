import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  blocksToMarkdown,
  buildSelectionRewritePrompt,
  createInitialStudioState,
  extractTocFromBlocks,
  formatBlockDiffText,
  isSparsePdfCitation,
  markdownToBlocks,
  normalizeSnapshots,
  reduceStudioState,
  resolveAskLayoutMode,
  shouldOfferStudioHydration,
} from "../src/utils/documentStudio.ts";

describe("DocumentStudio state machine", () => {
  it("transitions cleanly across COLLAPSED <-> STUDIO_OPEN <-> SELECTION_REWRITE <-> DIFF_REVIEW", () => {
    let st = createInitialStudioState(0);
    assert.equal(st.mode, "COLLAPSED");

    st = reduceStudioState(st, { type: "OPEN_STUDIO" });
    assert.equal(st.mode, "STUDIO_OPEN");
    assert.equal(st.activeTab, "preview");

    st = reduceStudioState(st, {
      type: "START_SELECTION_REWRITE",
      blockId: "blk_1",
      quote: "接触网悬挂状态需要定期复测。",
    });
    assert.equal(st.mode, "SELECTION_REWRITE");
    assert.deepEqual(st.selection, {
      blockId: "blk_1",
      quote: "接触网悬挂状态需要定期复测。",
    });

    st = reduceStudioState(st, { type: "SUBMIT_SELECTION_REWRITE" });
    assert.equal(st.mode, "STUDIO_OPEN");
    assert.equal(st.selection, null);

    st = reduceStudioState(st, {
      type: "SYNC_PENDING_HUNKS",
      count: 2,
      focusDiff: true,
    });
    assert.equal(st.mode, "DIFF_REVIEW");
    assert.equal(st.activeTab, "diff");
    assert.equal(st.pendingHunksCount, 2);

    st = reduceStudioState(st, { type: "SYNC_PENDING_HUNKS", count: 0 });
    assert.equal(st.mode, "STUDIO_OPEN");
    assert.equal(st.activeTab, "preview");

    st = reduceStudioState(st, { type: "CLOSE_STUDIO" });
    assert.equal(st.mode, "COLLAPSED");
  });

  it("ignores empty selection quotes when entering SELECTION_REWRITE", () => {
    const open = reduceStudioState(createInitialStudioState(0), { type: "OPEN_STUDIO" });
    const same = reduceStudioState(open, {
      type: "START_SELECTION_REWRITE",
      blockId: "blk_1",
      quote: "   \n  ",
    });
    assert.equal(same.mode, "STUDIO_OPEN");
    assert.equal(same.selection, null);
  });
});

describe("Three-tier responsive layout breakpoints", () => {
  it("uses drawer below 1024px (e.g., 960px)", () => {
    const layout = resolveAskLayoutMode(960, true);
    assert.equal(layout.mode, "drawer");
    assert.equal(layout.useDrawer, true);
    assert.equal(layout.useRightTabs, true);
  });

  it("collapses left rail and uses tabbed right dock at 1024-1367px (e.g., 1240px)", () => {
    const closed = resolveAskLayoutMode(1240, false);
    assert.equal(closed.mode, "tabbed");
    assert.equal(closed.collapseLeftRail, false);
    assert.equal(closed.useRightTabs, true);

    const open = resolveAskLayoutMode(1240, true);
    assert.equal(open.mode, "tabbed");
    assert.equal(open.collapseLeftRail, true);
    assert.equal(open.useRightTabs, true);
    assert.equal(open.useDrawer, false);
  });

  it("expands multi-column split at >= 1368px", () => {
    const layout = resolveAskLayoutMode(1368, true);
    assert.equal(layout.mode, "split");
    assert.equal(layout.collapseLeftRail, false);
    assert.equal(layout.useRightTabs, false);
    assert.equal(layout.useDrawer, false);
  });
});

describe("DocumentStudio blocks, TOC, diff, and citation helpers", () => {
  it("converts blocks to markdown, extracts unique TOC anchors, and preserves block_ids on round-trip", () => {
    const blocks = [
      { block_id: "b1", type: "heading", level: 1, text: "总览" },
      { block_id: "b2", type: "paragraph", text: "第一段正文。" },
      { block_id: "b3", type: "heading", level: 2, text: "总览" },
      {
        block_id: "b4",
        type: "table",
        text: "",
        rows: [
          ["指标", "数值"],
          ["张力", 15],
        ],
      },
    ];
    const md = blocksToMarkdown(blocks);
    assert.match(md, /# 总览/);
    assert.match(md, /\| 指标 \| 数值 \|/);

    const toc = extractTocFromBlocks(blocks);
    assert.equal(toc.length, 2);
    assert.equal(toc[0].anchorId, "总览");
    assert.equal(toc[1].anchorId, "总览-2");

    const parsed = markdownToBlocks(md, blocks);
    assert.equal(parsed[0].block_id, "b1");
    assert.equal(parsed[1].block_id, "b2");
  });

  it("normalizes snapshot revisions descending and formats block diff text", () => {
    const snaps = normalizeSnapshots([0, { rev: 2, title: "v2" }, 1, { rev: 2 }]);
    assert.deepEqual(
      snaps.map((s) => s.rev),
      [2, 1, 0],
    );
    assert.equal(
      formatBlockDiffText({ block_id: "h1", type: "heading", level: 2, text: "结论" }),
      "## 结论",
    );
  });

  it("detects long/deep research answers and sparse scanned PDF citations", () => {
    assert.equal(
      shouldOfferStudioHydration({ streaming: false, answer: "短回答", mode: "fast" }),
      false,
    );
    assert.equal(
      shouldOfferStudioHydration({ streaming: false, answer: "结论", mode: "deep_research" }),
      true,
    );
    assert.equal(
      isSparsePdfCitation({
        layer: "primary",
        source: "docs/scan.pdf",
        snippet: "[第 4 页]",
        page_num: 3,
      }),
      true,
    );
    assert.equal(
      isSparsePdfCitation({
        layer: "memory",
        source: "docs/scan.pdf",
        snippet: "",
        page_num: 0,
      }),
      false,
    );

    const prompt = buildSelectionRewritePrompt({
      block_id: "blk_9",
      quote: "原句",
      instruction: "精简为要点",
    });
    assert.match(prompt, /blk_9/);
    assert.match(prompt, /精简为要点/);
  });
});
