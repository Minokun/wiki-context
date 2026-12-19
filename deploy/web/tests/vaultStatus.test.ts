import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  formatSyncPhase,
  formatSyncProgressLabel,
  formatUnsyncedTooltip,
  getVaultSidebarStatus,
  getVaultSummaryStatusText,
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
    assert.equal(formatSyncPhase("listing"), "正在扫描远端目录");
    assert.equal(formatSyncPhase("fetching"), "正在拉取远端文档");
    assert.equal(formatSyncPhase("syncing"), "正在拉取远端文档");
    assert.equal(formatSyncPhase("extracting"), "正在提取文档内容");
    assert.equal(formatSyncPhase("extracting_visual"), "正在解析图片与图表");
    assert.equal(formatSyncPhase("rebuilding_index"), "正在建立搜索索引");
    assert.equal(formatSyncPhase(undefined), "正在同步");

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
      formatSyncProgressLabel({ status: "running", progress: { phase: "rebuilding_index", done: 4, total: 4 } }),
      "建索引中",
    );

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
});
