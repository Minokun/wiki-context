import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  applyVaultMentionSelection,
  buildWorkbenchJumpPayload,
  canSelectSingleVault,
  classifyCitationBadge,
  computeVaultSelectionState,
  extractAtMentionQuery,
  extractTurnResearchPlan,
  filterMentionVaults,
  formatCitationLocation,
  formatJumpPayloadLocation,
  formatToolStepSummary,
  formatVaultRoutingTooltip,
  formatVaultScopeSummary,
  getRetrievalModeNotice,
  groupCitationsByVault,
  isVaultPoolSelectable,
  partitionCitationsForDisplay,
  pickCompatibleSelectAllVaults,
  pickDefaultSelectedVaults,
  extractCitedNumbersInOrder,
  reconcileVaultSelection,
  resolveBootOrCalibrationTab,
  shouldCollapseVaultScope,
  shouldDefaultToAskTab,
  shouldOfferDeepResearchEscalation,
  splitDocumentForHighlight,
  type VaultPoolEntry,
} from "../src/utils/assistantPoolRules.ts";
import { MAX_EXPORT_REPORT_BYTES, saveExportedFile } from "../src/platform/adapter.ts";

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

    const nums = extractCitedNumbersInOrder(
      "结论见 [28] 与 [58][28]，再见 [44]。忽略 `代码 [99]`、```md\n[88]\n```、[1](https://example.com) 和 ![2](a.png)。",
    );
    assert.deepEqual(nums, [28, 58, 44]);

    const part = partitionCitationsForDisplay(
      [
        { n: 1, vault_id: "alg", vault_name: "算法部", layer: "primary", source: "目录.md", line_start: 1, line_end: 5 },
        { n: 28, vault_id: "wiki", vault_name: "弓网科技", layer: "primary", source: "附：4C优化流程.docx", line_start: 8, line_end: 12 },
        { n: 44, vault_id: "rem", vault_name: "公司知识库", layer: "primary", source: "4C优化流程.md", line_start: 8, line_end: 20 },
        { n: 58, vault_id: "ima", vault_name: "全世界的知识库", layer: "primary", source: "附：4C优化流程.docx", line_start: 8, line_end: 15 },
      ],
      "摘要 [28]，对比 [58]，参考 [44]。",
    );
    assert.deepEqual(part.cited.map((c) => c.n), [28, 58, 44]);
    assert.deepEqual(part.uncited.map((c) => c.n), [1]);
    assert.equal(part.uncitedGroups[0]?.vaultId, "alg");

    const partEmpty = partitionCitationsForDisplay(
      [{ n: 1, vault_id: "alg", vault_name: "算法部", layer: "primary", source: "目录.md" }],
      "还没有引用编号。",
    );
    assert.equal(partEmpty.citedCount, 0);
    assert.equal(partEmpty.uncitedCount, 1);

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

  it("supports C1 remote_probe_skipped boot_eligible placeholder without ask->vaults reverse flicker", () => {
    const fastConfigRes = {
      supported: true,
      forbidden: false,
      config: {
        llm_ready: true,
        remote_probe_skipped: true,
        vaults: {
          "v-rem": { authorized: false, boot_eligible: true },
        },
      },
    };
    assert.equal(shouldDefaultToAskTab(fastConfigRes), true);
    assert.equal(
      shouldDefaultToAskTab({
        supported: true,
        forbidden: false,
        config: {
          llm_ready: true,
          remote_probe_skipped: false,
          vaults: { "v-rem": { authorized: false, boot_eligible: true } },
        },
      }),
      false,
    );

    const bootTab = resolveBootOrCalibrationTab({
      currentTab: "vaults",
      userNavigated: false,
      isInitialBoot: true,
      configRes: fastConfigRes,
    });
    assert.equal(bootTab, "ask");

    // Background calibration reveals remote vault is offline -> MUST stay on "ask", never flip back to "vaults"
    const failedFullRes = {
      supported: true,
      forbidden: false,
      config: {
        llm_ready: true,
        remote_probe_skipped: false,
        vaults: { "v-rem": { authorized: false, boot_eligible: true } },
      },
    };
    assert.equal(
      resolveBootOrCalibrationTab({
        currentTab: bootTab,
        userNavigated: false,
        isInitialBoot: false,
        configRes: failedFullRes,
      }),
      "ask",
    );

    // If boot timed out to "vaults", calibration can still promote one-way "vaults" -> "ask" unless user navigated
    assert.equal(
      resolveBootOrCalibrationTab({
        currentTab: "vaults",
        userNavigated: false,
        isInitialBoot: false,
        configRes: {
          supported: true,
          forbidden: false,
          config: { llm_ready: true, vaults: { "v-local": { authorized: true } } },
        },
      }),
      "ask",
    );
    assert.equal(
      resolveBootOrCalibrationTab({
        currentTab: "vaults",
        userNavigated: true,
        isInitialBoot: false,
        configRes: {
          supported: true,
          forbidden: false,
          config: { llm_ready: true, vaults: { "v-local": { authorized: true } } },
        },
      }),
      "vaults",
    );
  });

  it("pre-selects probe_pending & boot_eligible remote vaults and drops them once probe fails", () => {
    const pendingRemote: VaultPoolEntry = {
      id: "v-rem-pending",
      name: "远端知识库",
      kind: "remote",
      sensitive: false,
      llm_egress: "allow",
      authorized: false,
      probe_pending: true,
      boot_eligible: true,
    };
    assert.equal(isVaultPoolSelectable(pendingRemote), true);
    assert.deepEqual(pickDefaultSelectedVaults([pendingRemote]), ["v-rem-pending"]);

    const pendingState = computeVaultSelectionState([pendingRemote, LOCAL_SENS], ["v-rem-pending"]);
    assert.deepEqual(pendingState.validSelectedIds, ["v-rem-pending"]);
    assert.equal(pendingState.perVault["v-rem-pending"]?.disabled, false);
    assert.equal(pendingState.perVault["v-local-sens"]?.disabled, true);

    const offlineRemote: VaultPoolEntry = {
      ...pendingRemote,
      probe_pending: false,
      authorized: false,
    };
    assert.equal(isVaultPoolSelectable(offlineRemote), false);
    const offlineState = computeVaultSelectionState([offlineRemote], ["v-rem-pending"]);
    assert.deepEqual(offlineState.validSelectedIds, []);
    assert.equal(offlineState.perVault["v-rem-pending"]?.disabled, true);
  });

  it("handles Web fallback and Tauri payload size guard in saveExportedFile", async () => {
    const prevWindow = (globalThis as Record<string, unknown>).window;
    const prevDocument = (globalThis as Record<string, unknown>).document;
    const prevUrl = (globalThis as Record<string, unknown>).URL;
    try {
      let clickedDownload = "";
      let removed = false;
      (globalThis as Record<string, unknown>).window = {
        setTimeout: () => 1,
      };
      (globalThis as Record<string, unknown>).URL = {
        createObjectURL: () => "blob:mock",
        revokeObjectURL: () => {},
      };
      (globalThis as Record<string, unknown>).document = {
        body: {
          appendChild: () => {},
        },
        createElement: () => ({
          href: "",
          download: "",
          click() {
            clickedDownload = this.download;
          },
          remove() {
            removed = true;
          },
        }),
      };

      const webRes = await saveExportedFile(new Blob(["# hi"]), "report.md", "md");
      assert.deepEqual(webRes, { saved: true });
      assert.equal(clickedDownload, "report.md");
      assert.equal(removed, true);

      // Tauri size guards reject empty and > 16 MiB blobs
      (globalThis as Record<string, unknown>).window = {
        __TAURI_INTERNALS__: {},
      };
      await assert.rejects(
        () => saveExportedFile(new Blob([]), "empty.md", "md"),
        /为空/,
      );
      const tooBig = new Blob([new Uint8Array(MAX_EXPORT_REPORT_BYTES + 1)]);
      await assert.rejects(
        () => saveExportedFile(tooBig, "big.docx", "docx"),
        /16 MiB/,
      );
    } finally {
      (globalThis as Record<string, unknown>).window = prevWindow;
      (globalThis as Record<string, unknown>).document = prevDocument;
      (globalThis as Record<string, unknown>).URL = prevUrl;
    }
  });
});

