"""Deterministic 5-Step Context Pack Engine & Pluggable Access Control.

Transforms a natural-language question into a single citation-anchored Markdown
evidence bundle (`<wiki_context>`) combining:
1. Dynamic complexity routing (`fact` 2.6k vs `complex` 4.8k tokens) + hot-reloaded
   canonical synonym convergence (`synonyms.json`);
2. Parallel Layer-3 (Compiled Wiki) + Layer-2 (Primary Source) FTS5/BM25 retrieval
   with multi-facet entity diversification;
3. Controlled 1-hop Wiki provenance boosting (verified against distinctive core IDF);
4. Bounded adjacent chunk merging (`<=95` lines) + distinct-term IDF sliding window
   with automatic Markdown `table_header` pinning;
5. Zero-hit missing-concept anti-hallucination warnings + unmirrored boundary notes.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from statistics import median
from typing import Any, Callable, Mapping, Sequence

from .config import VaultConfig, format_domain_profile
from .edges import extract_canonical_std_variants, p1_edges_enabled
from .memory import MemoryNote, MemoryStore
from .synonym_miner import _valid_term as _valid_synonym_term
from .telemetry import apply_secret_scrub
from .time_utils import to_shanghai_iso
from .search import (
    ACLFilter,
    BM25Index,
    CJK_RUN_RE,
    EN_STOPWORDS,
    LATIN_NUM_RE,
    MAX_ACL_INDEX_DEPTH,
    NUM_MEASURE_RE,
    _MODAL_PARTICLE_SUFFIX_RE,
    _STOP_QUERY_PHRASE_RE,
    classify_numeric_relation,
    encode_acl_prefix_token,
    extract_numeric_tokens,
    is_excluded_source,
    route,
    tokenize,
    tokenize_query,
)


def _hit_sort_key(item: dict) -> tuple[float, str, int, int, int]:
    return (
        -float(item.get("score") or 0.0),
        str(item.get("source") or ""),
        int(item.get("line_start") or 0),
        int(item.get("line_end") or 0),
        int(item.get("page_num") or 0),
    )


_ANCHOR_IMG_RE = re.compile(r"\[附图:\s*([^\]]+)\]")


def select_prioritized_visual_assets(
    assets: Sequence[dict[str, Any]] | None,
    *,
    text_hint: str = "",
    limit: int = 12,
) -> list[str]:
    """Return up to ``limit`` asset IDs, prioritizing figures anchored in ``text_hint``."""
    if not assets or limit <= 0:
        return []
    all_ids: list[str] = []
    seen_all: set[str] = set()
    for a in assets:
        aid = str(a.get("asset_id") or "").strip() if isinstance(a, dict) else ""
        if aid and aid not in seen_all:
            seen_all.add(aid)
            all_ids.append(aid)
    if not all_ids:
        return []

    prioritized: list[str] = []
    seen_prio: set[str] = set()
    if text_hint:
        for m in _ANCHOR_IMG_RE.finditer(text_hint):
            for part in m.group(1).split(","):
                cand = part.strip()
                if cand in seen_all and cand not in seen_prio:
                    seen_prio.add(cand)
                    prioritized.append(cand)
                    if len(prioritized) >= limit:
                        return prioritized

    for aid in all_ids:
        if aid not in seen_prio:
            prioritized.append(aid)
            if len(prioritized) >= limit:
                break
    return prioritized


_PROJECT_CODE_RE = re.compile(r"\b([A-Z]{2,4}\d{2}-\d{1,3})\b", re.I)
_LINE_ENTITY_RE = re.compile(
    r"([\u4e00-\u9fff]{2,6}?)\s*(?:市)?\s*(?:城市轨道交通|市域铁路|市域快线|市域|轨道交通|地铁|轻轨|机场)?\s*"
    r"([A-Za-z]?\d{1,3}\s*号线|S\d{1,2}\s*线?|机场线|市域线)"
)
_NAMED_LINE_RE = re.compile(r"(成德线|成眉线|宁象市域线|宁象线)")
_NON_CITY_LINE_PREFIXES = frozenset({
    "轨道交通", "城市轨道", "城市轨", "市域铁路", "市域快线", "招标文件", "投标文件",
    "项目名称", "工程名称", "供电系统", "直流牵引", "关于", "针对", "查询", "查找",
    "查看", "对比", "分析", "统计", "请问", "帮我", "汇总", "对照", "全国", "所有",
    "任何城市", "某城市", "各城市", "本工程", "本项目", "该工程", "该项目", "地铁",
    "轻轨", "城市", "市域", "铁路",
})
_CITY_VERB_PREFIXES = (
    "查找", "查看", "查询", "对比", "关于", "针对", "帮我", "请问", "分析", "统计", "检索",
    "查", "看", "问", "和", "与", "及", "或", "跟", "对", "在", "从", "比",
)


def _normalize_city_name(raw_city: str) -> str:
    city = (raw_city or "").strip()
    for prefix in _CITY_VERB_PREFIXES:
        if city.startswith(prefix) and len(city) - len(prefix) >= 2:
            city = city[len(prefix):]
    if city.endswith("市") and len(city) >= 3:
        city = city[:-1]
    if len(city) < 2 or city in _NON_CITY_LINE_PREFIXES:
        return ""
    if any(tok in city for tok in ("轨道", "招标", "投标", "项目", "工程", "文件", "系统", "设备", "供电")):
        return ""
    return city


def _extract_explicit_project_markers(text: str, focus_terms: list[str] | None = None) -> dict[str, set]:
    """Extract explicit project codes and transit line entities from query + focus_terms."""
    combined = " ".join([text or "", *(focus_terms or [])])
    codes = {m.group(1).upper() for m in _PROJECT_CODE_RE.finditer(combined)}
    lines: set[tuple[str, str]] = set()
    for m in _LINE_ENTITY_RE.finditer(combined):
        city = _normalize_city_name(m.group(1))
        line = re.sub(r"\s+", "", m.group(2)).upper()
        if city and line:
            lines.add((city, line))
    named = {m.group(1) for m in _NAMED_LINE_RE.finditer(combined)}
    return {"codes": codes, "lines": lines, "named": named}


def _blob_matches_project(blob: str, markers: dict[str, set]) -> bool:
    blob_u = blob.upper()
    blob_compact_u = re.sub(r"\s+", "", blob_u)
    if any(code in blob_u for code in markers["codes"]):
        return True
    if any((city in blob and line in blob_compact_u) for city, line in markers["lines"]):
        return True
    if any(name in blob for name in markers["named"]):
        return True
    return False


def _blob_has_other_project(blob: str, markers: dict[str, set]) -> bool:
    other_codes = {m.group(1).upper() for m in _PROJECT_CODE_RE.finditer(blob)}
    if other_codes and not (other_codes & markers["codes"]):
        return True
    if markers["lines"]:
        blob_lines: set[tuple[str, str]] = set()
        for m in _LINE_ENTITY_RE.finditer(blob):
            city = _normalize_city_name(m.group(1))
            line = re.sub(r"\s+", "", m.group(2)).upper()
            if city and line:
                blob_lines.add((city, line))
        # A line entity conflicts unless BOTH city AND line match one of the queried markers
        if blob_lines and all((city != c or line != l) for city, line in blob_lines for c, l in markers["lines"]):
            # Double-check: ensure blob doesn't contain any requested (city, line) pair via path+title split
            blob_compact_u = re.sub(r"\s+", "", blob.upper())
            if not any((c in blob and l in blob_compact_u) for c, l in markers["lines"]):
                return True
        # Catch path/header with same line number and no target city (e.g. "B北京/.../17号线招标文件")
        target_cities = {c for c, _ in markers["lines"]}
        target_lines = {l for _, l in markers["lines"]}
        blob_compact_u = re.sub(r"\s+", "", blob.upper())
        if any(l in blob_compact_u for l in target_lines) and not any(c in blob for c in target_cities):
            for m_city in re.finditer(r"(?:^|[/\s（(])[A-Z]?([\u4e00-\u9fff]{2,4})(?:市)?(?:地铁|轨道|/|[\s\d])", blob):
                cand_c = _normalize_city_name(m_city.group(1))
                if cand_c and cand_c not in target_cities:
                    return True
    return False


def _track2_windowing_enabled() -> bool:
    return os.environ.get("WCTX_ENABLE_TRACK2_WINDOWING", "1").strip().lower() not in {"0", "false", "no"}


_PINPOINT_FACT_QUERY_RE = re.compile(
    r"(?:TB/T|GB/T|GB\s*5\d|EN\s*5\d|IEC\s*\d|ISO\s*\d|[A-Z]{2,}-\d+|第\s*\d+(?:\.\d+)*\s*条|"
    r"表格|告警值|限界值|阈值|残余|力矩|电压|波长|防护等级|IP6\d|误差|±\d|°C|℃|M\d{2}|S_max)"
)
_PINPOINT_CODE_RE = re.compile(r"\b[A-Z]{2,}[0-9]+")
_OVERVIEW_SYNTH_QUERY_RE = re.compile(
    r"(?:总结|汇总|对比|区别|全流程|完整流程|概览|总览|怎么|如何|哪些情况|多久|能不能|怎么办|注意)"
)
_CJK_GENERIC_RM3_STOP = frozenset({
    "概览", "关键", "安排", "来源", "核心", "结论", "说明", "机制", "系统", "平台", "方案",
    "要求", "标准", "规则", "条款", "进行", "通过", "支持", "实现", "避免", "确保", "以及",
    "必须", "需要", "可以", "时候", "什么", "怎么", "如何", "哪些", "这个", "那个", "所有",
    "明确", "约束", "汇总", "记录", "阶段", "问题", "工作", "使用", "采用",
})
_CJK_FRAGMENT_MISSING_RE = re.compile(
    r"(?:时候|多久|多少|哪些|怎么|如何|什么|哪个|哪里|哪儿|为什么|是不是|能不能|会不会|有没有|"
    r"情况会|最容易|注意啥|^[的了着在把被给向对和及与或且]|"
    r"[的了着在把被给向对和及与或且还都也就才]$)"
)


def _is_pinpoint_fact_query(q: str) -> bool:
    """True when a query asks for exact standard clauses, codes, thresholds, units, or tables."""
    s = str(q or "")
    return bool(_PINPOINT_FACT_QUERY_RE.search(s) or _PINPOINT_CODE_RE.search(s))


def _extract_wiki_rm3_terms(
    wiki_hits: Sequence[dict[str, Any]],
    primary_index: BM25Index,
    *,
    allow_vocab_lookup: bool,
    exclude_tokens: set[str] | None = None,
    max_terms: int = 8,
) -> list[str]:
    """Extract distinctive bridge terms from top-2 confident, ACL-approved Wiki hits."""
    if not wiki_hits:
        return []
    top_sc = float(wiki_hits[0].get("score") or 0.0)
    if top_sc < 6.0:
        return []
    excluded: set[str] = set(exclude_tokens or ())
    tf: Counter[str] = Counter()
    title_toks: set[str] = set()
    body_toks: set[str] = set()
    for wh in wiki_hits[:2]:
        w_sc = float(wh.get("score") or 0.0)
        if w_sc < 6.0 or w_sc < top_sc * 0.50:
            continue
        excluded.update(wh.get("matched") or ())
        title_part = f"{wh.get('title') or ''} {wh.get('heading') or ''}"
        t_list = tokenize(title_part)
        b_list = tokenize(str(wh.get("text") or ""))
        title_toks.update(t_list)
        body_toks.update(b_list)
        for t in (*t_list, *b_list):
            if (
                len(t) >= 2
                and t not in excluded
                and t not in _CJK_GENERIC_RM3_STOP
                and not _CJK_FRAGMENT_MISSING_RE.search(t)
                and not t.startswith("sources")
            ):
                tf[t] += 1
    if not tf:
        return []
    scored: list[tuple[str, float]] = []
    if allow_vocab_lookup and hasattr(primary_index, "tokens_df"):
        dfs = primary_index.tokens_df(tf.keys())
        n_src = getattr(primary_index, "_n_sources_cached", 0) or getattr(primary_index, "n_sources", 0) or 1
        df_cap = max(15, int(n_src * 0.35))
        for t, c in tf.items():
            df = dfs.get(t, 0)
            if df <= 0 or df > df_cap:
                continue
            idf = math.log(1 + (n_src - df + 0.5) / (df + 0.5))
            boost = 1.35 if t in title_toks else 1.0
            scored.append((t, idf * (1.0 + 0.3 * min(c, 3)) * boost))
    else:
        # ACL-restricted callers never probe global tokens_df (zero oracle leak).
        # Prefer Wiki body terms over already-matched colloquial title terms to bridge into formal primary docs.
        for t, c in tf.items():
            in_body = t in body_toks
            in_title_only = (t in title_toks) and not in_body
            boost = 1.35 if in_body else (0.7 if in_title_only else 1.0)
            scored.append((t, (1.0 + 0.3 * min(c, 3)) * boost))
    scored.sort(key=lambda x: (-x[1], x[0]))
    return [t for t, _ in scored[:max_terms]]


def _default_scrub(text: str) -> str:
    if not text:
        return ""
    return str(text)


# -- Access Control Policy -------------------------------------------------- #


@dataclass(frozen=True)
class Principal:
    uid: str = "anonymous"
    groups: tuple[str, ...] = ("all",)
    allowed_vaults: tuple[str, ...] = ("*",)

    def can_access_vault(self, vault_id: str) -> bool:
        # Explicit vault whitelist narrows everything, regardless of group labels.
        return "*" in self.allowed_vaults or vault_id in self.allowed_vaults


def resolve_local_principal(
    cfg: VaultConfig,
    config_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Principal, dict[str, Any]]:
    """Resolve a trusted local principal without implicit `groups=('all',)` or OS `USER` fallback."""
    env_map = os.environ if env is None else env
    raw_uid = ""
    for key in ("WCTX_USER", "WIKI_USER", "KB_USER"):
        cand = str(env_map.get(key) or "").strip()
        if cand and cand.lower() not in {"local", "anonymous"}:
            raw_uid = cand
            break

    explicit_groups: tuple[str, ...] = ()
    group_source = "none"
    if raw_uid and config_dir is not None:
        cfg_dir = Path(config_dir).expanduser().resolve()
        console_p = cfg_dir / "console.json"
        if console_p.is_file():
            try:
                data = json.loads(console_p.read_text(encoding="utf-8"))
                lp = data.get("local_principals") if isinstance(data, dict) else None
                raw_grps = lp.get(raw_uid) if isinstance(lp, dict) else None
                if isinstance(raw_grps, list):
                    explicit_groups = tuple(
                        dict.fromkeys(
                            g.strip() for g in raw_grps if isinstance(g, str) and g.strip()
                        )
                    )
                    if explicit_groups:
                        group_source = "console.json"
            except (OSError, ValueError):
                pass
    if not explicit_groups:
        raw_env_grps = str(env_map.get("WCTX_GROUPS") or "").strip()
        if raw_env_grps:
            explicit_groups = tuple(
                dict.fromkeys(g.strip() for g in raw_env_grps.split(",") if g.strip())
            )
            if explicit_groups:
                group_source = "env"

    has_acl = bool(cfg.acl_rules)
    if has_acl:
        if not raw_uid or not explicit_groups:
            return (
                Principal(uid=raw_uid or "anonymous", groups=()),
                {
                    "explicit_uid": bool(raw_uid),
                    "has_explicit_groups": False,
                    "group_source": group_source,
                    "acl_restricted": True,
                },
            )
        return (
            Principal(uid=raw_uid, groups=explicit_groups),
            {
                "explicit_uid": True,
                "has_explicit_groups": True,
                "group_source": group_source,
                "acl_restricted": False,
            },
        )
    return (
        Principal(uid=raw_uid or "local", groups=explicit_groups),
        {
            "explicit_uid": bool(raw_uid),
            "has_explicit_groups": bool(explicit_groups),
            "group_source": group_source,
            "acl_restricted": False,
        },
    )


@dataclass(frozen=True)
class ACLDecision:
    allowed: bool
    reason_code: str = "allowed"  # "allowed" | "admin_bypass" | "deny_prefix" | "outside_allowlist" | "wiki_provenance_blocked" | "excluded"
    matched_rule: str = ""
    blocked_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "matched_rule": self.matched_rule,
            "blocked_refs": list(self.blocked_refs),
        }


class AccessPolicy:
    def can_access_source(self, principal: Principal, source: str) -> bool:
        raise NotImplementedError

    def can_access_wiki(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> bool:
        raise NotImplementedError

    def explain_source_access(self, principal: Principal, source: str) -> ACLDecision:
        ok = self.can_access_source(principal, source)
        return ACLDecision(allowed=ok, reason_code="allowed" if ok else "outside_allowlist")

    def explain_wiki_access(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> ACLDecision:
        ok = self.can_access_wiki(principal, wiki_source, refs)
        return ACLDecision(allowed=ok, reason_code="allowed" if ok else "wiki_provenance_blocked")


class AllowAllPolicy(AccessPolicy):
    def can_access_source(self, principal: Principal, source: str) -> bool:
        return True

    def can_access_wiki(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> bool:
        return True

    def explain_source_access(self, principal: Principal, source: str) -> ACLDecision:
        return ACLDecision(allowed=True, reason_code="allowed")

    def explain_wiki_access(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> ACLDecision:
        return ACLDecision(allowed=True, reason_code="allowed")


class PrefixACLPolicy(AccessPolicy):
    """Directory-prefix ACL (`deny` overrides `allow`) with automatic Wiki provenance inheritance."""

    def __init__(
        self,
        group_rules: dict[str, dict[str, list[str]]] | Callable[[], dict[str, dict[str, list[str]]]],
        *,
        public_wiki_without_sources: bool = True,
        allow_when_unconfigured: bool = False,
    ):
        self._group_rules = group_rules
        self.public_wiki_without_sources = public_wiki_without_sources
        self.allow_when_unconfigured = bool(allow_when_unconfigured)

    @property
    def group_rules(self) -> dict[str, dict[str, list[str]]]:
        return self._group_rules() if callable(self._group_rules) else self._group_rules

    @staticmethod
    def _match_prefix(path: str, prefix: str) -> bool:
        clean_p = prefix.strip().rstrip("*").rstrip("/")
        if not clean_p and "*" in prefix:
            return True
        if not clean_p:
            return False
        return path == clean_p or path.startswith(clean_p + "/")

    def explain_source_access(self, principal: Principal, source: str) -> ACLDecision:
        if "admin" in principal.groups or "all" in principal.groups:
            return ACLDecision(allowed=True, reason_code="admin_bypass", matched_rule="group:admin|all")
        rules = self.group_rules
        if not rules and self.allow_when_unconfigured:
            return ACLDecision(allowed=True, reason_code="allowed", matched_rule="unconfigured_acl_allow_all")
        denies: list[tuple[str, str]] = []
        allows: list[tuple[str, str]] = []
        for g in principal.groups:
            rule = rules.get(g) or {}
            for d in rule.get("deny") or ():
                denies.append((g, str(d)))
            for a in rule.get("allow") or ():
                allows.append((g, str(a)))
        for grp, pat in denies:
            if self._match_prefix(source, pat):
                return ACLDecision(allowed=False, reason_code="deny_prefix", matched_rule=f"{grp}:deny:{pat}")
        for grp, pat in allows:
            if self._match_prefix(source, pat):
                return ACLDecision(allowed=True, reason_code="allowed", matched_rule=f"{grp}:allow:{pat}")
        return ACLDecision(allowed=False, reason_code="outside_allowlist", matched_rule="")

    def can_access_source(self, principal: Principal, source: str) -> bool:
        return self.explain_source_access(principal, source).allowed

    def explain_wiki_access(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> ACLDecision:
        if "admin" in principal.groups or "all" in principal.groups:
            return ACLDecision(allowed=True, reason_code="admin_bypass", matched_rule="group:admin|all")
        rules = self.group_rules
        if not rules and self.allow_when_unconfigured:
            return ACLDecision(allowed=True, reason_code="allowed", matched_rule="unconfigured_acl_allow_all")
        valid_refs = [
            r for r in refs
            if isinstance(r, str) and (r.startswith("sources/") or r.startswith("史料/") or "/" in r)
        ]
        if not valid_refs:
            if self.public_wiki_without_sources:
                return ACLDecision(allowed=True, reason_code="allowed", matched_rule="public_wiki_no_refs")
            return ACLDecision(allowed=False, reason_code="outside_allowlist", matched_rule="no_public_wiki")
        blocked_refs: list[str] = []
        first_rule = ""
        for ref in valid_refs:
            dec = self.explain_source_access(principal, ref)
            if not dec.allowed:
                blocked_refs.append(ref)
                if not first_rule:
                    first_rule = dec.matched_rule or dec.reason_code
        if blocked_refs:
            return ACLDecision(
                allowed=False,
                reason_code="wiki_provenance_blocked",
                matched_rule=first_rule,
                blocked_refs=tuple(blocked_refs),
            )
        return ACLDecision(allowed=True, reason_code="allowed", matched_rule="wiki_refs_ok")

    def can_access_wiki(
        self, principal: Principal, wiki_source: str, refs: list[str] | tuple[str, ...]
    ) -> bool:
        return self.explain_wiki_access(principal, wiki_source, refs).allowed


def policy_for_vault(cfg: VaultConfig) -> AccessPolicy:
    if cfg.acl_rules:
        return PrefixACLPolicy(cfg.acl_rules)
    return AllowAllPolicy()


def compile_acl_filter(policy: AccessPolicy, principal: Principal) -> ACLFilter:
    """Compile runtime hot-reloaded `AccessPolicy` + `Principal` into a C-level FTS5 `ACLFilter`."""
    if isinstance(policy, AllowAllPolicy):
        return ACLFilter(allow_all=True)
    if isinstance(policy, PrefixACLPolicy):
        if "admin" in principal.groups or "all" in principal.groups:
            return ACLFilter(allow_all=True)
        rules = policy.group_rules
        if not rules and policy.allow_when_unconfigured:
            return ACLFilter(allow_all=True)
        allow_toks: list[str] = []
        deny_toks: list[str] = []
        exact_fts = True
        wild_allow = False
        pred = lambda src: policy.can_access_source(principal, src)  # noqa: E731

        for g in principal.groups:
            rule = rules.get(g) or {}
            for d in rule.get("deny") or ():
                d_str = str(d).strip()
                clean_d = d_str.rstrip("*").rstrip("/").replace("\\", "/").strip("/")
                if not clean_d and "*" in d_str:
                    return ACLFilter(deny_all=True, predicate=pred)
                if not clean_d:
                    continue
                if len([p for p in clean_d.split("/") if p and p != "."]) > MAX_ACL_INDEX_DEPTH:
                    exact_fts = False
                tok_d = encode_acl_prefix_token(clean_d)
                if tok_d not in deny_toks:
                    deny_toks.append(tok_d)

            for a in rule.get("allow") or ():
                a_str = str(a).strip()
                clean_a = a_str.rstrip("*").rstrip("/").replace("\\", "/").strip("/")
                if not clean_a and "*" in a_str:
                    wild_allow = True
                    continue
                if not clean_a:
                    continue
                if len([p for p in clean_a.split("/") if p and p != "."]) > MAX_ACL_INDEX_DEPTH:
                    exact_fts = False
                tok_a = encode_acl_prefix_token(clean_a)
                if tok_a not in allow_toks:
                    allow_toks.append(tok_a)

        if wild_allow:
            allow_toks = ["acl_all"]
        if not allow_toks:
            # Empty allow-set under PrefixACLPolicy means all-deny (`outside_allowlist`)
            return ACLFilter(deny_all=True, predicate=pred)
        return ACLFilter(
            allow_all=False,
            deny_all=False,
            allow_tokens=tuple(allow_toks),
            deny_tokens=tuple(deny_toks),
            exact_fts=exact_fts,
            predicate=pred,
        )

    return ACLFilter(
        allow_all=False,
        deny_all=False,
        exact_fts=False,
        predicate=lambda src: policy.can_access_source(principal, src),
    )


# -- Hot-Reloading Synonym Book --------------------------------------------- #


class SynonymBook:
    """mtime-watched one-way canonical synonym dictionary (`canonical <- aliases`)."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._mtime_ns: int | None = None
        self._entries: list[tuple[list[str], list[str]]] = []

    def _reload_if_needed(self) -> None:
        if self.path is None or not self.path.is_file():
            self._entries = []
            self._mtime_ns = None
            return
        try:
            st = self.path.stat()
        except OSError:
            return
        if st.st_mtime_ns == self._mtime_ns:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        entries: list[tuple[list[str], list[str]]] = []
        raw_groups = data.get("groups") if isinstance(data, dict) else data
        if isinstance(raw_groups, list):
            for item in raw_groups:
                if isinstance(item, dict):
                    cans = [str(x).strip() for x in (item.get("canonical") or ()) if str(x).strip()]
                    als = [str(x).strip() for x in (item.get("aliases") or ()) if str(x).strip()]
                    triggers = list(dict.fromkeys([*cans, *als]))
                    if cans and len(triggers) >= 2:
                        entries.append((cans, triggers))
                elif isinstance(item, list):
                    clean = [str(x).strip() for x in item if str(x).strip()]
                    if len(clean) >= 2:
                        entries.append(([clean[0]], clean))
        self._entries = entries
        self._mtime_ns = st.st_mtime_ns

    @property
    def groups(self) -> list[list[str]]:
        self._reload_if_needed()
        return [triggers for _, triggers in self._entries]

    def anchor_terms(self) -> tuple[str, ...]:
        self._reload_if_needed()
        terms: list[str] = []
        for cans, trigs in self._entries:
            for t in (*cans, *trigs):
                if 2 <= len(t) <= 6 and CJK_RUN_RE.fullmatch(t) and t not in terms:
                    terms.append(t)
        return tuple(sorted(terms, key=len, reverse=True))

    def expand_structured(self, text: str) -> list[tuple[list[str], list[str]]]:
        low = (text or "").lower()
        if not low:
            return []
        self._reload_if_needed()
        matched: list[tuple[list[str], list[str]]] = []
        seen: set[str] = set()
        for cans, triggers in self._entries:
            if any(t.lower() in low for t in triggers):
                added: list[str] = []
                for c in cans:
                    cl = c.lower()
                    if cl not in low and cl not in seen:
                        seen.add(cl)
                        added.append(c)
                if added:
                    matched.append((added, triggers))
        return matched

    def expand(self, text: str) -> list[str]:
        out: list[str] = []
        for added, _ in self.expand_structured(text):
            out.extend(added)
        return out


