import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  buildVaultCallDistribution,
  computeGlobalVaultTotals,
  formatElapsedDuration,
  formatRemoteHostBadge,
  formatSyncPhase,
  formatSyncProgressLabel,
  formatUnsyncedTooltip,
  getVaultCardRemoteAction,
  getVaultSidebarStatus,
  getVaultSummaryStatusText,
  groupRemoteVaultsByHost,
  resolveVaultTimestamps,
  type VaultSidebarInput,
} from "../src/utils/vaultStatus.ts";

function makeLocalVault(overrides: Partial<VaultSidebarInput> = {}): VaultSidebarInput {
  return {
    id: "wiki-personal",
    kind: "local",
    ready: true,
    source_available: true,
    wiki_docs: 42,
    uncompiled_count: 0,
    stale_count: 0,
    unsynced_count: 0,
    unsynced_sample: [],
    sources_path: "/Users/wxk/Notes",
    path: "/Users/wxk/.wiki-context/vaults/wiki-personal",
    ...overrides,
  };
}

describe("vaultStatus helpers", () => {
  it("formats unsynced tooltip with file samples and overflow summary", () => {
    assert.equal(formatUnsyncedTooltip([], 0), undefined);
    assert.equal(formatUnsyncedTooltip(undefined, undefined), undefined);

    assert.equal(
      formatUnsyncedTooltip([], 3),
      "发现 3 项未同步变更，点击同步更新索引",
    );

    assert.equal(
      formatUnsyncedTooltip(["AI相关/AGENTS提示词.md", "notes/todo.md"], 2),
      "未同步变更（2 项）：\nAI相关/AGENTS提示词.md\nnotes/todo.md",
    );

    assert.equal(
      formatUnsyncedTooltip(["a.md", "b.md"], 5),
      "未同步变更（5 项）：\na.md\nb.md\n…另有 3 项未列出",
    );
  });

  it("computes sidebar status when both unsynced and pending compile items exist", () => {
    const status = getVaultSidebarStatus(
      makeLocalVault({
        unsynced_count: 2,
        uncompiled_count: 3,
        stale_count: 1,
        unsynced_sample: ["AI相关/AGENTS提示词.md", "新增文档.md"],
      }),
    );

    assert.equal(status.subtitle, "待同步 2 · 待整理 4");
    assert.equal(status.hasUnsynced, true);
    assert.equal(status.unsyncedCount, 2);
    assert.equal(status.pendingCount, 4);
    assert.match(status.title, /AI相关\/AGENTS提示词\.md/);
    assert.match(status.title, /新增文档\.md/);
    assert.match(status.title, /\/Users\/wxk\/Notes/);
  });

  it("computes sidebar status when only unsynced changes exist", () => {
    const status = getVaultSidebarStatus(
      makeLocalVault({
        unsynced_count: 1,
        unsynced_sample: ["AI相关/AGENTS提示词.md"],
      }),
    );

    assert.equal(status.subtitle, "待同步 1 项");
    assert.equal(status.hasUnsynced, true);
    assert.equal(status.unsyncedCount, 1);
    assert.equal(status.pendingCount, 0);
    assert.match(status.title, /AI相关\/AGENTS提示词\.md/);
  });

  it("preserves pending compile and synced states when unsynced_count is zero", () => {
    const pendingOnly = getVaultSidebarStatus(
      makeLocalVault({
        uncompiled_count: 2,
        stale_count: 1,
      }),
    );
    assert.equal(pendingOnly.subtitle, "待整理 3 篇");
    assert.equal(pendingOnly.hasUnsynced, false);
    assert.equal(pendingOnly.title, "/Users/wxk/Notes");

    const allClean = getVaultSidebarStatus(makeLocalVault({ wiki_docs: 18 }));
    assert.equal(allClean.subtitle, "已整理 18 篇");
    assert.equal(allClean.hasUnsynced, false);
  });

  it("handles offline source directory and remote vaults", () => {
    const offline = getVaultSidebarStatus(
      makeLocalVault({ source_available: false, unsynced_count: 2 }),
    );
    assert.equal(offline.subtitle, "源目录离线");
    assert.equal(offline.isError, true);

    const remoteOnline = getVaultSidebarStatus({
      id: "wiki-remote",
      kind: "remote",
      ready: true,
      remote_uid: "alice",
      wiki_docs: 0,
      path: "",
      gateway_url: "https://example.local",
    });
    assert.equal(remoteOnline.subtitle, "共享 · alice");
    assert.equal(remoteOnline.hasUnsynced, false);

    const remoteOffline = getVaultSidebarStatus({
      id: "wiki-remote",
      kind: "remote",
      ready: false,
      online_error: "timeout",
      wiki_docs: 0,
      path: "",
      gateway_url: "https://example.local",
    });
    assert.equal(remoteOffline.subtitle, "连接异常 / 已离线");
    assert.equal(remoteOffline.title, "timeout");
    assert.equal(remoteOffline.isError, true);
  });

  it("computes active vault summary status text without falsely claiming synced when unsynced > 0", () => {
    assert.deepEqual(
      getVaultSummaryStatusText({ uncompiled_count: 0, unsynced_count: 0 }),
      { text: "已全部同步", tone: "muted" },
    );

    assert.deepEqual(
      getVaultSummaryStatusText({ uncompiled_count: 0, unsynced_count: 3 }),
      { text: "另有 3 项待同步", tone: "amber" },
    );

    assert.deepEqual(
      getVaultSummaryStatusText({ uncompiled_count: 5, cluster_count: 2, unsynced_count: 1 }),
      { text: "5 份待整理 → 归并 2 篇", tone: "muted" },
    );
  });

  it("formats sync phases, labels, and sidebar syncing status", () => {
    assert.equal(formatSyncPhase("starting"), "准备同步");
    assert.equal(formatSyncPhase("scanning"), "正在扫描文件");
    assert.equal(formatSyncPhase("checking"), "正在校验变更");
    assert.equal(formatSyncPhase("listing"), "正在扫描远端目录");
    assert.equal(formatSyncPhase("fetching"), "正在拉取远端文档");
    assert.equal(formatSyncPhase("syncing"), "正在拉取远端文档");
    assert.equal(formatSyncPhase("extracting"), "正在提取文档内容");
    assert.equal(formatSyncPhase("extracting_visual"), "正在解析图片与图表");
    assert.equal(formatSyncPhase("rebuilding_index"), "正在建立搜索索引");
    assert.equal(formatSyncPhase(undefined), "正在同步");

    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "scanning", done: 120, total: 0 } }),
      "扫描中 (120)",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "scanning", done: 0, total: 0 } }),
      "扫描文件中",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "checking", done: 45, total: 200 } }),
      "校验 45/200",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "checking", done: 0, total: 0 } }),
      "校验中",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "listing", done: 12, total: 0 } }),
      "扫描中 (12)",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "listing", done: 0, total: 0 } }),
      "扫描目录中",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "fetching", done: 3, total: 10 } }),
      "拉取 3/10",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "extracting", done: 2, total: 5 } }),
      "提取 2/5",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "extracting_visual", done: 1, total: 4 } }),
      "解析图表 1/4",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "rebuilding_index", done: 120, total: 500 } }),
      "建索引 120/500",
    );
    assert.equal(
      formatSyncProgressLabel({ status: "running", progress: { phase: "rebuilding_index", done: 4, total: 4 } }),
      "建索引中",
    );

    const base = Date.parse("2026-12-22T14:00:00+08:00");
    assert.equal(formatElapsedDuration("", base), "");
    assert.equal(formatElapsedDuration("not-a-date", base), "");
    assert.equal(formatElapsedDuration("2026-12-22T14:00:00+08:00", base + 12_000), "12秒");
    assert.equal(formatElapsedDuration("2026-12-22T14:00:00+08:00", base + 125_000), "2分05秒");
    assert.equal(formatElapsedDuration("2026-12-22T14:00:00+08:00", base + 3_720_000), "1小时02分");

    const syncingStatus = getVaultSidebarStatus(
      makeLocalVault({ unsynced_count: 15, uncompiled_count: 3 }),
      {
        status: "running",
        progress: { phase: "fetching", done: 5, total: 20, current: "算法周会.md" },
      },
    );
    assert.equal(syncingStatus.subtitle, "正在拉取远端文档");
    assert.equal(syncingStatus.title, "正在拉取远端文档：算法周会.md");
    assert.equal(syncingStatus.hasUnsynced, false);
    assert.equal(syncingStatus.unsyncedCount, 0);
    assert.equal(syncingStatus.isError, false);
  });

  it("aggregates global vault totals across local and remote vaults", () => {
    const totals = computeGlobalVaultTotals(
      [
        {
          id: "v1",
          kind: "local",
          docs: 16,
          wiki_docs: 1,
          active_memory_notes: 2,
          sections: 231,
          source_bytes: 1600,
          workspace_bytes: 500,
          unsynced_count: 3,
          uncompiled_count: 4,
          stale_count: 1,
        },
        {
          id: "v2",
          kind: "local",
          docs: 63,
          wiki_docs: 26,
          active_memory_notes: 0,
          sections: 1000,
          source_bytes: 4000,
          workspace_bytes: 1200,
          unsynced_count: 0,
          uncompiled_count: 0,
          stale_count: 0,
          compile_job: { job_id: "j2", kind: "compile", status: "running" },
        },
        {
          id: "v3",
          kind: "remote",
          docs: 100,
          wiki_docs: 40,
          active_memory_notes: 5,
          sections: 800,
          source_bytes: 0,
          workspace_bytes: 0,
          unsynced_count: 9,
          uncompiled_count: 7,
          stale_count: 2,
        },
      ],
      { v1: { status: "running" } },
      {},
    );

    assert.deepEqual(totals, {
      vaultCount: 3,
      localCount: 2,
      remoteCount: 1,
      docs: 179,
      wikiDocs: 67,
      activeMemoryNotes: 7,
      sections: 2031,
      sourceBytes: 5600,
      workspaceBytes: 1700,
      unsyncedCount: 3,
      pendingCompileCount: 5,
      syncingCount: 1,
      compilingCount: 1,
    });
  });

  it("builds 24h call distribution hiding zero vaults and surfacing unmatched calls", () => {
    const vaults = [
      { id: "algo", name: "算法部" },
      { id: "rd", name: "研发 & 技术" },
      { id: "fin", name: "财务类资料" },
      { id: "qianji", name: "千机大模型" },
      { id: "gw", name: "成都弓网" },
    ];

    const withOther = buildVaultCallDistribution(
      vaults,
      [
        { vault_id: "algo", count: 1 },
        { vault_id: "fin", count: 10 },
        { vault_id: "qianji", count: 1 },
        { vault_id: "gw", count: 3 },
        { vault_id: "deleted-vault", count: 6 },
      ],
      21,
    );
    assert.equal(withOther.total, 21);
    assert.equal(withOther.matchedCalls, 15);
    assert.equal(withOther.otherCalls, 6);
    assert.equal(withOther.zeroCount, 1);
    assert.deepEqual(
      withOther.activeItems.map((x) => ({ id: x.id, count: x.count, isOther: x.isOther })),
      [
        { id: "fin", count: 10, isOther: false },
        { id: "gw", count: 3, isOther: false },
        { id: "algo", count: 1, isOther: false },
        { id: "qianji", count: 1, isOther: false },
        { id: "__other__", count: 6, isOther: true },
      ],
    );
    const pctSum = withOther.activeItems.reduce((acc, x) => acc + x.pct, 0);
    assert.ok(Math.abs(pctSum - 100) < 1e-6);

    const exact = buildVaultCallDistribution(
      vaults.slice(0, 2),
      [
        { vault_id: "algo", count: 4 },
        { vault_id: "rd", count: 6 },
      ],
      10,
    );
    assert.equal(exact.otherCalls, 0);
    assert.equal(exact.zeroCount, 0);
    assert.equal(exact.activeItems.some((x) => x.isOther), false);
    assert.equal(exact.activeItems[0].id, "rd");
  });

  it("resolves vault created_at and latest updated_at across mixed timezones", () => {
    assert.deepEqual(resolveVaultTimestamps({}), { createdAt: "", updatedAt: "" });

    assert.deepEqual(
      resolveVaultTimestamps({
        added_at: "2026-11-23T05:01:12Z",
        generated_at: "2026-12-14T10:30:09+08:00",
        ima_last_synced_at: "2026-12-14T03:00:00Z", // 11:00:00+08:00 (latest)
      }),
      {
        createdAt: "2026-11-23T05:01:12Z",
        updatedAt: "2026-12-14T03:00:00Z",
      },
    );

    assert.deepEqual(
      resolveVaultTimestamps({
        created_at: "2026-12-01T08:00:00+08:00",
        added_at: "2026-11-23T05:01:12Z",
        updated_at: "2026-12-21T14:07:28+08:00",
        generated_at: "2026-12-21T14:10:07+08:00",
        dingtalk_last_synced_at: "2026-12-21T14:07:28+08:00",
      }),
      {
        createdAt: "2026-12-01T08:00:00+08:00",
        updatedAt: "2026-12-21T14:10:07+08:00",
      },
    );

    assert.deepEqual(
      resolveVaultTimestamps({
        generated_at: "2026-12-24T10:00:00+08:00",
        nas_last_synced_at: "2026-12-24T12:00:00+08:00",
      }),
      {
        createdAt: "",
        updatedAt: "2026-12-24T12:00:00+08:00",
      },
    );

    assert.deepEqual(
      resolveVaultTimestamps({
        generated_at: "2026-12-24T10:00:00+08:00",
        svn_last_synced_at: "2026-12-24T13:30:00+08:00",
      }),
      {
        createdAt: "",
        updatedAt: "2026-12-24T13:30:00+08:00",
      },
    );

    assert.deepEqual(
      resolveVaultTimestamps({
        generated_at: "2026-12-24T10:00:00+08:00",
        feishu_last_synced_at: "2026-12-24T15:00:00+08:00",
      }),
      {
        createdAt: "",
        updatedAt: "2026-12-24T15:00:00+08:00",
      },
    );
  });

  it("shows neutral disconnected state for soft-disconnected remote vaults", () => {
    const status = getVaultSidebarStatus({
      id: "market",
      kind: "remote",
      ready: false,
      disconnected: true,
      remote_uid: "wxk",
      wiki_docs: 0,
      gateway_url: "http://100.64.195.4:8090",
      path: "http://100.64.195.4:8090/mcp/market",
    });
    assert.deepEqual(status, {
      subtitle: "共享 · 已断开",
      title: "已手动断开，可随时一键重连",
      hasUnsynced: false,
      isError: false,
      unsyncedCount: 0,
      pendingCount: 0,
    });
  });

  it("shows access revoked state for remote vaults whose server token lost permission", () => {
    const status = getVaultSidebarStatus({
      id: "market",
      kind: "remote",
      ready: false,
      disconnected: false,
      access_revoked: true,
      access_revoked_reason: "服务端令牌已收回该知识库的访问权限",
      remote_uid: "wxk",
      wiki_docs: 0,
      gateway_url: "http://100.64.195.4:8090",
      path: "http://100.64.195.4:8090/mcp/market",
    });
    assert.deepEqual(status, {
      subtitle: "共享 · 权限已收回",
      title: "服务端令牌已收回该知识库的访问权限",
      hasUnsynced: false,
      isError: false,
      unsyncedCount: 0,
      pendingCount: 0,
    });
  });

  it("soft-disconnects connected remote vaults on card action and only allows hard-remove after disconnect or revoke", () => {
    assert.equal(
      getVaultCardRemoteAction({ kind: "remote", disconnected: false, access_revoked: false }),
      "disconnect",
    );
    assert.equal(
      getVaultCardRemoteAction({ kind: "remote", disconnected: true, access_revoked: false }),
      "remove",
    );
    assert.equal(
      getVaultCardRemoteAction({ kind: "remote", disconnected: false, access_revoked: true }),
      "remove",
    );
    assert.equal(
      getVaultCardRemoteAction({ kind: "local", disconnected: false, access_revoked: false }),
      "remove",
    );
  });

  it("groups remote vaults by host with per-host status counts and IP:port fallback", () => {
    const groups = groupRemoteVaultsByHost([
      { id: "local-1", kind: "local", ready: true },
      {
        id: "wiki-remote",
        kind: "remote",
        gateway_url: "http://100.64.195.4:8090",
        instance_id: "inst_90",
        remote_host: "user-R485I",
        ready: true,
      },
      {
        id: "wiki-safe",
        kind: "remote",
        gateway_url: "http://100.64.195.4:8090",
        instance_id: "inst_90",
        remote_host: "user-R485I",
        disconnected: true,
        ready: false,
      },
      {
        id: "dt-1",
        kind: "remote",
        gateway_url: "http://100.107.247.119:8090",
        instance_id: "inst_dgx",
        remote_host: "spark-3f84",
        ready: true,
      },
      {
        id: "dt-2",
        kind: "remote",
        gateway_url: "http://100.107.247.119:8090",
        instance_id: "inst_dgx",
        access_revoked: true,
        ready: false,
      },
      {
        id: "mystery",
        kind: "remote",
        gateway_url: "http://10.0.0.5:8090/",
        ready: false,
      },
    ]);

    assert.equal(groups.length, 3);
    assert.equal(groups[0].hostLabel, "user-R485I");
    assert.equal(groups[0].gatewayAddress, "100.64.195.4:8090");
    assert.deepEqual(groups[0].connectedIds, ["wiki-remote"]);
    assert.deepEqual(groups[0].disconnectedIds, ["wiki-safe"]);
    assert.equal(groups[0].revokedCount, 0);

    assert.equal(groups[1].hostLabel, "spark-3f84");
    assert.equal(groups[1].connectedCount, 1);
    assert.equal(groups[1].revokedCount, 1);
    assert.deepEqual(groups[1].revokedIds, ["dt-2"]);

    assert.equal(groups[2].hostLabel, "10.0.0.5:8090");
    assert.equal(groups[2].errorCount, 1);
    assert.equal(formatRemoteHostBadge({ remote_host: "spark-3f84", gateway_url: "http://100.107.247.119:8090" }), "spark-3f84");
    assert.equal(formatRemoteHostBadge({ gateway_url: "http://10.0.0.5:8090/" }), "10.0.0.5:8090");
  });
});