describe("Q4 Deep Research escalation & plan extraction (#57)", () => {
  it("offers deep research escalation strictly on agent_forced with citations and incomplete/truncated signal", () => {
    const cit = [{ n: 1, vault_id: "v1", source: "doc.md" }];
    assert.equal(
      shouldOfferDeepResearchEscalation({
        retrieval_mode: "agent_forced",
        citations: cit,
        answer: "知识库中未找到足够信息。",
      }),
      true,
    );
    assert.equal(
      shouldOfferDeepResearchEscalation({
        retrieval_mode: "agent_forced",
        citations: cit,
        answer: "部分参数如下",
        meta: { truncated: true },
      }),
      true,
    );
    // Complete answer with agent_forced does NOT trigger escalation (#57: 7/10 were already complete)
    assert.equal(
      shouldOfferDeepResearchEscalation({
        retrieval_mode: "agent_forced",
        citations: cit,
        answer: "系统默认限流为 3500 RPS [1]。",
        meta: { truncated: false },
      }),
      false,
    );
    // Zero citations or non-forced modes do NOT trigger
    assert.equal(
      shouldOfferDeepResearchEscalation({
        retrieval_mode: "agent_forced",
        citations: [],
        answer: "知识库中未找到相关内容。",
      }),
      false,
    );
    assert.equal(
      shouldOfferDeepResearchEscalation({
        retrieval_mode: "agent",
        citations: cit,
        answer: "未能确认完整细节。",
      }),
      false,
    );
  });

  it("extracts clamped editable research plan from done meta or research_plan tool step", () => {
    const plan = extractTurnResearchPlan({
      question: "原始研究主题",
      meta: {
        research_plan: {
          title: "自定义标题",
          outline: Array.from({ length: 15 }, (_, i) => `节 ${i + 1}`),
          sub_questions: Array.from({ length: 8 }, (_, i) => `子问题 ${i + 1}`),
        },
      },
    });
    assert.ok(plan);
    assert.equal(plan.title, "自定义标题");
    assert.equal(plan.outline.length, 12);
    assert.equal(plan.sub_questions.length, 6);
  });
});