# -- Built-in Bidding Colloquial Intent Expansion (P1-1, strict 1-hop) ------ #

_BUILTIN_BIDDING_SYNONYM_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("主要交付", "交付什么", "交哪些东西", "卖什么设备", "供什么货", "要供哪些货", "提供什么设备", "采购什么", "买什么设备"),
        ("供货范围", "设备清单", "技术文件交付", "招标内容与范围"),
    ),
    (
        ("质保期多久", "质保期", "保修期", "保多久", "质保几年"),
        ("质量保证期", "缺陷责任期", "质量保证"),
    ),
    (
        ("多久交货", "什么时候交货", "交货周期", "工期"),
        ("交货期", "进度要求", "供货周期"),
    ),
    (
        ("业绩门槛", "业绩条件", "需要哪些业绩", "投标业绩", "什么业绩"),
        ("投标人资格要求", "资格要求", "同类线路投运业绩", "评审办法"),
    ),
    (
        ("怎么对接", "对接接口", "接口怎么划分"),
        ("接口界面", "通信接口", "硬接线", "技术协议"),
    ),
)

_SOFT_YEAR_RE = re.compile(r"(?<!\d)(20[12]\d)(?!\d)")
_SOFT_STAGE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("澄清", ("澄清", "补遗", "答疑")),
    ("招标", ("招标", "邀标", "公告", "询价")),
    ("投标", ("投标", "报价", "偏离表")),
    ("合同", ("合同", "补充协议")),
    ("验收", ("验收", "调试", "试验")),
    ("规范", ("技术规范", "规格书", "技术要求")),
)


def _expand_builtin_bidding_intent_structured(text: str) -> list[tuple[list[str], list[str]]]:
    """Strict 1-hop colloquial -> bidding canonical term expansion."""
    low = (text or "").lower()
    if not low:
        return []
    matched: list[tuple[list[str], list[str]]] = []
    seen: set[str] = set()
    for triggers, canonicals in _BUILTIN_BIDDING_SYNONYM_GROUPS:
        if any(tr.lower() in low for tr in triggers):
            added: list[str] = []
            for c in canonicals:
                cl = c.lower()
                if cl not in low and cl not in seen:
                    seen.add(cl)
                    added.append(c)
            if added:
                matched.append((added, list(triggers)))
    return matched


def _expand_builtin_bidding_intent(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for added, _ in _expand_builtin_bidding_intent_structured(text):
        for term in added:
            if term not in seen:
                seen.add(term)
                out.append(term)
    return out


# -- Query Plan & Concept Extraction ---------------------------------------- #

CHARS_PER_TOKEN = 1.6
DEFAULT_FACT_TOKENS = 2600
DEFAULT_COMPLEX_TOKENS = 4800
MIN_TOKENS = 1000
MAX_TOKENS = 8000

_META_INQUIRY_RE = re.compile(
    r"(?:取值范围|测量范围|允许范围|标准范围|可能原因|主要原因|什么原因|根本原因|"
    r"结果不一致|不一致|是否有关联|有关联|是否有关系|检测手段|优先排查|重点检查|"
    r"需要预警|需要报警|注意事项|哪些方面|怎么处理|如何处理|如何确认|如何验证|什么时候|"
    r"具体信息|详细信息|基本信息|具体内容|什么来着|来着|"
    r"原文内容|完整原文|逐字原文|原始文本|原文出处|原文条款|条款原文|条款内容|具体条款|相关条款|对应条款|"
    r"所在行号|对应行号|具体行号|起止行号|行号范围|第几行|哪几行|哪一行|所在行|第几页|哪几页|哪一页|所在页|出处位置|"
    r"原文|行号|页码|出处|"
    r"简要说明|简述|项目背景|项目基本情况|基本情况|交付范围|设备构成|"
    r"最近进展|最新进展|最新动态|当前进展|进展情况|主要区别|技术项点要求|各项技术要求|编写要求|"
    r"(?:那你|请你|麻烦你|麻烦|帮我|给我|替我|请)?(?:大致|大概|简单|简要|详细|具体|全面|系统地?)?"
    r"(?:讲解|介绍|讲讲|说说|聊聊|梳理|总结|概括|解释|列出|指出|给出|看一下|看看|查一下|查查|找一下|找找)(?:一下|下)?|"
    r"那你给我|请你帮我|麻烦帮我|给我输出出来|输出出来|"
    r"\b(?:what\s+is\s+the|what\s+are\s+the|can\s+you\s+explain|please\s+explain|"
    r"walk\s+me\s+through|tell\s+me\s+about|give\s+me\s+an?\s+overview\s+of|"
    r"allowed\s+range|possible\s+causes?|root\s+cause|how\s+should\s+we)\b)",
    re.I,
)

_TECH_CODE_RE = re.compile(r"^(?:[a-z]{1,6}\d{1,5}|\d{1,4}[a-z]{1,4}|rfc|iso|iec|ieee|gb|tb|uic|en|din|dl)$", re.I)

_STRUCTURED_STD_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:GB(?:/T)?|TB(?:/T)?|DL(?:/T)?|JB(?:/T)?|NB(?:/T)?|JT(?:/T)?|CJ(?:/T)?|"
    r"Q/[A-Z0-9]+|ISO(?:/IEC)?|IEC|IEEE|EN|DIN|UIC|JJG|JJF|RFC)\s*[-–—]?\s*\d{2,6}(?:[.\-–—]\d{1,5})*(?![A-Za-z0-9])",
    re.I,
)

_CJK_INTERROGATIVE_RE = re.compile(
    r"(?:哪个|哪几|哪两|哪三|哪家|哪天|哪年|哪月|哪日|哪一|哪类|哪些|哪儿|哪里|"
    r"什么|多少|几个|几部分|几类|几种|几位|几项|几套|几台|是否|能否|可否|"
    r"如何|怎么|怎样|为什么|为何|有没有|是不是|请问|请列出|告诉我)"
)
_SPURIOUS_TRAILING_CJK_RE = re.compile(r"[的了着过在用做以和与及向从对把被是有为里中上下项]$")

_EXAM_HEADING_RE = re.compile(
    r"(?:复习(?:思考)?题|思考题|简答题|问答题|选择题|填空题|判断题|计算题|习题|课后练习|练习题|自测题|模拟题|考试题|试题|课堂训练|巩固练习|测评|思考与练习|单元练习|课后题|自测)"
)
_QUERY_WANTS_EXAM_RE = re.compile(r"(?:复习题|思考题|简答题|习题|考题|试题|练习题|自测|选择题|填空题|判断题)")

_GENERIC_CORE_WORDS = frozenset({
    "检测", "监测", "系统", "方案", "技术", "参数", "标准", "规范", "要求", "报告", "数据",
    "异常", "问题", "故障", "分析", "判断", "控制", "管理", "状态", "运行", "设备", "检查",
    "排查", "影响", "区别", "差异", "关联", "关系", "规则", "指标", "情况", "方法", "原因",
    "严重", "合格", "正常", "超标", "超限", "背景", "需求", "核心", "内容", "目标", "功能",
    "定位", "概述", "简介", "结论", "结果", "信息", "具体", "详情", "详细", "基本",
    "简要", "简明", "大致", "整体", "总体", "进展", "动态", "方面", "相关", "主要",
    "简称", "全称", "名称", "标准名称", "主题", "编号", "物料", "物料编号", "项目编号", "合同编号",
    "原文", "行号", "页码", "条款", "关于", "出处", "位置", "章节", "段落", "目录", "标题", "全文", "文档", "文件", "附件", "表格",
    "时间", "日期", "签订时间", "签订日期", "交货期", "完成时限", "同时", "两家", "三家", "参会", "我方", "对方",
    "改动", "变化", "修改", "字母", "开头", "字母开头", "组成", "部分", "分别", "各自",
    "验收要求", "编写要求", "技术要求", "技术项点要求", "各项技术要求", "文档编写规范", "模板章节要求",
    "基本情况", "项目背景", "交付范围", "设备构成", "最近进展", "最新进展", "最新动态", "项目基本情况",
    "clause", "clauses", "verbatim", "line", "lines", "section", "paragraph", "about", "excerpt", "quote", "citation",
    "system", "service", "config", "configuration", "architecture", "design", "spec",
    "specification", "standard", "requirement", "requirements", "background", "overview",
    "summary", "status", "issue", "problem", "error", "method", "value", "values", "limit",
    "limits", "threshold", "range", "default", "policy", "rule", "rules", "process", "data",
    "article", "articles", "report", "reports", "reported", "reporting", "news",
    "individual", "individuals", "figure", "person", "company", "companies",
    "suggest", "suggests", "suggested", "according", "regarding", "considering",
    "discussing", "discussed", "mentioned", "detailing", "published", "portrayal",
    "compared", "comparing", "consistent", "consistency", "indicate", "indicates",
    "indicated", "claim", "claims", "claimed", "event", "events", "action", "actions",
    "nature", "information", "associated", "related", "alleged", "accused",
    "implicated", "similar", "different", "earlier", "later", "first", "single",
    "letter", "character", "recently", "practices", "personal", "story", "stories",
})

_EN_PROPER_PHRASE_RE = re.compile(
    r"(?<![A-Za-z0-9\-])[A-Z][a-z][A-Za-z0-9'\-]*"
    r"(?:(?:\s+(?:of|the|and|in|on|for))?\s+[A-Z][a-z][A-Za-z0-9'\-]*){1,3}(?![A-Za-z0-9\-])"
)
_EN_PHRASE_LEAD_STOP = frozenset({
    "who", "which", "what", "where", "when", "why", "how", "does", "did", "do",
    "is", "are", "was", "were", "has", "have", "had", "can", "could", "would",
    "should", "considering", "according", "between", "both", "while", "after",
    "before", "during", "the", "a", "an", "in", "on", "at", "for", "from",
    "to", "with", "by", "as", "if", "of",
})
_EN_PHRASE_TRAIL_GENERIC = frozenset({"article", "articles", "report", "reports", "story", "stories"})

_COMPOUND_HEAD_ANCHORS = frozenset({
    "报告", "保单", "服务器", "数据库", "说明书", "手册", "合同", "清单", "配置", "账号",
    "高铁", "地铁", "铁路", "城轨", "线路",
})
_PAREN_ENUM_RE = re.compile(r"[（(]([^（）()]{4,160})[）)]")


@dataclass
class QueryPlan:
    question: str
    route_mode: str
    route_reason: list[str]
    token_budget: int
    char_budget: int
    weighted_tokens: dict[str, float]
    groups: list[set[str]]
    core_weighted_tokens: dict[str, float]
    core_concepts: list[tuple[str, set[str]]]
    facets: list[tuple[str, set[str]]]
    auto_synonyms: list[str]
    focus_terms: list[str] = field(default_factory=list)
    expanded_terms: list[str] = field(default_factory=list)


def _split_cjk_concept(run: str, anchors: tuple[str, ...]) -> list[str]:
    if len(run) <= 6 or not anchors:
        return [run]
    out: list[str] = []
    rem = run
    while rem:
        if len(rem) <= 6:
            if len(rem) >= 2:
                out.append(rem)
            break
        best_anchor = None
        best_pos = len(rem) + 1
        for a in anchors:
            pos = rem.find(a)
            if 0 <= pos < best_pos:
                best_pos = pos
                best_anchor = a
        if best_anchor is None:
            if len(rem) >= 2:
                out.append(rem)
            break
        if 0 < best_pos <= 4 and best_anchor in _COMPOUND_HEAD_ANCHORS:
            out.append(rem[: best_pos + len(best_anchor)])
            rem = rem[best_pos + len(best_anchor):]
            continue
        if best_pos > 0:
            prefix = rem[:best_pos]
            if len(prefix) >= 2:
                out.append(prefix)
        out.append(best_anchor)
        rem = rem[best_pos + len(best_anchor):]

    return [seg for seg in (out or [run]) if 2 <= len(seg) <= 16]


def _is_spurious_cjk_concept(sp: str, *, anchor_set: frozenset[str] | set[str]) -> bool:
    """Reject CJK interrogative shells and torn cross-word fragments from missing-concept guardrails."""
    if not sp or len(sp) < 2 or len(sp) > 16:
        return True
    if sp in _GENERIC_CORE_WORDS:
        return True
    if _CJK_INTERROGATIVE_RE.search(sp):
        return True
    if _SPURIOUS_TRAILING_CJK_RE.search(sp):
        return True
    if sp.endswith(("分别", "各自", "哪些", "哪几", "提出", "参加", "参会", "包括", "包含", "属于", "称为")):
        return True
    if sp.startswith(("哪些", "哪个", "哪几", "哪两", "哪家", "哪天", "请问", "请列", "列出", "各项", "是否", "能否")):
        return True
    if len(sp) == 4 and sp[:2] in _GENERIC_CORE_WORDS and sp[2:] in _GENERIC_CORE_WORDS:
        return True
    return False


def _strip_paren_field_lists(q: str) -> tuple[str, list[str]]:
    attr_chunks: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        sep_cnt = sum(inner.count(ch) for ch in ("、", ",", "，", ";", "；"))
        if sep_cnt >= 2:
            attr_chunks.append(inner)
            return " "
        return m.group(0)

    stripped = _PAREN_ENUM_RE.sub(_repl, q).strip()
    return stripped, attr_chunks


def build_query_plan(
    question: str,
    *,
    focus_terms: list[str] | None = None,
    expanded_terms: list[str] | None = None,
    max_tokens: int | None = None,
    synonym_book: SynonymBook | None = None,
    extra_anchors: tuple[str, ...] = (),
) -> QueryPlan:
    q = (question or "").strip()
    decision = route(q)
    mode = decision["mode"]
    if max_tokens is not None:
        budget = max(MIN_TOKENS, min(int(max_tokens), MAX_TOKENS))
    else:
        budget = DEFAULT_COMPLEX_TOKENS if mode == "complex" else DEFAULT_FACT_TOKENS
    char_budget = int(budget * CHARS_PER_TOKEN)

    raw_tokens, raw_groups = tokenize_query(q)
    main_q_cand, attr_chunks = _strip_paren_field_lists(q)
    main_core = _STOP_QUERY_PHRASE_RE.sub(" ", _META_INQUIRY_RE.sub(" ", _MODAL_PARTICLE_SUFFIX_RE.sub(" ", main_q_cand)))
    main_core_toks, _ = tokenize_query(main_core)
    has_distinct_main = bool(attr_chunks and len(set(main_core_toks)) >= 2)

    core_text = _MODAL_PARTICLE_SUFFIX_RE.sub(" ", q)
    core_text = _META_INQUIRY_RE.sub(" ", core_text)
    core_text_clean = _STOP_QUERY_PHRASE_RE.sub(" ", core_text)
    core_tokens_raw, _ = tokenize_query(core_text_clean)
    core_token_set = set(core_tokens_raw)
    main_token_set = set(main_core_toks) if has_distinct_main else core_token_set

    anchors = tuple(dict.fromkeys([
        *extra_anchors,
        *(synonym_book.anchor_terms() if synonym_book is not None else ()),
        *_COMPOUND_HEAD_ANCHORS,
        "标准", "规范", "规则", "接口", "协议", "阈值", "范围", "架构",
        "接触网", "检测", "监测", "技术", "项目", "装置", "系统", "工程", "设备", "原理",
    ]))
    anchor_set = frozenset(anchors)
    clause_filler_re = re.compile(
        r"(?:有一台|有一个|有一份|有一张|有一|有个|我的|你的|他的|她的|我方|对方|咱们|怎么样|怎样|"
        r"(?:第[一二三四五六七八九十百\d]{1,4}|[这那每各]?[几两三四五六七八九十]+|哪(?:几|两|三|一)?)[次期批轮节条项步类种部分个套台名位]|"
        r"哪个|哪几|哪两|哪三|哪家|哪天|哪年|哪月|哪日|哪一|哪类|哪些|哪儿|哪里|谁|多少|几个|几部分|几类|几种|"
        r"请列出|列出|指出|给出|请问|告诉我|分别|各自|同时|两家|三家|"
        r"与|和|及|或|或者|在|从|将|把|被|向|由|跟|的|了|着|但|而|中|有|是|"
        r"关于|有关|针对|涉及|围绕|对于|按照|根据|依据|查阅|查询|检索|定位|摘录|截取|引用|原文|行号|页码|出处|"
        r"是否|能否|可不可以|有没有|是不是|为什么|怎么|如何|什么|"
        r"简称|全称|主题|名称|开头|结尾|属于|包含|包括|组成|提出|负责|参与|参会|改动|"
        r"连续|超过|低于|高于|大于|小于|达到|通过|判断|发生|出现|存在|进行|使用|采用|导致|引起|说明|需要|应该|可以)+"
    )

    def _extract_concepts_from(text_src: str) -> list[tuple[str, set[str]]]:
        found: list[tuple[str, set[str]]] = []
        local_seen: set[str] = set()
        covered_spans: list[tuple[int, int]] = []

        def _overlaps(s_pos: int, e_pos: int) -> bool:
            return any(not (e_pos <= cs or s_pos >= ce) for cs, ce in covered_spans)

        for m in _STRUCTURED_STD_RE.finditer(text_src):
            raw_std = " ".join(m.group(0).split())
            low_std = raw_std.lower()
            if low_std in local_seen:
                continue
            toks, _ = tokenize_query(low_std)
            if toks:
                local_seen.add(low_std)
                covered_spans.append((m.start(), m.end()))
                found.append((raw_std, set(toks)))

        for m in _EN_PROPER_PHRASE_RE.finditer(text_src):
            if _overlaps(m.start(), m.end()):
                continue
            words = m.group(0).split()
            while words and words[0].lower() in _EN_PHRASE_LEAD_STOP:
                words.pop(0)
            while words and words[-1].lower() in _EN_PHRASE_TRAIL_GENERIC:
                words.pop()
            cap_words = [w for w in words if w and w[0].isupper()]
            if len(words) < 2 or len(cap_words) < 2:
                continue
            phrase = " ".join(words)
            low_p = phrase.lower()
            if low_p in local_seen or low_p in EN_STOPWORDS or low_p in _GENERIC_CORE_WORDS:
                continue
            toks, _ = tokenize_query(low_p)
            sig_toks = {t for t in toks if t not in EN_STOPWORDS and t not in _GENERIC_CORE_WORDS}
            if len(sig_toks) >= 2:
                local_seen.add(low_p)
                covered_spans.append((m.start(), m.end()))
                found.append((phrase, sig_toks))

        for m in LATIN_NUM_RE.finditer(text_src):
            if _overlaps(m.start(), m.end()):
                continue
            raw_lbl = m.group(0)
            low_lbl = raw_lbl.lower()
            if low_lbl in local_seen or low_lbl in EN_STOPWORDS or low_lbl in _GENERIC_CORE_WORDS:
                continue
            if low_lbl.isdigit() and len(low_lbl) <= 2:
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}t\d{2}", low_lbl) or (
                re.fullmatch(r"\d{2}[+\-]\d{2}", low_lbl) and m.start() > 0 and text_src[m.start() - 1] == ":"
            ):
                continue
            if len(low_lbl) < 2:
                continue
            toks, _ = tokenize_query(low_lbl)
            if toks:
                local_seen.add(low_lbl)
                covered_spans.append((m.start(), m.end()))
                found.append((raw_lbl, set(toks)))

        for m in NUM_MEASURE_RE.finditer(text_src):
            if _overlaps(m.start(), m.end()):
                continue
            if m.start() > 0 and re.match(r"[A-Za-z0-9\-_/]", text_src[m.start() - 1]):
                continue
            comp = (m.group(1) + m.group(2)).lower()
            covered_spans.append((m.start(), m.end()))
            if comp not in local_seen:
                local_seen.add(comp)
                found.append((comp, {comp}))

        cjk_src_chars = list(text_src)
        for cs, ce in covered_spans:
            for ci in range(max(0, cs), min(len(cjk_src_chars), ce)):
                cjk_src_chars[ci] = " "
        cjk_src = "".join(cjk_src_chars)

        for seg in clause_filler_re.split(cjk_src):
            for run in CJK_RUN_RE.findall(seg):
                if len(run) < 2 or run in _GENERIC_CORE_WORDS:
                    continue
                for sp in _split_cjk_concept(run, anchors):
                    if sp in local_seen or _is_spurious_cjk_concept(sp, anchor_set=anchor_set):
                        continue
                    sp_toks = set(tokenize(sp))
                    if sp_toks:
                        local_seen.add(sp)
                        found.append((sp, sp_toks))
        return found

    raw_focus = [str(t).strip() for t in (focus_terms or ()) if str(t).strip()][:6]
    sanitized_focus: list[str] = []
    seen_focus_low: set[str] = set()
    for item in raw_focus:
        clean_item = _STOP_QUERY_PHRASE_RE.sub(" ", _META_INQUIRY_RE.sub(" ", item)).strip(" ：:，,。.;；?!？！")
        if not clean_item:
            continue
        if len(clean_item) > 14 or re.search(r"[，。；？！?!]", clean_item):
            for sub_lbl, _ in _extract_concepts_from(clean_item):
                low_s = sub_lbl.lower()
                if low_s not in seen_focus_low:
                    seen_focus_low.add(low_s)
                    sanitized_focus.append(sub_lbl)
                    if len(sanitized_focus) >= 8:
                        break
        else:
            low_i = clean_item.lower()
            if low_i not in seen_focus_low and low_i not in _GENERIC_CORE_WORDS and low_i not in EN_STOPWORDS:
                seen_focus_low.add(low_i)
                sanitized_focus.append(clean_item)
        if len(sanitized_focus) >= 8:
            break

    focus_tok_set: set[str] = set()
    focus_groups: list[set[str]] = []
    seen_group_keys: set[tuple[str, ...]] = set()
    grounded_focus: list[str] = []
    grounded_focus_groups: list[set[str]] = []
    seen_grounded_keys: set[tuple[str, ...]] = set()
    focus_grounded_map: dict[str, bool] = {}
    focus_surface_toks: set[str] = set()
    for ft in sanitized_focus:
        ft_toks, ft_grps = tokenize_query(ft)
        focus_tok_set.update(ft_toks)
        for m in LATIN_NUM_RE.finditer(ft.lower()):
            focus_surface_toks.add(m.group(0))
        grp_union: set[str] = set(ft_toks)
        for g in ft_grps:
            grp_union.update(g)
        is_grounded = bool(set(ft_toks) & core_token_set) or (ft.lower() in q.lower())
        focus_grounded_map[ft] = is_grounded
        if is_grounded:
            grounded_focus.append(ft)
        gkey = tuple(sorted(grp_union))
        if grp_union and gkey not in seen_group_keys:
            seen_group_keys.add(gkey)
            focus_groups.append(grp_union)
        if is_grounded and grp_union and gkey not in seen_grounded_keys:
            seen_grounded_keys.add(gkey)
            grounded_focus_groups.append(grp_union)
    has_grounded_focus = bool(grounded_focus_groups)

    primary_surface_toks = {m.group(0) for m in LATIN_NUM_RE.finditer(q.lower())} | focus_surface_toks
    q_code_toks: set[str] = set()
    for m in LATIN_NUM_RE.finditer(q):
        q_code_toks.update(tokenize(m.group(0)))

    weights: dict[str, float] = {}
    core_weights: dict[str, float] = {}
    seen_tok_counts: dict[str, int] = {}
    for tok in raw_tokens:
        if tok in core_token_set:
            base_w = 1.85 if _TECH_CODE_RE.match(tok) else 1.0
            if sanitized_focus:
                if tok not in focus_tok_set and tok not in q_code_toks:
                    base_w *= 0.35
            elif tok not in main_token_set:
                base_w *= 0.42
            # Derived sub-variants of a compound code shouldn't stack 3x-5x weight over other query concepts
            is_derived_sub = (
                bool(re.search(r"[a-z0-9]", tok))
                and tok not in primary_surface_toks
                and any(tok in g and len(g) > 1 for g in raw_groups)
            )
            w = base_w * 0.48 if is_derived_sub else base_w
            occ = seen_tok_counts.get(tok, 0)
            seen_tok_counts[tok] = occ + 1
            inc = w if occ == 0 else w * 0.25
            cap = w * 1.60
            weights[tok] = min(cap, weights.get(tok, 0.0) + inc)
            core_weights[tok] = min(cap, core_weights.get(tok, 0.0) + inc)
        else:
            weights[tok] = max(weights.get(tok, 0.0), 0.20 if sanitized_focus else 0.30)

    for ft in sanitized_focus:
        ft_toks, ft_grps = tokenize_query(ft)
        is_grounded = (not has_grounded_focus) or focus_grounded_map.get(ft, False)
        for tok in ft_toks:
            if is_grounded:
                base_fw = 1.45 if (_TECH_CODE_RE.match(tok) or LATIN_NUM_RE.fullmatch(tok)) else 1.15
            else:
                base_fw = 0.85 if (_TECH_CODE_RE.match(tok) or LATIN_NUM_RE.fullmatch(tok)) else 0.60
            is_derived_ft = (
                bool(re.search(r"[a-z0-9]", tok))
                and tok not in primary_surface_toks
                and any(tok in g and len(g) > 1 for g in ft_grps)
            )
            fw = base_fw * 0.48 if is_derived_ft else base_fw
            weights[tok] = max(weights.get(tok, 0.0), fw)
            if is_grounded:
                core_weights[tok] = max(core_weights.get(tok, 0.0), fw)

    groups: list[set[str]] = (
        (list(grounded_focus_groups) if has_grounded_focus else list(focus_groups))
        if sanitized_focus
        else list(raw_groups)
    )
    if sanitized_focus:
        for m in LATIN_NUM_RE.finditer(core_text_clean):
            mtoks, _ = tokenize_query(m.group(0))
            mset = set(mtoks)
            if mset and not (mset & focus_tok_set):
                gkey = tuple(sorted(mset))
                if gkey not in seen_group_keys:
                    seen_group_keys.add(gkey)
                    groups.append(mset)

    syn_input = q if not sanitized_focus else f"{q} {' '.join(sanitized_focus)}"
    auto_syns: list[str] = []
    if synonym_book is not None:
        for added_cans, all_triggers in synonym_book.expand_structured(syn_input):
            auto_syns.extend(added_cans)
            trig_toks: set[str] = set()
            for tr in all_triggers:
                tt, _ = tokenize_query(tr)
                trig_toks.update(tt)
            syn_toks: list[str] = []
            for ac in added_cans:
                at, _ = tokenize_query(ac)
                syn_toks.extend(at)
            for st_tok in syn_toks:
                weights[st_tok] = max(weights.get(st_tok, 0.0), 0.58)
            merged = False
            for grp in groups:
                if grp & trig_toks:
                    grp.update(syn_toks)
                    merged = True
            if not merged and syn_toks:
                groups.append(set(syn_toks))

    for added_cans, all_triggers in _expand_builtin_bidding_intent_structured(syn_input):
        for ac in added_cans:
            if ac not in auto_syns:
                auto_syns.append(ac)
        trig_toks_b: set[str] = set()
        for tr in all_triggers:
            tt, _ = tokenize_query(tr)
            trig_toks_b.update(tt)
        syn_toks_b: list[str] = []
        for ac in added_cans:
            at, _ = tokenize_query(ac)
            syn_toks_b.extend(at)
        for st_tok in syn_toks_b:
            weights[st_tok] = max(weights.get(st_tok, 0.0), 0.62)
        merged_b = False
        for grp in groups:
            if grp & trig_toks_b:
                grp.update(syn_toks_b)
                merged_b = True
        if not merged_b and syn_toks_b:
            groups.append(set(syn_toks_b))

    ext_terms = [str(t).strip() for t in (expanded_terms or ()) if str(t).strip()][:6]
    if ext_terms:
        for phrase in ext_terms:
            etoks, _ = tokenize_query(phrase)
            if etoks:
                for et in etoks:
                    weights[et] = max(weights.get(et, 0.0), 0.65)
                groups.append(set(etoks))

    # P1 A0: Normalize compact/hyphenated standard identifiers (`TBT-2075.1` -> `TB/T 2075.1`)
    for raw_std, can_std in extract_canonical_std_variants(q):
        if can_std.lower() == " ".join(raw_std.lower().split()):
            continue
        if can_std not in auto_syns:
            auto_syns.append(can_std)
        can_toks, _ = tokenize_query(can_std)
        raw_toks, _ = tokenize_query(raw_std)
        raw_tset = set(raw_toks)
        can_tset = set(can_toks)
        for ct in can_toks:
            weights[ct] = max(weights.get(ct, 0.0), 1.35)
            core_weights[ct] = max(core_weights.get(ct, 0.0), 1.35)
        merged_std = False
        if raw_tset:
            for grp in groups:
                if grp & raw_tset:
                    grp.update(can_tset)
                    merged_std = True
        if not merged_std and can_tset:
            groups.append(can_tset)

    if sanitized_focus:
        core_concepts: list[tuple[str, set[str]]] = []
        seen_c_low: set[str] = set()
        concept_focus_src = grounded_focus if has_grounded_focus else sanitized_focus
        for ft in concept_focus_src:
            ext_sub = _extract_concepts_from(ft)
            if ext_sub:
                for sl, st in ext_sub:
                    if sl.lower() not in seen_c_low:
                        seen_c_low.add(sl.lower())
                        core_concepts.append((sl, st))
            else:
                ft_set = set(tokenize(ft))
                if ft_set and ft.lower() not in seen_c_low:
                    seen_c_low.add(ft.lower())
                    core_concepts.append((ft, ft_set))
        # Anti-hallucination guardrail: keep omitted tech codes / proper nouns from `question`
        for qlbl, qtset in _extract_concepts_from(core_text_clean):
            if (LATIN_NUM_RE.fullmatch(qlbl) or NUM_MEASURE_RE.fullmatch(qlbl.lower())) and qlbl.lower() not in seen_c_low:
                if not any(qtset & ct for _, ct in core_concepts):
                    seen_c_low.add(qlbl.lower())
                    core_concepts.append((qlbl, qtset))
        facet_source_concepts = list(core_concepts)
    else:
        core_concepts = _extract_concepts_from(core_text_clean)
        facet_source_concepts = _extract_concepts_from(main_core) if has_distinct_main else core_concepts
        if not facet_source_concepts:
            facet_source_concepts = core_concepts

    cjk_q_count = sum(1 for ch in q if "\u4e00" <= ch <= "\u9fff")
    ordered_facet_cands = list(facet_source_concepts)
    if cjk_q_count < 4 and len(ordered_facet_cands) > 1:
        def _en_facet_rank(item: tuple[str, set[str]]) -> tuple[int, int, str]:
            lbl, _ = item
            if _STRUCTURED_STD_RE.fullmatch(lbl) or _TECH_CODE_RE.match(lbl) or any(ch.isdigit() for ch in lbl):
                tier = 0
            elif " " in lbl:
                tier = 1
            elif lbl and lbl[0].isupper():
                is_special = any(ch.isupper() for ch in lbl[1:]) or bool(
                    re.search(rf"(?<!^)\b{re.escape(lbl)}\b", core_text_clean)
                )
                tier = 2 if is_special else 3
            else:
                tier = 4
            return (tier, -len(lbl), lbl.lower())

        ordered_facet_cands.sort(key=_en_facet_rank)

    facets: list[tuple[str, set[str]]] = []
    for lbl, tset in ordered_facet_cands:
        if not any(tset & prev_set for _, prev_set in facets):
            facets.append((lbl, tset))

    if not core_weights:
        core_weights = dict(weights)

    return QueryPlan(
        question=q,
        route_mode=mode,
        route_reason=decision["reason"],
        token_budget=budget,
        char_budget=char_budget,
        weighted_tokens=weights,
        groups=groups,
        core_weighted_tokens=core_weights,
        core_concepts=core_concepts,
        facets=facets[:5],
        auto_synonyms=auto_syns,
        focus_terms=sanitized_focus,
        expanded_terms=ext_terms,
    )


