import type {
  DingTalkStatusResponse,
  FeishuStatusResponse,
  ImaStatusResponse,
  NasStatusResponse,
  SvnStatusResponse,
} from "../types.ts";

export type VaultSourceId = "local" | "ima" | "dingtalk" | "nas" | "svn" | "feishu";

export type VaultSourceStatusTone = "idle" | "connected" | "attention" | "coming_soon";

export interface VaultSourceOption {
  id: VaultSourceId;
  name: string;
  description: string;
  available: boolean;
  badgeLabel: string;
  badgeTone: VaultSourceStatusTone;
  hint?: string;
}

export function buildVaultSourceOptions(params?: {
  imaStatus?: ImaStatusResponse | null;
  dingtalkStatus?: DingTalkStatusResponse | null;
  nasStatus?: NasStatusResponse | null;
  svnStatus?: SvnStatusResponse | null;
  feishuStatus?: FeishuStatusResponse | null;
}): VaultSourceOption[] {
  const imaStatus = params?.imaStatus ?? null;
  const dingtalkStatus = params?.dingtalkStatus ?? null;
  const nasStatus = params?.nasStatus ?? null;
  const svnStatus = params?.svnStatus ?? null;
  const feishuStatus = params?.feishuStatus ?? null;

  const imaConnected = Boolean(imaStatus?.has_credentials);
  const imaCount = imaStatus?.vaults?.length ?? 0;

  const dtAuth = Boolean(dingtalkStatus?.authenticated);
  const dtPick = Boolean(dtAuth && dingtalkStatus?.needs_profile_pick);
  const dtCount = dingtalkStatus?.connected_vaults?.length ?? 0;
  const dtCorp = dingtalkStatus?.active_corp_name?.trim() || "";
  const dtUser = dingtalkStatus?.active_user_name?.trim() || "";
  const dtHint =
    dtCorp && dtUser ? `${dtCorp} · ${dtUser}` : dtCorp || dtUser || undefined;

  const nasConnCount = nasStatus?.connections?.length ?? 0;
  const nasVaultCount = nasStatus?.connected_vaults?.length ?? 0;
  const nasBadgeTone: VaultSourceStatusTone =
    nasVaultCount > 0 || nasConnCount > 0 ? "connected" : "idle";
  const nasBadgeLabel =
    nasVaultCount > 0
      ? `已连接 · ${nasVaultCount} 个库`
      : nasConnCount > 0
        ? `已保存 ${nasConnCount} 个服务器`
        : "";

  const svnConnCount = svnStatus?.connections?.length ?? 0;
  const svnVaultCount = svnStatus?.connected_vaults?.length ?? 0;
  const svnBadgeTone: VaultSourceStatusTone =
    svnVaultCount > 0 || svnConnCount > 0 ? "connected" : "idle";
  const svnBadgeLabel =
    svnVaultCount > 0
      ? `已连接 · ${svnVaultCount} 个库`
      : svnConnCount > 0
        ? `已保存 ${svnConnCount} 个仓库`
        : "";

  const fsConnCount = feishuStatus?.connections?.length ?? 0;
  const fsVaultCount = feishuStatus?.connected_vaults?.length ?? 0;
  const fsBadgeTone: VaultSourceStatusTone =
    fsVaultCount > 0 || fsConnCount > 0 ? "connected" : "idle";
  const fsBadgeLabel =
    fsVaultCount > 0
      ? `已连接 · ${fsVaultCount} 个库`
      : fsConnCount > 0
        ? `已保存 ${fsConnCount} 个应用`
        : "";
  const fsAuthedUser = feishuStatus?.connections?.find((c) => c.has_user_auth && c.user_name)?.user_name;
  const fsHint = fsAuthedUser ? `已授权账号：${fsAuthedUser}` : undefined;

  return [
    {
      id: "local",
      name: "本地文件夹",
      description: "接入本机目录，支持 Markdown、PDF、Word、PPT、Excel 等（原目录只读）",
      available: true,
      badgeTone: "idle",
      badgeLabel: "",
    },
    {
      id: "ima",
      name: "腾讯 ima",
      description: "通过 OpenAPI 只读同步腾讯 ima 知识库与笔记",
      available: true,
      badgeTone: imaConnected ? "connected" : "idle",
      badgeLabel: imaConnected ? (imaCount > 0 ? `已连接 · ${imaCount} 个库` : "已连接") : "",
    },
    {
      id: "dingtalk",
      name: "钉钉",
      description: "只读扫码接入钉钉知识库、AI 听记与群聊归档",
      available: true,
      badgeTone: dtPick ? "attention" : dtAuth ? "connected" : "idle",
      badgeLabel: dtPick
        ? "待选组织"
        : dtAuth
          ? dtCount > 0
            ? `已连接 · ${dtCount} 个库`
            : "已连接"
          : "",
      hint: dtPick
        ? "已扫码登录，请选定默认组织账号"
        : dtAuth
          ? dtHint
          : undefined,
    },
    {
      id: "nas",
      name: "NAS",
      description: "支持添加多台群晖 DSM 或 WebDAV 服务器，只读同步共享目录",
      available: true,
      badgeTone: nasBadgeTone,
      badgeLabel: nasBadgeLabel,
    },
    {
      id: "svn",
      name: "SVN",
      description: "支持添加多个 Subversion 仓库账号，HTTP/HTTPS 只读增量同步，免装客户端",
      available: true,
      badgeTone: svnBadgeTone,
      badgeLabel: svnBadgeLabel,
    },
    {
      id: "feishu",
      name: "飞书",
      description: "只读扫码接入飞书知识空间与云文档（免手动建应用，也支持自有应用）",
      available: true,
      badgeTone: fsBadgeTone,
      badgeLabel: fsBadgeLabel,
      hint: fsHint,
    },
  ];
}

