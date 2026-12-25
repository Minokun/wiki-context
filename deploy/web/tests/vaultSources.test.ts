import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  buildConfiguredSourceChips,
  buildVaultSourceOptions,
  hasSourceAttention,
} from "../src/utils/vaultSources.ts";
import type {
  DingTalkStatusResponse,
  FeishuStatusResponse,
  ImaStatusResponse,
  NasStatusResponse,
  SvnStatusResponse,
} from "../src/types.ts";

function makeDingTalkStatus(
  overrides: Partial<DingTalkStatusResponse>,
): DingTalkStatusResponse {
  return {
    bin_installed: true,
    bin_version: "1.0.0",
    bin_path: "/usr/local/bin/dws",
    authenticated: false,
    profiles: [],
    active_profile: "",
    needs_profile_pick: false,
    connected_vaults: [],
    is_remote_client: false,
    login_state: "idle",
    ...overrides,
  };
}

function makeImaStatus(overrides: Partial<ImaStatusResponse>): ImaStatusResponse {
  return {
    has_credentials: false,
    vaults: [],
    ...overrides,
  };
}

describe("vaultSources registry helpers", () => {
  it("returns all 6 sources in exact order with expected availability", () => {
    const options = buildVaultSourceOptions();
    assert.deepEqual(
      options.map((o) => o.id),
      ["local", "ima", "dingtalk", "nas", "svn", "feishu"],
    );

    const byId = Object.fromEntries(options.map((o) => [o.id, o]));
    for (const id of ["local", "ima", "dingtalk", "nas", "svn", "feishu"] as const) {
      assert.equal(byId[id].available, true);
    }
    assert.equal(hasSourceAttention(options), false);
  });

  it("renders Tencent ima connection status badges across disconnected, 0, and 2 vaults", () => {
    const disconnected = buildVaultSourceOptions({
      imaStatus: makeImaStatus({ has_credentials: false }),
    }).find((o) => o.id === "ima")!;
    assert.equal(disconnected.badgeTone, "idle");
    assert.equal(disconnected.badgeLabel, "");

    const connectedEmpty = buildVaultSourceOptions({
      imaStatus: makeImaStatus({ has_credentials: true, vaults: [] }),
    }).find((o) => o.id === "ima")!;
    assert.equal(connectedEmpty.badgeTone, "connected");
    assert.equal(connectedEmpty.badgeLabel, "已连接");

    const connectedTwo = buildVaultSourceOptions({
      imaStatus: makeImaStatus({
        has_credentials: true,
        vaults: [
          { vault_id: "ima-1", name: "库1", ima_kb_id: "k1" },
          { vault_id: "ima-2", name: "库2", ima_kb_id: "k2" },
        ],
      }),
    }).find((o) => o.id === "ima")!;
    assert.equal(connectedTwo.badgeTone, "connected");
    assert.equal(connectedTwo.badgeLabel, "已连接 · 2 个库");
  });

  it("renders DingTalk status badges and attention flag across states", () => {
    const disconnected = buildVaultSourceOptions({
      dingtalkStatus: makeDingTalkStatus({ authenticated: false }),
    });
    const dtDisconnected = disconnected.find((o) => o.id === "dingtalk")!;
    assert.equal(dtDisconnected.badgeTone, "idle");
    assert.equal(dtDisconnected.badgeLabel, "");
    assert.equal(dtDisconnected.hint, undefined);
    assert.equal(hasSourceAttention(disconnected), false);

    const needsPick = buildVaultSourceOptions({
      dingtalkStatus: makeDingTalkStatus({
        authenticated: true,
        needs_profile_pick: true,
      }),
    });
    const dtPick = needsPick.find((o) => o.id === "dingtalk")!;
    assert.equal(dtPick.badgeTone, "attention");
    assert.equal(dtPick.badgeLabel, "待选组织");
    assert.equal(dtPick.hint, "已扫码登录，请选定默认组织账号");
    assert.equal(hasSourceAttention(needsPick), true);

    const connected = buildVaultSourceOptions({
      dingtalkStatus: makeDingTalkStatus({
        authenticated: true,
        needs_profile_pick: false,
        active_corp_name: "示例科技",
        active_user_name: "张三",
        connected_vaults: [
          { vault_id: "dt-1", name: "知识库", source_type: "dingtalk_wiki" },
          { vault_id: "dt-2", name: "听记", source_type: "dingtalk_minutes" },
          { vault_id: "dt-3", name: "群聊", source_type: "dingtalk_chat" },
        ],
      }),
    });
    const dtConnected = connected.find((o) => o.id === "dingtalk")!;
    assert.equal(dtConnected.badgeTone, "connected");
    assert.equal(dtConnected.badgeLabel, "已连接 · 3 个库");
    assert.equal(dtConnected.hint, "示例科技 · 张三");
    assert.equal(hasSourceAttention(connected), false);
  });

  it("renders NAS and SVN multi-connection and vault count badges", () => {
    const savedOnlyNas: NasStatusResponse = {
      connections: [
        {
          id: "nas-1",
          name: "94",
          protocol: "synology",
          base_url: "http://192.168.1.10:5000",
          username: "u",
          has_password: true,
          password_masked: "••••",
          insecure_tls: true,
          vault_count: 0,
          updated_at: "",
        },
        {
          id: "nas-2",
          name: "95",
          protocol: "synology",
          base_url: "http://192.168.1.11:5000",
          username: "u",
          has_password: true,
          password_masked: "••••",
          insecure_tls: true,
          vault_count: 0,
          updated_at: "",
        },
      ],
      connected_vaults: [],
    };
    const savedOnlySvn: SvnStatusResponse = {
      connections: [
        {
          id: "svn-1",
          name: "过程库",
          repo_url: "https://192.168.1.20:8443/svn/pm",
          username: "u",
          has_password: true,
          password_masked: "••••",
          insecure_tls: true,
          last_revision: "6348",
          vault_count: 0,
          updated_at: "",
        },
      ],
      connected_vaults: [],
    };

    const savedOpts = buildVaultSourceOptions({
      nasStatus: savedOnlyNas,
      svnStatus: savedOnlySvn,
    });
    assert.equal(savedOpts.find((o) => o.id === "nas")?.badgeLabel, "已保存 2 个服务器");
    assert.equal(savedOpts.find((o) => o.id === "svn")?.badgeLabel, "已保存 1 个仓库");

    const boundOpts = buildVaultSourceOptions({
      nasStatus: {
        ...savedOnlyNas,
        connected_vaults: [
          {
            vault_id: "nas-mkt",
            name: "营销部",
            connection_id: "nas-1",
            protocol: "synology",
            remote_path: "/share",
            last_synced_at: "",
          },
        ],
      },
      svnStatus: {
        ...savedOnlySvn,
        connected_vaults: [
          {
            vault_id: "svn-a",
            name: "A",
            connection_id: "svn-1",
            remote_path: "a",
            revision: "10",
            last_synced_at: "",
          },
          {
            vault_id: "svn-b",
            name: "B",
            connection_id: "svn-1",
            remote_path: "b",
            revision: "11",
            last_synced_at: "",
          },
        ],
      },
    });
    assert.equal(boundOpts.find((o) => o.id === "nas")?.badgeLabel, "已连接 · 1 个库");
    assert.equal(boundOpts.find((o) => o.id === "svn")?.badgeLabel, "已连接 · 2 个库");
  });

  it("renders Feishu multi-app, user auth hint, and vault count badges", () => {
    const savedOnly: FeishuStatusResponse = {
      connections: [
        {
          id: "fs-1",
          name: "公司飞书",
          domain: "feishu",
          app_id_masked: "cli_ab…1234",
          has_secret: true,
          has_user_auth: true,
          auth_mode: "user",
          user_name: "李四",
          vault_count: 0,
          updated_at: "",
        },
      ],
      connected_vaults: [],
    };
    const fsSaved = buildVaultSourceOptions({ feishuStatus: savedOnly }).find(
      (o) => o.id === "feishu",
    )!;
    assert.equal(fsSaved.badgeTone, "connected");
    assert.equal(fsSaved.badgeLabel, "已保存 1 个应用");
    assert.equal(fsSaved.hint, "已授权账号：李四");

    const fsBound = buildVaultSourceOptions({
      feishuStatus: {
        ...savedOnly,
        connected_vaults: [
          {
            vault_id: "fs-v1",
            name: "研发空间",
            connection_id: "fs-1",
            space_id: "sp1",
            node_token: "",
            last_synced_at: "",
          },
        ],
      },
    }).find((o) => o.id === "feishu")!;
    assert.equal(fsBound.badgeLabel, "已连接 · 1 个库");
  });

  it("builds configured source chips only for configured categories with multi-connection counts", () => {
    assert.deepEqual(buildConfiguredSourceChips(), []);

    const chips = buildConfiguredSourceChips({
      dingtalkStatus: makeDingTalkStatus({
        authenticated: true,
        needs_profile_pick: true,
      }),
      nasStatus: {
        connections: [
          {
            id: "nas-1",
            name: "群晖94",
            protocol: "synology",
            base_url: "http://10.0.0.94:5000",
            username: "u",
            has_password: true,
            password_masked: "••••",
            insecure_tls: true,
            vault_count: 1,
            updated_at: "",
          },
          {
            id: "nas-2",
            name: "群晖95",
            protocol: "synology",
            base_url: "http://10.0.0.95:5000",
            username: "u",
            has_password: true,
            password_masked: "••••",
            insecure_tls: true,
            vault_count: 1,
            updated_at: "",
          },
        ],
        connected_vaults: [
          {
            vault_id: "nas-v1",
            name: "研发",
            connection_id: "nas-1",
            protocol: "synology",
            remote_path: "/rd",
            last_synced_at: "",
          },
          {
            vault_id: "nas-v2",
            name: "市场",
            connection_id: "nas-2",
            protocol: "synology",
            remote_path: "/mkt",
            last_synced_at: "",
          },
        ],
      },
      svnStatus: {
        connections: [
          {
            id: "svn-1",
            name: "项目库",
            repo_url: "https://svn.local/pm",
            username: "u",
            has_password: true,
            password_masked: "••••",
            insecure_tls: true,
            last_revision: "100",
            vault_count: 0,
            updated_at: "",
          },
        ],
        connected_vaults: [],
      },
      feishuStatus: {
        connections: [],
        connected_vaults: [],
      },
      imaStatus: makeImaStatus({
        has_credentials: true,
        vaults: [{ vault_id: "ima-1", name: "个人笔记", ima_kb_id: "k1" }],
      }),
    });

    assert.deepEqual(
      chips.map((c) => c.id),
      ["dingtalk", "nas", "svn", "ima"],
    );
    assert.equal(chips[0].tone, "attention");
    assert.equal(chips[0].summary, "待选组织");
    assert.equal(chips[1].summary, "2 台 · 2 个库");
    assert.equal(chips[1].detail, "群晖94、群晖95");
    assert.equal(chips[2].summary, "1 个仓库");
    assert.equal(chips[2].detail, "项目库");
    assert.equal(chips[3].summary, "1 个库");
  });
});
