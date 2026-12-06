import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { parseInlineTokens, parseMarkdownBlocks } from "../src/utils/assistantMarkdown.ts";

describe("assistantMarkdown parser", () => {
  it("parses headings, ul/ol lists, blockquotes, fenced code, and paragraphs", () => {
    const md = [
      "# 主标题",
      "",
      "## 二级标题",
      "",
      "> 注意：这是引用说明",
      "> 第二行引用",
      "",
      "- 无序项一",
      "* 无序项二",
      "",
      "3. 有序首项",
      "4. 有序次项",
      "",
      "```ts",
      "const x = 1;",
      "```",
      "",
      "普通段落文本 [1] 与 [2, 3]。",
    ].join("\n");

    const blocks = parseMarkdownBlocks(md);
    assert.equal(blocks[0]?.kind, "heading");
    assert.deepEqual(blocks[0], { kind: "heading", level: 1, text: "主标题" });
    assert.deepEqual(blocks[1], { kind: "heading", level: 2, text: "二级标题" });
    assert.deepEqual(blocks[2], { kind: "blockquote", lines: ["注意：这是引用说明", "第二行引用"] });
    assert.deepEqual(blocks[3], { kind: "ul", items: ["无序项一", "无序项二"] });
    assert.deepEqual(blocks[4], { kind: "ol", start: 3, items: ["有序首项", "有序次项"] });
    assert.deepEqual(blocks[5], { kind: "code", lang: "ts", text: "const x = 1;" });
    assert.deepEqual(blocks[6], { kind: "paragraph", text: "普通段落文本 [1] 与 [2, 3]。" });
  });

  it("renders valid citations as citation_group and keeps out-of-range markers as plain text (G8)", () => {
    const valid = new Set([1, 2]);
    const tokens = parseInlineTokens("使用 `cfg` 与 **加粗** 和 *斜体* 引用 [1] 及 [1, 2] 但忽略 [99] 与 [1、88]。", valid);
    const groups = tokens.filter((t) => t.kind === "citation_group");
    assert.equal(groups.length, 3);
    assert.deepEqual(groups[0], { kind: "citation_group", nums: [1] });
    assert.deepEqual(groups[1], { kind: "citation_group", nums: [1, 2] });
    assert.deepEqual(groups[2], { kind: "citation_group", nums: [1] });

    const texts = tokens
      .filter((t): t is Extract<typeof t, { kind: "text" }> => t.kind === "text")
      .map((t) => t.text)
      .join("");
    assert.match(texts, /\[99\]/);

    // When no citations are valid (e.g., no_retrieval_first_turn), NO citation buttons emit
    const suppressed = parseInlineTokens("幻觉引用 [1] [2]", new Set());
    assert.equal(suppressed.some((t) => t.kind === "citation_group"), false);
  });
});