# -- Catalog Cache & Dynamic Cheatsheet ------------------------------------- #


class CatalogCache:
    def __init__(self, cfg: VaultConfig):
        self.cfg = cfg
        self.path = cfg.catalog_path
        self._mtime_ns: int | None = None
        self._cheatsheet: str = ""

    def cheatsheet(self, synonym_book: SynonymBook | None = None) -> str:
        if not self.path.is_file():
            return ""
        try:
            st = self.path.stat()
        except OSError:
            return ""
        if st.st_mtime_ns == self._mtime_ns and self._cheatsheet:
            return self._cheatsheet
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

        topics: list[str] = []
        skip_titles = {
            "log.md", "index.md", "overview", "日志.md", "目录.md", "知识库总览", "史料清单",
            "页面名", "专题", "title", "page", "pages", "notes", "说明",
        }
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("|") and ("---" in s or "页面名" in s or "专题" in s or re.search(r"\|\s*(?:Page|Title)\s*\|", s, re.I)):
                continue
            m1 = re.search(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", s)
            if m1:
                t = m1.group(1).strip()
                if t.lower() not in skip_titles and not t.startswith("Clippings/"):
                    topics.append(t)
                continue
            m2 = re.search(r"\[([^\]]+)\]\(([^)]+)\)", s)
            if m2:
                t = m2.group(1).strip()
                if t.lower() not in skip_titles:
                    topics.append(t)

        syn_pairs: list[str] = []
        if synonym_book is not None:
            is_local = (
                synonym_book.path is not None
                and synonym_book.path.parent.resolve() == self.cfg.root.resolve()
            )
            raw_low = raw.lower()
            for grp in synonym_book.groups:
                if not grp or not _valid_synonym_term(grp[0], is_alias=False):
                    continue
                valid_als = [a for a in grp[1:] if _valid_synonym_term(a, is_alias=True)]
                if not valid_als:
                    continue
                if is_local or any(term.lower() in raw_low for term in (grp[0], *valid_als)):
                    syn_pairs.append(f"{grp[0]}({'/'.join(valid_als[:2])})")
                if len(syn_pairs) >= 8:
                    break

        parts: list[str] = []
        if self.cfg.layout == "zh":
            if topics:
                parts.append("库内核心专题：" + "、".join(topics[:14]))
            if syn_pairs:
                parts.append("领域标准术语对照：" + "；".join(syn_pairs[:8]))
            self._cheatsheet = "。".join(parts)[:340]
        else:
            if topics:
                parts.append("Core topics: " + ", ".join(topics[:14]))
            if syn_pairs:
                parts.append("Domain terms: " + "; ".join(syn_pairs[:8]))
            self._cheatsheet = ". ".join(parts)[:360]

        self._mtime_ns = st.st_mtime_ns
        return self._cheatsheet


# -- ContextPackEngine ------------------------------------------------------ #


class ContextPackEngine:
    PROVENANCE_BOOST = 1.25
    ADJACENT_MERGE_GAP = 42
    MAX_MERGED_SPAN_LINES = 115

    def __init__(
        self,
        vault: Path | str,
        *,
        cfg: VaultConfig | None = None,
        synonym_book: SynonymBook | None = None,
        policy: AccessPolicy | None = None,
        scrub_fn: Callable[[str], str] | None = None,
        read_only_errata_only: bool = False,
        errata_reader: Any = None,
        vault_id: str = "",
    ):
        self.cfg = cfg if cfg is not None else VaultConfig.load(vault)
        self.vault = self.cfg.root
        self.synonym_book = synonym_book or SynonymBook(
            self.cfg.synonyms_path if self.cfg.synonyms_path.is_file() else None
        )
        self.policy = policy or policy_for_vault(self.cfg)
        self.catalog = CatalogCache(self.cfg)
        self._scrub = scrub_fn if scrub_fn is not None else _default_scrub
        self.read_only_errata_only = bool(read_only_errata_only)
        self.errata_reader = errata_reader
        self.vault_id = str(vault_id or "").strip()
        self.memory_store: MemoryStore | None = (
            None if self.read_only_errata_only else MemoryStore(self.vault, scrub_fn=self._scrub)
        )
        self._inline_src_re = re.compile(
            rf"(?:{re.escape(self.cfg.sources_dir)}|sources|史料)/[^\s`\"'<>)\]）】；，,]+"
        )
        self._vault_cfg_mtime_ns: int | None = None
        self._cached_domain_profile: dict[str, Any] = dict(self.cfg.domain_profile)

    def _reload_domain_profile_if_needed(self) -> dict[str, Any]:
        cfg_file = self.vault / "vault.json"
        if not cfg_file.is_file() and (self.vault / ".vault.json").is_file():
            cfg_file = self.vault / ".vault.json"
        try:
            st = cfg_file.stat() if cfg_file.is_file() else None
        except OSError:
            st = None
        mtime = st.st_mtime_ns if st is not None else 0
        if self._vault_cfg_mtime_ns != mtime:
            self._vault_cfg_mtime_ns = mtime
            try:
                self._cached_domain_profile = dict(VaultConfig.load(self.vault).domain_profile)
            except Exception:
                self._cached_domain_profile = {}
        return self._cached_domain_profile

    def domain_headline(self) -> str:
        dp = self._reload_domain_profile_if_needed()
        return str(dp.get("domain") or "").strip()[:80]

    def domain_profile_summary(self) -> str:
        dp = self._reload_domain_profile_if_needed()
        formatted = format_domain_profile(dp, layout=self.cfg.layout)
        if formatted:
            return formatted
        return self.catalog.cheatsheet(self.synonym_book)

    def domain_cheatsheet(self) -> str:
        return self.domain_profile_summary()

    def build(
        self,
        snap,
        question: str,
        *,
        focus_terms: list[str] | None = None,
        expanded_terms: list[str] | None = None,
        max_tokens: int | None = None,
        principal: Principal | None = None,
        resolve_mirror_fn: Callable[[str, str], Path | None] | None = None,
        exclude_patterns: tuple[str, ...] = (),
        include_debug: bool = False,
        expand_hops: int = 0,
        federated_memory_fn: Callable[[str, int, str], list[dict]] | None = None,
        project: str = "",
        omit_query: bool = False,
    ) -> dict:
        """Build the context pack.

        ``federated_memory_fn(question, max_notes, project)`` lets the MCP host blend
        question-relevant global/project Agent Memory (the ``wiki-memory`` broker) into the
        pack; it returns ``[]`` when the broker is off or nothing is clearly relevant.
        """
        t0 = time.perf_counter()
        eff_expand_hops = 1 if int(expand_hops or 0) >= 1 else 0
        q = (question or "").strip()
        if not q:
            return {"error": "question must not be empty"}

        user = principal or Principal()
        plan = build_query_plan(
            q,
            focus_terms=focus_terms,
            expanded_terms=expanded_terms,
            max_tokens=max_tokens,
            synonym_book=self.synonym_book,
            extra_anchors=self.cfg.anchor_terms,
        )
        index: BM25Index = snap.index

        acl_blocked_l2_sources: set[str] = set()
        acl_blocked_wiki_sources: set[str] = set()
        acl_shadow_blocked: list[dict] = []
        seen_shadow_keys: set[tuple[str, str]] = set()

        def allowed_l2(src: str, *, hit: dict | None = None) -> bool:
            if not src or is_excluded_source(src, exclude_patterns):
                return False
            dec = self.policy.explain_source_access(user, src)
            if dec.allowed:
                return True
            acl_blocked_l2_sources.add(src)
            if include_debug and ("l2", src) not in seen_shadow_keys:
                seen_shadow_keys.add(("l2", src))
                acl_shadow_blocked.append({
                    "layer": "primary",
                    "source": src,
                    "heading": str((hit or {}).get("heading") or ""),
                    "score": round(float((hit or {}).get("score") or 0.0), 4),
                    **dec.to_dict(),
                })
            return False

        def allowed_wiki(w: dict) -> bool:
            wsrc = w.get("source") or ""
            refs = w.get("sources") or []
            if not wsrc or is_excluded_source(wsrc, exclude_patterns):
                return False
            if any(isinstance(r, str) and is_excluded_source(r, exclude_patterns) for r in refs):
                return False
            dec = self.policy.explain_wiki_access(user, wsrc, refs)
            if dec.allowed:
                return True
            acl_blocked_wiki_sources.add(wsrc)
            if include_debug and ("wiki", wsrc) not in seen_shadow_keys:
                seen_shadow_keys.add(("wiki", wsrc))
                acl_shadow_blocked.append({
                    "layer": "wiki",
                    "source": wsrc,
                    "heading": str(w.get("heading") or ""),
                    "score": round(float(w.get("score") or 0.0), 4),
                    **dec.to_dict(),
                })
            return False

        # Step 2: Parallel coarse retrieval (with pre-LIMIT C-level FTS5 ACL filtering)
        acl_filter = compile_acl_filter(self.policy, user)
        if plan.token_budget <= 1500:
            wiki_max_k = 1
            target_l2_k = 3
        elif plan.token_budget <= 2200:
            wiki_max_k = 2 if len(plan.facets) >= 2 else 1
            target_l2_k = 4
        else:
            wiki_max_k = 3 if plan.route_mode == "complex" or len(plan.facets) >= 2 else 2
            target_l2_k = 6 if plan.route_mode == "complex" else 4

        raw_wiki = index.search_wiki_weighted(plan.weighted_tokens, plan.groups, k=8, max_per_source=3)
        wiki_candidates = [w for w in raw_wiki if allowed_wiki(w)]

        raw_l2 = index.search_weighted(
            plan.weighted_tokens,
            plan.groups,
            k=36 if plan.route_mode == "complex" else 28,
            max_per_source=3 if plan.route_mode == "complex" else 6,
            acl_filter=acl_filter,
            query_text=q,
        )
        # Defense-in-depth assert: re-verify returned rows through Python AccessPolicy
        l2_candidates = [h for h in raw_l2 if allowed_l2(h.get("source") or "", hit=h)]

        explicit_proj = _extract_explicit_project_markers(q, plan.focus_terms)
        has_explicit_proj = bool(explicit_proj["codes"] or explicit_proj["lines"] or explicit_proj["named"])

        def _filter_wiki_by_project(cands: list[dict]) -> list[dict]:
            if not cands or not has_explicit_proj:
                return cands
            kept: list[dict] = []
            for w in cands:
                w_blob = f"{w.get('source') or ''} {w.get('title') or ''} {w.get('heading') or ''} {str(w.get('text') or '')[:300]}"
                if _blob_matches_project(w_blob, explicit_proj):
                    kept.append(w)
                elif not _blob_has_other_project(w_blob, explicit_proj):
                    w_copy = dict(w)
                    w_copy["score"] = round(float(w.get("score") or 0.0) * 0.35, 4)
                    kept.append(w_copy)
            return sorted(kept, key=_hit_sort_key)

        wiki_candidates = _filter_wiki_by_project(wiki_candidates)

        # ACL-safe Wiki-guided RM3 expansion for conceptual queries when L2 is weak or misses Wiki's primary sources
        if (
            wiki_candidates
            and not _is_pinpoint_fact_query(q)
            and float(wiki_candidates[0].get("score") or 0.0) >= 6.0
            and len(wiki_candidates[0].get("matched") or ()) >= 2
        ):
            top_l2_sc_pre = float(l2_candidates[0].get("score") or 0.0) if l2_candidates else 0.0
            top3_l2_srcs = {h.get("source") or "" for h in l2_candidates[:3] if h.get("source")}
            top_w_sc_pre = float(wiki_candidates[0].get("score") or 0.0)
            missing_wiki_src = False
            for wh in wiki_candidates[:2]:
                w_sc = float(wh.get("score") or 0.0)
                if w_sc < 6.0 or w_sc < top_w_sc_pre * 0.50:
                    continue
                for r_src in (wh.get("sources") or ())[:12]:
                    if isinstance(r_src, str):
                        norm_r = self.cfg.normalize_source_ref(r_src)
                        if allowed_l2(norm_r) and norm_r not in top3_l2_srcs:
                            missing_wiki_src = True
                            break
                if missing_wiki_src:
                    break
            if (not l2_candidates) or top_l2_sc_pre < 16.0 or missing_wiki_src:
                rm3_terms = _extract_wiki_rm3_terms(
                    wiki_candidates,
                    index,
                    allow_vocab_lookup=acl_filter.allow_all,
                    exclude_tokens=set(plan.weighted_tokens),
                    max_terms=8,
                )
                if rm3_terms:
                    rm3_weights = dict(plan.weighted_tokens)
                    rm3_groups = list(plan.groups)
                    for rt in rm3_terms:
                        if rt not in rm3_weights:
                            rm3_weights[rt] = 0.45
                            rm3_groups.append({rt})
                    rm3_raw = index.search_weighted(
                        rm3_weights,
                        rm3_groups,
                        k=12,
                        max_per_source=2,
                        acl_filter=acl_filter,
                        query_text=q,
                    )
                    seen_l2_keys = {
                        (h.get("source") or "", h.get("line_start"))
                        for h in l2_candidates
                    }
                    for rh in rm3_raw:
                        rsrc = rh.get("source") or ""
                        rkey = (rsrc, rh.get("line_start"))
                        if rkey in seen_l2_keys or not allowed_l2(rsrc, hit=rh):
                            continue
                        rh_copy = dict(rh)
                        rh_copy["via_wiki_rm3"] = True
                        l2_candidates.append(rh_copy)
                        seen_l2_keys.add(rkey)
                    l2_candidates.sort(key=_hit_sort_key)

        # P-04: Demote textbook review/exam-question sections unless the user explicitly asks for exam questions
        if l2_candidates and not _QUERY_WANTS_EXAM_RE.search(q):
            for h in l2_candidates:
                hd = str(h.get("heading") or "")
                hd_compact = re.sub(r"\s+", "", hd)
                tx = str(h.get("text") or "")
                non_empty = [ln.strip() for ln in tx.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                q_line_ratio = (
                    sum(1 for ln in non_empty if ln.endswith(("?", "？"))) / len(non_empty)
                    if len(non_empty) >= 3
                    else 0.0
                )
                if _EXAM_HEADING_RE.search(hd_compact):
                    h["score"] = round(float(h.get("score") or 0.0) * 0.22, 4)
                elif hd.rstrip().endswith(("?", "？")) or q_line_ratio >= 0.60:
                    h["score"] = round(float(h.get("score") or 0.0) * 0.28, 4)
            l2_candidates.sort(key=_hit_sort_key)

        project_conflict_only = False
        if l2_candidates and has_explicit_proj:
            hdr_match_flags = [
                _blob_matches_project(
                    f"{h.get('source') or ''} {h.get('heading') or ''}",
                    explicit_proj,
                )
                for h in l2_candidates
            ]
            matched_flags = [
                hdr_m
                or _blob_matches_project(
                    str(h.get("text") or "")[:300],
                    explicit_proj,
                )
                for h, hdr_m in zip(l2_candidates, hdr_match_flags)
            ]
            if any(matched_flags):
                for h, is_match, is_hdr_match in zip(l2_candidates, matched_flags, hdr_match_flags):
                    src_hdr = f"{h.get('source') or ''} {h.get('heading') or ''}"
                    if is_hdr_match:
                        h["score"] = round(float(h.get("score") or 0.0) * 1.45, 4)
                    elif is_match:
                        h["score"] = round(float(h.get("score") or 0.0) * 1.25, 4)
                    elif _blob_has_other_project(src_hdr, explicit_proj):
                        h["score"] = round(float(h.get("score") or 0.0) * 0.20, 4)
                l2_candidates.sort(key=_hit_sort_key)
            else:
                saw_conflict = False
                for h in l2_candidates:
                    src_hdr = f"{h.get('source') or ''} {h.get('heading') or ''}"
                    if _blob_has_other_project(src_hdr, explicit_proj):
                        h["score"] = round(float(h.get("score") or 0.0) * 0.25, 4)
                        saw_conflict = True
                if saw_conflict:
                    project_conflict_only = True
                    l2_candidates.sort(key=_hit_sort_key)

        if l2_candidates:
            q_years = set(_SOFT_YEAR_RE.findall(q))
            q_stages = {k for k, kws in _SOFT_STAGE_RULES if any(kw in q for kw in kws)}
            bidding_targets = _expand_builtin_bidding_intent(q)
            q_cities = {c for c, _ in explicit_proj["lines"]}
            is_multi_city = len(q_cities) >= 2
            if q_years or q_stages or bidding_targets or is_multi_city:
                for h in l2_candidates:
                    src_hdr = f"{h.get('source') or ''} {h.get('heading') or ''}"
                    hd = str(h.get("heading") or "")
                    txt = str(h.get("text") or "")
                    mult = 1.0
                    if q_years and not is_multi_city:
                        h_years = set(_SOFT_YEAR_RE.findall(src_hdr))
                        if h_years & q_years:
                            mult *= 1.15
                        elif h_years:
                            mult *= 0.78
                    if q_stages and not is_multi_city:
                        h_stages = {k for k, kws in _SOFT_STAGE_RULES if any(kw in src_hdr for kw in kws)}
                        if h_stages & q_stages:
                            mult *= 1.15
                        elif h_stages:
                            mult *= 0.85
                    if bidding_targets:
                        hd_hits = sum(1 for t in bidding_targets if t in hd)
                        tx_hits = sum(1 for t in bidding_targets if t in txt[:600])
                        if hd_hits >= 2:
                            mult *= 1.45
                        elif hd_hits == 1:
                            mult *= 1.28
                        elif tx_hits >= 1:
                            mult *= 1.10
                    if is_multi_city:
                        full_blob = f"{src_hdr} {txt}"
                        if all(c in full_blob for c in q_cities):
                            mult *= 1.35
                    if mult != 1.0:
                        h["score"] = round(float(h.get("score") or 0.0) * mult, 4)
                l2_candidates.sort(key=_hit_sort_key)

        if include_debug and not acl_filter.allow_all:
            # Populate Playground X-Ray Shadow Diff for hits pruned inside SQLite FTS5 `acl_pfx`
            for sh_hit in index.search_weighted(plan.weighted_tokens, plan.groups, k=10, max_per_source=3, query_text=q):
                allowed_l2(sh_hit.get("source") or "", hit=sh_hit)

        active_facets: list[tuple[str, set[str]]] = list(plan.facets)
        concept_df_map: dict[str, int] = {}
        has_cjk_q = any("\u4e00" <= ch <= "\u9fff" for ch in q)
        if acl_filter.allow_all and not has_cjk_q and len(plan.core_concepts) >= 2:
            all_c_toks = [t for _, tset in plan.core_concepts for t in tset]
            concept_df_map = index.tokens_df(all_c_toks)
            n_src_est = (getattr(index, "_n_sources_cached", 0) or getattr(index, "n_sources", 0) or 1)
            scored_f: list[tuple[int, float, int, str, set[str]]] = []
            for lbl, tset in plan.core_concepts:
                in_vault_idfs = [
                    math.log(1 + (n_src_est - concept_df_map[t] + 0.5) / (concept_df_map[t] + 0.5))
                    for t in tset
                    if concept_df_map.get(t, 0) > 0
                ]
                if not in_vault_idfs:
                    continue
                is_prop = int(bool(
                    _STRUCTURED_STD_RE.fullmatch(lbl)
                    or _TECH_CODE_RE.match(lbl)
                    or any(ch.isdigit() for ch in lbl)
                    or " " in lbl
                    or (lbl and lbl[0].isupper())
                ))
                scored_f.append((is_prop, max(in_vault_idfs), len(lbl), lbl, tset))
            if scored_f:
                scored_f.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3].lower()))
                idf_facets: list[tuple[str, set[str]]] = []
                for _, _, _, lbl, tset in scored_f:
                    if not any(tset & prev_set for _, prev_set in idf_facets):
                        idf_facets.append((lbl, tset))
                        if len(idf_facets) >= 5:
                            break
                if idf_facets:
                    active_facets = idf_facets

        if plan.route_mode == "complex" and plan.token_budget >= 3200 and len(active_facets) >= 2:
            target_l2_k = 8

        if len(active_facets) >= 2:
            wiki_candidates, l2_candidates = self._ensure_facet_candidates(
                index=index,
                plan=plan,
                wiki_candidates=wiki_candidates,
                l2_candidates=l2_candidates,
                allowed_wiki=allowed_wiki,
                allowed_l2=allowed_l2,
                acl_filter=acl_filter,
                facets=active_facets,
            )
            wiki_candidates = _filter_wiki_by_project(wiki_candidates)

        # Step 3: Controlled 1-hop Wiki provenance
        wiki_per_source = 1
        if plan.route_mode == "complex" and len(plan.facets) < 2 and wiki_candidates:
            top_w_src = wiki_candidates[0].get("source") or ""
            top_w_sc = float(wiki_candidates[0].get("score") or 0.0)
            other_w_best = max(
                (float(w.get("score") or 0.0) for w in wiki_candidates if w.get("source") != top_w_src),
                default=0.0,
            )
            if top_w_sc >= other_w_best * 1.35:
                wiki_per_source = 2

        selected_wiki = self._select_balanced_hits(
            wiki_candidates, plan.facets, max_k=wiki_max_k, max_per_source=wiki_per_source
        )
        if len(selected_wiki) > 1:
            top_w_best = float(selected_wiki[0].get("score") or 0.0)
            selected_wiki = [
                selected_wiki[0],
                *[
                    w for w in selected_wiki[1:]
                    if float(w.get("score") or 0.0) >= top_w_best * 0.28 or w.get("facet_rescued")
                ],
            ]
        core_tok_set = set(plan.core_weighted_tokens)
        q_idf_sample = (l2_candidates[0].get("_q_idf") if l2_candidates else None) or {}
        core_idfs = [q_idf_sample[t] for t in core_tok_set if t in q_idf_sample]
        if core_idfs:
            idf_floor = max(core_idfs) * 0.45
            dist_core_toks = {t for t in core_tok_set if q_idf_sample.get(t, 0.0) >= idf_floor} or core_tok_set
        else:
            dist_core_toks = core_tok_set

        raw_l2_top_sc = float(l2_candidates[0].get("score") or 0.0) if l2_candidates else 0.0
        if selected_wiki and raw_l2_top_sc >= 12.0:
            top_l2_srcs = {
                h.get("source")
                for h in l2_candidates[:3]
                if h.get("source") and float(h.get("score") or 0.0) >= raw_l2_top_sc * 0.45
            }
            high_idf_toks = (
                {t for t in core_tok_set if q_idf_sample.get(t, 0.0) >= max(core_idfs) * 0.78}
                if core_idfs
                else set()
            )
            kept_wiki: list[dict] = []
            for w in selected_wiki:
                w_sc = float(w.get("score") or 0.0)
                w_matched = set(w.get("matched") or ())
                w_core_matched = len(w_matched & core_tok_set)
                w_cov = (w_core_matched / max(1, len(core_tok_set))) if core_tok_set else 0.0
                if w_sc >= 14.0 and (w_core_matched >= 3 or w_cov >= 0.25):
                    kept_wiki.append(w)
                    continue
                if w_sc >= 5.5 and w_core_matched >= 2 and w_cov >= 0.30:
                    kept_wiki.append(w)
                    continue
                w_refs = {self.cfg.normalize_source_ref(r) for r in (w.get("sources") or ()) if isinstance(r, str)}
                if w_refs & top_l2_srcs:
                    kept_wiki.append(w)
                    continue
                if high_idf_toks and (w_matched & high_idf_toks) and (w_sc >= 12.0 or w_cov >= 0.25):
                    kept_wiki.append(w)
            selected_wiki = kept_wiki

        provenance_sources = self._collect_scoped_provenance(selected_wiki, allowed_l2)

        existing_l2_sources: set[str] = set()
        for h in l2_candidates:
            src = h.get("source") or ""
            existing_l2_sources.add(src)
            if src in provenance_sources:
                matched_core = set(h.get("matched") or ()) & dist_core_toks
                if not matched_core:
                    htoks = set(tokenize(f"{h.get('heading', '')} {h.get('text', '')[:800]}"))
                    matched_core = htoks & dist_core_toks
                if matched_core:
                    h["score"] = round(float(h["score"]) * self.PROVENANCE_BOOST, 4)
                    h["via_wiki"] = True

        probe_groups = [tset for _, tset in plan.core_concepts] or plan.groups
        for p_src in provenance_sources:
            if p_src in existing_l2_sources:
                continue
            for rh in index.score_source_units(p_src, plan.core_weighted_tokens, probe_groups, top_n=1):
                if float(rh.get("score") or 0.0) >= 2.5:
                    rh["via_wiki"] = True
                    l2_candidates.append(rh)
                    existing_l2_sources.add(p_src)

        l2_candidates.sort(key=_hit_sort_key)

        # Step 4: Bounded merge -> budget-aware Wiki & elastic L2 selection -> table-header-pinned windowing
        docs_by_src = getattr(snap, "docs_by_source", None)
        if docs_by_src is None:
            docs_by_src = {
                r.get("source"): r
                for r in (getattr(snap, "docs", ()) or ())
                if isinstance(r, dict) and r.get("source")
            }
        dup_map = getattr(snap, "duplicates_by_source", {}) or {}
        assets_map = getattr(snap, "assets_by_source", {}) or {}

        merged_pool = self._merge_adjacent_candidates(l2_candidates, resolve_mirror_fn=resolve_mirror_fn)

        # Format Wiki blocks first so exact Wiki cost informs provisional L2 budget & short-doc cap
        prov_wiki_usable = max(
            720,
            plan.char_budget - 220 - len(selected_wiki) * 110 - target_l2_k * 90,
        )
        if selected_wiki and _is_pinpoint_fact_query(q) and raw_l2_top_sc >= 10.0:
            formatted_wiki = []
            actual_wiki_chars = 0
        else:
            wiki_share = 0.28 if _OVERVIEW_SYNTH_QUERY_RE.search(q) else 0.24
            wiki_char_budget = int(prov_wiki_usable * wiki_share) if selected_wiki else 0
            formatted_wiki = self._format_wiki_blocks(selected_wiki, plan, wiki_char_budget)
            actual_wiki_chars = sum(len(w["content"]) + 90 for w in formatted_wiki)

        avail_after_wiki = max(480, plan.char_budget - 220 - actual_wiki_chars)
        n_vault_sources = getattr(index, "_n_sources_cached", 0) or getattr(index, "n_sources", 0) or len(docs_by_src)
        selected_l2, eff_l2_cap = self._select_l2_with_elastic_cap(
            merged_pool,
            active_facets,
            max_k=target_l2_k,
            route_mode=plan.route_mode,
            q_idf=q_idf_sample,
            avail_after_wiki=avail_after_wiki,
            docs_by_src=docs_by_src,
            assets_map=assets_map,
            n_vault_sources=n_vault_sources,
            core_toks=dist_core_toks,
        )

        # Optional 1-hop bridge entity expansion (when explicitly enabled for complex multi-hop queries)
        if eff_expand_hops >= 1 and plan.route_mode == "complex" and selected_l2:
            hop_entities = self._extract_bridge_entities(selected_l2, plan, max_entities=3)
            if hop_entities:
                hop_weights: dict[str, float] = {}
                hop_groups: list[set[str]] = []
                for ent in hop_entities:
                    etoks = tokenize(ent)
                    if etoks:
                        for et in etoks:
                            hop_weights[et] = max(hop_weights.get(et, 0.0), 1.4)
                        hop_groups.append(set(etoks))
                if hop_weights:
                    hop_hits = index.search_weighted(
                        hop_weights,
                        hop_groups,
                        k=6,
                        max_per_source=1,
                        acl_filter=acl_filter,
                        query_text=" ".join(hop_entities),
                    )
                    seen_hop_srcs = {
                        h.get("source") or "" for h in selected_l2
                    } | {
                        fs for h in selected_l2 for fs in (h.get("_folded_sources") or ())
                    }
                    hop_cap = min(eff_l2_cap + 2, 10) if avail_after_wiki >= (len(selected_l2) + 2) * 250 else eff_l2_cap
                    added_hops = 0
                    for hh in hop_hits:
                        if added_hops >= 2 or len(selected_l2) >= hop_cap:
                            break
                        hsrc = hh.get("source") or ""
                        if not hsrc or hsrc in seen_hop_srcs or not allowed_l2(hsrc, hit=hh):
                            continue
                        hh_copy = dict(hh)
                        hh_copy["via_expand_hop"] = True
                        selected_l2.append(hh_copy)
                        seen_hop_srcs.add(hsrc)
                        added_hops += 1
                    eff_l2_cap = max(eff_l2_cap, len(selected_l2))

        # P1 A1: Controlled 1-hop explicit structural edge expansion (singleton links, strict ACL pre-filter)
        if p1_edges_enabled() and getattr(index, "_has_doc_edges", False) and selected_l2:
            top_edge_parents = [h for h in selected_l2[:2] if h.get("source") and not h.get("via_edge")]
            top_edge_srcs = [str(h["source"]) for h in top_edge_parents]
            edge_map = index.get_outgoing_singleton_edges(top_edge_srcs) if top_edge_srcs else {}
            if any(edge_map.get(s) for s in top_edge_srcs):
                seen_edge_srcs = {
                    h.get("source") or "" for h in selected_l2
                } | {
                    fs for h in selected_l2 for fs in (h.get("_folded_sources") or ())
                }
                max_edge_add = 1 if plan.route_mode == "fact" else 2
                added_edges = 0
                for p_hit in top_edge_parents:
                    if added_edges >= max_edge_add or len(selected_l2) >= 9:
                        break
                    p_src = str(p_hit.get("source") or "")
                    p_sc = float(p_hit.get("score") or 0.0)
                    for t_src, etype in edge_map.get(p_src, ()):
                        if added_edges >= max_edge_add or len(selected_l2) >= 9:
                            break
                        if not t_src or t_src in seen_edge_srcs:
                            continue
                        # Mandatory ACL check BEFORE reading or scoring target content
                        if not allowed_l2(t_src):
                            continue
                        scored_units = index.score_source_units(
                            t_src, plan.core_weighted_tokens, probe_groups, top_n=2
                        )
                        target_u = next(
                            (
                                su for su in scored_units
                                if BM25Index._is_substantive_unit_text(su.get("text") or "")
                            ),
                            None,
                        )
                        if target_u is None:
                            target_u = index.get_source_lead_unit(t_src, skip_heading_only=True)
                        if target_u is None:
                            continue
                        edge_hit = dict(target_u)
                        raw_u_sc = float(edge_hit.get("score") or 0.0)
                        bounded_sc = min(raw_u_sc if raw_u_sc > 0 else p_sc * 0.45, p_sc * 0.65) if p_sc > 0 else raw_u_sc
                        edge_hit["score"] = round(max(bounded_sc, min(p_sc * 0.45, 5.0)), 4)
                        edge_hit["via_edge"] = etype
                        edge_hit["via_edge_from"] = p_src
                        selected_l2.append(edge_hit)
                        seen_edge_srcs.add(t_src)
                        added_edges += 1
                if added_edges > 0:
                    eff_l2_cap = max(eff_l2_cap, len(selected_l2))

        # Split dynamic overhead accounting (base framing + active blockquote metadata lines)
        l2_sources = [h.get("source") or "" for h in selected_l2]
        doc_meta_map = (
            index.get_doc_metas(l2_sources)
            if (plan.token_budget > 1500 and hasattr(index, "get_doc_metas"))
            else {}
        )
        will_render_bridge = bool(plan.route_mode == "complex" and plan.token_budget > 1800 and selected_l2)

        def _compute_l2_char_budget(l2_sel: list[dict], dm_map: dict[str, dict]) -> int:
            dyn_overhead = self._estimate_overhead_reserve(
                selected_wiki=formatted_wiki,
                selected_l2=l2_sel,
                dup_map=dup_map,
                assets_map=assets_map,
                doc_meta_map=dm_map,
                token_budget=plan.token_budget,
                allowed_l2=allowed_l2,
                has_bridge_hints=will_render_bridge,
            )
            usable = max(560, plan.char_budget - dyn_overhead)
            floor_b = 420 if formatted_wiki else 480
            return max(floor_b, usable - actual_wiki_chars)

        l2_char_budget = _compute_l2_char_budget(selected_l2, doc_meta_map)
        formatted_l2 = self._format_l2_blocks(
            selected_l2,
            plan,
            l2_char_budget,
            snap=snap,
            resolve_mirror_fn=resolve_mirror_fn,
            allowed_l2=allowed_l2,
            doc_meta_map=doc_meta_map,
            docs_by_src=docs_by_src,
            merged_pool=merged_pool,
        )

        # P-02 & P0-3: Index-backed exact-match rescue + ACL-safe Tier B confirmation BEFORE claiming any gap
        def _compose_combined_text(
            w_blocks: list[dict],
            s_blocks: list[dict],
            pinned: list[str],
            mems: list[dict],
            *,
            include_residual: bool = True,
        ) -> tuple[str, float]:
            base_s = s_blocks if include_residual else [s for s in s_blocks if not s.get("via_residual_span")]
            top_l2_v = max((float(s.get("score") or 0.0) for s in base_s), default=0.0)
            top_w_v = max((float(w.get("score") or 0.0) for w in w_blocks), default=0.0)
            sc_l2 = (
                [s for s in base_s if float(s.get("score") or 0.0) >= top_l2_v * 0.35]
                if top_l2_v >= 15.0
                else base_s
            )
            sc_w = (
                [w for w in w_blocks if float(w.get("score") or 0.0) >= top_w_v * 0.50]
                if top_w_v >= 15.0
                else w_blocks
            )
            txt = "\n".join(
                [
                    *(w["content"] + " " + w["heading"] for w in sc_w),
                    *(s["content"] + " " + s["heading"] + " " + s["source"] for s in sc_l2),
                    *pinned,
                    *(m["text"] for m in mems),
                ]
            ).lower()
            return txt, top_l2_v

        pre_combined, _ = _compose_combined_text(formatted_wiki, formatted_l2, [], [], include_residual=False)
        pre_missing = self._detect_missing_concepts(plan, pre_combined)
        confirmed_in_vault_concepts: set[str] = set()
        if pre_missing:
            concept_map = {lbl: tset for lbl, tset in plan.core_concepts}
            seen_sel_keys = {(h.get("source"), h.get("line_start"), h.get("page_num")) for h in selected_l2}
            selected_l2_srcs = {h.get("source") or "" for h in selected_l2}
            anchor_concepts = [
                (al, ats)
                for al, ats in plan.core_concepts
                if al.lower() not in _GENERIC_CORE_WORDS and al.lower() not in EN_STOPWORDS
            ]
            rescued_any = False
            raw_probe_budget = os.environ.get("WCTX_SECONDARY_PROBE_BUDGET_MS", "").strip()
            try:
                probe_budget_ms = float(raw_probe_budget) if raw_probe_budget else 1500.0
            except ValueError:
                probe_budget_ms = 1500.0

            pm_tok_sets: dict[str, set[str]] = {}
            all_pm_toks: set[str] = set()
            for mc in pre_missing[:4]:
                mc_toks = set(concept_map.get(mc) or tokenize(mc))
                syn_toks: set[str] = set()
                if self.synonym_book is not None:
                    for syn in self.synonym_book.expand(mc):
                        syn_toks.update(tokenize(syn))
                check_toks = mc_toks | syn_toks
                pm_tok_sets[mc] = check_toks
                all_pm_toks.update(check_toks)
            pm_df: dict[str, int] = (
                index.tokens_df(all_pm_toks)
                if (
                    acl_filter.allow_all
                    and all_pm_toks
                    and hasattr(index, "tokens_df")
                    and getattr(index, "candidate_backend", None) is None
                )
                else {}
            )

            for mc_idx, mc in enumerate(pre_missing[:4]):
                mc_toks = concept_map.get(mc) or set(tokenize(mc))
                if not mc_toks:
                    continue
                if pm_df and all(pm_df.get(t, 0) == 0 for t in pm_tok_sets.get(mc, mc_toks)):
                    continue
                if mc_idx >= 2 and (time.perf_counter() - t0) * 1000.0 >= probe_budget_ms:
                    break
                probe_weights = {t: 2.0 for t in sorted(mc_toks)}
                for kt, kw in plan.core_weighted_tokens.items():
                    if kt not in probe_weights:
                        probe_weights[kt] = kw * 0.2
                probe_hits = index.search_weighted(
                    probe_weights,
                    [set(mc_toks)],
                    k=4 if mc_idx >= 2 else 6,
                    max_per_source=2,
                    acl_filter=acl_filter,
                    query_text=mc,
                )
                other_anchors = [(al, ats) for al, ats in anchor_concepts if al != mc]
                for ph in probe_hits:
                    psrc = ph.get("source") or ""
                    if not allowed_l2(psrc, hit=ph):
                        continue
                    pblob = f"{psrc} {ph.get('heading', '')} {ph.get('text', '')}".lower()
                    pcompact = re.sub(r"[.\-/+_\s]+", "", pblob)
                    if not self._concept_present_in_text(
                        mc, mc_toks, pblob, pcompact, synonym_book=self.synonym_book
                    ):
                        continue
                    co_occurs = (
                        (psrc in selected_l2_srcs)
                        or (len(other_anchors) == 0)
                        or any(
                            self._concept_present_in_text(
                                al, ats, pblob, pcompact, synonym_book=self.synonym_book
                            )
                            for al, ats in other_anchors
                        )
                    )
                    if not co_occurs:
                        continue
                    # Confirmed present with query context in an accessible vault doc (even if windowed)
                    confirmed_in_vault_concepts.add(mc)
                    # Cap active slot mutations to first 2 concepts so Tier B confirmation probes (2..3) never evict high-scoring hits
                    if mc_idx >= 2:
                        break
                    pkey = (psrc, ph.get("line_start"), ph.get("page_num"))
                    if pkey in seen_sel_keys:
                        break
                    raw_ph_sc = float(ph.get("score") or 0.0)
                    ph = dict(ph)
                    ph["facet_rescued"] = mc
                    ph["_p02_rescued"] = True
                    ph["score"] = max(raw_ph_sc, 18.0)
                    if len(selected_l2) >= eff_l2_cap and len(selected_l2) >= 2:
                        top_sel_sc = float(selected_l2[0].get("score") or 0.0)
                        rep_idx = min(
                            range(len(selected_l2) - 1, 0, -1),
                            key=lambda i: (
                                1 if selected_l2[i].get("_p02_rescued") else 0,
                                float(selected_l2[i].get("score") or 0.0),
                            ),
                        )
                        rep_sc = float(selected_l2[rep_idx].get("score") or 0.0)
                        if rep_idx == 1 and top_sel_sc > 0.0 and rep_sc >= top_sel_sc * 0.50 and raw_ph_sc < rep_sc:
                            break
                        selected_l2[rep_idx] = ph
                    else:
                        selected_l2.append(ph)
                    seen_sel_keys.add(pkey)
                    selected_l2_srcs.add(psrc)
                    rescued_any = True
                    break
            if rescued_any:
                if plan.token_budget > 1500 and hasattr(index, "get_doc_metas"):
                    doc_meta_map = index.get_doc_metas([h.get("source") or "" for h in selected_l2])
                l2_char_budget = _compute_l2_char_budget(selected_l2, doc_meta_map)
                formatted_l2 = self._format_l2_blocks(
                    selected_l2,
                    plan,
                    l2_char_budget,
                    snap=snap,
                    resolve_mirror_fn=resolve_mirror_fn,
                    allowed_l2=allowed_l2,
                    doc_meta_map=doc_meta_map,
                    docs_by_src=docs_by_src,
                    merged_pool=merged_pool,
                )

        # Layer-4 Operational Memory & 1-hop Source-Anchored Errata Pins
        retrieved_src_set: set[str] = set()
        for w_blk in formatted_wiki:
            if w_blk.get("source"):
                retrieved_src_set.add(w_blk["source"])  # wiki-anchored notes (e.g. 知识库/x.md)
        for s_blk in formatted_l2:
            retrieved_src_set.add(s_blk["source"])
            for twin in (s_blk.get("also_at") or ()):
                retrieved_src_set.add(twin)

        if self.read_only_errata_only:
            if self.errata_reader is not None and retrieved_src_set:
                errata_by_src = self.errata_reader.match_errata_for_sources(
                    cfg=self.cfg,
                    retrieved_sources=retrieved_src_set,
                    policy=self.policy,
                    principal=user,
                )
            else:
                errata_by_src = {}
            standalone_notes = []
        else:
            assert self.memory_store is not None
            errata_by_src, standalone_notes = self.memory_store.match_for_context(
                weighted_tokens=plan.weighted_tokens,
                retrieved_sources=retrieved_src_set,
                policy=self.policy,
                principal=user,
                query=question,
            )

        max_pin_chars = max(200, int(plan.char_budget * 0.10)) if self.read_only_errata_only else 0
        used_pin_chars = 0
        unique_pin_ids: set[str] = set()
        pinned_errata_texts: list[str] = []

        def _make_pin_dict(enote: Any) -> dict[str, Any]:
            pin: dict[str, Any] = {
                "id": enote.note_id,
                "author": enote.author,
                "text": enote.text,
            }
            if self.vault_id:
                pin["vault"] = self.vault_id
            return pin

        for w_blk in formatted_wiki:
            w_src = w_blk.get("source") or ""
            w_pins: list[dict] = []
            seen_w_pin_ids: set[str] = set()
            for enote in errata_by_src.get(w_src, ()):
                if enote.note_id not in seen_w_pin_ids:
                    if self.read_only_errata_only:
                        est_c = len(enote.text) + 48
                        if unique_pin_ids and (used_pin_chars + est_c) > max_pin_chars:
                            continue
                        used_pin_chars += est_c
                    seen_w_pin_ids.add(enote.note_id)
                    unique_pin_ids.add(enote.note_id)
                    w_pins.append(_make_pin_dict(enote))
                    pinned_errata_texts.append(enote.text)
            if w_pins:
                w_blk["errata_pins"] = w_pins

        for s_blk in formatted_l2:
            cand_srcs = [s_blk["source"], *(s_blk.get("also_at") or ())]
            pins: list[dict] = []
            seen_pin_ids: set[str] = set()
            for cs in cand_srcs:
                for enote in errata_by_src.get(cs, ()):
                    if enote.note_id not in seen_pin_ids:
                        if self.read_only_errata_only:
                            est_c = len(enote.text) + 48
                            if unique_pin_ids and (used_pin_chars + est_c) > max_pin_chars:
                                continue
                            used_pin_chars += est_c
                        seen_pin_ids.add(enote.note_id)
                        unique_pin_ids.add(enote.note_id)
                        pins.append(_make_pin_dict(enote))
                        pinned_errata_texts.append(enote.text)
            if pins:
                s_blk["errata_pins"] = pins

        max_mem_chars = max(600, int(plan.char_budget * 0.12))
        used_mem_chars = 0
        memory_blocks: list[dict] = []
        if not self.read_only_errata_only:
            for n in standalone_notes:
                item_chars = len(n.text) + len(n.why) + 60
                if memory_blocks and (used_mem_chars + item_chars) > max_mem_chars:
                    break
                used_mem_chars += item_chars
                memory_blocks.append({
                    "id": n.note_id,
                    "kind": n.kind,
                    "author": n.author,
                    "created_at": to_shanghai_iso(n.created_at),
                    "updated_at": to_shanghai_iso(n.updated_at or n.created_at),
                    "why": n.why,
                    "triggers": list(n.triggers),
                    "related_sources": list(n.related_sources),
                    "text": n.text,
                })

        # Cross-project Agent Memory (wiki-memory broker): dominance-gated passive fusion.
        # Kept out of `combined_text` on purpose — the vault gap diagnosis below stays about
        # vault documents; memory coverage is reported separately so the agent cites [M#].
        federated_blocks: list[dict] = []
        if not self.read_only_errata_only and federated_memory_fn is not None:
            fed_budget = max(600, int(plan.char_budget * 0.12)) - used_mem_chars
            fed_used = 0
            try:
                fed_notes = federated_memory_fn(q, 3, project or "") or []
            except Exception:  # noqa: BLE001 - memory fusion must never break retrieval
                fed_notes = []
            emitted = 0
            for fb in fed_notes:
                fb_text = self._scrub(str(fb.get("text") or ""))
                if not fb_text:
                    continue
                fb_why = self._scrub(str(fb.get("why") or ""))
                item_chars = len(fb_text) + len(fb_why) + 60
                if federated_blocks and (fed_used + item_chars) > max(fed_budget, 0):
                    continue
                fed_used += item_chars
                emitted += 1
                federated_blocks.append({**fb, "text": fb_text, "why": fb_why, "label": f"M{emitted}"})

        # Step 5: Anti-hallucination missing-concept & unmirrored boundary check (zero global vocab oracle when restricted)
        combined_text, top_l2_sc = _compose_combined_text(
            formatted_wiki, formatted_l2, pinned_errata_texts, memory_blocks
        )
        uncovered_facets: list[str] = []
        if plan.route_mode == "complex" and len(active_facets) >= 2:
            l2_cov_blob = "\n".join(
                f"{s.get('source', '')} {s.get('heading', '')} {s.get('content', '')}"
                for s in formatted_l2
            ).lower()
            if acl_filter.allow_all:
                if not concept_df_map and active_facets:
                    concept_df_map = index.tokens_df(t for _, tset in active_facets for t in tset)
                for flbl, ftoks in active_facets:
                    if any(concept_df_map.get(t, 0) > 0 for t in ftoks) and not self._facet_covered_in_blob(
                        flbl, ftoks, l2_cov_blob, q_idf=q_idf_sample
                    ):
                        uncovered_facets.append(flbl)
            elif confirmed_in_vault_concepts:
                for flbl, ftoks in active_facets:
                    if flbl in confirmed_in_vault_concepts and not self._facet_covered_in_blob(
                        flbl, ftoks, l2_cov_blob, q_idf=q_idf_sample
                    ):
                        uncovered_facets.append(flbl)

        missing_concepts, tier_b_concepts = self._classify_missing_concepts(
            plan,
            combined_text,
            index=index,
            vault_gap_only_en=True,
            top_l2_score=top_l2_sc,
            allow_vocab_lookup=acl_filter.allow_all,
            confirmed_in_vault=confirmed_in_vault_concepts,
        )
        boundary_notes = self._collect_boundary_notes(
            snap,
            formatted_l2,
            plan=plan,
            missing_concepts=missing_concepts,
            top_l2_score=top_l2_sc,
            allowed_l2=allowed_l2,
            uncovered_facets=uncovered_facets,
            in_vault_unpacked=tier_b_concepts,
            docs_by_src=docs_by_src,
            omit_query=omit_query,
        )
        if project_conflict_only and len(boundary_notes) < 6:
            req_labels = sorted(
                {*(f"{c}{l}" for c, l in explicit_proj["lines"]), *explicit_proj["codes"], *explicit_proj["named"]}
            )
            if req_labels:
                is_zh_note = any("\u4e00" <= ch <= "\u9fff" for ch in q)
                shown_req = "、".join(req_labels[:2])
                boundary_notes.append(
                    f"未在当前库中找到与「{shown_req}」直接匹配的文档；已对其他城市或项目的结果降权，请核对来源归属"
                    if is_zh_note
                    else f"No direct document match found for [{shown_req}]; results from other cities/projects were demoted"
                )

        memory_covered: list[str] = []
        if missing_concepts and federated_blocks:
            fed_blob = " ".join(
                f"{b.get('text') or ''} {b.get('why') or ''} {' '.join(b.get('triggers') or ())}".lower()
                for b in federated_blocks
            )
            memory_covered = [mc for mc in missing_concepts if str(mc).lower() in fed_blob]

        bridge_hints: list[str] = []
        if plan.route_mode == "complex" and plan.token_budget > 1800 and formatted_l2:
            raw_bridges = self._extract_bridge_entities(formatted_l2, plan, max_entities=3)
            cur_total = 0
            for bh in raw_bridges:
                clean_bh = bh.replace("\r", " ").replace("\n", " ").replace("\t", " ")
                clean_bh = clean_bh.replace("</wiki_context>", "").replace("[S", "").replace(">", "")
                clean_bh = self._scrub(re.sub(r"\s+", " ", clean_bh).strip())
                if not clean_bh:
                    continue
                add_cost = len(clean_bh) + (3 if bridge_hints else 0)
                if cur_total + add_cost > 100:
                    break
                bridge_hints.append(clean_bh)
                cur_total += add_cost

        raw_gen_at = str((getattr(snap, "summary", None) or {}).get("generated_at") or "")
        updated_at = to_shanghai_iso(raw_gen_at) if raw_gen_at else ""
        context_md = self._render_markdown(
            generation_id=snap.generation_id or "unknown",
            updated_at=updated_at,
            plan=plan,
            wiki_blocks=formatted_wiki,
            l2_blocks=formatted_l2,
            memory_blocks=memory_blocks,
            missing_concepts=missing_concepts,
            boundary_notes=boundary_notes,
            bridge_hints=bridge_hints,
            federated_blocks=federated_blocks,
            memory_covered=memory_covered,
        )

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        acl_filtered_count = len(acl_blocked_l2_sources) + len(acl_blocked_wiki_sources)
        out = {
            "vault": self.cfg.name,
            "generation_id": snap.generation_id,
            "route": plan.route_mode,
            "route_reason": plan.route_reason,
            "token_budget": plan.token_budget,
            "focus_terms": plan.focus_terms,
            "expanded_terms": plan.expanded_terms,
            "auto_synonyms": plan.auto_synonyms,
            "bridge_hints": bridge_hints,
            "missing_concepts": missing_concepts,
            "memory_covered_concepts": memory_covered,
            "boundary_notes": boundary_notes,
            "wiki_count": len(formatted_wiki),
            "primary_count": len(formatted_l2),
            "memory_count": (
                len(unique_pin_ids)
                if self.read_only_errata_only
                else len(memory_blocks) + len(pinned_errata_texts) + len(federated_blocks)
            ),
            "errata_pin_count": len(unique_pin_ids),
            "acl_filtered_count": acl_filtered_count,
            "elapsed_ms": elapsed_ms,
            "wiki_hits": formatted_wiki,
            "primary_hits": formatted_l2,
            "memory_hits": [] if self.read_only_errata_only else memory_blocks,
            "federated_memory_hits": [] if self.read_only_errata_only else federated_blocks,
            "context_markdown": context_md,
        }
        if self.read_only_errata_only:
            out["standalone_notes"] = []
            out["memory_covered_concepts"] = []
        if include_debug:
            out["plan_debug"] = {
                "route_mode": plan.route_mode,
                "route_reason": list(plan.route_reason),
                "token_budget": plan.token_budget,
                "char_budget": plan.char_budget,
                "weighted_tokens": {k: round(float(v), 3) for k, v in sorted(plan.weighted_tokens.items(), key=lambda kv: -kv[1])[:40]},
                "core_concepts": [[lbl, sorted(toks)] for lbl, toks in plan.core_concepts],
                "facets": [[lbl, sorted(toks)] for lbl, toks in plan.facets],
                "auto_synonyms": list(plan.auto_synonyms),
            }
            out["acl_shadow_blocked"] = acl_shadow_blocked
        return out

    # -- Pipeline Helpers --------------------------------------------------- #

    @staticmethod
    def _facet_covered_in_blob(
        lbl: str,
        f_toks: set[str],
        blob: str,
        q_idf: dict[str, float] | None = None,
    ) -> bool:
        low_lbl = lbl.lower().strip()
        if not low_lbl:
            return True
        if CJK_RUN_RE.search(lbl):
            return (low_lbl in blob) or any(t in blob for t in f_toks if len(t) >= 2)
        if re.fullmatch(r"[a-z0-9._\-/+ ]+", low_lbl) and " " in low_lbl:
            if re.search(rf"(?<![a-z0-9]){re.escape(low_lbl)}(?![a-z0-9])", blob):
                return True
        sig = sorted(t for t in f_toks if len(t) >= 2 and t not in EN_STOPWORDS and t not in _GENERIC_CORE_WORDS)
        if not sig:
            return True
        hits = [
            t
            for t in sig
            if (
                re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", blob)
                if re.fullmatch(r"[a-z0-9._\-/+]+", t)
                else (t in blob)
            )
        ]
        if len(sig) == 1:
            return len(hits) == 1
        if q_idf:
            top_sig = max(sig, key=lambda t: (q_idf.get(t, 0.0), len(t), t))
            return top_sig in hits and len(hits) >= max(2, math.ceil(len(sig) * 0.6))
        if len(sig) <= 3:
            return len(hits) == len(sig)
        return len(hits) >= max(2, len(sig) - 1)

    def _ensure_facet_candidates(
        self,
        *,
        index: BM25Index,
        plan: QueryPlan,
        wiki_candidates: list[dict],
        l2_candidates: list[dict],
        allowed_wiki: Callable[[dict], bool],
        allowed_l2: Callable[[str], bool],
        acl_filter: ACLFilter | None = None,
        facets: list[tuple[str, set[str]]] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        use_facets = facets if facets is not None else plan.facets
        top_l2_text = " ".join(
            f"{h.get('source', '')} {h.get('heading', '')} {h.get('text', '')[:800]}"
            for h in l2_candidates[:8]
        ).lower()
        top_wiki_text = " ".join(
            f"{w.get('source', '')} {w.get('title', '')} {w.get('heading', '')} {w.get('text', '')[:400]}"
            for w in wiki_candidates[:3]
        ).lower()
        q_idf_sample = (l2_candidates[0].get("_q_idf") if l2_candidates else None) or {}

        seen_l2 = {(h.get("source"), h.get("line_start"), h.get("page_num")) for h in l2_candidates}
        seen_w = {(w.get("source"), w.get("line_start")) for w in wiki_candidates}
        main_top_l2_sc = max((float(h.get("score") or 0.0) for h in l2_candidates), default=0.0)
        main_top_wiki_sc = max((float(w.get("score") or 0.0) for w in wiki_candidates), default=0.0)

        for lbl, f_toks in use_facets:
            sub_weights = {t: 1.5 for t in sorted(f_toks)}
            for k_tok, v_w in plan.core_weighted_tokens.items():
                if k_tok not in sub_weights:
                    sub_weights[k_tok] = v_w * 0.15
            sub_groups = [set(f_toks)]

            if not self._facet_covered_in_blob(lbl, f_toks, top_l2_text, q_idf=q_idf_sample):
                for sh in index.search_weighted(
                    sub_weights,
                    sub_groups,
                    k=4,
                    max_per_source=1,
                    acl_filter=acl_filter,
                    query_text=lbl,
                ):
                    key = (sh.get("source"), sh.get("line_start"), sh.get("page_num"))
                    if key not in seen_l2 and allowed_l2(sh.get("source") or ""):
                        if main_top_l2_sc > 0.0:
                            sh["score"] = round(min(float(sh.get("score") or 0.0), main_top_l2_sc * 0.55), 4)
                        sh["facet_rescued"] = lbl
                        l2_candidates.append(sh)
                        seen_l2.add(key)

            if not self._facet_covered_in_blob(lbl, f_toks, top_wiki_text, q_idf=q_idf_sample):
                for sw in index.search_wiki_weighted(sub_weights, sub_groups, k=1, max_per_source=1):
                    wkey = (sw.get("source"), sw.get("line_start"))
                    if wkey not in seen_w and allowed_wiki(sw):
                        if main_top_wiki_sc > 0.0:
                            sw["score"] = round(min(float(sw.get("score") or 0.0), main_top_wiki_sc * 0.65), 4)
                        sw["facet_rescued"] = lbl
                        wiki_candidates.append(sw)
                        seen_w.add(wkey)

        return wiki_candidates, l2_candidates

    def _collect_scoped_provenance(
        self, selected_wiki: list[dict], allowed_l2: Callable[[str], bool]
    ) -> list[str]:
        refs: list[str] = []
        seen: set[str] = set()

        def add_ref(r: str) -> None:
            clean = r.strip().rstrip(".,;，。；)）]")
            if self.cfg.is_source_ref(clean):
                norm = self.cfg.normalize_source_ref(clean)
                if norm not in seen and allowed_l2(norm):
                    seen.add(norm)
                    refs.append(norm)

        top_sc = max((float(w.get("score") or 0.0) for w in selected_wiki), default=0.0)
        for w in selected_wiki:
            sc = float(w.get("score") or 0.0)
            if sc < 3.0:
                continue
            for ih in self._inline_src_re.findall(w.get("text") or ""):
                add_ref(ih)
            if (sc >= 6.0 and sc >= top_sc * 0.65) or w.get("facet_rescued"):
                for s in (w.get("sources") or ())[:12]:
                    if isinstance(s, str):
                        add_ref(s)
        return refs

    def _merge_adjacent_candidates(
        self,
        candidates: list[dict],
        *,
        resolve_mirror_fn: Callable[[str, str], Path | None] | None,
    ) -> list[dict]:
        by_src: dict[str, list[dict]] = {}
        passthrough: list[dict] = []
        for h in candidates:
            if h.get("kind") == "section" and isinstance(h.get("line_start"), int) and isinstance(h.get("line_end"), int):
                by_src.setdefault(h["source"], []).append(dict(h))
            else:
                passthrough.append(dict(h))

        merged_all: list[dict] = list(passthrough)
        for src, chunks in by_src.items():
            chunks.sort(key=lambda x: (x["line_start"], x["line_end"]))
            cur = chunks[0]
            grouped: list[dict] = []
            for nxt in chunks[1:]:
                span = max(cur["line_end"], nxt["line_end"]) - min(cur["line_start"], nxt["line_start"])
                if nxt["line_start"] <= cur["line_end"] + self.ADJACENT_MERGE_GAP and span <= self.MAX_MERGED_SPAN_LINES:
                    new_s = min(cur["line_start"], nxt["line_start"])
                    new_e = max(cur["line_end"], nxt["line_end"])
                    best = cur if float(cur["score"]) >= float(nxt["score"]) else nxt
                    combined = self._read_merged_lines(src, new_s, new_e, resolve_mirror_fn)
                    if not combined:
                        combined = cur.get("text", "") + "\n\n" + nxt.get("text", "")
                    cur = {
                        **best,
                        "line_start": new_s,
                        "line_end": new_e,
                        "score": round(max(float(cur["score"]), float(nxt["score"])) * 1.04, 4),
                        "text": combined,
                        "table_header": cur.get("table_header") or nxt.get("table_header") or "",
                        "via_wiki": bool(cur.get("via_wiki") or nxt.get("via_wiki")),
                    }
                else:
                    grouped.append(cur)
                    cur = nxt
            grouped.append(cur)
            merged_all.extend(grouped)

        merged_all.sort(key=_hit_sort_key)
        return merged_all

    def _read_merged_lines(
        self,
        source: str,
        start: int,
        end: int,
        resolve_mirror_fn: Callable[[str, str], Path | None] | None,
    ) -> str:
        if resolve_mirror_fn is None or not self.cfg.is_source_ref(source) or end - start > 400:
            return ""
        rel = self.cfg.strip_source_prefix(source)
        mirror = resolve_mirror_fn(source, rel)
        if mirror is None or not mirror.is_file():
            return ""
        try:
            lines = mirror.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[max(0, start - 1): min(len(lines), end)])
        except OSError:
            return ""

    def _select_balanced_hits(
        self,
        candidates: list[dict],
        facets: list[tuple[str, set[str]]],
        *,
        max_k: int,
        max_per_source: int,
    ) -> list[dict]:
        if not candidates or max_k <= 0:
            return []
        picked: list[dict] = []
        per_src: dict[str, int] = {}
        reserve = 1 if len(facets) >= 2 and max_k >= 2 else 0
        init_cap = max(1, max_k - reserve)

        for c in candidates:
            src = c.get("source") or ""
            if per_src.get(src, 0) >= max_per_source:
                continue
            picked.append(c)
            per_src[src] = per_src.get(src, 0) + 1
            if len(picked) >= init_cap:
                break

        if len(facets) >= 2 and len(picked) < max_k:
            cov_blob = " ".join(
                f"{p.get('source', '')} {p.get('title', '')} {p.get('heading', '')} {p.get('text', '')[:600]}"
                for p in picked
            ).lower()
            for lbl, f_toks in facets:
                if len(picked) >= max_k:
                    break
                if lbl.lower() in cov_blob or any(t in cov_blob for t in f_toks if len(t) >= 2):
                    continue
                for c in candidates:
                    if c in picked:
                        continue
                    src = c.get("source") or ""
                    if per_src.get(src, 0) >= max_per_source + 1:
                        continue
                    c_blob = f"{c.get('source', '')} {c.get('title', '')} {c.get('heading', '')} {c.get('text', '')[:600]}".lower()
                    if lbl.lower() in c_blob or any(t in c_blob for t in f_toks):
                        picked.append(c)
                        per_src[src] = per_src.get(src, 0) + 1
                        cov_blob += " " + c_blob
                        break

        for c in candidates:
            if len(picked) >= max_k:
                break
            if c in picked:
                continue
            src = c.get("source") or ""
            if per_src.get(src, 0) >= max_per_source:
                continue
            picked.append(c)
            per_src[src] = per_src.get(src, 0) + 1
        return picked

    @staticmethod
    def _estimate_overhead_reserve(
        *,
        selected_wiki: list[dict],
        selected_l2: list[dict],
        dup_map: dict[str, list[str]],
        assets_map: dict[str, list[dict]],
        doc_meta_map: dict[str, dict],
        token_budget: int,
        allowed_l2: Callable[[str], bool] | None = None,
        has_bridge_hints: bool = False,
    ) -> int:
        """Estimate total framing & blockquote metadata overhead without starving short-doc packs."""
        reserve = 220 + len(selected_wiki) * 110 + (110 if has_bridge_hints else 0)
        for h in selected_l2:
            src = h.get("source") or ""
            txt_len = len(h.get("text") or "")
            blk_over = 75  # ### [S#] heading + locator line
            dups = [
                d for d in (*(dup_map.get(src) or ()), *(h.get("_folded_sources") or ()))
                if d and d != src and (allowed_l2 is None or allowed_l2(d))
            ]
            if dups:
                blk_over += 65
            if assets_map.get(src):
                blk_over += 75
            if txt_len > 480:
                blk_over += 60  # likely read_more
                if token_budget > 1500:
                    blk_over += 70  # likely other_matches
            dm = doc_meta_map.get(src) if token_budget > 1500 else None
            if dm and (txt_len > 480 or (isinstance(h.get("line_start"), int) and h["line_start"] > int(dm.get("meta_line_end") or 0))):
                blk_over += 115
            reserve += blk_over
        return reserve

    @staticmethod
    def _fold_into_picked(
        cand: dict,
        picked: list[dict],
        picked_sets: list[set[str]],
        *,
        cand_toks: set[str] | None = None,
        cand_nums: set[str] | None = None,
        picked_nums: list[set[str]] | None = None,
        per_src: dict[str, int] | None = None,
        docs_by_src: dict[str, dict] | None = None,
        assets_map: dict[str, list[dict]] | None = None,
    ) -> bool:
        """Fold exact-hash or lossless near-duplicate hits; protect conflicting numbers & promote strict supersets."""
        cand_text = cand.get("text") or ""
        cand_src = cand.get("source") or ""
        if not cand_text or not picked:
            return False
        ctoks = cand_toks if cand_toks is not None else set(tokenize(cand_text[:1200]))
        if len(ctoks) < 10:
            return False
        cnums = cand_nums if cand_nums is not None else extract_numeric_tokens(cand_text[:2000])
        c_hash = str(((docs_by_src or {}).get(cand_src) or {}).get("source_hash") or "")

        for idx, (p, pset) in enumerate(zip(picked, picked_sets)):
            p_src = p.get("source") or ""
            if p_src == cand_src or not pset:
                continue

            # Exact binary twin by verified source_hash folds unconditionally
            p_hash = str(((docs_by_src or {}).get(p_src) or {}).get("source_hash") or "")
            if len(c_hash) >= 16 and c_hash == p_hash:
                folded = p.setdefault("_folded_sources", [])
                if cand_src and cand_src not in folded:
                    folded.append(cand_src)
                return True

            overlap = len(ctoks & pset) / min(len(ctoks), len(pset))
            if overlap < 0.88:
                continue

            p_text = p.get("text") or ""
            pnums = (
                picked_nums[idx]
                if (picked_nums is not None and idx < len(picked_nums))
                else extract_numeric_tokens(p_text[:2000])
            )
            rel = classify_numeric_relation(pnums, cnums)
            if rel == "conflict":
                continue

            c_has_assets = bool((assets_map or {}).get(cand_src))
            p_has_assets = bool((assets_map or {}).get(p_src))
            c_doc_chars = int(((docs_by_src or {}).get(cand_src) or {}).get("chars") or 0)
            p_doc_chars = int(((docs_by_src or {}).get(p_src) or {}).get("chars") or 0)
            promote_cand = (
                rel == "b_superset"
                or (
                    rel == "equal"
                    and (
                        (c_has_assets and not p_has_assets)
                        or len(cand_text) > int(len(p_text) * 1.05)
                        or (c_doc_chars > 0 and c_doc_chars > int(p_doc_chars * 1.05))
                    )
                )
            )
            if promote_cand:
                promoted = dict(cand)
                promoted["score"] = max(float(cand.get("score") or 0.0), float(p.get("score") or 0.0))
                if p.get("via_wiki"):
                    promoted["via_wiki"] = True
                prev_folded = [fs for fs in (p.get("_folded_sources") or ()) if fs and fs != cand_src]
                if p_src and p_src not in prev_folded:
                    prev_folded.append(p_src)
                promoted["_folded_sources"] = prev_folded
                picked[idx] = promoted
                picked_sets[idx] = ctoks
                if picked_nums is not None and idx < len(picked_nums):
                    picked_nums[idx] = cnums
                if per_src is not None:
                    per_src[p_src] = max(0, per_src.get(p_src, 0) - 1)
                    per_src[cand_src] = per_src.get(cand_src, 0) + 1
                return True

            folded = p.setdefault("_folded_sources", [])
            if cand_src and cand_src not in folded:
                folded.append(cand_src)
            return True
        return False

    def _select_l2_with_elastic_cap(
        self,
        candidates: list[dict],
        facets: list[tuple[str, set[str]]],
        *,
        max_k: int,
        route_mode: str = "fact",
        q_idf: dict[str, float] | None = None,
        avail_after_wiki: int = 0,
        docs_by_src: dict[str, dict] | None = None,
        assets_map: dict[str, list[dict]] | None = None,
        n_vault_sources: int = 0,
        core_toks: set[str] | None = None,
    ) -> tuple[list[dict], int]:
        if not candidates or max_k <= 0:
            return [], max_k

        # Short-doc detection on unique candidate sources
        seen_uniq_srcs: set[str] = set()
        uniq_lens: list[int] = []
        for cand in candidates:
            s = cand.get("source") or ""
            if s and s not in seen_uniq_srcs:
                seen_uniq_srcs.add(s)
                uniq_lens.append(len((cand.get("text") or "").strip()))
                if len(uniq_lens) >= 12:
                    break
        short_doc_mode = len(uniq_lens) >= 2 and median(uniq_lens) <= 900
        small_corpus_fits = bool(
            short_doc_mode
            and 0 < n_vault_sources <= 20
            and sum(uniq_lens) <= max(avail_after_wiki, 1200)
        )

        eff_max_k = max_k
        if short_doc_mode and avail_after_wiki > 0:
            eff_max_k = min(12, max(max_k, avail_after_wiki // 250))
            while eff_max_k > max_k and (avail_after_wiki - eff_max_k * 90) < eff_max_k * 160:
                eff_max_k -= 1
        elif eff_max_k > 6 and avail_after_wiki > 0:
            while eff_max_k > 6 and (avail_after_wiki - eff_max_k * 90) < eff_max_k * 250:
                eff_max_k -= 1

        top_cand = candidates[0]
        top_src = top_cand.get("source") or ""
        top_sc = float(top_cand.get("score") or 0.0)
        min_ratio = 0.15 if route_mode == "complex" else 0.25

        # Single-subject fact guard: bypassed in short-doc mode so independent sibling evidence survives
        dist_subj_toks: set[str] = set()
        if not short_doc_mode and route_mode == "fact" and len(facets) == 1 and top_sc >= 20.0:
            f_toks = facets[0][1]
            idf_map = q_idf or {}
            f_idfs = [idf_map[t] for t in f_toks if t in idf_map]
            if f_idfs:
                floor_f = max(f_idfs) * 0.72
                dist_subj_toks = {t for t in f_toks if idf_map.get(t, 0.0) >= floor_f} or set(f_toks)
            else:
                dist_subj_toks = set(f_toks)
            top_blob = f"{top_src} {top_cand.get('heading', '')} {top_cand.get('text', '')[:1200]}".lower()
            if not any(t in top_blob for t in dist_subj_toks):
                dist_subj_toks = set()

        def _eligible_secondary(c: dict) -> bool:
            if c is top_cand:
                return True
            sc = float(c.get("score") or 0.0)
            eff_min_ratio = min_ratio
            if small_corpus_fits:
                eff_min_ratio = 0.02
            elif short_doc_mode and core_toks and (set(c.get("matched") or ()) & core_toks):
                eff_min_ratio = 0.10
            if top_sc > 0 and sc < top_sc * eff_min_ratio and not c.get("facet_rescued"):
                return False
            c_src = c.get("source") or ""
            if dist_subj_toks and c_src != top_src:
                c_blob = f"{c_src} {c.get('heading', '')} {c.get('text', '')[:1200]}".lower()
                if not any(t in c_blob for t in dist_subj_toks):
                    return False
                if sc < top_sc * 0.60:
                    return False
            return True

        filtered = [c for c in candidates if _eligible_secondary(c)] or [top_cand]
        other_best = max(
            (float(c.get("score") or 0.0) for c in filtered if c.get("source") != top_src),
            default=0.0,
        )
        cand_tok_cache: dict[int, set[str]] = {}
        cand_num_cache: dict[int, set[str]] = {}

        def _cand_toks(c: dict) -> set[str]:
            cid = id(c)
            toks = cand_tok_cache.get(cid)
            if toks is None:
                toks = set(tokenize((c.get("text") or "")[:1200]))
                cand_tok_cache[cid] = toks
            return toks

        def _cand_nums(c: dict) -> set[str]:
            cid = id(c)
            nums = cand_num_cache.get(cid)
            if nums is None:
                nums = extract_numeric_tokens((c.get("text") or "")[:2000])
                cand_num_cache[cid] = nums
            return nums

        picked: list[dict] = []
        picked_sets: list[set[str]] = []
        picked_nums: list[set[str]] = []
        per_src: dict[str, int] = {}
        is_multi_facet_complex = route_mode == "complex" and len(facets) >= 2 and eff_max_k >= 4
        if is_multi_facet_complex and eff_max_k >= 7:
            reserve = min(len(facets) - 1, 3)
        elif is_multi_facet_complex:
            reserve = min(len(facets) - 1, 2)
        else:
            reserve = 1 if len(facets) >= 2 and eff_max_k >= 3 else 0
        main_cap = max(1, eff_max_k - reserve)

        def _try_fold(c: dict, ctoks: set[str]) -> bool:
            return self._fold_into_picked(
                c,
                picked,
                picked_sets,
                cand_toks=ctoks,
                cand_nums=_cand_nums(c),
                picked_nums=picked_nums,
                per_src=per_src,
                docs_by_src=docs_by_src,
                assets_map=assets_map,
            )

        for c in filtered:
            src = c.get("source") or ""
            cnt = per_src.get(src, 0)
            if is_multi_facet_complex:
                limit = 2 if (src == top_src and float(c.get("score") or 0.0) >= other_best * 1.8) else 1
            elif src == top_src:
                limit = 4 if float(c.get("score") or 0.0) >= other_best * 1.4 else 3
            else:
                limit = 1 if dist_subj_toks else 3
            ctoks = _cand_toks(c)
            if cnt >= limit or _try_fold(c, ctoks):
                continue
            picked.append(c)
            picked_sets.append(ctoks)
            picked_nums.append(_cand_nums(c))
            per_src[src] = cnt + 1
            if len(picked) >= main_cap:
                break

        if len(facets) >= 2 and len(picked) < eff_max_k:
            cov_blob = " ".join(
                f"{p.get('source', '')} {p.get('heading', '')} {p.get('text', '')[:1200]}"
                for p in picked
            ).lower()
            for lbl, f_toks in facets:
                if len(picked) >= eff_max_k:
                    break
                if self._facet_covered_in_blob(lbl, f_toks, cov_blob, q_idf=q_idf):
                    continue
                chosen = None
                chosen_blob = ""
                for require_unseen in (True, False):
                    for c in filtered:
                        if c in picked:
                            continue
                        src = c.get("source") or ""
                        if require_unseen and per_src.get(src, 0) > 0:
                            continue
                        if not require_unseen and per_src.get(src, 0) >= 2:
                            continue
                        ctoks = _cand_toks(c)
                        if _try_fold(c, ctoks):
                            continue
                        c_blob = f"{c.get('source', '')} {c.get('heading', '')} {c.get('text', '')[:800]}".lower()
                        if self._facet_covered_in_blob(lbl, f_toks, c_blob, q_idf=q_idf):
                            chosen = c
                            chosen_blob = c_blob
                            break
                    if chosen is not None:
                        break
                if chosen is not None:
                    picked.append(chosen)
                    picked_sets.append(_cand_toks(chosen))
                    picked_nums.append(_cand_nums(chosen))
                    src = chosen.get("source") or ""
                    per_src[src] = per_src.get(src, 0) + 1
                    cov_blob += " " + chosen_blob

        pass_limits = (
            (1, 2) if is_multi_facet_complex else (None,)
        )
        for pass_cap in pass_limits:
            if len(picked) >= eff_max_k:
                break
            for c in filtered:
                if len(picked) >= eff_max_k:
                    break
                if c in picked:
                    continue
                src = c.get("source") or ""
                sec_limit = (
                    pass_cap
                    if pass_cap is not None
                    else (1 if (dist_subj_toks and src != top_src) else 3)
                )
                ctoks = _cand_toks(c)
                if per_src.get(src, 0) >= sec_limit or _try_fold(c, ctoks):
                    continue
                picked.append(c)
                picked_sets.append(ctoks)
                picked_nums.append(_cand_nums(c))
                per_src[src] = per_src.get(src, 0) + 1

        return picked, eff_max_k

    @staticmethod
    def _extract_bridge_entities(
        blocks: list[dict],
        plan: QueryPlan,
        *,
        max_entities: int = 3,
    ) -> list[str]:
        """Extract up to `max_entities` distinctive bridge entities/links not already in the query."""
        if not blocks or max_entities <= 0:
            return []
        q_low = plan.question.lower()
        q_toks = set(plan.weighted_tokens)
        bad_words = {
            "document", "section", "published", "source", "page", "chapter", "table",
            "figure", "appendix", "copyright", "terms", "privacy", "read more", "doc header",
        }
        seen_low: set[str] = set()
        out: list[str] = []

        def _consider(raw_ent: str) -> None:
            if len(out) >= max_entities:
                return
            ent = re.sub(r"\s+", " ", raw_ent).strip(" \t\r\n.,;:!?\"'()[]")
            if len(ent) < 3 or len(ent) > 32:
                return
            if any(ch in ent for ch in ("\r", "\n", ">")) or "[S" in ent or "</wiki_context>" in ent:
                return
            low = ent.lower()
            if low in seen_low or low in q_low or low in bad_words:
                return
            if any(bw in low for bw in ("terms of use", "privacy policy", "copyright", "read more")):
                return
            etoks = [t for t in tokenize(ent) if t not in EN_STOPWORDS and t not in _GENERIC_CORE_WORDS]
            if not etoks or all(t in q_toks for t in etoks):
                return
            seen_low.add(low)
            out.append(ent)

        texts = [
            f"{blk.get('heading', '')}\n{(blk.get('content') or blk.get('text') or '')[:1200]}"
            for blk in blocks[:8]
        ]
        # Pass 1: explicit [[WikiLinks]] across scanned blocks
        for txt in texts:
            for m in re.finditer(r"\[\[([^\]|\n]+)(?:\|[^\]]*)?\]\]", txt):
                _consider(m.group(1))
        # Pass 2: structured standards & alphanumeric tech codes
        for txt in texts:
            for m in _STRUCTURED_STD_RE.finditer(txt):
                _consider(m.group(0))
            for m in re.finditer(r"\b[A-Z]{2,6}[-_][A-Z0-9]{2,8}\b", txt):
                _consider(m.group(0))
        # Pass 3: proper-noun phrases & bracketed CJK terms from top blocks
        for txt in texts[:3]:
            for m in _EN_PROPER_PHRASE_RE.finditer(txt):
                phrase = m.group(0).strip()
                first_w = phrase.split()[0].lower()
                if first_w in _EN_PHRASE_LEAD_STOP:
                    continue
                _consider(phrase)
            for m in re.finditer(r"[「『《【]([^」』》】\n]{2,24})[」』》】]", txt):
                _consider(m.group(1))
            if len(out) >= max_entities:
                break
        return out[:max_entities]

    @staticmethod
    def _prepare_virtual_lines(raw_lines: list[str]) -> tuple[list[str], list[int], str]:
        """Split single-line HTML table rows into virtual sub-lines preserving 0-based original offsets."""
        lines: list[str] = []
        line_offsets: list[int] = []
        html_tbl_hdr = ""
        for orig_idx, raw_ln in enumerate(raw_lines):
            if len(raw_ln) > 300 and "</tr>" in raw_ln.lower() and "<tr" in raw_ln.lower():
                parts = [p for p in re.split(r"(?i)(?<=</tr>)\s*(?=<tr\b)", raw_ln) if p]
                if len(parts) >= 2:
                    if not html_tbl_hdr and len(parts[0]) <= 320:
                        html_tbl_hdr = parts[0]
                    for pt in parts:
                        lines.append(pt)
                        line_offsets.append(orig_idx)
                    continue
            lines.append(raw_ln)
            line_offsets.append(orig_idx)
        return lines, line_offsets, html_tbl_hdr

    @staticmethod
    def _build_window_tok_vals(
        plan: QueryPlan,
        q_idf: dict[str, float] | None,
        hdr_low: str,
    ) -> dict[str, float]:
        tok_val: dict[str, float] = {}
        for tok, qw in plan.weighted_tokens.items():
            if len(tok) == 1 and tok.isascii() and not tok.isdigit():
                continue
            idf = (q_idf or {}).get(tok, 1.0)
            base_v = qw * (max(0.25, idf) ** 1.35) if q_idf else (qw * max(0.25, idf))
            if re.search(r"\d", tok):
                base_v *= 1.25
            if hdr_low and tok in hdr_low:
                base_v *= 0.08
            tok_val[tok] = base_v
        return tok_val

    @staticmethod
    def _score_document_lines(lines: list[str], tok_val: dict[str, float]) -> tuple[list[set[str]], list[int]]:
        line_tok_sets: list[set[str]] = []
        line_lens: list[int] = []
        alnum_toks = [t for t in tok_val if t.isascii() and t.isalnum()]
        other_toks = [t for t in tok_val if not (t.isascii() and t.isalnum())]
        tok_keys = set(tok_val)
        for ln in lines:
            low_ln = ln.lower()
            matched_t: set[str] = set()
            if alnum_toks:
                words = set(re.findall(r"[a-z0-9]+", low_ln))
                for t in alnum_toks:
                    if t in words:
                        matched_t.add(t)
            for t in other_toks:
                if t in low_ln:
                    matched_t.add(t)
            if not matched_t:
                matched_t = set(tokenize(low_ln)) & tok_keys
            line_tok_sets.append(matched_t)
            line_lens.append(len(ln) + 1)
        return line_tok_sets, line_lens

    def _window_block_safely(
        self,
        text: str,
        *,
        plan: QueryPlan,
        q_idf: dict[str, float] | None,
        table_header: str,
        max_chars: int,
        base_line_start: int | None,
        downweight_toks: set[str] | None = None,
    ) -> tuple[str, int | None, int | None, bool]:
        if not text:
            return "", base_line_start, base_line_start, False
        if len(text) <= max_chars:
            out = self._scrub(text)
            end_l = (base_line_start + text.count("\n")) if base_line_start is not None else None
            return out, base_line_start, end_l, False

        raw_lines = text.splitlines()
        if not raw_lines:
            return "", base_line_start, base_line_start, False

        lines, line_offsets, html_tbl_hdr = ContextPackEngine._prepare_virtual_lines(raw_lines)
        hdr = (table_header or "").strip() or html_tbl_hdr
        hdr_low = hdr.lower()
        hdr_cost = (len(hdr) + 2) if hdr else 0
        body_budget = max(min(220, max_chars), max_chars - hdr_cost)

        tok_val = ContextPackEngine._build_window_tok_vals(plan, q_idf, hdr_low)
        if downweight_toks:
            for dt in downweight_toks:
                if dt in tok_val:
                    tok_val[dt] *= 0.20
        line_tok_sets, line_lens = ContextPackEngine._score_document_lines(lines, tok_val)

        best_l, best_r = 0, 0
        best_unique_sc = -1.0
        best_total_hits = -1
        cur_chars = 0
        active_counts: dict[str, int] = {}
        unique_sc = 0.0
        total_hits = 0
        left = 0

        for right in range(len(lines)):
            cur_chars += line_lens[right]
            for tok in line_tok_sets[right]:
                prev = active_counts.get(tok, 0)
                if prev == 0:
                    unique_sc += tok_val[tok]
                active_counts[tok] = prev + 1
                total_hits += 1
            while left < right and cur_chars > body_budget:
                cur_chars -= line_lens[left]
                for tok in line_tok_sets[left]:
                    active_counts[tok] -= 1
                    total_hits -= 1
                    if active_counts[tok] == 0:
                        unique_sc -= tok_val[tok]
                left += 1
            if (unique_sc > best_unique_sc + 1e-9) or (
                abs(unique_sc - best_unique_sc) <= 1e-9 and total_hits > best_total_hits
            ):
                best_unique_sc = unique_sc
                best_total_hits = total_hits
                best_l, best_r = left, right

        used_chars = sum(line_lens[best_l: best_r + 1])
        if _track2_windowing_enabled():
            # Trim zero-match edge lines so unmatched filler doesn't starve score-aware expansion
            if any(line_tok_sets[idx] for idx in range(best_l, best_r + 1)):
                while best_l < best_r and not line_tok_sets[best_l]:
                    used_chars -= line_lens[best_l]
                    best_l += 1
                while best_r > best_l and not line_tok_sets[best_r]:
                    used_chars -= line_lens[best_r]
                    best_r -= 1

            shown_toks: set[str] = set()
            for idx in range(best_l, best_r + 1):
                shown_toks.update(line_tok_sets[idx])

            def _edge_gain(idx: int) -> float:
                tset = line_tok_sets[idx]
                if not tset:
                    return 0.0
                return sum(tok_val[t] for t in tset if t not in shown_toks) + 0.15 * sum(tok_val[t] for t in tset)

            pad_right = True
            while True:
                can_l = best_l > 0 and used_chars + line_lens[best_l - 1] <= body_budget
                can_r = best_r + 1 < len(lines) and used_chars + line_lens[best_r + 1] <= body_budget
                if not can_l and not can_r:
                    break
                if can_l and not can_r:
                    pick_right = False
                elif can_r and not can_l:
                    pick_right = True
                else:
                    gain_l = _edge_gain(best_l - 1)
                    gain_r = _edge_gain(best_r + 1)
                    if abs(gain_l - gain_r) > 1e-9:
                        pick_right = gain_r > gain_l
                    else:
                        pick_right = pad_right
                        pad_right = not pad_right
                if pick_right:
                    best_r += 1
                    used_chars += line_lens[best_r]
                    shown_toks.update(line_tok_sets[best_r])
                else:
                    best_l -= 1
                    used_chars += line_lens[best_l]
                    shown_toks.update(line_tok_sets[best_l])
        else:
            # Expand window within `body_budget` if the winning span is very short
            while best_r + 1 < len(lines) and used_chars + line_lens[best_r + 1] <= body_budget:
                best_r += 1
                used_chars += line_lens[best_r]
            while best_l > 0 and used_chars + line_lens[best_l - 1] <= body_budget:
                best_l -= 1
                used_chars += line_lens[best_l]

        selected_slice = "\n".join(lines[best_l: best_r + 1])
        if len(selected_slice) > body_budget + 200:
            if _track2_windowing_enabled():
                selected_slice = self._slice_long_block_sentence_aware(
                    selected_slice, tok_val=tok_val, body_budget=body_budget
                )
            else:
                low_s = selected_slice.lower()
                top_toks = sorted(tok_val, key=lambda t: (-tok_val[t], t))
                pos = next((low_s.find(t) for t in top_toks if low_s.find(t) >= 0), 0)
                s_idx = max(0, min(pos - body_budget // 3, len(selected_slice) - body_budget))
                selected_slice = selected_slice[s_idx: s_idx + body_budget]

        is_full_span = (best_l == 0 and best_r == len(lines) - 1 and len(selected_slice) >= len(text) - 2)
        prefix = f"{hdr}\n" if (hdr and best_l > 0 and not selected_slice.lstrip().startswith(hdr[:40])) else ""
        out_text = self._scrub(prefix + selected_slice)
        shown_s = (base_line_start + line_offsets[best_l]) if base_line_start is not None else None
        shown_e = (base_line_start + line_offsets[best_r]) if base_line_start is not None else None
        return out_text, shown_s, shown_e, (not is_full_span)

    @staticmethod
    def _slice_long_block_sentence_aware(
        text: str,
        *,
        tok_val: dict[str, float],
        body_budget: int,
    ) -> str:
        """Select highest-value contiguous sentence run inside an over-long line/paragraph."""
        if len(text) <= body_budget or body_budget <= 0:
            return text[:max(0, body_budget)]
        sent_spans = [
            (m.start(), m.end())
            for m in re.finditer(r"[^.!?。！？\n]+(?:[.!?。！？]+(?:\s+|$)|$)", text)
            if m.end() > m.start()
        ]
        if len(sent_spans) >= 2 and tok_val:
            sent_texts = [text[s:e] for s, e in sent_spans]
            sent_tok_sets, _ = ContextPackEngine._score_document_lines(sent_texts, tok_val)
            best_si, best_sj = 0, 0
            best_u = -1.0
            best_h = -1
            active: dict[str, int] = {}
            u_sc = 0.0
            h_cnt = 0
            sl = 0
            for sr in range(len(sent_spans)):
                for tok in sent_tok_sets[sr]:
                    prev = active.get(tok, 0)
                    if prev == 0:
                        u_sc += tok_val[tok]
                    active[tok] = prev + 1
                    h_cnt += 1
                while sl < sr and (sent_spans[sr][1] - sent_spans[sl][0]) > body_budget:
                    for tok in sent_tok_sets[sl]:
                        active[tok] -= 1
                        h_cnt -= 1
                        if active[tok] == 0:
                            u_sc -= tok_val[tok]
                    sl += 1
                if (sent_spans[sr][1] - sent_spans[sl][0]) <= body_budget and (
                    u_sc > best_u + 1e-9 or (abs(u_sc - best_u) <= 1e-9 and h_cnt > best_h)
                ):
                    best_u = u_sc
                    best_h = h_cnt
                    best_si, best_sj = sl, sr
            if best_u > 0.0:
                while best_sj + 1 < len(sent_spans) and (sent_spans[best_sj + 1][1] - sent_spans[best_si][0]) <= body_budget:
                    best_sj += 1
                while best_si > 0 and (sent_spans[best_sj][1] - sent_spans[best_si - 1][0]) <= body_budget:
                    best_si -= 1
                cand = text[sent_spans[best_si][0]: sent_spans[best_sj][1]].strip()
                if cand and len(cand) <= body_budget:
                    return cand

        # Single massive sentence fallback: center window around densest cluster of matched tokens
        low_s = text.lower()
        hits: list[tuple[int, str]] = []
        for tok in sorted(tok_val, key=lambda t: (-tok_val[t], t)):
            if tok.isascii() and tok.isalnum():
                for m in re.finditer(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low_s):
                    hits.append((m.start(), tok))
            else:
                p = low_s.find(tok)
                if p >= 0:
                    hits.append((p, tok))
        if hits:
            hits.sort()
            best_pos = hits[0][0]
            best_win_sc = -1.0
            win_counts: dict[str, int] = {}
            win_u = 0.0
            hl = 0
            for hr in range(len(hits)):
                htok = hits[hr][1]
                if win_counts.get(htok, 0) == 0:
                    win_u += tok_val[htok]
                win_counts[htok] = win_counts.get(htok, 0) + 1
                while hl < hr and (hits[hr][0] - hits[hl][0]) > int(body_budget * 0.85):
                    ltok = hits[hl][1]
                    win_counts[ltok] -= 1
                    if win_counts[ltok] == 0:
                        win_u -= tok_val[ltok]
                    hl += 1
                if win_u > best_win_sc + 1e-9:
                    best_win_sc = win_u
                    best_pos = (hits[hl][0] + hits[hr][0]) // 2
            s_idx = max(0, min(best_pos - body_budget // 2, len(text) - body_budget))
            return text[s_idx: s_idx + body_budget]
        return text[:body_budget]

    def _find_other_matches_ranked(
        self,
        text: str,
        *,
        plan: QueryPlan,
        q_idf: dict[str, float] | None,
        table_header: str,
        base_line_start: int | None,
        shown_start: int | None,
        shown_end: int | None,
        tot_lines: int | None,
        max_matches: int = 3,
    ) -> list[tuple[float, dict]]:
        """Locate up to ``max_matches`` scored non-overlapping residual spans outside ``[shown_start..shown_end]``."""
        if not text or base_line_start is None or shown_start is None or shown_end is None:
            return []
        raw_lines = text.splitlines()
        if len(raw_lines) < 6:
            return []

        lines, line_offsets, html_tbl_hdr = self._prepare_virtual_lines(raw_lines)
        hdr = (table_header or "").strip() or html_tbl_hdr
        tok_val = self._build_window_tok_vals(plan, q_idf, hdr.lower())
        if not tok_val:
            return []
        line_tok_sets, line_lens = self._score_document_lines(lines, tok_val)

        # Residual downweighting: tokens already displayed in the primary window get 0.20x weight
        covered_in_shown: set[str] = set()
        for off, tset in zip(line_offsets, line_tok_sets):
            abs_ln = base_line_start + off
            if shown_start <= abs_ln <= shown_end:
                covered_in_shown.update(tset)
        res_tok_val = {
            t: (w * 0.20 if t in covered_in_shown else w)
            for t, w in tok_val.items()
        }

        disjoint_indices = [
            idx
            for idx, off in enumerate(line_offsets)
            if (base_line_start + off) < shown_start or (base_line_start + off) > shown_end
        ]
        if len(disjoint_indices) < 2:
            return []

        span_char_cap = 420
        span_line_cap = 10
        candidates: list[tuple[float, int, int, set[str]]] = []
        i = 0
        while i < len(lines):
            abs_i = base_line_start + line_offsets[i]
            if shown_start <= abs_i <= shown_end or not line_tok_sets[i]:
                i += 1
                continue
            cur_c = 0
            unique_t: set[str] = set()
            r = i
            while r < len(lines) and (r - i) < span_line_cap:
                abs_r = base_line_start + line_offsets[r]
                if shown_start <= abs_r <= shown_end:
                    break
                if r > i and cur_c + line_lens[r] > span_char_cap:
                    break
                cur_c += line_lens[r]
                unique_t.update(line_tok_sets[r])
                r += 1
            end_idx = r - 1
            if unique_t and end_idx >= i:
                sc = sum(res_tok_val.get(t, 0.0) for t in unique_t)
                candidates.append((sc, i, end_idx, unique_t))
            i = max(i + 1, end_idx + 1)

        if not candidates:
            return []
        candidates.sort(key=lambda item: (-item[0], item[1]))
        floor_sc = max(0.8, candidates[0][0] * 0.25)

        picked_ranges: list[tuple[int, int]] = []
        scored_out: list[tuple[float, dict]] = []
        for sc, l_idx, r_idx, utoks in candidates:
            if sc < floor_sc:
                break
            m_s = base_line_start + line_offsets[l_idx]
            m_e = base_line_start + line_offsets[r_idx]
            if tot_lines is not None and m_e > tot_lines:
                m_e = tot_lines
            if m_e < m_s:
                continue
            if any(not (m_e < ps or m_s > pe) for ps, pe in picked_ranges):
                continue
            picked_ranges.append((m_s, m_e))
            ranked_toks = sorted(utoks, key=lambda t: (-res_tok_val.get(t, 0.0), t))[:5]
            raw_snip = " ".join(ln.strip() for ln in lines[l_idx : r_idx + 1] if ln.strip())
            clean_snip = self._scrub(raw_snip)[:180]
            scored_out.append((
                sc,
                {
                    "start": m_s,
                    "end": m_e,
                    "matched": ranked_toks,
                    "snippet": clean_snip,
                },
            ))
            if len(scored_out) >= max_matches:
                break
        scored_out.sort(key=lambda item: item[1]["start"])
        return scored_out

    def _find_other_matches(
        self,
        text: str,
        *,
        plan: QueryPlan,
        q_idf: dict[str, float] | None,
        table_header: str,
        base_line_start: int | None,
        shown_start: int | None,
        shown_end: int | None,
        tot_lines: int | None,
        max_matches: int = 3,
    ) -> list[dict]:
        """Locate up to ``max_matches`` non-overlapping residual spans outside ``[shown_start..shown_end]``."""
        return [
            item
            for _, item in self._find_other_matches_ranked(
                text,
                plan=plan,
                q_idf=q_idf,
                table_header=table_header,
                base_line_start=base_line_start,
                shown_start=shown_start,
                shown_end=shown_end,
                tot_lines=tot_lines,
                max_matches=max_matches,
            )
        ]

    def _expand_heading_only_wiki_hit(self, w: dict, *, max_chars: int) -> tuple[str, int | None, int | None]:
        """P-09: When a Wiki hit contains only an H1/title line, append its opening `## 概览` / body lines."""
        raw_text = w.get("text") or ""
        ls = w.get("line_start")
        le = w.get("line_end")
        non_heading = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if non_heading or not isinstance(ls, int):
            return raw_text, ls, le
        src = str(w.get("source") or "")
        parts = PurePosixPath(src).parts
        if len(parts) < 2:
            return raw_text, ls, le
        try:
            wiki_root_res = self.cfg.wiki_root.resolve()
            wfile = (wiki_root_res / PurePosixPath(*parts[1:])).resolve()
            if wiki_root_res not in wfile.parents or not wfile.is_file():
                return raw_text, ls, le
            all_lines = wfile.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return raw_text, ls, le

        start_idx = max(0, ls - 1)
        picked_lines: list[str] = []
        total_c = 0
        seen_subheadings = 0
        new_end = ls
        for idx in range(start_idx, min(len(all_lines), start_idx + 28)):
            ln = all_lines[idx]
            stripped = ln.strip()
            if idx > start_idx and re.match(r"^##\s+", stripped):
                seen_subheadings += 1
                if seen_subheadings >= 2 or (seen_subheadings == 1 and any(x.strip() and not x.strip().startswith("#") for x in picked_lines)):
                    break
            next_c = total_c + len(ln) + 1
            if picked_lines and next_c > min(680, max(360, max_chars)):
                break
            picked_lines.append(ln)
            total_c = next_c
            new_end = idx + 1
        while picked_lines and not picked_lines[-1].strip():
            picked_lines.pop()
            new_end -= 1
        if len(picked_lines) <= len(raw_text.splitlines()):
            return raw_text, ls, le
        return "\n".join(picked_lines), ls, max(ls, new_end)

    def _format_wiki_blocks(self, wiki_hits: list[dict], plan: QueryPlan, total_budget: int) -> list[dict]:
        if not wiki_hits or total_budget <= 0:
            return []
        per_budget = max(min(550, total_budget // len(wiki_hits)), total_budget // len(wiki_hits))
        per_budget = max(240, per_budget)
        out: list[dict] = []
        for idx, w in enumerate(wiki_hits, 1):
            exp_text, exp_s, exp_e = self._expand_heading_only_wiki_hit(w, max_chars=per_budget)
            content, shown_s, shown_e, windowed = self._window_block_safely(
                exp_text,
                plan=plan,
                q_idf=w.get("_q_idf"),
                table_header=w.get("table_header") or "",
                max_chars=per_budget,
                base_line_start=exp_s,
            )
            orig_sources = list(
                dict.fromkeys(
                    str(s).strip()
                    for s in (w.get("sources") or ())
                    if isinstance(s, str) and str(s).strip()
                )
            )[:8]
            out.append({
                "id": f"W{idx}",
                "source": w["source"],
                "title": w.get("title") or "",
                "heading": w.get("heading") or "",
                "line_start": shown_s if shown_s is not None else exp_s,
                "line_end": shown_e if shown_e is not None else exp_e,
                "freshness": w.get("freshness") or "unverified",
                "score": w.get("score"),
                "windowed": windowed,
                "origin_sources": orig_sources,
                "content": content,
            })
        return out

    @staticmethod
    def _align_section_line_start(text: str, sec_s: int | None, sec_e: int | None, mirror_lines: list[str] | None) -> int | None:
        """P-05(a): Re-align `line_start` when indexed chunk text had leading blank lines stripped."""
        if not isinstance(sec_s, int) or not text or not mirror_lines:
            return sec_s
        first_line = text.splitlines()[0].strip()
        if not first_line:
            return sec_s
        lo = max(0, sec_s - 1)
        hi = min(len(mirror_lines), (sec_e if isinstance(sec_e, int) else sec_s + 5))
        if lo < len(mirror_lines) and mirror_lines[lo].strip() == first_line:
            return sec_s
        for idx in range(lo, min(len(mirror_lines), lo + 6)):
            if mirror_lines[idx].strip() == first_line:
                return idx + 1
        return sec_s

    @staticmethod
    def _text_end_line(text: str, sec_s: int | None, mirror_lines: list[str] | None) -> int | None:
        """1-based file line of ``text``'s last line, or ``None`` when ``text`` is not a verbatim contiguous
        run of mirror lines starting at ``sec_s`` (and at least one following line exists).

        Indexed section text is stored ``strip()``ped, so with a legacy index its ``line_end`` can sit past the
        text's real last line (trailing blank lines). Anything appended "after the section" must therefore
        start right after the *text*, not after ``line_end``: otherwise the lines in between vanish from the
        display while ``L<a>-L<b>`` labels are still derived from line counts. Checking the whole chunk against
        the mirror also keeps a stale index from appending lines at a guessed position.
        """
        if not isinstance(sec_s, int) or sec_s < 1 or not mirror_lines or not text:
            return None
        text_lines = text.splitlines()
        end_line = sec_s + text.count("\n")  # same derivation as the displayed `L<a>-L<b>` label
        if end_line >= len(mirror_lines):
            return None
        # `text` spans file lines sec_s..end_line; a trailing newline stands for a final blank line
        # (merged chunks are read verbatim from the mirror and keep it).
        for offset, mirror_line in enumerate(mirror_lines[sec_s - 1:end_line]):
            text_line = text_lines[offset] if offset < len(text_lines) else ""
            if mirror_line.strip() != text_line.strip():
                return None
        return end_line

    @staticmethod
    def _expand_enumeration_tail(
        text: str,
        *,
        sec_e: int | None,
        mirror_lines: list[str] | None,
        question: str,
        max_chars: int,
        sec_s: int | None,
    ) -> tuple[str, int | None]:
        """P-06: Pull sibling enumeration sub-headings/items immediately after a truncated list header.

        ``sec_s`` is the aligned file line of ``text``'s first line (``None``: unknown, nothing is appended).
        Appended lines are the mirror's own lines directly following ``text``, so the result stays one
        contiguous file slice and the ``L<a>-L<b>`` label derived from its line count stays exact (windowed or
        not).
        """
        if not isinstance(sec_e, int) or not mirror_lines or len(text) >= int(max_chars * 0.70):
            return text, sec_e
        has_enum_intent = bool(re.search(r"(?:哪些|哪几|分别|组成|包含|包括|几个|六个|四个|五个|三个|步骤|子系统|分类|清单)", question))
        has_list_cue = bool(re.search(r"(?:组成|包括|包含|分为|如下|以下|步骤)", text))
        if not (has_enum_intent or has_list_cue):
            return text, sec_e

        text_end = ContextPackEngine._text_end_line(text, sec_s, mirror_lines)
        if text_end is None:
            return text, sec_e
        start_idx = text_end  # 0-based index of the line right after `text`
        if start_idx >= len(mirror_lines):
            return text, sec_e

        first_non_blank = ""
        for j in range(start_idx, min(len(mirror_lines), max(start_idx, sec_e) + 6)):
            if mirror_lines[j].strip():
                first_non_blank = mirror_lines[j].strip()
                break
        sibling_re = re.compile(
            r"^(?:#{1,4}\s+(?:\d+[A-Za-z]\b|[一二三四五六七八九十]+、|\d+[.、\s]|步骤|[（(]\d+[)）])|"
            r"[-*•]\s+|\d+[.、)）]\s+)"
        )
        if not sibling_re.match(first_non_blank):
            return text, sec_e

        extra: list[str] = []
        used = len(text) + 16
        new_e = sec_e
        for j in range(start_idx, min(len(mirror_lines), max(start_idx, sec_e) + 65)):
            ln = mirror_lines[j]
            st = ln.strip()
            if j > start_idx and re.match(r"^#{1,2}\s+", st) and not sibling_re.match(st):
                break
            if used + len(ln) + 1 > max_chars:
                break
            extra.append(ln)
            used += len(ln) + 1
            new_e = j + 1
        while extra and not extra[-1].strip():
            extra.pop()
            new_e -= 1
        if not extra:
            return text, sec_e
        return f"{text}\n" + "\n".join(extra), max(sec_e, new_e)

    @staticmethod
    def _build_sticky_doc_meta(
        meta: dict | None,
        *,
        heading: str,
        content: str,
        shown_start: int | None,
        token_budget: int,
        scrub_fn: Callable[[str], str],
    ) -> dict | None:
        """Build deduplicated, scrubbed document header line when the displayed window skips the doc head."""
        if not meta or token_budget <= 1500 or not isinstance(shown_start, int):
            return None
        meta_end = int(meta.get("meta_line_end") or 0)
        if shown_start <= meta_end:
            return None
        body_low = f"{heading} {content}".lower()

        parts: list[str] = []
        raw_title = str(meta.get("title") or "").strip()
        if raw_title:
            t_toks = [t for t in tokenize(raw_title) if len(t) >= 2 and t not in EN_STOPWORDS]
            t_low = raw_title.lower()
            title_covered = (t_low in body_low) or (
                bool(t_toks) and all(t in body_low for t in t_toks[:6])
            )
            if not title_covered:
                parts.append(f'Title="{raw_title[:60]}"')

        raw_fields = str(meta.get("fields_text") or "").strip()
        if raw_fields:
            for item in raw_fields.split(" | "):
                if "=" not in item:
                    continue
                k, v = item.split("=", 1)
                v_clean = v.strip()
                if not v_clean or v_clean.lower() in body_low:
                    continue
                parts.append(f"{k.strip()}={v_clean}")

        if not parts:
            return None
        combined = " | ".join(parts)
        combined = combined.replace("\r", " ").replace("\n", " ").replace("\t", " ")
        combined = combined.replace("</wiki_context>", "").replace("[S", "").replace(">", "")
        combined = re.sub(r"\s+", " ", combined).strip()
        combined = scrub_fn(combined)
        if not combined:
            return None
        if len(combined) > 120:
            combined = combined[:119].rstrip() + "…"
        ms = int(meta.get("meta_line_start") or 1)
        me = max(ms, meta_end)
        return {"line_start": ms, "line_end": me, "text": combined}

    def _format_l2_blocks(
        self,
        l2_hits: list[dict],
        plan: QueryPlan,
        total_budget: int,
        *,
        snap,
        resolve_mirror_fn: Callable[[str, str], Path | None] | None = None,
        allowed_l2: Callable[[str], bool] | None = None,
        doc_meta_map: dict[str, dict] | None = None,
        docs_by_src: dict[str, dict] | None = None,
        merged_pool: list[dict] | None = None,
    ) -> list[dict]:
        if not l2_hits or total_budget <= 0:
            return []
        n = len(l2_hits)
        s0 = float(l2_hits[0].get("score") or 0.0)
        s1 = float(l2_hits[1].get("score") or 0.0) if n > 1 else 0.0
        lead_w = 1.85 if (n > 1 and s1 > 0 and s0 >= s1 * 1.55) else 1.40
        weights = [
            0.45 if h.get("via_edge") else (lead_w if i == 0 else (1.05 if i == 1 else 0.85))
            for i, h in enumerate(l2_hits)
        ]
        w_sum = sum(weights) or 1.0

        # P-07 & Stage 0: Proportional per-block floor with strict total_budget conservation
        per_floor = min(420, max(min(160, total_budget // max(n, 1)), min(120, total_budget // max(n, 1))))
        if total_budget // max(n, 1) >= 160:
            per_floor = min(420, max(160, total_budget // max(n, 1)))
        keep_floor = min(240, max(100, per_floor))
        allocs = [max(per_floor, int(total_budget * (wt / w_sum))) for wt in weights]
        text_lens = [len(h.get("text") or "") + len(h.get("table_header") or "") + 16 for h in l2_hits]
        surplus = 0
        needy_indices: list[int] = []
        for i in range(n):
            if text_lens[i] < allocs[i]:
                freed = allocs[i] - max(keep_floor, text_lens[i])
                if freed > 0:
                    allocs[i] -= freed
                    surplus += freed
            elif text_lens[i] > allocs[i]:
                needy_indices.append(i)
        if surplus > 0 and needy_indices:
            needy_w_sum = sum(weights[i] for i in needy_indices) or 1.0
            for i in needy_indices:
                allocs[i] += int(surplus * (weights[i] / needy_w_sum))

        # Proportional clamp so sum(allocs) never exceeds total_budget
        alloc_sum = sum(allocs)
        if alloc_sum > total_budget and alloc_sum > 0:
            scale = total_budget / alloc_sum
            hard_min = min(per_floor, max(80, total_budget // max(n, 1)))
            allocs = [max(hard_min, int(a * scale)) for a in allocs]
            excess = sum(allocs) - total_budget
            if excess > 0:
                for i in sorted(range(n), key=lambda k: allocs[k], reverse=True):
                    if excess <= 0:
                        break
                    trim = min(excess, max(0, allocs[i] - hard_min))
                    allocs[i] -= trim
                    excess -= trim
        for i, h in enumerate(l2_hits):
            if h.get("via_edge"):
                allocs[i] = min(allocs[i], 380)

        dup_map = getattr(snap, "duplicates_by_source", {}) or {}
        assets_map = getattr(snap, "assets_by_source", {}) or {}
        if docs_by_src is None:
            docs_by_src = getattr(snap, "docs_by_source", None)
        if docs_by_src is None:
            docs_by_src = {r.get("source"): r for r in (getattr(snap, "docs", ()) or ()) if isinstance(r, dict)}
        dm_lookup = doc_meta_map or {}
        mirror_lines_cache: dict[str, list[str] | None] = {}

        def _get_mirror_lines(src_name: str) -> list[str] | None:
            if src_name in mirror_lines_cache:
                return mirror_lines_cache[src_name]
            if resolve_mirror_fn is not None and self.cfg.is_source_ref(src_name):
                rel_p = self.cfg.strip_source_prefix(src_name)
                mp = resolve_mirror_fn(src_name, rel_p)
                if mp is not None and mp.is_file():
                    try:
                        ml = mp.read_text(encoding="utf-8", errors="replace").splitlines()
                        mirror_lines_cache[src_name] = ml
                        return ml
                    except OSError:
                        pass
            mirror_lines_cache[src_name] = None
            return None

        def _doc_total_lines(src_name: str) -> int | None:
            d_row = docs_by_src.get(src_name) or {}
            if isinstance(d_row.get("lines"), int) and d_row["lines"] > 0:
                return d_row["lines"]
            ml = _get_mirror_lines(src_name)
            return len(ml) if ml is not None else None

        out: list[dict] = []
        promo_pool: list[tuple[float, int, dict, list[str], int, int, int, int | None, dict, dict]] = []
        pool_by_src: dict[str, list[dict]] = {}
        if merged_pool and _track2_windowing_enabled() and plan.route_mode == "complex" and plan.token_budget >= 3200:
            for mc in merged_pool:
                msrc = mc.get("source") or ""
                if (
                    msrc
                    and (mc.get("kind") or "section") == "section"
                    and isinstance(mc.get("line_start"), int)
                    and isinstance(mc.get("line_end"), int)
                    and (mc.get("text") or "").strip()
                ):
                    pool_by_src.setdefault(msrc, []).append(mc)

        for idx, (h, alloc) in enumerate(zip(l2_hits, allocs), 1):
            src = h["source"]
            raw_text = h.get("text") or ""
            sec_s = h.get("line_start")
            sec_e = h.get("line_end")
            ml = _get_mirror_lines(src) if resolve_mirror_fn is not None else None
            eff_sec_s = self._align_section_line_start(raw_text, sec_s, sec_e, ml)
            if idx <= 2 and (h.get("kind") or "section") == "section" and ml is not None:
                raw_text, sec_e = self._expand_enumeration_tail(
                    raw_text,
                    sec_s=eff_sec_s,
                    sec_e=sec_e,
                    mirror_lines=ml,
                    question=plan.question,
                    max_chars=alloc,
                )

            content, shown_s, shown_e, windowed = self._window_block_safely(
                raw_text,
                plan=plan,
                q_idf=h.get("_q_idf"),
                table_header=h.get("table_header") or "",
                max_chars=alloc,
                base_line_start=eff_sec_s,
            )
            tot_l = _doc_total_lines(src)
            if tot_l is not None:
                if isinstance(shown_e, int) and shown_e > tot_l:
                    shown_e = tot_l
                if isinstance(sec_e, int) and sec_e > tot_l:
                    sec_e = tot_l

            eff_shown_s = shown_s if shown_s is not None else eff_sec_s
            entry: dict = {
                "id": f"S{idx}",
                "source": src,
                "kind": h.get("kind") or "section",
                "heading": h.get("heading") or "",
                "line_start": eff_shown_s,
                "line_end": shown_e if shown_e is not None else sec_e,
                "section_line_start": eff_sec_s,
                "section_line_end": sec_e,
                "page_num": h.get("page_num"),
                "score": h.get("score"),
                "via_wiki": bool(h.get("via_wiki")),
                "via_edge": h.get("via_edge") or "",
                "via_edge_from": h.get("via_edge_from") or "",
                "windowed": windowed,
                "content": content,
            }
            if not entry["via_edge"]:
                entry.pop("via_edge", None)
                entry.pop("via_edge_from", None)
            scored_other_m: list[tuple[float, dict]] = []
            if windowed and isinstance(shown_s, int) and isinstance(shown_e, int):
                rm_start = max(1, shown_s - 40)
                rm_end = min(shown_e + 80, tot_l) if tot_l is not None else (shown_e + 80)
                already_covers_all = (
                    tot_l is not None
                    and shown_s <= (eff_sec_s or 1)
                    and shown_e >= tot_l
                )
                if not already_covers_all and rm_end >= rm_start:
                    entry["read_more"] = {
                        "source": src,
                        "start": rm_start,
                        "end": rm_end,
                    }
                scored_other_m = self._find_other_matches_ranked(
                    raw_text,
                    plan=plan,
                    q_idf=h.get("_q_idf"),
                    table_header=h.get("table_header") or "",
                    base_line_start=eff_sec_s,
                    shown_start=shown_s,
                    shown_end=shown_e,
                    tot_lines=tot_l,
                )
                if scored_other_m:
                    entry["other_matches"] = [om for _, om in scored_other_m]
            elif h.get("kind") == "page" and h.get("page_num") is not None and windowed:
                entry["read_more"] = {"source": src, "page_num": h.get("page_num")}

            sticky_meta = self._build_sticky_doc_meta(
                dm_lookup.get(src),
                heading=entry["heading"],
                content=content,
                shown_start=eff_shown_s,
                token_budget=plan.token_budget,
                scrub_fn=self._scrub,
            )
            if sticky_meta is not None:
                entry["doc_meta"] = sticky_meta

            dups: list[str] = []
            for d_src in dup_map.get(src) or ():
                if d_src and d_src != src and d_src not in dups and (allowed_l2 is None or allowed_l2(d_src)):
                    dups.append(d_src)
            for fs in (h.get("_folded_sources") or ()):
                if fs and fs != src and fs not in dups and (allowed_l2 is None or allowed_l2(fs)):
                    dups.append(fs)
            if dups:
                entry["also_at"] = dups[:4]
            v_assets = assets_map.get(src)
            if v_assets:
                entry["visual_assets"] = select_prioritized_visual_assets(v_assets, text_hint=content, limit=12)
            out.append(entry)

            if (
                _track2_windowing_enabled()
                and idx <= 4
                and not h.get("via_edge")
                and isinstance(eff_sec_s, int)
                and isinstance(shown_s, int)
                and isinstance(shown_e, int)
                and (h.get("kind") or "section") == "section"
            ):
                raw_lines = raw_text.splitlines()
                for res_sc, om in scored_other_m:
                    if res_sc < 1.5:
                        continue
                    prio = res_sc * (1.0 - 0.08 * (idx - 1))
                    promo_pool.append((prio, idx - 1, entry, raw_lines, eff_sec_s, shown_s, shown_e, tot_l, h, om))
                extra_chunks = pool_by_src.get(src)
                if extra_chunks and plan.route_mode == "complex" and plan.token_budget >= 3200:
                    shown_toks_p = set(tokenize(content))
                    base_tv = ContextPackEngine._build_window_tok_vals(plan, h.get("_q_idf"), "")
                    res_tv = {t: (w * 0.20 if t in shown_toks_p else w) for t, w in base_tv.items()}
                    for mc in extra_chunks:
                        mc_s = int(mc["line_start"])
                        mc_e = int(mc["line_end"])
                        if not (mc_e < shown_s or mc_s > shown_e):
                            continue
                        mc_txt = mc.get("text") or ""
                        mc_toks = set(tokenize(mc_txt)) & set(res_tv)
                        if not mc_toks:
                            continue
                        mc_res_sc = sum(res_tv[t] for t in sorted(mc_toks))
                        if mc_res_sc < 1.8:
                            continue
                        prio = mc_res_sc * (1.0 - 0.08 * (idx - 1))
                        mc_om = {
                            "start": mc_s,
                            "end": mc_e,
                            "_cross_text": mc_txt,
                            "_cross_heading": mc.get("heading") or "",
                            "_cross_table_hdr": mc.get("table_header") or "",
                            "_shown_toks": shown_toks_p,
                        }
                        promo_pool.append((prio, idx - 1, entry, raw_lines, eff_sec_s, shown_s, shown_e, tot_l, h, mc_om))

        if (
            _track2_windowing_enabled()
            and promo_pool
            and plan.route_mode == "complex"
            and plan.token_budget >= 3200
            and len(out) < 10
        ):
            promo_pool.sort(key=lambda item: (-item[0], item[1], item[9]["start"]))
            max_promote = min(2, 10 - len(out))
            promo_char_cap = 360
            cur_est_chars = sum(
                len(b["content"])
                + 85
                + (85 if "read_more" in b else 0)
                + (len(b["other_matches"]) * 65 if b.get("other_matches") else 0)
                + (95 if "doc_meta" in b else 0)
                for b in out
            ) + 420
            max_safe_total = min(8420, int(plan.token_budget * 2.25))
            promoted_srcs: set[str] = set()
            promoted_cnt = 0

            for _prio, _pidx, parent_entry, raw_lines, eff_sec_s, p_shown_s, p_shown_e, tot_l, h, om in promo_pool:
                if promoted_cnt >= max_promote or len(out) >= 10:
                    break
                if promoted_cnt >= 1 and _prio < 3.0:
                    break
                if cur_est_chars + promo_char_cap + 140 > max_safe_total:
                    break
                src = parent_entry["source"]
                if src in promoted_srcs:
                    continue
                m_s = int(om["start"])
                m_e = int(om["end"])
                if not (m_e < p_shown_s or m_s > p_shown_e):
                    continue
                cross_text = om.get("_cross_text")
                if cross_text is not None:
                    if any(
                        b.get("source") == src
                        and isinstance(b.get("line_start"), int)
                        and isinstance(b.get("line_end"), int)
                        and not (m_e < b["line_start"] or m_s > b["line_end"])
                        for b in out
                    ):
                        continue
                    ml = _get_mirror_lines(src) if resolve_mirror_fn is not None else None
                    c_sec_s = self._align_section_line_start(cross_text, m_s, m_e, ml)
                    sub_content, sub_s, sub_e, sub_win = self._window_block_safely(
                        cross_text,
                        plan=plan,
                        q_idf=h.get("_q_idf"),
                        table_header=om.get("_cross_table_hdr") or "",
                        max_chars=promo_char_cap,
                        base_line_start=c_sec_s,
                        downweight_toks=om.get("_shown_toks"),
                    )
                    promo_sec_s = c_sec_s
                    promo_sec_e = m_e
                    promo_heading = om.get("_cross_heading") or parent_entry["heading"]
                else:
                    ml = _get_mirror_lines(src) if resolve_mirror_fn is not None else None
                    if ml is not None and 1 <= m_s <= m_e <= len(ml):
                        seg_lines = list(ml[m_s - 1 : m_e])
                        seg_base = m_s
                    else:
                        l_off = max(0, m_s - eff_sec_s)
                        r_off = min(len(raw_lines) - 1, m_e - eff_sec_s)
                        if r_off < l_off:
                            continue
                        seg_lines = list(raw_lines[l_off : r_off + 1])
                        seg_base = eff_sec_s + l_off
                    while seg_lines and not seg_lines[0].strip():
                        seg_lines.pop(0)
                        seg_base += 1
                    while seg_lines and not seg_lines[-1].strip():
                        seg_lines.pop()
                    if not seg_lines:
                        continue
                    sub_text = "\n".join(seg_lines)
                    sub_content, sub_s, sub_e, sub_win = self._window_block_safely(
                        sub_text,
                        plan=plan,
                        q_idf=h.get("_q_idf"),
                        table_header=h.get("table_header") or "",
                        max_chars=promo_char_cap,
                        base_line_start=seg_base,
                    )
                    promo_sec_s = eff_sec_s
                    promo_sec_e = parent_entry.get("section_line_end")
                    promo_heading = parent_entry["heading"]
                if not sub_content.strip() or not isinstance(sub_s, int) or not isinstance(sub_e, int):
                    continue
                if tot_l is not None and sub_e > tot_l:
                    sub_e = tot_l
                if any(
                    b.get("source") == src
                    and isinstance(b.get("line_start"), int)
                    and isinstance(b.get("line_end"), int)
                    and not (sub_e < b["line_start"] or sub_s > b["line_end"])
                    for b in out
                ):
                    continue

                rem_om = [
                    x for x in (parent_entry.get("other_matches") or ())
                    if x["end"] < sub_s or x["start"] > sub_e
                ]
                if rem_om:
                    parent_entry["other_matches"] = rem_om
                else:
                    parent_entry.pop("other_matches", None)

                promo_entry: dict = {
                    "id": f"S{len(out) + 1}",
                    "source": src,
                    "kind": parent_entry["kind"],
                    "heading": promo_heading,
                    "line_start": sub_s,
                    "line_end": sub_e,
                    "section_line_start": promo_sec_s,
                    "section_line_end": promo_sec_e,
                    "page_num": parent_entry.get("page_num"),
                    "score": round(float(parent_entry.get("score") or 0.0) * 0.85, 4),
                    "via_wiki": bool(parent_entry.get("via_wiki")),
                    "via_residual_span": True,
                    "windowed": True,
                    "content": sub_content,
                }
                rm_start = max(1, sub_s - 40)
                rm_end = min(sub_e + 80, tot_l) if tot_l is not None else (sub_e + 80)
                if rm_end >= rm_start:
                    promo_entry["read_more"] = {
                        "source": src,
                        "start": rm_start,
                        "end": rm_end,
                    }
                if "doc_meta" in parent_entry:
                    promo_entry["doc_meta"] = parent_entry["doc_meta"]
                if "also_at" in parent_entry:
                    promo_entry["also_at"] = list(parent_entry["also_at"])
                out.append(promo_entry)
                promoted_srcs.add(src)
                promoted_cnt += 1
                cur_est_chars += len(sub_content) + 130
        return out

    @staticmethod
    def _concept_present_in_text(
        lbl: str,
        tset: set[str],
        text_lower: str,
        compact_text: str,
        *,
        synonym_book: SynonymBook | None = None,
    ) -> bool:
        low_lbl = lbl.lower().strip()
        if not low_lbl:
            return True
        syns = list(synonym_book.expand(lbl)) if synonym_book is not None else []
        for b_syn in _expand_builtin_bidding_intent(lbl):
            if b_syn not in syns:
                syns.append(b_syn)

        # P-03: Structured standard identifiers (`GB/T 49999`, `TB/T 3590`, `IEC 61373`) must match intact with digit boundary
        if _STRUCTURED_STD_RE.fullmatch(lbl):
            m_std = re.match(r"^([a-z/]+)\s*[-–—]?\s*(\d[\d.\-–—]*)$", low_lbl)
            if m_std:
                pfx = re.escape(m_std.group(1))
                num_body = re.sub(r"\s+", "", m_std.group(2))
                std_pat = rf"(?<![a-z0-9]){pfx}\s*[-–—]?\s*{re.escape(num_body)}(?![0-9])"
                if re.search(std_pat, text_lower):
                    return True
                # Only accept synonyms that preserve the standard's numeric code (never bare prefix synonyms like `GB/T` -> `中国国家标准`)
                return any(num_body in s.lower() and s.lower() in text_lower for s in syns)

        # P-03: Numeric/alphanumeric codes require token boundaries so `49999` never matches `400001` and `6C` never matches `16C`
        if re.search(r"\d", low_lbl) and re.fullmatch(r"[a-z0-9._\-/+]+", low_lbl):
            code_pat = rf"(?<![a-z0-9]){re.escape(low_lbl)}(?![a-z0-9])"
            if re.search(code_pat, text_lower):
                return True
            compact_code = re.sub(r"[.\-/+_\s]+", "", low_lbl)
            if (
                len(compact_code) >= 4
                and re.fullmatch(r"[a-z0-9]+", compact_code)
                and any(ch.isalpha() for ch in compact_code)
                and any(ch.isdigit() for ch in compact_code)
                and re.search(rf"(?<![a-z0-9]){re.escape(compact_code)}(?![a-z0-9])", compact_text)
            ):
                return True
            parts = [re.escape(p) for p in re.split(r"[.\-/+_\s]+", low_lbl) if p]
            if len(parts) > 1:
                sep_pat = r"[.\-/+\s_]*".join(parts)
                if re.search(rf"(?<![a-z0-9]){sep_pat}(?![a-z0-9])", text_lower):
                    return True
            return any(
                re.search(rf"(?<![a-z0-9]){re.escape(s.lower())}(?![a-z0-9])", text_lower)
                if re.fullmatch(r"[a-z0-9._\-/+]+", s.lower())
                else (s.lower() in text_lower)
                for s in syns
            )

        if low_lbl in text_lower:
            return True
        compact_lbl = re.sub(r"[.\-/+_\s]+", "", low_lbl)
        if (
            len(compact_lbl) >= 4
            and re.fullmatch(r"[a-z0-9]+", compact_lbl)
            and any(ch.isalpha() for ch in compact_lbl)
            and any(ch.isdigit() for ch in compact_lbl)
            and re.search(rf"(?<![a-z0-9]){re.escape(compact_lbl)}(?![a-z0-9])", compact_text)
        ):
            return True
        if len(compact_lbl) >= 3 and compact_lbl in compact_text:
            return True
        if any(s.lower() in text_lower for s in syns):
            return True
        if len(low_lbl) >= 3 and len(tset) >= 2 and all(t in text_lower for t in tset):
            return True
        if re.fullmatch(r"[a-z]{5,}", low_lbl):
            stem = low_lbl
            if low_lbl.endswith("ies") and len(low_lbl) >= 6:
                stem = low_lbl[:-3] + "y"
            elif low_lbl.endswith(("ches", "shes", "sses", "xes", "zes")) and len(low_lbl) >= 6:
                stem = low_lbl[:-2]
            elif low_lbl.endswith("ied") and len(low_lbl) >= 6:
                stem = low_lbl[:-3] + "y"
            elif low_lbl.endswith("ing") and len(low_lbl) >= 7:
                stem = low_lbl[:-3]
            elif low_lbl.endswith("ed") and len(low_lbl) >= 6:
                stem = low_lbl[:-2]
            elif low_lbl.endswith("s") and not low_lbl.endswith("ss"):
                stem = low_lbl[:-1]
            if len(stem) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(stem)}[a-z]{{0,4}}(?![a-z0-9])", text_lower):
                return True
        if " " in low_lbl and len(tset) >= 2 and re.fullmatch(r"[a-z0-9.\-/+ '\-]+", low_lbl):
            if all(
                re.search(rf"(?<![a-z0-9]){re.escape(t[:max(4, len(t) - 2)])}[a-z]{{0,4}}(?![a-z0-9])", text_lower)
                if (re.fullmatch(r"[a-z]+", t) and len(t) >= 5)
                else bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text_lower))
                for t in tset
            ):
                return True
            hyphen_toks = [w for w in low_lbl.split() if "-" in w and len(w) >= 7]
            if hyphen_toks and any(hw in text_lower for hw in hyphen_toks):
                return True
        if 2 <= len(low_lbl) <= 3 and CJK_RUN_RE.fullmatch(low_lbl):
            if re.search(rf"{re.escape(low_lbl[0])}[\u4e00-\u9fff]{re.escape(low_lbl[1:])}", text_lower):
                return True
        if len(low_lbl) >= 4 and CJK_RUN_RE.fullmatch(low_lbl):
            bgs = [low_lbl[i:i + 2] for i in range(len(low_lbl) - 1)]
            hits = sum(1 for bg in bgs if bg in text_lower)
            p1, p2 = re.escape(low_lbl[:2]), re.escape(low_lbl[2:])
            near_4 = (
                len(low_lbl) == 4
                and bool(re.search(rf"{p1}[^\n]{{0,16}}{p2}|{p2}[^\n]{{0,16}}{p1}", text_lower))
            )
            if near_4 or (len(bgs) >= 4 and hits >= len(bgs) - 1):
                return True
        return False

    def _classify_missing_concepts(
        self,
        plan: QueryPlan,
        combined_text_lower: str,
        *,
        index: BM25Index | None = None,
        vault_gap_only_en: bool = False,
        top_l2_score: float = 0.0,
        allow_vocab_lookup: bool = True,
        confirmed_in_vault: set[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Classify missing concepts into Tier A (hard vault gap) and Tier B (in-vault unpacked)."""
        if not plan.core_concepts:
            return [], []
        compact_combined = re.sub(r"[.\-/+_\s]+", "", combined_text_lower)
        syn_book = getattr(self, "synonym_book", None)
        df_map: dict[str, int] = {}
        is_en_q = not CJK_RUN_RE.search(plan.question)
        if allow_vocab_lookup and vault_gap_only_en and index is not None:
            df_map = index.tokens_df(t for _, tset in plan.core_concepts for t in tset)
        confirmed = confirmed_in_vault or set()

        tier_a: list[str] = []
        tier_b: list[str] = []
        for lbl, tset in plan.core_concepts:
            low_lbl = lbl.lower()
            if low_lbl in _GENERIC_CORE_WORDS or low_lbl in EN_STOPWORDS:
                continue
            if ContextPackEngine._concept_present_in_text(
                lbl, tset, combined_text_lower, compact_combined, synonym_book=syn_book
            ):
                continue
            if lbl in confirmed:
                tier_b.append(lbl)
                continue
            is_calendar_year = bool(re.fullmatch(r"(?:19|20)\d{2}", low_lbl))
            if (
                allow_vocab_lookup
                and vault_gap_only_en
                and index is not None
                and is_en_q
                and not CJK_RUN_RE.search(lbl)
                and not _STRUCTURED_STD_RE.fullmatch(lbl)
                and not _TECH_CODE_RE.match(lbl)
                and (not re.search(r"\d", lbl) or is_calendar_year)
            ):
                if is_calendar_year:
                    if df_map.get(low_lbl, 0) > 0:
                        tier_b.append(lbl)
                        continue
                    tier_a.append(lbl)
                    continue
                sig_toks = [t for t in tset if t not in EN_STOPWORDS and t not in _GENERIC_CORE_WORDS]
                if not sig_toks:
                    continue
                if lbl.islower() and lbl.isalpha() and " " not in lbl:
                    all_zero = all(df_map.get(t, 0) == 0 for t in sig_toks)
                    if top_l2_score >= 3.0 or not all_zero:
                        continue
                else:
                    if not any(df_map.get(t, 0) == 0 for t in sig_toks):
                        continue
            elif (
                not is_en_q
                and CJK_RUN_RE.fullmatch(lbl)
                and not _STRUCTURED_STD_RE.fullmatch(lbl)
                and not _TECH_CODE_RE.match(lbl)
            ):
                if _CJK_FRAGMENT_MISSING_RE.search(lbl):
                    continue
                if allow_vocab_lookup and vault_gap_only_en and index is not None and top_l2_score >= 10.0:
                    cjk_toks = [t for t in tset if t not in _GENERIC_CORE_WORDS]
                    if cjk_toks:
                        hit_df = sum(1 for t in cjk_toks if df_map.get(t, 0) > 0)
                        if (hit_df / len(cjk_toks)) >= 0.50:
                            tier_b.append(lbl)
                            continue
            tier_a.append(lbl)
        return tier_a, tier_b

    def _detect_missing_concepts(
        self,
        plan: QueryPlan,
        combined_text_lower: str,
        *,
        index: BM25Index | None = None,
        vault_gap_only_en: bool = False,
        top_l2_score: float = 0.0,
        allow_vocab_lookup: bool = True,
    ) -> list[str]:
        tier_a, _ = ContextPackEngine._classify_missing_concepts(
            self,
            plan,
            combined_text_lower,
            index=index,
            vault_gap_only_en=vault_gap_only_en,
            top_l2_score=top_l2_score,
            allow_vocab_lookup=allow_vocab_lookup,
        )
        return tier_a

    def _collect_boundary_notes(
        self,
        snap,
        formatted_l2: list[dict],
        *,
        plan: QueryPlan | None = None,
        missing_concepts: list[str] | None = None,
        top_l2_score: float = 0.0,
        allowed_l2: Callable[[str], bool] | None = None,
        uncovered_facets: list[str] | None = None,
        in_vault_unpacked: list[str] | None = None,
        docs_by_src: dict[str, dict] | None = None,
        omit_query: bool = False,
    ) -> list[str]:
        notes: list[str] = []
        summary = getattr(snap, "summary", {}) or {}
        skipped_srcs = summary.get("policy_skipped_sources") or []
        skipped_img_dirs: dict[str, int] = summary.get("skipped_image_dirs") or {}
        failed_srcs = summary.get("failed_sources") or []
        is_zh = self.cfg.layout == "zh"

        hit_dirs: set[str] = set()
        hit_sources: set[str] = set()
        for b in formatted_l2:
            src = b["source"]
            hit_sources.add(src)
            parent = str(PurePosixPath(src).parent)
            if parent and parent != ".":
                hit_dirs.add(parent)

        reported_img_dirs: set[str] = set()
        for d in sorted(hit_dirs):
            cnt = sum(
                1 for s in skipped_srcs
                if str(PurePosixPath(s).parent) == d and (allowed_l2 is None or allowed_l2(s))
            ) + int(skipped_img_dirs.get(d) or 0)
            if cnt > 0:
                if d in skipped_img_dirs:
                    reported_img_dirs.add(d)
                notes.append(
                    f"目录「{d}」下另有 {cnt} 个图片/非文档文件未做全文收录"
                    if is_zh
                    else f"Directory '{d}' has {cnt} non-indexed image/binary file(s)"
                )

        # Surface unindexed image directories when query concepts are missing or top hits are weak
        if skipped_img_dirs and (missing_concepts or top_l2_score < 15.0):
            q_toks = set(plan.weighted_tokens) if plan is not None else set()
            ranked_dirs: list[tuple[int, int, str]] = []
            for img_d, img_cnt in skipped_img_dirs.items():
                if img_d in reported_img_dirs or int(img_cnt or 0) <= 0:
                    continue
                if allowed_l2 is not None and not allowed_l2(f"{img_d}/_"):
                    continue
                d_toks = set(tokenize(img_d.lower()))
                overlap = len(q_toks & d_toks)
                if overlap > 0 or missing_concepts or top_l2_score < 8.0:
                    ranked_dirs.append((overlap, int(img_cnt), img_d))
            ranked_dirs.sort(key=lambda item: (-item[0], -item[1], item[2]))
            for overlap, img_cnt, img_d in ranked_dirs[:2]:
                if overlap == 0 and len(notes) >= 2:
                    break
                notes.append(
                    f"源目录「{img_d}」下有 {img_cnt} 张图片默认未做文字入库（可按路径调 wiki_inspect_visual 查看，或在 vault.json 的 ocr_image_dirs 中开启入库）"
                    if is_zh
                    else f"Source directory '{img_d}' has {img_cnt} unindexed image(s) (view via wiki_inspect_visual or enable in vault.json ocr_image_dirs)"
                )

        if docs_by_src is None:
            docs_by_src = getattr(snap, "docs_by_source", None)
        if docs_by_src is None:
            docs_by_src = {r.get("source"): r for r in (getattr(snap, "docs", ()) or ())}
        for src in sorted(hit_sources):
            doc_row = docs_by_src.get(src) or {}
            vpages = doc_row.get("visual_pages") or []
            if vpages:
                notes.append(
                    f"「{src}」含 {len(vpages)} 页图表/视觉版式，文字镜像可能不含图中细节"
                    if is_zh
                    else f"'{src}' contains {len(vpages)} visual/diagram page(s); plain-text mirror may omit figure details"
                )

        from .gateway import RESTRICTED_EGRESS, resolve_vault_llm_egress

        v_sens = bool(getattr(self.cfg, "sensitive", False))
        v_egress = resolve_vault_llm_egress(getattr(self.cfg, "llm_egress", ""), vault_sensitive=v_sens)
        suppress_concepts = bool(omit_query) or v_sens or (v_egress in RESTRICTED_EGRESS)

        if in_vault_unpacked and len(notes) < 6:
            if suppress_concepts:
                notes.append(
                    "受单轮预算或窗口裁剪限制，部分提问概念未在本轮原文片段中完整展示，可按需调用 wiki_search / wiki_read 进一步核实"
                    if is_zh
                    else "Due to single-turn budget or window limits, some query concepts were not fully included in this pack; call wiki_search / wiki_read to verify"
                )
            else:
                shown_b = ", ".join(in_vault_unpacked[:3])
                notes.append(
                    f"概念「{shown_b}」在可见知识库中存在相关记录，但受单轮预算或窗口裁剪限制未完整进槽；如需核实可调用 wiki_search / wiki_read 进一步查证，勿仅因本轮未展示而直接断定库内无资料"
                    if is_zh
                    else f"Concept(s) [{shown_b}] appear in accessible vault documents outside this excerpt window; call wiki_search / wiki_read to verify whether they support the specific claim"
                )

        if uncovered_facets and len(notes) < 6:
            if suppress_concepts:
                notes.append(
                    "多面问题中部分子主题证据未完整进槽，建议对其单独调用 wiki_search / wiki_read"
                    if is_zh
                    else "Some in-vault facets were not fully covered in this top-K pack; run wiki_search / wiki_read to verify"
                )
            else:
                shown_f = ", ".join(uncovered_facets[:3])
                notes.append(
                    f"多面问题中关于「{shown_f}」的证据未完整进槽，建议对其单独调用 wiki_search / wiki_read"
                    if is_zh
                    else f"In-vault facet(s) [{shown_f}] were not fully covered in this top-K pack; run wiki_search / wiki_read for those terms"
                )

        vis_failed = [s for s in failed_srcs if allowed_l2 is None or allowed_l2(s)]
        if vis_failed and len(notes) < 6:
            proj_markers = _extract_explicit_project_markers(plan.question, plan.focus_terms)
            has_proj_scope = bool(proj_markers["codes"] or proj_markers["lines"] or proj_markers["named"] or hit_sources)
            if has_proj_scope:
                hit_proj_prefixes: set[str] = set()
                for hs in hit_sources:
                    parts = [p for p in str(hs).replace("\\", "/").split("/") if p]
                    if len(parts) >= 3:
                        hit_proj_prefixes.add("/".join(parts[:3]) + "/")
                    elif len(parts) >= 2:
                        hit_proj_prefixes.add("/".join(parts[:2]) + "/")
                scoped_failed = [
                    s
                    for s in vis_failed
                    if _blob_matches_project(s, proj_markers)
                    or any(str(s).replace("\\", "/").startswith(pfx) for pfx in hit_proj_prefixes)
                ]
                if scoped_failed:
                    notes.append(
                        f"当前相关目录下另有 {len(scoped_failed)} 份史料转换失败未入索引"
                        if is_zh
                        else f"Current project scope has {len(scoped_failed)} failed source extraction(s) excluded from index"
                    )
            else:
                notes.append(
                    f"全库另有 {len(vis_failed)} 份史料转换失败未入索引"
                    if is_zh
                    else f"Vault has {len(vis_failed)} failed source extraction(s) excluded from index"
                )
        return notes[:6]

    def _render_markdown(
        self,
        *,
        generation_id: str,
        updated_at: str = "",
        plan: QueryPlan,
        wiki_blocks: list[dict],
        l2_blocks: list[dict],
        memory_blocks: list[dict] | None = None,
        missing_concepts: list[str],
        boundary_notes: list[str],
        bridge_hints: list[str] | None = None,
        federated_blocks: list[dict] | None = None,
        memory_covered: list[str] | None = None,
    ) -> str:
        is_zh = self.cfg.layout == "zh"
        upd_attr = f' updated_at="{updated_at}"' if updated_at else ""
        lines: list[str] = [
            f'<wiki_context vault="{self.cfg.name}" route="{plan.route_mode}" generation="{generation_id}"{upd_attr}>'
        ]
        if plan.auto_synonyms:
            label = "术语自动对齐" if is_zh else "Auto-aligned synonyms"
            lines.append(f"<!-- {label}: {', '.join(plan.auto_synonyms)} -->")

        if wiki_blocks:
            lines.append(
                "## 一、 知识库编译导读（二级综述，具体数值与条款以下方一手史料为准）"
                if is_zh
                else "## 1. Compiled Wiki Synthesis (Verify exact figures & clauses against Primary Sources below)"
            )
            for w in wiki_blocks:
                loc = f"L{w['line_start']}-L{w['line_end']}" if w.get("line_start") else ""
                f_state = w["freshness"]
                if f_state in {"stale", "missing"}:
                    badge = f"⚠️ {f_state}:源史料已变更，须核对下方原件" if is_zh else f"⚠️ {f_state}: source changed, verify primary"
                else:
                    badge = f"freshness:{f_state}"
                lines.append(f"### [{w['id']}] {w['source']} § {w['heading']} ({loc}) [{badge}]")
                for ep in (w.get("errata_pins") or ()):
                    if is_zh:
                        lines.append(self._scrub(f"> 📌 [知识页勘误/变更通知 {ep['id']} by {ep['author']}]: {ep['text']}"))
                    else:
                        lines.append(self._scrub(f"> 📌 [Wiki Errata / Field Override {ep['id']} by {ep['author']}]: {ep['text']}"))
                lines.append(w["content"].strip())
                lines.append("")

        lines.append(
            "## 二、 一手史料原文证据（权威事实源）"
            if is_zh
            else "## 2. Primary Source Evidence (Authoritative Ground Truth)"
        )
        if not l2_blocks:
            lines.append(
                "*(未命中直接相关的一手史料片段)*\n" if is_zh else "*(No directly matching primary source chunks found)*\n"
            )
        else:
            for s in l2_blocks:
                meta_parts = [s["source"]]
                if s.get("heading"):
                    meta_parts.append(s["heading"])
                if s.get("line_start") is not None and s.get("line_end") is not None:
                    loc_s = f"L{s['line_start']}-L{s['line_end']}"
                    if s.get("windowed") and s.get("section_line_end"):
                        sec_lbl = "本节" if is_zh else "section"
                        loc_s += f" ({sec_lbl} L{s['section_line_start']}-L{s['section_line_end']})"
                    meta_parts.append(loc_s)
                elif s.get("page_num") is not None:
                    meta_parts.append(f"Page {int(s['page_num']) + 1}")

                tag_s = (" [Wiki关联溯源]" if is_zh else " [via Wiki provenance]") if s.get("via_wiki") else ""
                if s.get("via_edge"):
                    edge_lbl = s["via_edge"]
                    tag_s += f" [引用关联:{edge_lbl}]" if is_zh else f" [via edge:{edge_lbl}]"
                rm = s.get("read_more")
                more_s = ""
                if rm:
                    lbl = "继续深读" if is_zh else "Read more"
                    if "start" in rm:
                        more_s = f' | {lbl}: wiki_read(source="{rm["source"]}", start={rm["start"]}, end={rm["end"]})'
                    elif "page_num" in rm:
                        more_s = f' | {lbl}: wiki_read(source="{rm["source"]}", page_num={rm["page_num"]})'

                lines.append(f"### [{s['id']}] {' | '.join(meta_parts)}{tag_s}{more_s}")
                dm = s.get("doc_meta")
                if dm and dm.get("text"):
                    if is_zh:
                        dm_line = f"> 📄 文档头信息 (摘自本文 L{dm['line_start']}-L{dm['line_end']}，可据以比对来源/日期；数值与条款以正文为准): {dm['text']}"
                    else:
                        dm_line = f"> 📄 Doc Header (from L{dm['line_start']}-L{dm['line_end']}; use for source/date comparison; verify figures against body): {dm['text']}"
                    lines.append(self._scrub(dm_line))
                if s.get("also_at"):
                    dup_lbl = "近似/衍生副本亦见" if is_zh else "Near-duplicate / derived copies"
                    lines.append(self._scrub(f"> {dup_lbl}: {', '.join(s['also_at'])}"))
                if s.get("visual_assets"):
                    va_list = ", ".join(s["visual_assets"])
                    if is_zh:
                        lines.append(self._scrub(f'> 🖼️ 关联高清附图: {va_list}（可按需调用 wiki_inspect_visual(source="{s["source"]}") 查看原图）'))
                    else:
                        lines.append(self._scrub(f'> 🖼️ Visual figures available: {va_list} (call wiki_inspect_visual(source="{s["source"]}") to view image)'))
                if s.get("other_matches") and plan.token_budget > 1500:
                    om_parts = [
                        f"L{m['start']}-L{m['end']} ({', '.join(m['matched'])})"
                        for m in s["other_matches"][:3]
                    ]
                    om_lbl = "本文其他命中位置" if is_zh else "Other matching spans"
                    lines.append(self._scrub(f"> 📍 {om_lbl}: {'; '.join(om_parts)}"))
                for ep in (s.get("errata_pins") or ()):
                    if is_zh:
                        lines.append(self._scrub(f"> 📌 [原件勘误/变更通知 {ep['id']} by {ep['author']}]: {ep['text']}"))
                    else:
                        lines.append(self._scrub(f"> 📌 [Errata / Field Override {ep['id']} by {ep['author']}]: {ep['text']}"))
                if s is l2_blocks[0] and bridge_hints:
                    bh_joined = " / ".join(bridge_hints)
                    if is_zh:
                        lines.append(self._scrub(f"> 🔗 关联桥接线索: {bh_joined}（如需二跳证据可据此检索）"))
                    else:
                        lines.append(self._scrub(f"> 🔗 Bridge clues: {bh_joined} (search these entities if a second hop is needed)"))
                lines.append(s["content"].strip())
                lines.append("")

        if memory_blocks:
            lines.append(
                "## 附加、 领域实战经验与工作记忆（待沉淀笔记，请结合一手史料核验）"
                if is_zh
                else "## Operational Memory & Field Notes (Uncompiled Session/Team Notes — Verify Against Primary Sources)"
            )
            for m in memory_blocks:
                refs_s = f" (refs: {', '.join(m['related_sources'])})" if m.get("related_sources") else ""
                why_s = f" *(why: {m['why']})*" if m.get("why") else ""
                lines.append(f"- **[{m['id']} | {m['kind']} by {m['author']}]**{refs_s}: {m['text']}{why_s}")
            lines.append("")

        if federated_blocks:
            lines.append(
                "## 附加B、 跨项目记忆（wiki-memory：全局/项目历史记忆，按问题相关性自动融合；是历史决策而非本库文档）"
                if is_zh
                else "## Cross-Project Memory (wiki-memory broker: global/project Agent Memory fused by relevance; past decisions, not vault documents)"
            )
            for m in federated_blocks:
                scope_s = str(m.get("scope") or "")
                if scope_s == "project" and m.get("project_name"):
                    scope_s = f"project:{m['project_name']}"
                when_s = f" | {m.get('updated_at') or m.get('created_at') or ''}".rstrip()
                lines.append(
                    f"- **[{m.get('label', 'M?')} | {m.get('id')} | {m.get('kind')} | {scope_s}{when_s}]**: {m['text']}"
                )
            lines.append(
                "- 以上记忆由其它会话或其它 Agent 写入全局记忆库（非本库文档），可直接引用并标注 [M#]；"
                "如与用户当前说法冲突，以用户为准，并用 `memory_save(supersedes=<id>)` 更新。"
                if is_zh
                else "- These memories were saved to the shared Agent Memory store by other sessions/agents (not vault documents): cite them as [M#]; if they conflict with what the user says now, follow the user and update via `memory_save(supersedes=<id>)`."
            )
            lines.append("")

        lines.append(
            "## 三、 缺口诊断与作答硬约束（必读）"
            if is_zh
            else "## 3. Gap Diagnostics & Grounding Guardrails (Mandatory)"
        )
        if missing_concepts:
            if is_zh:
                quoted = "、".join(f"「{c}」" for c in missing_concepts)
                lines.append(
                    f"- ⚠️ 缺词预警：提问中的关键概念 {quoted} 在本次召回的全部原文中均未出现（0 命中）！"
                    "极可能属于库内资料空白，请严格核对，切勿用外部常识脑补数值或条款。"
                )
            else:
                quoted = ", ".join(f"'{c}'" for c in missing_concepts)
                lines.append(
                    f"- ⚠️ Missing-Concept Alert: Key query concept(s) {quoted} had 0 hits across all retrieved chunks! "
                    "This likely indicates a knowledge gap in the vault — do NOT hallucinate figures or clauses from pretraining."
                )
        if memory_covered:
            if is_zh:
                quoted_m = "、".join(f"「{c}」" for c in memory_covered)
                lines.append(
                    f"- 💡 其中 {quoted_m} 虽无库内文档记载，但已被上方跨项目记忆 [M#] 覆盖："
                    "属于历史决策/偏好，可据此作答并标注对应记忆编号，不要误报为「无法确认」。"
                )
            else:
                quoted_m = ", ".join(f"'{c}'" for c in memory_covered)
                lines.append(
                    f"- 💡 {quoted_m} have no vault documents but ARE covered by cross-project memory [M#] above: "
                    "answer from those past decisions/preferences and cite the memory label instead of reporting 'insufficient evidence'."
                )
        for bn in boundary_notes:
            if is_zh:
                lines.append(f"- 覆盖边界：{bn}（索引未提及 ≠ 原件不存在）。")
            else:
                lines.append(f"- Coverage Boundary: {bn} (unindexed != absent in raw file).")

        if is_zh:
            lines.append(
                "- 可答性铁律：请逐条核对你的论断是否被上方 [S1]~[Sn] 直接支撑并标注出处；"
                "凡原文未明确记载的数值、条款或结论，必须直说「库内现有资料不足以确认」，严禁使用预训练常识补全。"
            )
        else:
            lines.append(
                "- Grounding Rule: Every claim must be directly supported by [S1]~[Sn] above with explicit source citations; "
                "if a figure, clause, or conclusion is not stated in the retrieved text, state clearly that the vault lacks sufficient evidence."
            )
        lines.append("</wiki_context>")
        return "\n".join(lines)