export function hasSourceAttention(options: readonly VaultSourceOption[]): boolean {
  return options.some((o) => o.badgeTone === "attention");
}

export type ConfiguredSourceId = Exclude<VaultSourceId, "local">;

export interface ConfiguredSourceChip {
  id: ConfiguredSourceId;
  name: string;
  summary: string;
  tone: "connected" | "attention";
  detail?: string;
}

function joinShortNames(names: readonly (string | undefined | null)[]): string | undefined {
  const cleaned = names.map((n) => (n || "").trim()).filter(Boolean);
  if (cleaned.length === 0) return undefined;
  if (cleaned.length <= 3) return cleaned.join("、");
  return `${cleaned.slice(0, 3).join("、")} 等 ${cleaned.length} 项`;
}

export function buildConfiguredSourceChips(params?: {
  imaStatus?: ImaStatusResponse | null;
  dingtalkStatus?: DingTalkStatusResponse | null;
  nasStatus?: NasStatusResponse | null;
  svnStatus?: SvnStatusResponse | null;
  feishuStatus?: FeishuStatusResponse | null;
}): ConfiguredSourceChip[] {
  const imaStatus = params?.imaStatus ?? null;
  const dingtalkStatus = params?.dingtalkStatus ?? null;
  const nasStatus = params?.nasStatus ?? null;
  const svnStatus = params?.svnStatus ?? null;
  const feishuStatus = params?.feishuStatus ?? null;

  const chips: ConfiguredSourceChip[] = [];

  const dtAuth = Boolean(dingtalkStatus?.authenticated);
  const dtPick = Boolean(dtAuth && dingtalkStatus?.needs_profile_pick);
  const dtVaultCount = dingtalkStatus?.connected_vaults?.length ?? 0;
  if (dtAuth || dtVaultCount > 0) {
    const dtCorp = dingtalkStatus?.active_corp_name?.trim() || "";
    const dtUser = dingtalkStatus?.active_user_name?.trim() || "";
    const detail = dtPick
      ? "已扫码登录，请选定默认组织账号"
      : dtCorp && dtUser
        ? `${dtCorp} · ${dtUser}`
        : dtCorp || dtUser || undefined;
    chips.push({
      id: "dingtalk",
      name: "钉钉",
      tone: dtPick ? "attention" : "connected",
      summary: dtPick ? "待选组织" : dtVaultCount > 0 ? `${dtVaultCount} 个库` : "已登录",
      detail,
    });
  }

  const nasConns = nasStatus?.connections ?? [];
  const nasVaultCount = nasStatus?.connected_vaults?.length ?? 0;
  if (nasConns.length > 0 || nasVaultCount > 0) {
    const summary =
      nasConns.length > 0 && nasVaultCount > 0
        ? `${nasConns.length} 台 · ${nasVaultCount} 个库`
        : nasConns.length > 0
          ? `${nasConns.length} 台服务器`
          : `${nasVaultCount} 个库`;
    chips.push({
      id: "nas",
      name: "NAS",
      tone: "connected",
      summary,
      detail: joinShortNames(nasConns.map((c) => c.name || c.base_url)),
    });
  }

  const svnConns = svnStatus?.connections ?? [];
  const svnVaultCount = svnStatus?.connected_vaults?.length ?? 0;
  if (svnConns.length > 0 || svnVaultCount > 0) {
    const summary =
      svnConns.length > 0 && svnVaultCount > 0
        ? `${svnConns.length} 仓 · ${svnVaultCount} 个库`
        : svnConns.length > 0
          ? `${svnConns.length} 个仓库`
          : `${svnVaultCount} 个库`;
    chips.push({
      id: "svn",
      name: "SVN",
      tone: "connected",
      summary,
      detail: joinShortNames(svnConns.map((c) => c.name || c.repo_url)),
    });
  }

  const fsConns = feishuStatus?.connections ?? [];
  const fsVaultCount = feishuStatus?.connected_vaults?.length ?? 0;
  if (fsConns.length > 0 || fsVaultCount > 0) {
    const summary =
      fsConns.length > 0 && fsVaultCount > 0
        ? `${fsConns.length} 个应用 · ${fsVaultCount} 个库`
        : fsConns.length > 0
          ? `${fsConns.length} 个应用`
          : `${fsVaultCount} 个库`;
    const authedUser = fsConns.find((c) => c.has_user_auth && c.user_name)?.user_name?.trim();
    const detail = authedUser
      ? `已授权账号：${authedUser}`
      : joinShortNames(fsConns.map((c) => c.name));
    chips.push({
      id: "feishu",
      name: "飞书",
      tone: "connected",
      summary,
      detail,
    });
  }

  const imaConnected = Boolean(imaStatus?.has_credentials);
  const imaVaultCount = imaStatus?.vaults?.length ?? 0;
  if (imaConnected || imaVaultCount > 0) {
    chips.push({
      id: "ima",
      name: "腾讯 ima",
      tone: "connected",
      summary: imaVaultCount > 0 ? `${imaVaultCount} 个库` : "已连接",
    });
  }

  return chips;
}