describe("Citation badges & highlight splitting", () => {
  it("classifies source paths and layers into accurate file-type badges", () => {
    assert.deepEqual(classifyCitationBadge("sources/spec.PDF", "primary"), { kind: "pdf", label: "PDF" });
    assert.deepEqual(classifyCitationBadge("史料/架构图.png", "primary"), { kind: "image", label: "图片" });
    assert.deepEqual(classifyCitationBadge("sources/plan.docx", "primary"), { kind: "office", label: "文档" });
    assert.deepEqual(classifyCitationBadge("知识库/总览.md", "wiki"), { kind: "wiki", label: "知识页" });
    assert.deepEqual(classifyCitationBadge("补充/mem-1.md", "memory"), { kind: "memory", label: "记忆" });
    assert.deepEqual(classifyCitationBadge("史料/记录.md", "primary"), { kind: "source", label: "原资料" });
  });

  it("splits frontmatter at line 1 and aligns highlight strictly by 1-based line numbers", () => {
    const doc = [
      "---",
      'source: "sources/a.md"',
      "---",
      "",
      "# Title",
      "Line six",
      "Line seven",
      "Line eight",
    ].join("\n");
    const split = splitDocumentForHighlight(doc, 1, 6, 7);
    assert.equal(split.frontmatter, 'source: "sources/a.md"');
    assert.equal(split.frontmatterLineCount, 4);
    assert.equal(split.bodyStartLine, 5);
    assert.equal(split.hasHighlight, true);
    assert.equal(split.before, "# Title");
    assert.equal(split.highlighted, "Line six\nLine seven");
    assert.equal(split.after, "Line eight");
  });

  it("does not treat mid-file --- rules as frontmatter when displayStartLine > 1", () => {
    const windowDoc = ["---", "body line 21", "body line 22"].join("\n");
    const split = splitDocumentForHighlight(windowDoc, 20, 21, 21);
    assert.equal(split.frontmatter, "");
    assert.equal(split.bodyStartLine, 20);
    assert.equal(split.hasHighlight, true);
    assert.equal(split.before, "---");
    assert.equal(split.highlighted, "body line 21");
    assert.equal(split.after, "body line 22");
  });

  it("handles out-of-range highlight lines gracefully", () => {
    const split = splitDocumentForHighlight("# Title\nLine 2", 1, 99, 105);
    assert.equal(split.hasHighlight, false);
    assert.equal(split.before, "# Title\nLine 2");
    assert.equal(split.highlighted, "");
    assert.equal(split.after, "");
  });
});

