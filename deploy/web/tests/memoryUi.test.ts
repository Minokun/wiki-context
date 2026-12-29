import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  buildMemoryListQuery,
  countPortraitManifestEntries,
  formatOccurredRange,
  formatProofBadge,
  stripHtmlCommentsForMarkdown,
  toDateInputValue,
} from "../src/utils/memoryHelpers.ts";

describe("memoryHelpers", () => {
  it("strips HTML comments from PORTRAIT.md without altering readable prose", () => {
    const raw = [
      "# User Portrait",
      "",
      "## Compact Summary",
      "Prefers concise Chinese answers.",
      "<!-- summary_eids=mem-1,mem-2 -->",
      "",
      "- Always verify tests <!-- blk:b-123 eids=mem-1 -->",
      "",
      "",
      "## Evidence IDs",
      "`mem-1`",
    ].join("\n");
    const cleaned = stripHtmlCommentsForMarkdown(raw);
    assert.ok(!cleaned.includes("<!--"));
    assert.ok(!cleaned.includes("summary_eids"));
    assert.ok(!cleaned.includes("blk:b-123"));
    assert.ok(cleaned.includes("- Always verify tests"));
    assert.ok(cleaned.includes("Prefers concise Chinese answers."));
  });

  it("formats proof_count badges only when count >= 2", () => {
    assert.equal(formatProofBadge(undefined), null);
    assert.equal(formatProofBadge(0), null);
    assert.equal(formatProofBadge(1), null);
    assert.equal(formatProofBadge(2), "×2");
    assert.equal(formatProofBadge(5), "×5");
  });

  it("formats occurred_start / occurred_end ranges cleanly", () => {
    assert.equal(formatOccurredRange("", ""), "");
    assert.equal(formatOccurredRange("2026-12-01", ""), "事件 2026-12-01 起");
    assert.equal(formatOccurredRange("", "2026-12-31"), "事件截至 2026-12-31");
    assert.equal(
      formatOccurredRange("2026-12-01T00:00:00+08:00", "2026-12-01T23:59:59.999999+08:00"),
      "事件 2026-12-01",
    );
    assert.equal(
      formatOccurredRange("2026-12-01T00:00:00+08:00", "2026-12-05T23:59:59+08:00"),
      "事件 2026-12-01 ~ 2026-12-05",
    );
    assert.equal(
      formatOccurredRange("2026-12-01T14:30:00+08:00", ""),
      "事件 2026-12-01 14:30 起",
    );
    assert.equal(
      formatOccurredRange("2026-12-01T16:30:00Z", ""),
      "事件 2026-12-02 00:30 起",
    );
  });

  it("normalizes date input values in Asia/Shanghai timezone", () => {
    assert.equal(toDateInputValue("2026-12-01"), "2026-12-01");
    assert.equal(toDateInputValue("2026-12-01T16:30:00Z"), "2026-12-02");
    assert.equal(toDateInputValue(""), "");
  });

  it("builds memory list query string with optional temporal filters", () => {
    const plain = new URLSearchParams(
      buildMemoryListQuery({
        vault_id: "__global__",
        status: "active",
        kind: "all",
        scope: "all",
        q: "",
        sort: "updated_desc",
      }),
    );
    assert.equal(plain.has("as_of"), false);
    assert.equal(plain.has("time_from"), false);
    assert.equal(plain.has("time_to"), false);

    const temporal = new URLSearchParams(
      buildMemoryListQuery({
        vault_id: "__global__",
        status: "active",
        kind: "decision",
        scope: "project",
        q: "auth",
        sort: "created_desc",
        temporal: { as_of: "2026-12-15", time_from: "2026-12-01", time_to: "2026-12-31" },
      }),
    );
    assert.equal(temporal.get("as_of"), "2026-12-15");
    assert.equal(temporal.get("time_from"), "2026-12-01");
    assert.equal(temporal.get("time_to"), "2026-12-31");
  });

  it("counts portrait manifest entries whether flat or nested", () => {
    assert.equal(countPortraitManifestEntries(null), 0);
    assert.equal(countPortraitManifestEntries({ "mem-1": "abcd1234", "mem-2": "efgh5678" }), 2);
    assert.equal(
      countPortraitManifestEntries({
        manifest: { "mem-1": "abcd1234", "mem-2": "efgh5678", "mem-3": "11112222" },
        last_evaluated_at: "2026-12-29T10:00:00+08:00",
      }),
      3,
    );
  });
});
