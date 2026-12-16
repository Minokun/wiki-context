import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  extractInlineVaultAssetKeys,
  isSafeImageUrl,
  parseInlineTokens,
  parseMarkdownBlocks,
  parseWctxAssetUrl,
  slugifyHeading,
} from "../src/utils/assistantMarkdown.ts";
import { sanitizeSvg } from "../src/components/renderers/svgSanitize.ts";

describe("assistantMarkdown parser", () => {
  it("parses headings with anchor IDs, ul/ol lists, blockquotes, fenced code, and paragraphs", () => {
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
    assert.deepEqual(blocks[0], { kind: "heading", level: 1, text: "主标题", id: "主标题" });
    assert.deepEqual(blocks[1], { kind: "heading", level: 2, text: "二级标题", id: "二级标题" });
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

  it("parses GFM tables, horizontal rules, links, strikethrough, __bold__, and indented lists", () => {
    const md = [
      "段落一",
      "",
      "---",
      "",
      "| 项目 | 指标 | 备注 |",
      "| :--- | :---: | ---: |",
      "| A\\|B | 100 | [1] 达标 |",
      "| C | 200 | **重点** |",
      "",
      "- 一级",
      "  - 二级缩进",
    ].join("\n");

    const blocks = parseMarkdownBlocks(md);
    assert.deepEqual(blocks[0], { kind: "paragraph", text: "段落一" });
    assert.deepEqual(blocks[1], { kind: "hr" });
    assert.deepEqual(blocks[2], {
      kind: "table",
      headers: ["项目", "指标", "备注"],
      alignments: ["left", "center", "right"],
      rows: [
        ["A|B", "100", "[1] 达标"],
        ["C", "200", "**重点**"],
      ],
    });
    assert.deepEqual(blocks[3], {
      kind: "ul",
      items: ["一级", "二级缩进"],
      indents: [0, 1],
    });

    const inline = parseInlineTokens(
      "访问 [官网](https://example.com/docs) 与 ~~旧值~~ __新值__ 忽略 [xss](javascript:alert(1)) [1]",
      new Set([1]),
    );
    assert.deepEqual(inline, [
      { kind: "text", text: "访问 " },
      { kind: "link", label: "官网", href: "https://example.com/docs" },
      { kind: "text", text: " 与 " },
      { kind: "strike", text: "旧值" },
      { kind: "text", text: " " },
      { kind: "bold", text: "新值" },
      { kind: "text", text: " 忽略 [xss](javascript:alert(1)) " },
      { kind: "citation_group", nums: [1] },
    ]);
  });

  it("generates unique heading slugs for TOC navigation", () => {
    assert.equal(slugifyHeading("## `API` [Overview](https://x.test) v2.0!"), "api-overview-v20");
    const blocks = parseMarkdownBlocks("# 章节一\n\n## 章节一\n\n### 章节一");
    assert.deepEqual(
      blocks.map((b) => (b.kind === "heading" ? b.id : "")),
      ["章节一", "章节一-1", "章节一-2"],
    );
  });

  it("parses mermaid, chart, echarts blocks and block/inline LaTeX math safely", () => {
    const md = [
      "```mermaid",
      "flowchart LR",
      "  A --> B",
      "```",
      "",
      "```chart",
      '{"type":"bar","data":[{"label":"Q1","value":12}]}',
      "```",
      "",
      "```echarts",
      '{"series":[{"type":"line","data":[1,2,3]}]}',
      "```",
      "",
      "$$",
      "E = mc^2",
      "$$",
      "",
      "$$a^2 + b^2 = c^2$$",
    ].join("\n");

    const blocks = parseMarkdownBlocks(md);
    assert.deepEqual(blocks[0], { kind: "mermaid", text: "flowchart LR\n  A --> B" });
    assert.deepEqual(blocks[1], {
      kind: "chart",
      variant: "chart",
      text: '{"type":"bar","data":[{"label":"Q1","value":12}]}',
    });
    assert.deepEqual(blocks[2], {
      kind: "chart",
      variant: "echarts",
      text: '{"series":[{"type":"line","data":[1,2,3]}]}',
    });
    assert.deepEqual(blocks[3], { kind: "math", text: "E = mc^2" });
    assert.deepEqual(blocks[4], { kind: "math", text: "a^2 + b^2 = c^2" });

    // Inline math vs currency protection
    const inlineMath = parseInlineTokens("公式 $x^2 + y^2$ 与价格 $5 和 $10 以及 $5-$10 还有 \\$z\\$", new Set());
    assert.deepEqual(inlineMath, [
      { kind: "text", text: "公式 " },
      { kind: "math_inline", text: "x^2 + y^2" },
      { kind: "text", text: " 与价格 $5 和 $10 以及 $5-$10 还有 \\$z\\$" },
    ]);
  });

  it("parses GitHub callouts, nested blockquotes, mixed nested lists, and safe images", () => {
    const md = [
      "> [!WARNING] 注意事项",
      "> 第一行警告",
      "> > 嵌套引用内容",
      "",
      "- 外层项",
      "  1. 内嵌有序",
      "  2. 第二项",
      "",
      "1. 步骤一",
      "   - 子要点",
    ].join("\n");

    const blocks = parseMarkdownBlocks(md);
    assert.deepEqual(blocks[0], {
      kind: "callout",
      variant: "warning",
      title: "注意事项",
      lines: ["第一行警告", "> 嵌套引用内容"],
    });
    assert.deepEqual(blocks[1], {
      kind: "ul",
      items: ["外层项", "内嵌有序", "第二项"],
      indents: [0, 1, 1],
      itemKinds: ["ul", "ol", "ol"],
    });
    assert.deepEqual(blocks[2], {
      kind: "ol",
      start: 1,
      items: ["步骤一", "子要点"],
      indents: [0, 1],
      itemKinds: ["ol", "ul"],
    });

    // Nested blockquote content parses recursively
    const nested = parseMarkdownBlocks((blocks[0] as Extract<typeof blocks[0], { kind: "callout" }>).lines.join("\n"));
    assert.deepEqual(nested[0], { kind: "paragraph", text: "第一行警告" });
    assert.deepEqual(nested[1], { kind: "blockquote", lines: ["嵌套引用内容"] });

    // Safe vs unsafe images
    assert.equal(isSafeImageUrl("https://cdn.example.com/fig.png"), true);
    assert.equal(isSafeImageUrl("data:image/png;base64,iVBORw0KGgo="), true);
    assert.equal(isSafeImageUrl("data:image/svg+xml;base64,PHN2Zz4="), false);
    assert.equal(isSafeImageUrl("javascript:alert(1)"), false);

    const imgTokens = parseInlineTokens(
      "![架构图](https://cdn.example.com/arch.png) ![恶意](javascript:alert(1)) ![svg](data:image/svg+xml;base64,PHN2Zz4=)",
      new Set(),
    );
    assert.deepEqual(imgTokens, [
      { kind: "image", alt: "架构图", src: "https://cdn.example.com/arch.png" },
      { kind: "text", text: " ![恶意](javascript:alert(1)) ![svg](data:image/svg+xml;base64,PHN2Zz4=)" },
    ]);
  });

  it("parses wctx-asset inline vault images safely and extracts inline asset keys", () => {
    assert.deepEqual(parseWctxAssetUrl("wctx-asset://19/image3.png"), {
      citationN: 19,
      asset: "image3.png",
    });
    assert.equal(parseWctxAssetUrl("wctx-asset://0/image3.png"), null);
    assert.equal(parseWctxAssetUrl("wctx-asset://19/../etc/passwd"), null);
    assert.equal(parseWctxAssetUrl("wctx-asset://19/sub/image3.png"), null);
    assert.equal(parseWctxAssetUrl("wctx-asset://19/"), null);

    const tokens = parseInlineTokens(
      "![吊弦示例](wctx-asset://19/image3.png) ![越界](wctx-asset://99/image4.png)",
      new Set([19]),
    );
    assert.deepEqual(tokens, [
      { kind: "vault_image", alt: "吊弦示例", citationN: 19, asset: "image3.png" },
      { kind: "text", text: " 越界" },
    ]);

    const keys = extractInlineVaultAssetKeys(
      "#### C_CLSDXXJ\n![吊弦示例](wctx-asset://19/image3.png)\n![缺失](wctx-asset://99/image4.png)",
      [
        { n: 19, vault_id: "wiki", source: "史料/4C接触网标注规范.docx" },
        { n: 20, vault_id: "wiki", source: "史料/4C接触网标注规范.docx" },
      ],
    );
    assert.deepEqual(Array.from(keys), ["wiki::史料/4C接触网标注规范.docx::image3.png"]);

    const backtickTokens = parseInlineTokens(
      "说明 `[1]` ，数组 `arr[1]` 和 `![吊弦](wctx-asset://1/image3.png)` 结束。",
      new Set([1]),
    );
    assert.deepEqual(backtickTokens, [
      { kind: "text", text: "说明 " },
      { kind: "citation_group", nums: [1] },
      { kind: "text", text: " ，数组 " },
      { kind: "code", text: "arr[1]" },
      { kind: "text", text: " 和 " },
      { kind: "vault_image", alt: "吊弦", citationN: 1, asset: "image3.png" },
      { kind: "text", text: " 结束。" },
    ]);
  });
});

describe("svgSanitize XSS whitelist", () => {
  it("strips script, foreignObject, on* event handlers, and dangerous href/CSS while keeping safe SVG", () => {
    const dirty = `
      <svg viewBox="0 0 100 100" onload="alert(1)">
        <style>
          @import url('https://evil.com/x.css');
          .node rect { fill: #fff; background: expression(alert(1)); }
        </style>
        <script>alert("xss")</script>
        <foreignObject x="0" y="0" width="50" height="50">
          <body xmlns="http://www.w3.org/1999/xhtml">
            <iframe src="https://evil.com/phish"></iframe>
            <a href="javascript:alert(1)" onclick="evil()">click</a>
          </body>
        </foreignObject>
        <g onclick="steal()">
          <rect x="10" y="10" width="20" height="20" fill="url(#grad1)" />
          <path d="M0 0 L10 10" stroke="#111" style="fill:url(https://evil.com/track)" />
          <a href="java&#x09;script:alert(1)"><text x="5" y="15">bad</text></a>
          <a xlink:href="data:text/html,<script>alert(1)</script>"><text x="5" y="25">bad2</text></a>
          <a href="https://example.com/ok"><text x="5" y="35">ok</text></a>
          <use href="#icon-check" />
          <use href="https://evil.com/sprite.svg#x" />
        </g>
        <defs>
          <linearGradient id="grad1"><stop offset="0%" stop-color="#000" /></linearGradient>
        </defs>
      </svg>
    `;

    const clean = sanitizeSvg(dirty);
    assert.match(clean, /^<svg\b/);
    assert.doesNotMatch(clean, /<script/i);
    assert.doesNotMatch(clean, /foreignObject/i);
    assert.doesNotMatch(clean, /<iframe/i);
    assert.doesNotMatch(clean, /\bonload=/i);
    assert.doesNotMatch(clean, /\bonclick=/i);
    assert.doesNotMatch(clean, /javascript:/i);
    assert.doesNotMatch(clean, /data:text\/html/i);
    assert.doesNotMatch(clean, /@import/i);
    assert.doesNotMatch(clean, /expression\(/i);
    assert.doesNotMatch(clean, /evil\.com/);

    assert.match(clean, /<rect\b[^>]*fill="url\(#grad1\)"/);
    assert.match(clean, /<a href="https:\/\/example\.com\/ok">/);
    assert.match(clean, /<use href="#icon-check" \/>/);
    assert.match(clean, /\.node rect \{ fill: #fff;/);
  });

  it("returns empty string when input contains no svg root", () => {
    assert.equal(sanitizeSvg("<div><script>alert(1)</script></div>"), "");
  });
});