describe("reconcileVaultSelection auto-selection for newly authorized vaults", () => {
  const NEW_IMA: VaultPoolEntry = {
    id: "wiki-ima",
    name: "全世界的知识库",
    kind: "local",
    sensitive: false,
    llm_egress: "allow",
    authorized: true,
  };

  it("auto-selects newly authorized vaults when user has not touched selection", () => {
    const res = reconcileVaultSelection([LOCAL_NORM, REM_ALLOW, NEW_IMA], [LOCAL_NORM.id, REM_ALLOW.id], [LOCAL_NORM.id, REM_ALLOW.id], {
      userTouchedSelection: false,
      isPersistedConversation: false,
    });
    assert.deepEqual(res.selectedIds, [LOCAL_NORM.id, REM_ALLOW.id, NEW_IMA.id]);
    assert.deepEqual(res.nextKnownSelectableIds, [LOCAL_NORM.id, REM_ALLOW.id, NEW_IMA.id]);
  });

  it("appends newly authorized vault without re-checking a previously unchecked vault", () => {
    const res = reconcileVaultSelection([LOCAL_NORM, REM_ALLOW, NEW_IMA], [LOCAL_NORM.id], [LOCAL_NORM.id, REM_ALLOW.id], {
      userTouchedSelection: true,
      isPersistedConversation: false,
    });
    assert.deepEqual(res.selectedIds, [LOCAL_NORM.id, NEW_IMA.id]);
  });

  it("does not auto-append newly authorized vaults in persisted conversations", () => {
    const res = reconcileVaultSelection([LOCAL_NORM, REM_ALLOW, NEW_IMA], [LOCAL_NORM.id], [LOCAL_NORM.id, REM_ALLOW.id], {
      userTouchedSelection: true,
      isPersistedConversation: true,
    });
    assert.deepEqual(res.selectedIds, [LOCAL_NORM.id]);
  });

  it("respects cross-pool isolation when local sensitive vault is selected", () => {
    const NEW_REM: VaultPoolEntry = {
      id: "rem-new",
      name: "新远端库",
      kind: "remote",
      sensitive: false,
      llm_egress: "allow",
      authorized: true,
    };
    const res = reconcileVaultSelection([LOCAL_SENS, NEW_REM], [LOCAL_SENS.id], [LOCAL_SENS.id], {
      userTouchedSelection: true,
      isPersistedConversation: false,
    });
    assert.deepEqual(res.selectedIds, [LOCAL_SENS.id]);
  });
});

