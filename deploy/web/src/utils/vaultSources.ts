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
      description: "支持群晖 DSM（自动识别）及通用 WebDAV，只读同步共享目录",
      available: true,
      badgeTone: nasBadgeTone,
      badgeLabel: nasBadgeLabel,
    },
    {
      id: "svn",
      name: "SVN",
      description: "通过 HTTP/HTTPS 只读增量同步 Subversion 文档仓库，免装客户端",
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
