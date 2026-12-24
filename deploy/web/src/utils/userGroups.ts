export const FIXED_ALL_GROUP = "all";
export const FLEXIBLE_READER_GROUP = "reader";
export const LEGACY_ADMIN_GROUP = "admin";

export interface UserGroupInfo {
  /** Value stored in token.groups */
  id: string;
  /** Short label shown on chip */
  label: string;
  /** Long label shown on hover */
  hint: string;
  kind: "all" | "reader" | "custom";
  /** Fixed vault whitelist for all/custom; null for reader. */
  fixedVaults: string[] | null;
}

export const GROUP_RULE_NOTE =
  "用户组规则：all 固定可访问全部知识库，不可修改；自定义用户组的知识库在上方「用户组与知识库权限」里统一指定，令牌内不可修改；只有 reader 可以在令牌里自由勾选或取消知识库。";

export function buildUserGroupOptions(groupVaults: Record<string, string[]>): UserGroupInfo[] {
  const options: UserGroupInfo[] = [
    {
      id: FIXED_ALL_GROUP,
      label: "all",
      hint: "固定可访问全部知识库，不可修改",
      kind: "all",
      fixedVaults: ["*"],
    },
    {
      id: FLEXIBLE_READER_GROUP,
      label: "reader",
      hint: "默认全部知识库，可按令牌自由勾选或取消",
      kind: "reader",
      fixedVaults: null,
    },
  ];
  for (const [name, vaults] of Object.entries(groupVaults || {})) {
    const cleanName = name.trim();
    if (!cleanName || cleanName === "all" || cleanName === "reader" || cleanName === "admin" || cleanName === "*") continue;
    const vals = Array.isArray(vaults) ? Array.from(new Set(vaults.map((v) => v.trim()).filter(Boolean))) : [];
    options.push({
      id: cleanName,
      label: cleanName,
      hint: "自定义用户组：可访问的知识库由用户组固定，令牌内不可修改",
      kind: "custom",
      fixedVaults: vals.includes("*") ? ["*"] : vals,
    });
  }
  return options;
}

/** Active group for a token: single selected group, falling back to reader. */
export function activeTokenGroup(groups: string[], groupVaults: Record<string, string[]>): string {
  const clean = (groups || [])
    .map((g) => g.trim())
    .filter((g) => g && g !== LEGACY_ADMIN_GROUP && g !== "*");
  if (clean.includes(FIXED_ALL_GROUP)) return FIXED_ALL_GROUP;
  const customMatch = clean.find((g) => Object.prototype.hasOwnProperty.call(groupVaults || {}, g));
  if (customMatch) return customMatch;
  if (clean.length > 0) return clean[0];
  return FLEXIBLE_READER_GROUP;
}

/** Only `reader` may edit its vault whitelist on the token itself. */
export function canEditTokenVaults(group: string): boolean {
  return group === FLEXIBLE_READER_GROUP;
}

export function vaultsForGroupSelection(
  group: string,
  groupVaults: Record<string, string[]>,
  fallbackVaults: string[] = ["*"],
): string[] {
  if (group === FIXED_ALL_GROUP) return ["*"];
  if (group === FLEXIBLE_READER_GROUP) return fallbackVaults.length > 0 ? [...fallbackVaults] : ["*"];
  if (Object.prototype.hasOwnProperty.call(groupVaults || {}, group)) {
    const fixed = groupVaults?.[group];
    if (!Array.isArray(fixed)) return [];
    const cleaned = Array.from(new Set(fixed.map((v) => v.trim()).filter(Boolean)));
    return cleaned.includes("*") ? ["*"] : cleaned;
  }
  return fallbackVaults.length > 0 ? [...fallbackVaults] : ["*"];
}

export function selectTokenGroup(
  group: string,
  groupVaults: Record<string, string[]>,
  currentVaults: string[] = ["*"],
): { groups: string[]; vaults: string[] } {
  return {
    groups: [group],
    vaults: vaultsForGroupSelection(group, groupVaults, currentVaults),
  };
}

export function cleanCustomGroupVaultMap(input: Record<string, string[]>): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const [rawName, rawVaults] of Object.entries(input || {})) {
    const name = rawName.trim();
    if (!name || name === "all" || name === "reader" || name === "admin" || name === "*") continue;
    const vals = Array.isArray(rawVaults) ? rawVaults.map((v) => v.trim()).filter(Boolean) : [];
    if (vals.includes("*")) {
      out[name] = ["*"];
    } else if (vals.length > 0) {
      out[name] = Array.from(new Set(vals));
    }
  }
  return out;
}

export function validateCustomGroupVaultMap(input: Record<string, string[]>): string | null {
  for (const [rawName, rawVaults] of Object.entries(input || {})) {
    const name = rawName.trim();
    if (!name) return "用户组名称不能为空";
    if (name === "all" || name === "reader" || name === "admin" || name === "*") {
      return `${name} 是内置用户组名称，不能用作自定义用户组`;
    }
    const vals = Array.isArray(rawVaults) ? rawVaults.map((v) => v.trim()).filter(Boolean) : [];
    if (vals.length === 0) {
      return `自定义用户组「${name}」至少需要选择一个知识库`;
    }
  }
  return null;
}
