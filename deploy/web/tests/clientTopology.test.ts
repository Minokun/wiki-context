import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  formatClientSyncBadge,
  isHubTopologyEffective,
  summarizePreviewDiff,
} from "../src/utils/clientTopology.ts";

describe("clientTopology helpers", () => {
  it("treats hub topology as effective only for auto and stdio modes", () => {
    assert.equal(isHubTopologyEffective("hub", "auto"), true);
    assert.equal(isHubTopologyEffective("hub", "stdio"), true);
    assert.equal(isHubTopologyEffective("hub", "http"), false);
    assert.equal(isHubTopologyEffective("hub", "bridge"), false);
    assert.equal(isHubTopologyEffective("legacy", "auto"), false);
    assert.equal(isHubTopologyEffective("legacy", "stdio"), false);
  });

  it("formats hub and legacy client sync badges accurately", () => {
    assert.equal(
      formatClientSyncBadge({
        sync_status: "synced",
        matched_count: 17,
        total_vaults: 17,
        hub_configured: true,
        memory_configured: true,
      }),
      "统一入口 · 17 库 + 记忆",
    );
    assert.equal(
      formatClientSyncBadge({
        sync_status: "partial",
        matched_count: 17,
        total_vaults: 17,
        hub_configured: true,
        memory_configured: false,
      }),
      "统一入口 · 待更新",
    );
    assert.equal(
      formatClientSyncBadge({
        sync_status: "synced",
        matched_count: 3,
        total_vaults: 3,
        hub_configured: false,
        memory_configured: true,
      }),
      "已连接 3/3 + 记忆",
    );
    assert.equal(
      formatClientSyncBadge({
        sync_status: "partial",
        matched_count: 2,
        total_vaults: 5,
        hub_configured: false,
        memory_configured: false,
      }),
      "待更新 2/5",
    );
  });

  it("summarizes preview diffs", () => {
    assert.deepEqual(
      summarizePreviewDiff({ willAdd: ["wiki-kb"], willKeep: ["wiki-memory"], willRemove: ["a", "b"] }),
      { hasChanges: true, addCount: 1, keepCount: 1, removeCount: 2 },
    );
    assert.deepEqual(
      summarizePreviewDiff({ willAdd: [], willKeep: ["wiki-kb", "wiki-memory"], willRemove: [] }),
      { hasChanges: false, addCount: 0, keepCount: 2, removeCount: 0 },
    );
  });
});
