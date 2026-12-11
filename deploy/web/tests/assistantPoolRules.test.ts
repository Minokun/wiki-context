import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  applyVaultMentionSelection,
  buildWorkbenchJumpPayload,
  computeVaultSelectionState,
  extractAtMentionQuery,
  filterMentionVaults,
  formatCitationLocation,
  formatJumpPayloadLocation,
  formatToolStepSummary,
  formatVaultRoutingTooltip,
  getRetrievalModeNotice,
  groupCitationsByVault,
  pickDefaultSelectedVaults,
  shouldDefaultToAskTab,
  type VaultPoolEntry,
} from "../src/utils/assistantPoolRules.ts";

const LOCAL_NORM: VaultPoolEntry = {
  id: "v-local",
  name: "本地研发库",
  kind: "local",
  sensitive: false,
  llm_egress: "allow",
  authorized: true,
};

const LOCAL_SENS: VaultPoolEntry = {
  id: "v-local-sens",
  name: "本地敏感库",
  kind: "local",
  sensitive: true,
  llm_egress: "only_local",
  authorized: true,
};

const REM_ALLOW: VaultPoolEntry = {
  id: "v-rem-allow",
  name: "公司知识库",
  kind: "remote",
  sensitive: false,
  llm_egress: "allow",
  authorized: true,
};

const REM_ONLY_LOCAL: VaultPoolEntry = {
  id: "v-rem-local",
  name: "远端仅本机库",
  kind: "remote",
  sensitive: false,
  llm_egress: "only_local",
  authorized: true,
};

