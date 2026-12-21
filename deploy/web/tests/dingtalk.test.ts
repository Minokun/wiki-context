import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  DINGTALK_MINUTES_RETENTION_NOTE,
  DINGTALK_MODAL_TABS,
  DINGTALK_PRIVACY_LABEL,
  applyVaultPrivacyUpdate,
  buildChatConnectPayload,
  buildConnectPrivacyFields,
  buildMinutesConnectPayload,
  buildPrivacyPayload,
  filterDingTalkGroups,
  getDingTalkBadgeLabel,
  getDingTalkSyncLabel,
  getDingTalkTabForSourceType,
  getDingTalkVaultStatusBadges,
  getPrivacyBadgeMeta,
  isDingTalkSourceType,
  resolvePrivacyMode,
} from "../src/utils/dingtalk.ts";
import type { DingTalkGroupItem, DingTalkStatusResponse } from "../src/types.ts";

describe("DingTalk 4-tab modal & vault helpers", () => {
  it("defines the 4 unified tabs and maps source types to tabs and labels", () => {
    assert.deepEqual(
      DINGTALK_MODAL_TABS.map((t) => t.id),
      ["account", "wiki", "minutes", "chat"],
    );
    assert.deepEqual(
      DINGTALK_MODAL_TABS.map((t) => t.label),
      ["账号连接", "同步知识库", "AI 听记", "群聊"],
    );

    assert.equal(isDingTalkSourceType("dingtalk_wiki"), true);
    assert.equal(isDingTalkSourceType("dingtalk_minutes"), true);
    assert.equal(isDingTalkSourceType("dingtalk_chat"), true);
    assert.equal(isDingTalkSourceType("ima"), false);

    assert.equal(getDingTalkTabForSourceType("dingtalk_chat"), "chat");
    assert.equal(getDingTalkTabForSourceType("dingtalk_minutes"), "minutes");
    assert.equal(getDingTalkTabForSourceType("dingtalk_wiki"), "wiki");
    assert.equal(getDingTalkTabForSourceType("local"), "account");

    assert.equal(getDingTalkBadgeLabel("dingtalk_chat"), "钉钉群聊");
    assert.equal(getDingTalkSyncLabel("dingtalk_chat", false, ""), "钉钉群聊 · 只读同步");
    assert.equal(
      getDingTalkSyncLabel("dingtalk_chat", true, "only_local"),
      "钉钉群聊 · 敏感只读",
    );
    assert.equal(
      getDingTalkSyncLabel("dingtalk_minutes", false, "forbid"),
      "钉钉 AI 听记 · 敏感只读",
    );
  });

  it("defaults privacy to OFF / unrestricted and builds opt-in only_local/forbid payloads", () => {
    assert.match(DINGTALK_PRIVACY_LABEL, /默认关闭/);
    assert.match(DINGTALK_MINUTES_RETENTION_NOTE, /不会删除已归档的历史会议纪要/);

    assert.deepEqual(buildConnectPrivacyFields(false, false), {
      sensitive: false,
      llm_egress: "",
    });
    assert.deepEqual(buildConnectPrivacyFields(false, true), {
      sensitive: false,
      llm_egress: "",
    });
    assert.deepEqual(buildConnectPrivacyFields(true, false), {
      sensitive: true,
      llm_egress: "only_local",
    });
    assert.deepEqual(buildConnectPrivacyFields(true, true), {
      sensitive: true,
      llm_egress: "forbid",
    });

    assert.equal(resolvePrivacyMode(undefined, undefined), "off");
    assert.equal(resolvePrivacyMode(false, ""), "off");
    assert.equal(resolvePrivacyMode(false, "allow"), "off");
    assert.equal(resolvePrivacyMode(true, ""), "only_local");
    assert.equal(resolvePrivacyMode(false, "only_local"), "only_local");
    assert.equal(resolvePrivacyMode(true, "forbid"), "forbid");
    assert.equal(resolvePrivacyMode(false, "forbid"), "forbid");

    assert.equal(getPrivacyBadgeMeta(false, "").shortLabel, "OFF");
    assert.equal(getPrivacyBadgeMeta(true, "only_local").shortLabel, "仅本地");
    assert.equal(getPrivacyBadgeMeta(true, "forbid").shortLabel, "禁止模型");
  });

  it("builds dingtalk_chat connect payloads for allowlist vs all_groups with default privacy OFF", () => {
    const allowlistPayload = buildChatConnectPayload({
      chatScopeMode: "allowlist",
      conversationIds: ["cid_1", " cid_2 ", "cid_1", ""],
      name: "研发群归档",
    });
    assert.deepEqual(allowlistPayload, {
      source_type: "dingtalk_chat",
      name: "研发群归档",
      filter: {
        chat_scope_mode: "allowlist",
        conversation_ids: ["cid_1", "cid_2"],
      },
      sync_now: true,
      async: true,
      sensitive: false,
      llm_egress: "",
    });

    assert.throws(
      () =>
        buildChatConnectPayload({
          chatScopeMode: "allowlist",
          conversationIds: ["  ", ""],
        }),
      /至少勾选一个群聊/,
    );

    const allGroupsPayload = buildChatConnectPayload({
      chatScopeMode: "all_groups",
      conversationIds: ["cid_ignored"],
      privacyEnabled: true,
      forbidLlm: true,
    });
    assert.deepEqual(allGroupsPayload, {
      source_type: "dingtalk_chat",
      target_id: "all_groups",
      name: "钉钉全部群聊",
      filter: {
        chat_scope_mode: "all_groups",
      },
      sync_now: true,
      async: true,
      sensitive: true,
      llm_egress: "forbid",
    });

    const withDays = buildChatConnectPayload({
      chatScopeMode: "allowlist",
      conversationIds: ["cid_1"],
      days: 30,
    });
    assert.equal(withDays.filter?.days, 30);
    assert.equal(
      buildChatConnectPayload({ chatScopeMode: "all_groups", conversationIds: [], days: 0 }).filter?.days,
      1,
    );
    assert.equal(
      buildChatConnectPayload({ chatScopeMode: "all_groups", conversationIds: [], days: 999 }).filter?.days,
      365,
    );
  });

  it("builds dingtalk_minutes connect payload with default privacy OFF and opt-in only_local", () => {
    const defaultPayload = buildMinutesConnectPayload({
      scope: "all",
      days: 30,
      tagId: "",
    });
    assert.deepEqual(defaultPayload, {
      source_type: "dingtalk_minutes",
      target_id: "all:days-30",
      name: "钉钉听记（近30天）",
      filter: { scope: "all", days: 30, tag_id: "" },
      sync_now: true,
      async: true,
      sensitive: false,
      llm_egress: "",
    });

    const privatePayload = buildMinutesConnectPayload({
      scope: "mine",
      days: 14,
      tagId: "tag_eng",
      name: "周会纪要",
      privacyEnabled: true,
      forbidLlm: false,
    });
    assert.equal(privatePayload.sensitive, true);
    assert.equal(privatePayload.llm_egress, "only_local");
    assert.equal(privatePayload.target_id, "mine:tag_eng");
  });

  it("filters group list by name or conversation_id case-insensitively", () => {
    const groups: DingTalkGroupItem[] = [
      { conversation_id: "cid_Alpha", name: "弓网算法研发群", member_count: 18 },
      { conversation_id: "cid_Beta", name: "交付项目沟通", member_count: 9 },
    ];
    assert.equal(filterDingTalkGroups(groups, "").length, 2);
    assert.deepEqual(
      filterDingTalkGroups(groups, "算法").map((g) => g.conversation_id),
      ["cid_Alpha"],
    );
    assert.deepEqual(
      filterDingTalkGroups(groups, "cid_beta").map((g) => g.name),
      ["交付项目沟通"],
    );
  });

  it("builds privacy toggle payloads and applies updates to DingTalkStatusResponse", () => {
    assert.deepEqual(buildPrivacyPayload("dt-chat-1", "off"), {
      vault_id: "dt-chat-1",
      sensitive: false,
      llm_egress: "",
    });
    assert.deepEqual(buildPrivacyPayload("dt-chat-1", "only_local"), {
      vault_id: "dt-chat-1",
      sensitive: true,
      llm_egress: "only_local",
    });
    assert.deepEqual(buildPrivacyPayload("dt-chat-1", "forbid"), {
      vault_id: "dt-chat-1",
      sensitive: true,
      llm_egress: "forbid",
    });

    const status: DingTalkStatusResponse = {
      bin_installed: true,
      bin_version: "1.0.0",
      bin_path: "/bin/dws",
      authenticated: true,
      profiles: [],
      active_profile: "default",
      needs_profile_pick: false,
      connected_vaults: [
        {
          vault_id: "dt-chat-1",
          name: "研发群",
          source_type: "dingtalk_chat",
          target_id: "all_groups",
          sensitive: false,
          llm_egress: "",
        },
      ],
      is_remote_client: false,
      login_state: "IDLE",
    };

    const payload = buildPrivacyPayload("dt-chat-1", "only_local");
    const updated = applyVaultPrivacyUpdate(status, "dt-chat-1", payload, {
      ok: true,
      vault_id: "dt-chat-1",
      sensitive: true,
      llm_egress: "only_local",
      redaction_state: "pending_cleanup",
    });
    assert.equal(updated?.connected_vaults[0].sensitive, true);
    assert.equal(updated?.connected_vaults[0].llm_egress, "only_local");
    assert.equal(updated?.connected_vaults[0].redaction_state, "pending_cleanup");
  });

  it("renders status badges for partial, failed, pending_cleanup, dm_skipped_count, and per_group_fallback", () => {
    const badges = getDingTalkVaultStatusBadges({
      last_partial_at: "2026-12-21T08:00:00Z",
      last_status: "failed",
      redaction_state: "pending_cleanup",
      fetch_mode: "per_group_fallback",
      dm_skipped_count: 7,
    });
    assert.deepEqual(
      badges.map((b) => b.key),
      ["partial", "failed", "pending_cleanup", "per_group_fallback", "dm_skipped"],
    );
    assert.equal(badges.find((b) => b.key === "dm_skipped")?.label, "已跳过私聊 7");
    assert.equal(
      badges.find((b) => b.key === "per_group_fallback")?.label,
      "逐群回退拉取",
    );

    const redactingBadges = getDingTalkVaultStatusBadges({
      sync_status: "PARTIAL_STALE",
      redaction_state: "redacting",
    });
    assert.deepEqual(
      redactingBadges.map((b) => b.key),
      ["partial", "redacting"],
    );
  });
});