describe("vault scope picker collapse and summary helpers", () => {
  it("keeps <= 4 short vaults inline and collapses > 4 or long-named sets", () => {
    assert.equal(
      shouldCollapseVaultScope([
        { name: "研发库" },
        { name: "财务资料" },
        { name: "算法部" },
        { name: "我的文档" },
      ]),
      false,
    );
    assert.equal(
      shouldCollapseVaultScope([
        { name: "a" },
        { name: "b" },
        { name: "c" },
        { name: "d" },
        { name: "e" },
      ]),
      true,
    );
    assert.equal(
      shouldCollapseVaultScope([
        { name: "JC24-14上海21号线接触网作业车网检项目" },
        { name: "JC25-02宁波至象山市域动车组项目弓网在线监测系统" },
      ]),
      true,
    );
    assert.equal(
      shouldCollapseVaultScope([
        { name: "a".repeat(21) },
        { name: "b".repeat(21) },
      ]),
      false,
    );
    assert.equal(
      shouldCollapseVaultScope([
        { name: "a".repeat(21) },
        { name: "b".repeat(22) },
      ]),
      true,
    );
  });

  it("formats compact summaries across setup, empty, single, pair, partial, and all states", () => {
    const auth = [
      { id: "v1", name: "算法部" },
      { id: "v2", name: "研发管理" },
      { id: "v3", name: "我的文档" },
      { id: "v4", name: "财务类资料" },
    ];
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: [], selectedIds: [], setupNeededCount: 3 }),
      { label: "暂未开启知识库", countBadge: "3 待配置", tone: "setup" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: [], selectedIds: [], setupNeededCount: 0 }),
      { label: "暂未开启知识库", countBadge: "", tone: "setup" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: auth, selectedIds: [], setupNeededCount: 0 }),
      { label: "未选知识库", countBadge: "0/4", tone: "empty" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: [auth[0]], selectedIds: ["v1"], setupNeededCount: 0 }),
      { label: "算法部", countBadge: "", tone: "default" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: auth, selectedIds: ["v1"], setupNeededCount: 0 }),
      { label: "算法部", countBadge: "1/4", tone: "default" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: auth, selectedIds: ["v1", "v2"], setupNeededCount: 0 }),
      { label: "算法部、研发管理", countBadge: "2/4", tone: "default" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: auth, selectedIds: ["v1", "v2", "v3"], setupNeededCount: 0 }),
      { label: "已选知识库", countBadge: "3/4", tone: "default" },
    );
    assert.deepEqual(
      formatVaultScopeSummary({ authorized: auth, selectedIds: ["v1", "v2", "v3", "v4"], setupNeededCount: 0 }),
      { label: "全部知识库", countBadge: "4", tone: "default" },
    );
  });

  it("picks compatible select-all vaults respecting persistence and sensitive pools", () => {
    const vaults = [LOCAL_NORM, LOCAL_SENS, REM_ALLOW, REM_ONLY_LOCAL];
    assert.deepEqual(pickCompatibleSelectAllVaults(vaults), [LOCAL_NORM.id, REM_ALLOW.id]);
    assert.deepEqual(pickCompatibleSelectAllVaults(vaults, { isPersistedConversation: true }), [
      LOCAL_NORM.id,
      REM_ALLOW.id,
    ]);
    assert.deepEqual(pickCompatibleSelectAllVaults([LOCAL_SENS, REM_ONLY_LOCAL]), [LOCAL_SENS.id]);
    assert.deepEqual(
      pickCompatibleSelectAllVaults([LOCAL_SENS, REM_ONLY_LOCAL], { isPersistedConversation: true }),
      [],
    );
    assert.deepEqual(pickCompatibleSelectAllVaults([REM_ONLY_LOCAL]), [REM_ONLY_LOCAL.id]);
  });

  it("checks single-vault selection validity under persistence and authorization rules", () => {
    const unauth: VaultPoolEntry = { ...LOCAL_NORM, id: "v-unauth", authorized: false };
    const vaults = [LOCAL_NORM, LOCAL_SENS, REM_ALLOW, REM_ONLY_LOCAL, unauth];
    assert.equal(canSelectSingleVault(vaults, LOCAL_NORM.id), true);
    assert.equal(canSelectSingleVault(vaults, LOCAL_SENS.id), true);
    assert.equal(canSelectSingleVault(vaults, LOCAL_SENS.id, { isPersistedConversation: true }), false);
    assert.equal(canSelectSingleVault(vaults, REM_ONLY_LOCAL.id, { isPersistedConversation: true }), false);
    assert.equal(canSelectSingleVault(vaults, unauth.id), false);
  });
});