describe("assistantPoolRules state machine", () => {
  const allVaults = [LOCAL_NORM, LOCAL_SENS, REM_ALLOW, REM_ONLY_LOCAL];

  it("picks non-sensitive vaults by default when available", () => {
    assert.deepEqual(pickDefaultSelectedVaults(allVaults), ["v-local", "v-rem-allow"]);
    assert.deepEqual(pickDefaultSelectedVaults([LOCAL_SENS, REM_ONLY_LOCAL]), ["v-local-sens"]);
    assert.deepEqual(pickDefaultSelectedVaults([REM_ONLY_LOCAL]), ["v-rem-local"]);
  });

  it("blocks mixing local sensitive with any remote vault", () => {
    const state = computeVaultSelectionState(allVaults, ["v-local-sens", "v-rem-allow"]);
    assert.deepEqual(state.validSelectedIds, ["v-local-sens"]);
    assert.equal(state.isIncognito, true);
    assert.equal(state.perVault["v-rem-allow"]?.disabled, true);
    assert.equal(state.perVault["v-rem-local"]?.disabled, true);
    assert.equal(state.perVault["v-local"]?.disabled, false);
  });

  it("allows remote only_local + local normal but disables other remotes and local sensitive", () => {
    const state = computeVaultSelectionState(allVaults, ["v-rem-local", "v-local"]);
    assert.deepEqual(state.validSelectedIds, ["v-rem-local", "v-local"]);
    assert.equal(state.isIncognito, true);
    assert.equal(state.perVault["v-rem-allow"]?.disabled, true);
    assert.equal(state.perVault["v-local-sens"]?.disabled, true);
    assert.equal(state.perVault["v-rem-local"]?.disabled, false);
  });

  it("locks sensitive/only_local vaults out of persisted conversations", () => {
    const state = computeVaultSelectionState(allVaults, ["v-local", "v-local-sens"], {
      isPersistedConversation: true,
    });
    assert.deepEqual(state.validSelectedIds, ["v-local"]);
    assert.equal(state.isIncognito, false);
    assert.equal(state.perVault["v-local-sens"]?.disabled, true);
    assert.equal(state.perVault["v-rem-local"]?.disabled, true);
    assert.match(state.perVault["v-local-sens"]?.disabledReason || "", /新建无痕对话/);
  });

  it("formats 0-based page_num as +1 and preserves pageNum=0 in WorkbenchJumpPayload (G8)", () => {
    const cit = {
      n: 1,
      vault_id: "v-local",
      vault_name: "本地研发库",
      layer: "primary",
      source: "史料/手册.pdf",
      page_num: 0,
      line_start: null,
      line_end: null,
    };
    assert.equal(formatCitationLocation(cit), "第 1 页");
    const jump = buildWorkbenchJumpPayload(cit, "限流");
    assert.equal(jump.pageNum, 0);
    assert.equal(jump.vaultId, "v-local");
    assert.equal(jump.source, "史料/手册.pdf");
  });

  it("groups citations by vault and formats retrieval notices & tool summaries", () => {
    const grouped = groupCitationsByVault([
      { n: 1, vault_id: "a", vault_name: "A库", layer: "primary", source: "a.md", line_start: 1, line_end: 5 },
      { n: 2, vault_id: "b", vault_name: "B库", layer: "wiki", source: "b.md", line_start: 10, line_end: 20 },
      { n: 3, vault_id: "a", vault_name: "A库", layer: "primary", source: "a2.md", page_num: 2 },
    ]);
    assert.equal(grouped.length, 2);
    assert.deepEqual(grouped.map((g) => g.vaultId), ["a", "b"]);
    assert.equal(grouped[0]?.citations.length, 2);

    assert.equal(getRetrievalModeNotice("no_retrieval_first_turn")?.suppressCitations, true);
    assert.equal(getRetrievalModeNotice("no_retrieval_followup")?.suppressCitations, false);
    assert.equal(getRetrievalModeNotice("fallback")?.tone, "amber");

    const stepStr = formatToolStepSummary(
      { tool: "kb_read", vault: "v-local", args: { source: "a.pdf", page_num: 0 } },
      { "v-local": "本地研发库" },
    );
    assert.equal(stepStr, "阅读「本地研发库」a.pdf 第 1 页");
  });

  it("evaluates shouldDefaultToAskTab across supported, forbidden, llm_ready, and authorized vaults", () => {
    assert.equal(shouldDefaultToAskTab(null), false);
    assert.equal(shouldDefaultToAskTab(undefined), false);
    assert.equal(
      shouldDefaultToAskTab({
        supported: false,
        config: { llm_ready: true, vaults: { a: { authorized: true } } },
      }),
      false,
    );
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: true,
        config: { llm_ready: true, vaults: { a: { authorized: true } } },
      }),
      false,
    );
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: false,
        config: { llm_ready: false, vaults: { a: { authorized: true } } },
      }),
      false,
    );
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: false,
        config: { llm_ready: true, vaults: { a: { authorized: false } } },
      }),
      false,
    );
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: false,
        config: { llm_ready: true, vaults: {} },
      }),
      false,
    );
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: false,
        config: {
          llm_ready: true,
          vaults: { a: { authorized: false }, b: { authorized: true } },
        },
      }),
      true,
    );
  });

  it("formats WorkbenchJumpPayload locations preserving 0-based pageNum=0", () => {
    assert.equal(
      formatJumpPayloadLocation({ pageNum: 0, lineStart: null, lineEnd: null }),
      "第 1 页",
    );
    assert.equal(
      formatJumpPayloadLocation({ pageNum: 4, lineStart: 10, lineEnd: 20 }),
      "第 5 页",
    );
    assert.equal(
      formatJumpPayloadLocation({ pageNum: null, lineStart: 12, lineEnd: 28 }),
      "L12-28",
    );
    assert.equal(
      formatJumpPayloadLocation({ pageNum: null, lineStart: 12, lineEnd: null }),
      "L12-12",
    );
    assert.equal(
      formatJumpPayloadLocation({ pageNum: null, lineStart: null, lineEnd: null }),
      "L?-?",
    );
  });

  it("formats vault routing tooltip combining domain_profile and manual_description", () => {
    assert.equal(
      formatVaultRoutingTooltip({
        id: "wiki-remote",
        name: "公司知识库",
        domain_profile: {
          domain: "轨道交通工程",
          entity_hints: ["6C系统", "JC项目号"],
          query_tips: "提取项目编号",
        },
        manual_description: "公司文档查此库",
      }),
      "公司知识库\n领域：轨道交通工程\n关键词：6C系统、JC项目号\n检索提示：提取项目编号\n补充说明：公司文档查此库",
    );

    assert.equal(
      formatVaultRoutingTooltip({
        id: "wiki-remote",
        name: "公司知识库",
        domain_profile: {},
        manual_description: "仅手填描述",
      }),
      "公司知识库\n补充说明：仅手填描述",
    );

    assert.equal(
      formatVaultRoutingTooltip({
        id: "wiki-remote",
        name: "公司知识库",
        domain_profile: { domain: "仅有画像", entity_hints: [], query_tips: "" },
      }),
      "公司知识库\n领域：仅有画像",
    );

    assert.equal(
      formatVaultRoutingTooltip({
        id: "wiki-empty",
        domain_profile: null,
        manual_description: "",
      }),
      "wiki-empty",
    );
  });

  it("formats kb_search tool summary and supports @vault mention helpers", () => {
    assert.equal(
      formatToolStepSummary(
        { tool: "kb_search", vault: "v-local", args: { query: "限流阈值" }, hits_count: 4 },
        { "v-local": "本地研发库" },
      ),
      "搜索「本地研发库」关键词：限流阈值",
    );

    const m1 = extractAtMentionQuery("请帮我查 @研发", 8);
    assert.deepEqual(m1, { start: 5, end: 8, query: "研发" });
    assert.equal(extractAtMentionQuery("user@example.com", 12), null);
    assert.equal(extractAtMentionQuery("hello @v1 之后", 12), null);

    const filtered = filterMentionVaults(allVaults, "本地");
    assert.deepEqual(filtered.map((v) => v.id).sort(), ["v-local", "v-local-sens"]);

    // Persisted conversation blocks selecting sensitive vault via @mention
    const blocked = applyVaultMentionSelection(allVaults, ["v-local"], "v-local-sens", {
      isPersistedConversation: true,
    });
    assert.ok(blocked.blockedReason);
    assert.deepEqual(blocked.nextSelectedIds, ["v-local"]);

    // Selecting local sensitive switches away from incompatible remote vault
    const switched = applyVaultMentionSelection(allVaults, ["v-rem-allow"], "v-local-sens", {
      isPersistedConversation: false,
    });
    assert.equal(switched.blockedReason, undefined);
    assert.deepEqual(switched.nextSelectedIds, ["v-local-sens"]);
  });
});
