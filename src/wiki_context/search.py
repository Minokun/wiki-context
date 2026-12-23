"""Bilingual BM25 + SQLite FTS5 hybrid search engine & query complexity router.

Features:
- Bilingual zero-dependency tokenizer: preserves exact alphanumeric/technical codes
  (`v1.2`, `tb/t-2075`, `rfc-9110`, `350mm`, `p99`), English words, and CJK sliding
  bigrams while stripping conversational fillers & trailing modal particles.
- Lock-free thread-local read-only SQLite FTS5 backend (`?mode=ro&immutable=1`) with
  two-stage exact per-source IDF + concept-coverage (`COVERAGE_ALPHA`) reranking.
- Exact parity in-memory JSONL fallback backend (`InMemoryBackend`).
- Bilingual query complexity router (`fact` vs `complex`) for dynamic token budgeting.
"""

from __future__ import annotations

import heapq
import json
import math
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Protocol

from .config import VaultConfig
from .state_lock import replace_with_retry


class IndexUnavailableError(RuntimeError):
    """Raised when a vault's index has not been built, is empty, or is incompatible."""


# On-disk index format produced by ``indexer.rebuild_index`` / ``build_fts_sqlite``.
# ``indexer.SCHEMA_VERSION`` is bound to this constant so readers and writers stay in lockstep.
INDEX_SCHEMA_VERSION = 2
SUPPORTED_INDEX_SCHEMA_VERSIONS: frozenset[int] = frozenset({1, 2})

# Columns every reader query depends on. A generation written by a different indexer
# (e.g. the legacy vault-local ``scripts/wiki_index.py``, schema 3) lacks some of these
# and would otherwise fail later with ``sqlite3.OperationalError: no such column``.
_REQUIRED_SQLITE_COLUMNS: dict[str, frozenset[str]] = {
    "meta": frozenset({"key", "value"}),
    "wiki_meta": frozenset({"key", "value"}),
    "vocab": frozenset({"tok", "df_sources"}),
    "wiki_vocab": frozenset({"tok", "df_sources"}),
    "units": frozenset({
        "id", "kind", "source", "heading", "table_header", "line_start", "line_end",
        "page_num", "mirror", "dl", "tf_z", "body_toks_z", "text_z",
    }),
    "wiki_units": frozenset({
        "id", "source", "title", "heading", "table_header", "line_start", "line_end",
        "freshness", "sources_json", "dl", "tf_z", "text_z",
    }),
    "fts_units": frozenset({"head", "body"}),
    "fts_wiki": frozenset({"tokens"}),
}

_V2_REQUIRED_SQLITE_COLUMNS: dict[str, frozenset[str]] = {
    "doc_meta": frozenset({"source", "meta_line_start", "meta_line_end", "title", "fields_text"}),
}


def _rebuild_hint(gen_dir: Path) -> str:
    # gen_dir = <vault>/<mirrors>/.index[/gen-*]
    root = gen_dir.parent if gen_dir.name.startswith("gen-") else gen_dir
    vault = root.parent.parent
    return f"rebuild with `wctx index --vault \"{vault}\"`"


def check_index_compatibility(gen_dir: Path, con: sqlite3.Connection) -> None:
    """Raise ``IndexUnavailableError`` if ``gen_dir`` was not written in a supported format."""
    sum_p = gen_dir / "summary.json"
    ver: int | None = None
    if sum_p.is_file():
        try:
            summary = json.loads(sum_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            summary = {}
        ver = summary.get("schema_version") if isinstance(summary, dict) else None
        if ver is not None and ver not in SUPPORTED_INDEX_SCHEMA_VERSIONS:
            raise IndexUnavailableError(
                f"Index generation '{gen_dir.name}' has schema_version={ver}, expected "
                f"one of {sorted(SUPPORTED_INDEX_SCHEMA_VERSIONS)}; it was written by an incompatible indexer "
                f"(e.g. legacy scripts/wiki_index.py or oxr_sync.py) — {_rebuild_hint(gen_dir)}"
            )
    required_map = dict(_REQUIRED_SQLITE_COLUMNS)
    if ver == 2:
        required_map.update(_V2_REQUIRED_SQLITE_COLUMNS)
    problems: list[str] = []
    for table, required in required_map.items():
        try:
            cols = {str(r[1]) for r in con.execute(f"PRAGMA table_info('{table}')").fetchall()}
        except sqlite3.Error as exc:
            problems.append(f"{table}: {exc}")
            continue
        if not cols:
            problems.append(f"missing table {table}")
            continue
        missing = sorted(required - cols)
        if missing:
            problems.append(f"{table} missing column(s) {', '.join(missing)}")
    if problems:
        raise IndexUnavailableError(
            f"Index generation '{gen_dir.name}' has an incompatible SQLite schema "
            f"({'; '.join(problems)}) — {_rebuild_hint(gen_dir)}"
        )


LATIN_NUM_RE = re.compile(r"[a-z0-9]+(?:[._\-/+][a-z0-9]+)*", re.I)
_UNIT_SPLIT_RE = re.compile(
    r"^(\d+(?:\.\d+)?)(mm|cm|km|m|ms|us|ns|s|min|hr|h|hz|khz|mhz|ghz|gb|mb|kb|tb|"
    r"kv|mv|vdc|vac|v|ka|ma|ua|a|kw|mw|w|kn|mn|n|mpa|kpa|pa|bar|kg|mg|g|mk|c|db|fps|rps|qps)$",
    re.I,
)
_ALPHA_NUM_SPLIT_RE = re.compile(r"^([a-z]{1,8})(\d{1,6})$", re.I)

NUM_MEASURE_RE = re.compile(
    r"(\d{1,6})\s*(号线|车|期|标段|批次|号|段|站|页|章|节|条|款|项|天|日|月|年|倍|次|个|台|套|万|亿)"
)
_NUM_UNIT_SPACE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(\d+(?:\.\d+)?)\s+"
    r"(mm|cm|km|ms|us|ns|min|hr|hz|khz|mhz|ghz|gb|mb|kb|tb|"
    r"kv|mv|vdc|vac|ka|ma|ua|kw|mw|kn|mn|mpa|kpa|pa|bar|kg|mg|db|fps|rps|qps|v|a|w|m|s|g|n|c|h)"
    r"(?![A-Za-z0-9_])",
    re.I,
)
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{1,}")

EN_STOPWORDS = frozenset({
    "a", "about", "above", "after", "against", "all", "also", "an", "and", "another",
    "any", "are", "around", "as", "at", "be", "because", "been", "before", "being",
    "between", "both", "but", "by", "can", "could", "did", "do", "does", "during",
    "each", "either", "even", "every", "for", "from", "give", "had", "has", "have",
    "here", "how", "however", "i", "if", "in", "into", "is", "it", "its", "just",
    "many", "may", "me", "might", "more", "most", "much", "must", "my", "neither",
    "no", "nor", "not", "now", "of", "on", "only", "or", "other", "our", "out",
    "over", "own", "please", "same", "several", "shall", "should", "show", "since",
    "so", "some", "still", "such", "tell", "than", "that", "the", "their", "them",
    "then", "there", "these", "this", "those", "through", "to", "too", "under",
    "up", "upon", "us", "very", "was", "we", "were", "what", "when", "where",
    "whether", "which", "while", "who", "whom", "whose", "why", "will", "with",
    "within", "without", "would", "yet", "you", "your",
})

CJK_STOP_CHARS = frozenset(
    "的了是在有和与及或把被让给向从到对在着过吗呢吧啊呀哦喔呗嘛啦这那之其并而但又也还就都只各每某"
)

STOP_BIGRAMS = frozenset({
    "的是", "是在", "什么", "怎么", "如何", "可以", "需要", "一个", "这个", "那个",
    "我们", "他们", "你们", "以及", "并且", "或者", "是否", "有哪", "哪些", "多少",
    "为什", "么样", "如果", "因为", "所以", "但是", "进行", "么处",
})

_STOP_QUERY_PHRASE_RE = re.compile(
    r"(?:为什么|是什么|什么是|可不可以|能不能|是不是|怎么|如何|哪些|多少|是否|以及|并且|或者|我们|他们|这个|那个|一个)"
)

_MODAL_PARTICLE_SUFFIX_RE = re.compile(
    r"(?<![网贴酒泥氧水唱茶泡咖])[吧呢吗呀啊呗嘛啦喔哦]+(?=$|[？?！!，,。；;：:\s”\"’'])"
)

_WIKI_FOOTER_HEADINGS = frozenset({
    "来源", "参考来源", "引用来源", "资料来源", "数据来源", "关联页面", "相关页面", "延伸阅读", "参见",
    "sources", "references", "related pages", "see also", "citations", "further reading",
})

_NUMERIC_SLOT_RE = re.compile(
    r"(?:^|(?<![A-Za-z0-9_]))"
    r"([$¥€£])?"
    r"(-?\d+(?:,\d{3})*(?:\.\d+)?)"
    r"\s*(%|‰|mm|cm|km|m|ms|us|ns|s|min|hr|h|hz|khz|mhz|ghz|gb|mb|kb|tb|"
    r"kv|mv|vdc|vac|v|ka|ma|ua|a|kw|mw|w|kn|mn|n|mpa|kpa|pa|bar|kg|mg|g|mk|db|fps|rps|qps|"
    r"c|f|k|usd|eur|cny|rmb|million|billion|thousand|trillion|"
    r"亿元|万元|美元|元|千|万|亿|年|月|日|天|号|条|款|项|页|倍|次|个|台|套|岁|人)?"
    r"(?![A-Za-z0-9_])",
    re.I,
)


def extract_numeric_tokens(text: str) -> set[str]:
    """Extract normalized numeric/unit slots (``'val|unit'``) for conflict-safe near-dup folding."""
    if not text:
        return set()
    out: set[str] = set()
    for cur_sym, raw_num, unit in _NUMERIC_SLOT_RE.findall(text):
        num = raw_num.replace(",", "")
        if "." in num:
            num = num.rstrip("0").rstrip(".") or "0"
        u = (cur_sym or unit or "").strip().lower()
        out.add(f"{num}|{u}" if u else num)
    return out


def _split_num_slot(slot: str) -> tuple[str, str]:
    if "|" in slot:
        n, u = slot.split("|", 1)
        return n, u
    return slot, ""


def classify_numeric_relation(
    nums_a: set[str],
    nums_b: set[str],
) -> str:
    """Compare numeric slot sets from two near-duplicate texts.

    Returns one of: ``'equal'``, ``'conflict'``, ``'a_superset'``, ``'b_superset'``.
    """
    if nums_a == nums_b:
        return "equal"
    only_a = nums_a - nums_b
    only_b = nums_b - nums_a
    if only_a and only_b:
        return "conflict"

    # Strict subset/superset: check if extra explicit-unit numbers share a unit with an existing differing number
    smaller, larger, label = (
        (nums_b, nums_a, "a_superset") if only_a else (nums_a, nums_b, "b_superset")
    )
    extra = larger - smaller
    smaller_by_unit: dict[str, set[str]] = defaultdict(set)
    for tok in smaller:
        n_val, u_val = _split_num_slot(tok)
        if u_val:
            smaller_by_unit[u_val].add(n_val)
    for tok in extra:
        n_val, u_val = _split_num_slot(tok)
        if u_val and u_val in smaller_by_unit and n_val not in smaller_by_unit[u_val]:
            return "conflict"
    return label


def _is_wiki_footer_heading(heading: str) -> bool:
    if not heading:
        return False
    leaf = heading.rsplit(">", 1)[-1].strip().lower()
    return leaf in _WIKI_FOOTER_HEADINGS


def _expand_latin_token(tok: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(piece: str) -> None:
        if piece and piece not in EN_STOPWORDS and piece not in seen:
            seen.add(piece)
            out.append(piece)

    def expand_alnum_piece(p: str) -> None:
        m_u = _UNIT_SPLIT_RE.match(p)
        if m_u:
            add(m_u.group(1))
            add(m_u.group(2))
        m_a = _ALPHA_NUM_SPLIT_RE.match(p)
        if m_a:
            add(m_a.group(1))
            add(m_a.group(2))
        # Handle mixed alpha+digit+alpha codes (e.g. `snk908x`, `k908x`, `yolov8x`)
        if re.search(r"[a-z]", p) and re.search(r"\d", p):
            for seg in re.findall(r"[a-z]{2,}|\d{2,}", p):
                add(seg)
            for tail in re.findall(r"[a-z]\d{2,}[a-z]?|\d{2,}[a-z]+", p):
                add(tail)

    add(tok)
    parts = [x for x in re.split(r"[.\-/+_]+", tok) if x]
    if len(parts) > 1:
        compact = "".join(parts)
        if len(compact) >= 2:
            add(compact)
            expand_alnum_piece(compact)
        for p in parts:
            add(p)
            expand_alnum_piece(p)
    else:
        expand_alnum_piece(tok)
    return out


def tokenize(text: str) -> list[str]:
    """Bilingual document tokenizer (English words/codes + CJK bigrams)."""
    if not text:
        return []
    out: list[str] = []
    low = text.lower()
    for m in LATIN_NUM_RE.finditer(low):
        out.extend(_expand_latin_token(m.group(0)))
    for m in NUM_MEASURE_RE.finditer(low):
        out.append(m.group(1) + m.group(2))
    for m in _NUM_UNIT_SPACE_RE.finditer(low):
        out.append(m.group(1) + m.group(2))
    for run in CJK_RUN_RE.findall(low):
        if len(run) == 1:
            if run not in CJK_STOP_CHARS:
                out.append(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in STOP_BIGRAMS:
                out.append(bg)
    return out


def tokenize_query(query: str) -> tuple[list[str], list[set[str]]]:
    """Query tokenizer returning ``(tokens, concept_groups)``."""
    if not query:
        return [], []
    low = query.lower()
    out: list[str] = []
    groups: list[set[str]] = []

    for m in LATIN_NUM_RE.finditer(low):
        expanded = _expand_latin_token(m.group(0))
        if expanded:
            out.extend(expanded)
            groups.append(set(expanded))
    for m in NUM_MEASURE_RE.finditer(low):
        comp = m.group(1) + m.group(2)
        out.append(comp)
        groups.append({comp})
    for m in _NUM_UNIT_SPACE_RE.finditer(low):
        num_s, unit_s = m.group(1), m.group(2)
        comp = num_s + unit_s
        if comp not in out:
            out.append(comp)
        groups.append({comp, num_s, unit_s})

    cleaned = _MODAL_PARTICLE_SUFFIX_RE.sub(" ", low)
    cleaned = _STOP_QUERY_PHRASE_RE.sub(" ", cleaned)
    for run in CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            if run not in CJK_STOP_CHARS:
                out.append(run)
                groups.append({run})
            continue
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in STOP_BIGRAMS:
                out.append(bg)
                groups.append({bg})
    return out, groups


def encode_fts_token(tok: str) -> str:
    return (
        tok.replace("_", "_u_")
        .replace("/", "_s_")
        .replace("-", "_d_")
        .replace(".", "_p_")
        .replace("+", "_a_")
    )


MAX_ACL_INDEX_DEPTH = 10


def _normalize_acl_prefix(prefix: str) -> str:
    clean = prefix.replace("\\", "/").strip()
    clean = clean.rstrip("*").rstrip("/").strip("/")
    parts = [p for p in clean.split("/") if p and p != "."]
    return "/".join(parts).lower()


def encode_acl_prefix_token(prefix: str) -> str:
    norm = _normalize_acl_prefix(prefix)
    if not norm:
        return "acl_all"
    # Sanitize any non-ASCII / punctuation so `tokenize='ascii'` treats each prefix as a single exact token
    hex_or_ascii = "".join(ch if ("a" <= ch <= "z" or "0" <= ch <= "9" or ch in "_/-.+") else f"x{ord(ch):x}" for ch in norm)
    return "acl_p_" + encode_fts_token(hex_or_ascii)


def source_acl_prefix_tokens(source: str, *, max_depth: int = MAX_ACL_INDEX_DEPTH) -> list[str]:
    """Emit root wildcard + ancestor directory/file prefix tokens for C-level FTS5 ACL filtering."""
    norm = _normalize_acl_prefix(source)
    if not norm:
        return ["acl_all"]
    parts = norm.split("/")
    out = ["acl_all"]
    limit = min(len(parts), max_depth)
    for depth in range(1, limit + 1):
        out.append(encode_acl_prefix_token("/".join(parts[:depth])))
    return out


@dataclass(frozen=True)
class ACLFilter:
    """Pre-compiled, hot-reload-safe ACL filter pushed into SQLite FTS5 before `LIMIT`."""

    allow_all: bool = False
    deny_all: bool = False
    allow_tokens: tuple[str, ...] = ()
    deny_tokens: tuple[str, ...] = ()
    exact_fts: bool = True
    predicate: Callable[[str], bool] | None = None

    def allows_source(self, source: str) -> bool:
        if self.allow_all:
            return True
        if self.deny_all:
            return False
        if self.predicate is not None:
            return self.predicate(source)
        src_toks = set(source_acl_prefix_tokens(source))
        if self.deny_tokens and (src_toks & set(self.deny_tokens)):
            return False
        if self.allow_tokens:
            return bool(src_toks & set(self.allow_tokens))
        return False

    def wrap_fts_query(self, lexical_expr: str, *, scoped_cols: bool) -> str:
        base = f"({{head body}} : ({lexical_expr}))" if scoped_cols else f"({lexical_expr})"
        if not scoped_cols or self.allow_all or not self.exact_fts:
            return base
        allow_part = " OR ".join(self.allow_tokens) if self.allow_tokens else "acl_none"
        expr = f"{base} AND (acl_pfx : ({allow_part}))"
        if self.deny_tokens:
            deny_part = " OR ".join(self.deny_tokens)
            expr = f"{expr} NOT (acl_pfx : ({deny_part}))"
        return expr


class SearchCandidateBackend(Protocol):
    """Zero-dependency candidate-ID seam for optional hybrid RRF or enterprise federation."""

    def fetch_candidates(
        self,
        query: str,
        weighted_tokens: dict[str, float],
        *,
        limit: int = 32,
    ) -> list[Any]: ...


class HttpCandidateBackend:
    """Stdlib `urllib.request` client for optional remote vector/sparse/federated candidate generation."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        timeout: float = 1.5,
        headers: dict[str, str] | None = None,
        rrf_k: int = 60,
        rrf_scale: float = 180.0,
        semantic_floor: float = 3.2,
    ):
        self.endpoint_url = endpoint_url.strip()
        self.timeout = max(0.1, float(timeout))
        self.headers = dict(headers or {})
        self.rrf_k = max(1, int(rrf_k))
        self.rrf_scale = float(rrf_scale)
        self.semantic_floor = float(semantic_floor)

    def fetch_candidates(
        self,
        query: str,
        weighted_tokens: dict[str, float],
        *,
        limit: int = 32,
    ) -> list[Any]:
        if not self.endpoint_url:
            return []
        payload = json.dumps(
            {"query": query, "tokens": weighted_tokens, "limit": int(limit)},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint_url,
            data=payload,
            headers={"Content-Type": "application/json", **self.headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, urllib.error.URLError, ValueError):
            return []
        if isinstance(data, dict):
            cands = data.get("candidates")
            return list(cands) if isinstance(cands, list) else []
        return list(data) if isinstance(data, list) else []


def _is_cjk_bigram(tok: str) -> bool:
    return len(tok) == 2 and "\u4e00" <= tok[0] <= "\u9fff" and "\u4e00" <= tok[1] <= "\u9fff"


def _chained_cjk_pairs(ordered_tokens: list[str]) -> list[tuple[str, str]]:
    """Return adjacent overlapping CJK bigram pairs `(b0, b1)` (`b0[1] == b1[0]`) representing >=3-char compounds."""
    cjk_seq = [t for t in ordered_tokens if _is_cjk_bigram(t)]
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for i in range(len(cjk_seq) - 1):
        a, b = cjk_seq[i], cjk_seq[i + 1]
        if a[1] == b[0] and (a, b) not in seen:
            seen.add((a, b))
            pairs.append((a, b))
    return pairs


def _detect_bridge_bigrams(ordered_tokens: list[str], q_df: dict[str, int], n_sources: int) -> set[str]:
    """Identify low-DF cross-word transition bigrams flanked by established domain bigrams."""
    if n_sources < 5:
        return set()
    cjk_seq = [t for t in ordered_tokens if _is_cjk_bigram(t)]
    bridges: set[str] = set()
    for i in range(1, len(cjk_seq) - 1):
        left, mid, right = cjk_seq[i - 1], cjk_seq[i], cjk_seq[i + 1]
        if left[1] == mid[0] and mid[1] == right[0]:
            df_l = q_df.get(left, 0)
            df_m = q_df.get(mid, 0)
            df_r = q_df.get(right, 0)
            if df_m <= 1 and df_l >= 3 and df_r >= 3 and df_m * 3 <= min(df_l, df_r):
                bridges.add(mid)
    return bridges


def _prune_stage1_probe_tokens(
    probe_tokens: list[str],
    q_df: dict[str, int],
    n_sources: int,
    *,
    max_df_ratio: float = 0.25,
    min_sources: int = 30,
) -> list[str]:
    """Corpus-guarded pruning of ultra-high-DF CJK bigrams from Stage-1 `OR` scans."""
    if n_sources < min_sources or len(probe_tokens) <= 2:
        return probe_tokens
    anchors = [
        t for t in probe_tokens
        if not _is_cjk_bigram(t) or (q_df.get(t, 0) / n_sources) <= max_df_ratio
    ]
    if not anchors:
        # All tokens are high-DF CJK bigrams: keep at least the 2 most selective tokens
        ranked = sorted(probe_tokens, key=lambda t: (q_df.get(t, n_sources), t))
        return ranked[: max(2, min(4, len(ranked)))]
    if len(anchors) >= 2:
        return anchors
    # Preserve a >=2 token floor by keeping the next lowest-DF token alongside the single anchor
    rest = sorted((t for t in probe_tokens if t not in anchors), key=lambda t: (q_df.get(t, n_sources), t))
    return [*anchors, *rest[: 2 - len(anchors)]]


_LAYER_ROOT_NAMES = frozenset({"sources", "史料", "mirrors", "史料_md", "wiki", "知识库", "notes", "记忆"})


_FILE_EXT_RE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|md|txt|csv|html?)(?![a-z0-9])", re.I)
_COMPACT_KEY_STRIP_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def _source_filename_tokens(source: str) -> list[str]:
    if not source:
        return []
    p = PurePosixPath(source.replace("\\", "/"))
    parts = [seg for seg in p.parts if seg and seg != "."]
    if parts and parts[0] in _LAYER_ROOT_NAMES:
        parts = parts[1:]
    if not parts:
        return []
    parts[-1] = PurePosixPath(parts[-1]).stem
    return tokenize(" ".join(parts))


def _compact_filename_key(text: str) -> str:
    if not text:
        return ""
    cleaned = _FILE_EXT_RE.sub("", text.lower())
    return _COMPACT_KEY_STRIP_RE.sub("", cleaned)


def _source_stem_info(source: str) -> tuple[str, set[str]]:
    if not source:
        return "", set()
    stem = PurePosixPath(source.replace("\\", "/")).stem
    return _compact_filename_key(stem), set(tokenize(stem))


def _filename_match_multiplier(
    source: str,
    q_tok_set: set[str],
    q_compact: str,
) -> float:
    if not q_compact or not source:
        return 1.0
    stem_compact, stem_toks = _source_stem_info(source)
    if len(stem_compact) < 6:
        return 1.0
    if stem_compact in q_compact or (len(q_compact) >= 8 and q_compact == stem_compact):
        return 2.8 if len(stem_compact) >= 8 else 2.2
    if len(stem_toks) >= 4 and q_tok_set:
        shared = len(stem_toks & q_tok_set)
        overlap = shared / len(stem_toks)
        if overlap >= 0.75 and shared >= 4:
            return 1.8 + 0.6 * min(1.0, (overlap - 0.75) / 0.25)
    return 1.0


def load_exclude_patterns(vault: Path | str) -> tuple[str, ...]:
    cfg = VaultConfig.load(vault)
    env_raw = os.environ.get("WCTX_EXCLUDE_SOURCES", "").strip()
    env_pats = tuple(x.strip() for x in env_raw.split(",") if x.strip()) if env_raw else ()
    return tuple(dict.fromkeys([*cfg.exclude_patterns, *env_pats]))


def is_excluded_source(source: str, patterns: tuple[str, ...]) -> bool:
    if not source or not patterns:
        return False
    low = source.lower()
    return any(p.lower() in low for p in patterns)


def _compute_distinctive_groups(
    groups: list[set[str]],
    q_idf: dict[str, float],
    q_df: dict[str, int],
    n_sources: int,
    idf_ratio: float,
    *,
    bridge_bigrams: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[set[str]], set[str]]:
    if not q_idf:
        return [], set()
    if n_sources >= 20:
        stable = [v for t, v in q_idf.items() if q_df.get(t, 0) >= 2 and t not in bridge_bigrams]
        max_idf = max(stable) if stable else max(q_idf.values())
    else:
        non_bridge = [v for t, v in q_idf.items() if t not in bridge_bigrams]
        max_idf = max(non_bridge) if non_bridge else max(q_idf.values())
    thresh = max_idf * idf_ratio
    dist_groups: list[set[str]] = []
    dist_tokens: set[str] = set()
    seen: set[frozenset[str]] = set()
    for grp in groups:
        matched = {t for t in grp if t in q_idf and q_idf[t] >= thresh and t not in bridge_bigrams}
        if not matched:
            continue
        fz = frozenset(matched)
        if fz in seen:
            continue
        seen.add(fz)
        dist_groups.append(matched)
        dist_tokens.update(matched)
    return dist_groups, dist_tokens


def _dedup_per_source(
    scored_items: list[tuple[int, float, dict]],
    *,
    k: int,
    max_per_source: int,
) -> list[tuple[int, float, dict]]:
    if k <= 0 or not scored_items:
        return []
    picked: list[tuple[int, float, dict]] = []
    counts: dict[str, int] = defaultdict(int)
    deferred: list[tuple[int, float, dict]] = []
    for item in scored_items:
        src = item[2].get("source") or ""
        if counts[src] < max_per_source:
            picked.append(item)
            counts[src] += 1
            if len(picked) >= k:
                return picked
        else:
            deferred.append(item)
    for item in deferred:
        if len(picked) >= k:
            break
        picked.append(item)
    return picked


# -- SQLite FTS5 Builder ---------------------------------------------------- #


def _supports_contentless_delete() -> bool:
    """Return True when SQLite >= 3.43 supports FTS5 `content='', contentless_delete=1`."""
    if sqlite3.sqlite_version_info < (3, 43, 0):
        return False
    return os.environ.get("WCTX_FTS5_CONTENTLESS", "1").strip().lower() not in {"0", "false", "no", "off"}


def _wiki_schema_sql(contentless: bool = False) -> str:
    fts_opts = "tokenize='ascii', content='', contentless_delete=1" if contentless else "tokenize='ascii'"
    return f"""
CREATE TABLE wiki_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE wiki_vocab (tok TEXT PRIMARY KEY, df_sources INTEGER NOT NULL);
CREATE TABLE wiki_units (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    heading TEXT NOT NULL,
    table_header TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    freshness TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    dl INTEGER NOT NULL,
    tf_z BLOB NOT NULL,
    text_z BLOB NOT NULL
);
CREATE VIRTUAL TABLE fts_wiki USING fts5(tokens, {fts_opts});
"""


_WIKI_SCHEMA_SQL = _wiki_schema_sql(False)


def _populate_wiki_tables(con: sqlite3.Connection, wiki_rows: list[dict]) -> None:
    """Populate Layer-3 Wiki tables (`wiki_units`, `fts_wiki`, `wiki_meta`, `wiki_vocab`)."""
    w_source_sets: dict[str, set[str]] = defaultdict(set)
    all_w_sources: set[str] = set()
    total_w_dl = 0

    for wid, row in enumerate(wiki_rows, 1):
        wsrc = row.get("source") or ""
        all_w_sources.add(wsrc)
        title = row.get("title") or ""
        heading = row.get("heading") or ""
        text = row.get("text") or ""
        body_toks = tokenize(text)
        head_toks = tokenize(f"{title} {heading}")

        tf_w: dict[str, float] = defaultdict(float)
        for t in body_toks:
            tf_w[t] += 1.0
        for t in head_toks:
            tf_w[t] += BM25Index.HEADING_BOOST

        dl_w = max(1, len(body_toks) + len(head_toks))
        total_w_dl += dl_w
        for t in tf_w:
            w_source_sets[t].add(wsrc)

        con.execute(
            "INSERT INTO wiki_units VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                wid,
                wsrc,
                title,
                heading,
                row.get("table_header") or "",
                row.get("line_start"),
                row.get("line_end"),
                row.get("freshness") or "unverified",
                json.dumps(row.get("sources") or [], ensure_ascii=False),
                dl_w,
                zlib.compress(json.dumps(tf_w, separators=(",", ":")).encode("utf-8"), level=3),
                zlib.compress(text.encode("utf-8"), level=3),
            ),
        )
        fts_toks = " ".join(encode_fts_token(t) for t in (*head_toks, *body_toks))
        con.execute("INSERT INTO fts_wiki(rowid, tokens) VALUES (?, ?)", (wid, fts_toks))

    avg_w_dl = (total_w_dl / len(wiki_rows)) if wiki_rows else 1.0
    con.executemany(
        "INSERT INTO wiki_meta VALUES (?, ?)",
        [
            ("n_units", str(len(wiki_rows))),
            ("n_sources", str(len(all_w_sources))),
            ("avg_len", f"{avg_w_dl:.4f}"),
        ],
    )
    con.executemany(
        "INSERT INTO wiki_vocab VALUES (?, ?)",
        [(tok, len(srcs)) for tok, srcs in w_source_sets.items()],
    )


def refresh_wiki_fts_sqlite(prev_db_path: Path, db_path: Path, wiki_rows: list[dict]) -> None:
    """Clone an immutable SQLite FTS5 snapshot and refresh ONLY the Layer-3 Wiki tables."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(f".{db_path.name}.tmp-{os.getpid()}")
    tmp_db.unlink(missing_ok=True)
    shutil.copy2(prev_db_path, tmp_db)

    with closing(sqlite3.connect(str(tmp_db))) as con:
        con.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            DROP TABLE IF EXISTS fts_wiki;
            DROP TABLE IF EXISTS wiki_units;
            DROP TABLE IF EXISTS wiki_vocab;
            DROP TABLE IF EXISTS wiki_meta;
            """
            + _wiki_schema_sql(_supports_contentless_delete())
        )
        _populate_wiki_tables(con, wiki_rows)
        con.commit()

    replace_with_retry(tmp_db, db_path)


def build_fts_sqlite(
    db_path: Path,
    layer2_rows: list[dict],
    wiki_rows: list[dict],
    *,
    doc_meta_rows: list[dict] | None = None,
    doc_targets_rows: list[tuple[str, str, str]] | None = None,
    doc_links_rows: list[tuple[str, str, str]] | None = None,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(f".{db_path.name}.tmp-{os.getpid()}")
    tmp_db.unlink(missing_ok=True)
    use_cl = _supports_contentless_delete()
    fts_units_opts = "tokenize='ascii', content='', contentless_delete=1" if use_cl else "tokenize='ascii'"

    with closing(sqlite3.connect(str(tmp_db))) as con:
        con.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE vocab (tok TEXT PRIMARY KEY, df_sources INTEGER NOT NULL);
            CREATE TABLE doc_meta (
                source TEXT PRIMARY KEY,
                meta_line_start INTEGER NOT NULL,
                meta_line_end INTEGER NOT NULL,
                title TEXT NOT NULL,
                fields_text TEXT NOT NULL
            );
            CREATE TABLE doc_targets (
                target_key TEXT NOT NULL,
                target_kind TEXT NOT NULL,
                target_source TEXT NOT NULL
            );
            CREATE INDEX idx_doc_targets_key ON doc_targets(target_key);
            CREATE TABLE doc_links (
                src_source TEXT NOT NULL,
                target_key TEXT NOT NULL,
                edge_type TEXT NOT NULL
            );
            CREATE INDEX idx_doc_links_src ON doc_links(src_source);
            CREATE TABLE doc_link_candidates (
                target_key TEXT PRIMARY KEY,
                cnt INTEGER NOT NULL,
                is_singleton INTEGER NOT NULL
            );
            CREATE TABLE units (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                heading TEXT NOT NULL,
                table_header TEXT NOT NULL,
                line_start INTEGER,
                line_end INTEGER,
                page_num INTEGER,
                mirror TEXT NOT NULL,
                dl INTEGER NOT NULL,
                tf_z BLOB NOT NULL,
                body_toks_z BLOB NOT NULL,
                text_z BLOB NOT NULL
            );
            CREATE INDEX idx_units_source ON units(source);
            """
            + f"CREATE VIRTUAL TABLE fts_units USING fts5(head, body, acl_pfx, {fts_units_opts});\n"
            + _wiki_schema_sql(use_cl)
        )

        # Populate Layer-2 primary source units
        l2_source_sets: dict[str, set[str]] = defaultdict(set)
        all_l2_sources: set[str] = set()
        total_dl = 0

        for uid, row in enumerate(layer2_rows, 1):
            src = row.get("source") or ""
            all_l2_sources.add(src)
            heading = row.get("heading") or ""
            text = row.get("text") or ""
            body_toks = tokenize(text)
            head_toks = tokenize(heading)
            fname_toks = _source_filename_tokens(src)

            tf: dict[str, float] = defaultdict(float)
            for t in body_toks:
                tf[t] += 1.0
            for t in head_toks:
                tf[t] += BM25Index.HEADING_BOOST
            for t in fname_toks:
                tf[t] += BM25Index.FILENAME_BOOST

            dl = max(1, len(body_toks) + len(head_toks))
            total_dl += dl
            for t in tf:
                l2_source_sets[t].add(src)

            body_set_list = sorted(set(body_toks) | set(head_toks) | set(fname_toks))
            con.execute(
                "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uid,
                    row.get("kind") or "section",
                    src,
                    heading,
                    row.get("table_header") or "",
                    row.get("line_start"),
                    row.get("line_end"),
                    row.get("page_num"),
                    row.get("mirror") or "",
                    dl,
                    zlib.compress(json.dumps(tf, separators=(",", ":")).encode("utf-8"), level=3),
                    zlib.compress(json.dumps(body_set_list, separators=(",", ":")).encode("utf-8"), level=3),
                    zlib.compress(text.encode("utf-8"), level=3),
                ),
            )
            fts_head = " ".join(encode_fts_token(t) for t in (*head_toks, *fname_toks))
            fts_body = " ".join(encode_fts_token(t) for t in body_toks)
            fts_acl = " ".join(source_acl_prefix_tokens(src))
            con.execute(
                "INSERT INTO fts_units(rowid, head, body, acl_pfx) VALUES (?, ?, ?, ?)",
                (uid, fts_head, fts_body, fts_acl),
            )

        avg_dl = (total_dl / len(layer2_rows)) if layer2_rows else 1.0
        con.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("n_units", str(len(layer2_rows))),
                ("n_sources", str(len(all_l2_sources))),
                ("avg_len", f"{avg_dl:.4f}"),
                ("total_dl", str(total_dl)),
                ("fts_contentless", "1" if use_cl else "0"),
            ],
        )
        con.executemany(
            "INSERT INTO vocab VALUES (?, ?)",
            [(tok, len(srcs)) for tok, srcs in l2_source_sets.items()],
        )
        if doc_meta_rows:
            con.executemany(
                "INSERT OR REPLACE INTO doc_meta VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        str(r.get("source") or ""),
                        int(r.get("meta_line_start") or 0),
                        int(r.get("meta_line_end") or 0),
                        str(r.get("title") or ""),
                        str(r.get("fields_text") or ""),
                    )
                    for r in doc_meta_rows
                    if r.get("source")
                ],
            )
        if doc_targets_rows:
            con.executemany(
                "INSERT INTO doc_targets (target_key, target_kind, target_source) VALUES (?, ?, ?)",
                [(str(k), str(kd), str(src)) for k, kd, src in doc_targets_rows if k and src],
            )
            con.execute(
                "INSERT INTO doc_link_candidates (target_key, cnt, is_singleton) "
                "SELECT target_key, COUNT(DISTINCT target_source), "
                "CASE WHEN COUNT(DISTINCT target_source) = 1 THEN 1 ELSE 0 END "
                "FROM doc_targets GROUP BY target_key"
            )
        if doc_links_rows:
            con.executemany(
                "INSERT INTO doc_links (src_source, target_key, edge_type) VALUES (?, ?, ?)",
                [(str(src), str(k), str(et)) for src, k, et in doc_links_rows if src and k and et],
            )

        # Populate Layer-3 Wiki units
        _populate_wiki_tables(con, wiki_rows)
        con.commit()

    replace_with_retry(tmp_db, db_path)


def _clone_sqlite_file(src: Path, dst: Path) -> None:
    """Fast clone via APFS `cp -c` on macOS when supported, else sequential `copyfile`."""
    dst.unlink(missing_ok=True)
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["cp", "-c", str(src), str(dst)], capture_output=True, check=False)
            if proc.returncode == 0 and dst.is_file():
                return
        except OSError:
            pass
        dst.unlink(missing_ok=True)
    shutil.copyfile(src, dst)


def update_fts_sqlite_incremental(
    prev_db_path: Path,
    db_path: Path,
    *,
    removed_sources: Iterable[str],
    added_l2_rows: list[dict],
    doc_meta_rows: list[dict] | None = None,
    doc_targets_rows: list[tuple[str, str, str]] | None = None,
    doc_links_rows: list[tuple[str, str, str]] | None = None,
    wiki_rows: list[dict] | None = None,
) -> None:
    """Clone an immutable SQLite FTS5 snapshot and apply exact Layer-2 per-source deltas."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(f".{db_path.name}.tmp-{os.getpid()}")
    _clone_sqlite_file(prev_db_path, tmp_db)

    rm_sources = list(dict.fromkeys(str(s) for s in removed_sources if s))
    added_sources_set = {str(r.get("source") or "") for r in added_l2_rows if r.get("source")}
    edge_replace_sources = list(dict.fromkeys([*rm_sources, *sorted(added_sources_set)]))

    with closing(sqlite3.connect(str(tmp_db))) as con:
        con.execute("PRAGMA journal_mode = OFF;")
        con.execute("PRAGMA synchronous = OFF;")

        meta_map = dict(con.execute("SELECT key, value FROM meta").fetchall())
        n_units = int(meta_map.get("n_units") or 0)
        n_sources = int(meta_map.get("n_sources") or 0)
        if "total_dl" in meta_map:
            total_dl = int(meta_map["total_dl"])
        else:
            total_dl = int(con.execute("SELECT COALESCE(SUM(dl), 0) FROM units").fetchone()[0])

        vocab_delta: dict[str, int] = defaultdict(int)
        removed_src_count = 0

        for src in rm_sources:
            old_rows = con.execute(
                "SELECT id, dl, body_toks_z FROM units WHERE source = ?", (src,)
            ).fetchall()
            if old_rows:
                removed_src_count += 1
                old_src_toks: set[str] = set()
                old_ids: list[int] = []
                for uid, dl, btz in old_rows:
                    old_ids.append(int(uid))
                    total_dl -= int(dl)
                    n_units -= 1
                    old_src_toks.update(json.loads(zlib.decompress(btz).decode("utf-8")))
                for tok in old_src_toks:
                    vocab_delta[tok] -= 1
                for i in range(0, len(old_ids), 400):
                    chunk = old_ids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    con.execute(f"DELETE FROM fts_units WHERE rowid IN ({ph})", chunk)
                    con.execute(f"DELETE FROM units WHERE id IN ({ph})", chunk)
            con.execute("DELETE FROM doc_meta WHERE source = ?", (src,))
            con.execute("DELETE FROM doc_targets WHERE target_source = ?", (src,))
            con.execute("DELETE FROM doc_links WHERE src_source = ?", (src,))

        for src in added_sources_set:
            if src not in rm_sources:
                con.execute("DELETE FROM doc_meta WHERE source = ?", (src,))
                con.execute("DELETE FROM doc_targets WHERE target_source = ?", (src,))
                con.execute("DELETE FROM doc_links WHERE src_source = ?", (src,))

        next_id = int(con.execute("SELECT COALESCE(MAX(id), 0) FROM units").fetchone()[0]) + 1
        new_toks_by_src: dict[str, set[str]] = defaultdict(set)
        for row in added_l2_rows:
            src = row.get("source") or ""
            heading = row.get("heading") or ""
            text = row.get("text") or ""
            body_toks = tokenize(text)
            head_toks = tokenize(heading)
            fname_toks = _source_filename_tokens(src)

            tf: dict[str, float] = defaultdict(float)
            for t in body_toks:
                tf[t] += 1.0
            for t in head_toks:
                tf[t] += BM25Index.HEADING_BOOST
            for t in fname_toks:
                tf[t] += BM25Index.FILENAME_BOOST

            dl = max(1, len(body_toks) + len(head_toks))
            total_dl += dl
            n_units += 1
            body_set_list = sorted(set(body_toks) | set(head_toks) | set(fname_toks))
            new_toks_by_src[src].update(body_set_list)

            con.execute(
                "INSERT INTO units VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    next_id,
                    row.get("kind") or "section",
                    src,
                    heading,
                    row.get("table_header") or "",
                    row.get("line_start"),
                    row.get("line_end"),
                    row.get("page_num"),
                    row.get("mirror") or "",
                    dl,
                    zlib.compress(json.dumps(tf, separators=(",", ":")).encode("utf-8"), level=3),
                    zlib.compress(json.dumps(body_set_list, separators=(",", ":")).encode("utf-8"), level=3),
                    zlib.compress(text.encode("utf-8"), level=3),
                ),
            )
            fts_head = " ".join(encode_fts_token(t) for t in (*head_toks, *fname_toks))
            fts_body = " ".join(encode_fts_token(t) for t in body_toks)
            fts_acl = " ".join(source_acl_prefix_tokens(src))
            con.execute(
                "INSERT INTO fts_units(rowid, head, body, acl_pfx) VALUES (?, ?, ?, ?)",
                (next_id, fts_head, fts_body, fts_acl),
            )
            next_id += 1

        for src, tset in new_toks_by_src.items():
            for tok in tset:
                vocab_delta[tok] += 1

        n_sources = max(0, n_sources - removed_src_count + len(new_toks_by_src))
        avg_dl = (total_dl / n_units) if n_units else 1.0

        for tok, delta in vocab_delta.items():
            if delta == 0:
                continue
            vrow = con.execute("SELECT df_sources FROM vocab WHERE tok = ?", (tok,)).fetchone()
            new_df = (int(vrow[0]) if vrow is not None else 0) + delta
            if new_df <= 0:
                if vrow is not None:
                    con.execute("DELETE FROM vocab WHERE tok = ?", (tok,))
            elif vrow is None:
                con.execute("INSERT INTO vocab VALUES (?, ?)", (tok, new_df))
            else:
                con.execute("UPDATE vocab SET df_sources = ? WHERE tok = ?", (new_df, tok))

        con.executemany(
            "INSERT OR REPLACE INTO meta VALUES (?, ?)",
            [
                ("n_units", str(n_units)),
                ("n_sources", str(n_sources)),
                ("avg_len", f"{avg_dl:.4f}"),
                ("total_dl", str(total_dl)),
            ],
        )

        if doc_meta_rows:
            con.executemany(
                "INSERT OR REPLACE INTO doc_meta VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        str(r.get("source") or ""),
                        int(r.get("meta_line_start") or 0),
                        int(r.get("meta_line_end") or 0),
                        str(r.get("title") or ""),
                        str(r.get("fields_text") or ""),
                    )
                    for r in doc_meta_rows
                    if r.get("source")
                ],
            )
        if doc_targets_rows:
            con.executemany(
                "INSERT INTO doc_targets (target_key, target_kind, target_source) VALUES (?, ?, ?)",
                [(str(k), str(kd), str(src)) for k, kd, src in doc_targets_rows if k and src],
            )
        if doc_links_rows:
            con.executemany(
                "INSERT INTO doc_links (src_source, target_key, edge_type) VALUES (?, ?, ?)",
                [(str(src), str(k), str(et)) for src, k, et in doc_links_rows if src and k and et],
            )
        if edge_replace_sources:
            con.execute("DELETE FROM doc_link_candidates")
            con.execute(
                "INSERT INTO doc_link_candidates (target_key, cnt, is_singleton) "
                "SELECT target_key, COUNT(DISTINCT target_source), "
                "CASE WHEN COUNT(DISTINCT target_source) = 1 THEN 1 ELSE 0 END "
                "FROM doc_targets GROUP BY target_key"
            )

        if wiki_rows is not None:
            con.executescript(
                """
                DROP TABLE IF EXISTS fts_wiki;
                DROP TABLE IF EXISTS wiki_units;
                DROP TABLE IF EXISTS wiki_vocab;
                DROP TABLE IF EXISTS wiki_meta;
                """
                + _wiki_schema_sql(_supports_contentless_delete())
            )
            _populate_wiki_tables(con, wiki_rows)

        con.commit()

    replace_with_retry(tmp_db, db_path)


# -- BM25Index (SQLite FTS5 + InMemory Fallback) ---------------------------- #


def _lru_put(cache: OrderedDict, key: Any, val: Any, limit: int) -> None:
    if key in cache:
        cache.move_to_end(key)
        cache[key] = val
        return
    cache[key] = val
    while len(cache) > limit:
        cache.popitem(last=False)


class GlobalSQLiteBudget:
    """Process-wide SQLite read-connection budget tiered by soft RLIMIT_NOFILE."""

    def __init__(
        self,
        *,
        soft_nofile: int | None = None,
        on_pressure: Callable[[], int] | None = None,
    ):
        if soft_nofile is None:
            try:
                import resource

                soft_nofile = int(resource.getrlimit(resource.RLIMIT_NOFILE)[0])
            except Exception:
                soft_nofile = 512
        if soft_nofile < 0:
            soft_nofile = 4096
        self.soft_nofile = soft_nofile
        if soft_nofile >= 512:
            self.tier = "normal"
            self.total_budget = 64
            self.active_budget = 48
            self.drain_budget = 16
            self.max_loaded_vaults_cap = 48
            self.remote_socket_cap = 8
            self.errata_open_cap = 4
        elif soft_nofile >= 128:
            self.tier = "constrained"
            self.total_budget = 32
            self.active_budget = 24
            self.drain_budget = 8
            self.max_loaded_vaults_cap = 24
            self.remote_socket_cap = 4
            self.errata_open_cap = 2
        else:
            self.tier = "minimal"
            self.total_budget = 8
            self.active_budget = 6
            self.drain_budget = 2
            self.max_loaded_vaults_cap = 4
            self.remote_socket_cap = 2
            self.errata_open_cap = 1
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._in_use = 0
        self._peak_in_use = 0
        self._on_pressure = on_pressure

    def set_pressure_callback(self, cb: Callable[[], int] | None) -> None:
        with self._lock:
            self._on_pressure = cb

    def per_vault_pool_size(self, loaded_vaults_target: int) -> int:
        n = max(1, int(loaded_vaults_target))
        return max(1, min(4, self.active_budget // n))

    def unit_cache_bytes_for(self, loaded_vaults_target: int) -> int:
        n = max(1, int(loaded_vaults_target))
        return max(2 * 1024 * 1024, (256 * 1024 * 1024) // n)

    def acquire(self, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        reclaimed_once = False
        while True:
            cb: Callable[[], int] | None = None
            with self._cond:
                if self._in_use < self.total_budget:
                    self._in_use += 1
                    if self._in_use > self._peak_in_use:
                        self._peak_in_use = self._in_use
                    return
                if not reclaimed_once and self._on_pressure is not None:
                    cb = self._on_pressure
                    reclaimed_once = True
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise IndexUnavailableError(
                            f"Global SQLite FD budget exhausted ({self._in_use}/{self.total_budget}, tier={self.tier})"
                        )
                    self._cond.wait(timeout=remaining)
            if cb is not None:
                try:
                    cb()
                except Exception:
                    pass

    def release(self) -> None:
        with self._cond:
            if self._in_use > 0:
                self._in_use -= 1
            self._cond.notify_all()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tier": self.tier,
                "soft_nofile": self.soft_nofile,
                "total_budget": self.total_budget,
                "active_budget": self.active_budget,
                "drain_budget": self.drain_budget,
                "in_use": self._in_use,
                "peak_in_use": self._peak_in_use,
                "max_loaded_vaults_cap": self.max_loaded_vaults_cap,
                "remote_socket_cap": self.remote_socket_cap,
                "errata_open_cap": self.errata_open_cap,
            }


class BM25Index:
    K1 = 1.2
    B = 0.75
    HEADING_BOOST = 2.5
    FILENAME_BOOST = 1.6
    COVERAGE_ALPHA = 1.6
    COVERAGE_IDF_RATIO = 0.45
    CHAIN_COHESION_BONUS = 0.08
    MAX_CHAIN_COHESION_BONUS = 0.24
    HIGH_DF_BIGRAM_RATIO = 0.25
    HIGH_DF_PRUNE_MIN_SOURCES = 30
    MAX_READ_POOL_SIZE = 16

    def __init__(
        self,
        vault: Path | str,
        *,
        cfg: VaultConfig | None = None,
        backend: str = "auto",
        exclude_patterns: tuple[str, ...] | None = None,
        candidate_backend: SearchCandidateBackend | None = None,
        sqlite_budget: GlobalSQLiteBudget | None = None,
        pool_size: int | None = None,
        unit_cache_max_bytes: int | None = None,
    ):
        self.cfg = cfg if cfg is not None else VaultConfig.load(vault)
        self.vault = self.cfg.root
        self.exclude_patterns = (
            exclude_patterns if exclude_patterns is not None else load_exclude_patterns(self.vault)
        )
        self._backend_pref = backend
        self.backend_name = "memory"
        if candidate_backend is not None:
            self.candidate_backend: SearchCandidateBackend | None = candidate_backend
        else:
            env_cand_url = os.environ.get("WCTX_HYBRID_CANDIDATE_URL", "").strip()
            self.candidate_backend = HttpCandidateBackend(env_cand_url) if env_cand_url else None

        self._sqlite_path: Path | None = None
        self._has_acl_pfx = False
        self._has_doc_meta = False
        self._has_doc_edges = False
        self._sqlite_budget = sqlite_budget
        eff_pool = max(1, min(self.MAX_READ_POOL_SIZE, int(pool_size))) if pool_size is not None else self.MAX_READ_POOL_SIZE
        self._pool_size = eff_pool
        self._con_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=eff_pool)
        self._all_cons: set[sqlite3.Connection] = set()
        self._borrowed_cons: set[sqlite3.Connection] = set()
        self._budgeted_cons: set[sqlite3.Connection] = set()
        self._con_lock = threading.Lock()
        self._con_cond = threading.Condition(self._con_lock)
        self._closed = False

        # Thread-safe memory-bounded decoded unit stats cache & vocab df cache for SQLite backend
        self._unit_cache_lock = threading.Lock()
        self._unit_cache: OrderedDict[int, tuple[tuple, dict[str, float], set[str], int]] = OrderedDict()
        self._unit_cache_bytes = 0
        self._unit_cache_max_bytes = (
            max(2 * 1024 * 1024, int(unit_cache_max_bytes))
            if unit_cache_max_bytes is not None
            else 48 * 1024 * 1024
        )
        self._vocab_df_cache: OrderedDict[str, int] = OrderedDict()
        self._doc_meta_cache: OrderedDict[str, dict | None] = OrderedDict()
        self._doc_edges_cache: OrderedDict[str, list[tuple[str, str]]] = OrderedDict()
        self._source_stems: list[tuple[str, str]] | None = None
        self._n_sources_cached = 0

        # Memory backend fields
        self.units: list[dict] = []
        self.lengths: list[int] = []
        self.avg_len = 1.0
        self.n_sources = 0
        self.df_sources: dict[str, int] = {}
        self.postings: dict[str, dict[int, float]] = defaultdict(dict)
        self.body_tok_sets: list[set[str]] = []

        self.wiki_units: list[dict] = []
        self.wiki_lengths: list[int] = []
        self.wiki_avg_len = 1.0
        self.wiki_n_sources = 0
        self.wiki_df_sources: dict[str, int] = {}
        self.wiki_postings: dict[str, dict[int, float]] = defaultdict(dict)

        self._load()

    def _excluded(self, source: str) -> bool:
        return is_excluded_source(source, self.exclude_patterns)

    def _open_sqlite_con(self) -> tuple[sqlite3.Connection, bool]:
        assert self._sqlite_path is not None
        acquired = False
        if self._sqlite_budget is not None:
            self._sqlite_budget.acquire(timeout=2.0)
            acquired = True
        uri = f"{self._sqlite_path.resolve().as_uri()}?mode=ro&immutable=1"
        try:
            con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        except Exception:
            if acquired and self._sqlite_budget is not None:
                self._sqlite_budget.release()
            raise
        return con, acquired

    def _close_con_and_release(self, con: sqlite3.Connection, *, release_budget: bool | None = None) -> None:
        should_release = False
        if release_budget is None:
            with self._con_lock:
                should_release = con in self._budgeted_cons
                self._budgeted_cons.discard(con)
        else:
            should_release = bool(release_budget)
            if should_release:
                with self._con_lock:
                    self._budgeted_cons.discard(con)
        try:
            con.close()
        except sqlite3.Error:
            pass
        finally:
            if should_release and self._sqlite_budget is not None:
                self._sqlite_budget.release()

    def shrink_idle(self, max_keep: int = 0) -> int:
        """Close idle pooled SQLite connections down to max_keep without marking index closed."""
        keep = max(0, int(max_keep))
        to_close: list[tuple[sqlite3.Connection, bool]] = []
        with self._con_lock:
            while self._con_pool.qsize() > keep:
                try:
                    con = self._con_pool.get_nowait()
                except queue.Empty:
                    break
                self._all_cons.discard(con)
                rel = con in self._budgeted_cons
                self._budgeted_cons.discard(con)
                to_close.append((con, rel))
        for con, rel in to_close:
            self._close_con_and_release(con, release_budget=rel)
        return len(to_close)

    @contextmanager
    def _borrow_con(self) -> Iterator[sqlite3.Connection]:
        if self._sqlite_path is None or self._closed:
            raise IndexUnavailableError("SQLite index is closed or unavailable")
        try:
            con = self._con_pool.get_nowait()
            with self._con_lock:
                if self._closed:
                    self._all_cons.discard(con)
                    rel = con in self._budgeted_cons
                    self._budgeted_cons.discard(con)
                    close_rejected = True
                else:
                    self._borrowed_cons.add(con)
                    rel = False
                    close_rejected = False
            if close_rejected:
                self._close_con_and_release(con, release_budget=rel)
                raise IndexUnavailableError("SQLite index has been closed")
        except queue.Empty:
            con, acquired = self._open_sqlite_con()
            with self._con_lock:
                if self._closed:
                    close_rejected = True
                else:
                    self._all_cons.add(con)
                    self._borrowed_cons.add(con)
                    if acquired:
                        self._budgeted_cons.add(con)
                    close_rejected = False
            if close_rejected:
                self._close_con_and_release(con, release_budget=acquired)
                raise IndexUnavailableError("SQLite index has been closed")
        try:
            yield con
        finally:
            should_close = False
            rel = False
            with self._con_lock:
                self._borrowed_cons.discard(con)
                if self._closed:
                    self._all_cons.discard(con)
                    rel = con in self._budgeted_cons
                    self._budgeted_cons.discard(con)
                    should_close = True
                else:
                    try:
                        self._con_pool.put_nowait(con)
                    except queue.Full:
                        self._all_cons.discard(con)
                        rel = con in self._budgeted_cons
                        self._budgeted_cons.discard(con)
                        should_close = True
                self._con_cond.notify_all()
            if should_close:
                self._close_con_and_release(con, release_budget=rel)

    def wait_borrowed(self, timeout: float = 0.5) -> bool:
        """Wait for any currently borrowed SQLite read connections to be returned and closed."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._con_cond:
            while self._borrowed_cons:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._con_cond.wait(timeout=remaining)
            return True

    def close(self) -> None:
        idle_cons: list[tuple[sqlite3.Connection, bool]] = []
        with self._con_lock:
            self._closed = True
            while True:
                try:
                    con = self._con_pool.get_nowait()
                except queue.Empty:
                    break
                self._all_cons.discard(con)
                rel = con in self._budgeted_cons
                self._budgeted_cons.discard(con)
                idle_cons.append((con, rel))
            self._con_cond.notify_all()
        with self._unit_cache_lock:
            self._unit_cache.clear()
            self._unit_cache_bytes = 0
            self._vocab_df_cache.clear()
            self._doc_meta_cache.clear()
            self._doc_edges_cache.clear()
            self._source_stems = None
        for c, rel in idle_cons:
            self._close_con_and_release(c, release_budget=rel)

    def __enter__(self) -> BM25Index:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _put_cached_units(
        self, items: list[tuple[int, tuple, dict[str, float], set[str], int]]
    ) -> None:
        if not items or self._closed:
            return
        max_single = self._unit_cache_max_bytes // 2
        with self._unit_cache_lock:
            for uid, meta_tuple, tf_map, body_set, est_bytes in items:
                if est_bytes > max_single:
                    continue
                if uid in self._unit_cache:
                    self._unit_cache.move_to_end(uid)
                    continue
                self._unit_cache[uid] = (meta_tuple, tf_map, body_set, est_bytes)
                self._unit_cache_bytes += est_bytes
            while self._unit_cache_bytes > self._unit_cache_max_bytes and self._unit_cache:
                _, (_, _, _, evicted_bytes) = self._unit_cache.popitem(last=False)
                self._unit_cache_bytes -= evicted_bytes

    def tokens_df(self, tokens: Iterable[str]) -> dict[str, int]:
        """Batch lookup of source document frequency (`df_sources`) per token."""
        uniq = list(dict.fromkeys(t for t in tokens if t))
        if not uniq:
            return {}
        if self.backend_name != "sqlite":
            return {t: int(self.df_sources.get(t, 0)) for t in uniq}
        out: dict[str, int] = {}
        missing: list[str] = []
        with self._unit_cache_lock:
            for t in uniq:
                if t in self._vocab_df_cache:
                    out[t] = self._vocab_df_cache[t]
                else:
                    missing.append(t)
        if missing and self._sqlite_path is not None and not self._closed:
            fetched: dict[str, int] = {}
            with self._borrow_con() as con:
                for i in range(0, len(missing), 400):
                    chunk = missing[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    for tok, df in con.execute(f"SELECT tok, df_sources FROM vocab WHERE tok IN ({ph})", chunk):
                        fetched[tok] = int(df or 0)
            with self._unit_cache_lock:
                for t in missing:
                    val = fetched.get(t, 0)
                    _lru_put(self._vocab_df_cache, t, val, 4096)
                    out[t] = val
        return out

    def get_doc_metas(self, sources: Iterable[str]) -> dict[str, dict]:
        """Batch lookup of document header metadata from v2 ``doc_meta`` table (returns {} on v1/memory)."""
        uniq = list(dict.fromkeys(s for s in sources if s))
        if not uniq or self.backend_name != "sqlite" or not self._has_doc_meta or self._closed:
            return {}
        out: dict[str, dict] = {}
        missing: list[str] = []
        with self._unit_cache_lock:
            for src in uniq:
                if src in self._doc_meta_cache:
                    cached = self._doc_meta_cache[src]
                    if cached is not None:
                        out[src] = cached
                else:
                    missing.append(src)
        if missing and self._sqlite_path is not None and not self._closed:
            fetched: dict[str, dict] = {}
            with self._borrow_con() as con:
                for i in range(0, len(missing), 200):
                    chunk = missing[i : i + 200]
                    ph = ",".join("?" for _ in chunk)
                    try:
                        rows = con.execute(
                            f"SELECT source, meta_line_start, meta_line_end, title, fields_text "
                            f"FROM doc_meta WHERE source IN ({ph})",
                            chunk,
                        ).fetchall()
                    except sqlite3.Error:
                        rows = []
                    for src, ms, me, title, ftext in rows:
                        fetched[str(src)] = {
                            "source": str(src),
                            "meta_line_start": int(ms or 0),
                            "meta_line_end": int(me or 0),
                            "title": str(title or ""),
                            "fields_text": str(ftext or ""),
                        }
            with self._unit_cache_lock:
                for src in missing:
                    val = fetched.get(src)
                    _lru_put(self._doc_meta_cache, src, val, 2048)
                    if val is not None:
                        out[src] = val
        return out

    def token_df(self, token: str) -> int:
        if not token:
            return 0
        return self.tokens_df((token,)).get(token, 0)

    def token_idf(self, token: str) -> float:
        df = self.token_df(token)
        if df <= 0:
            return 0.0
        n = (self._n_sources_cached if self.backend_name == "sqlite" else self.n_sources) or 1
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def _resolve_generation_dir(self) -> Path:
        cur_file = self.cfg.index_root / "current.json"
        if cur_file.is_file():
            try:
                meta = json.loads(cur_file.read_text(encoding="utf-8"))
                gen_id = meta.get("generation_id")
                if isinstance(gen_id, str) and "/" not in gen_id and ".." not in gen_id:
                    cand = self.cfg.index_root / gen_id
                    if cand.is_dir():
                        return cand
            except (OSError, ValueError):
                pass
        return self.cfg.index_root

    def _load(self) -> None:
        gen_dir = self._resolve_generation_dir()
        db_file = gen_dir / "bm25.sqlite"
        if self._backend_pref in {"auto", "sqlite"} and db_file.is_file():
            self._sqlite_path = db_file
            try:
                with self._borrow_con() as con:
                    check_index_compatibility(gen_dir, con)
                    fts_cols = {str(r[1]) for r in con.execute("PRAGMA table_info('fts_units')").fetchall()}
                    self._has_acl_pfx = "acl_pfx" in fts_cols
                    dm_cols = {str(r[1]) for r in con.execute("PRAGMA table_info('doc_meta')").fetchall()}
                    self._has_doc_meta = {"source", "meta_line_start", "meta_line_end", "title", "fields_text"}.issubset(dm_cols)
                    dt_cols = {str(r[1]) for r in con.execute("PRAGMA table_info('doc_targets')").fetchall()}
                    dl_cols = {str(r[1]) for r in con.execute("PRAGMA table_info('doc_links')").fetchall()}
                    dc_cols = {str(r[1]) for r in con.execute("PRAGMA table_info('doc_link_candidates')").fetchall()}
                    self._has_doc_edges = (
                        {"target_key", "target_kind", "target_source"}.issubset(dt_cols)
                        and {"src_source", "target_key", "edge_type"}.issubset(dl_cols)
                        and {"target_key", "cnt", "is_singleton"}.issubset(dc_cols)
                    )
                    meta_map = dict(con.execute("SELECT key, value FROM meta").fetchall())
                    n_u = int(meta_map.get("n_units", "0"))
                    self._n_sources_cached = int(meta_map.get("n_sources", "0")) or n_u
                    w_meta = dict(con.execute("SELECT key, value FROM wiki_meta").fetchall())
                    n_w = int(w_meta.get("n_units", "0"))
            except Exception:
                self.close()
                raise
            if n_u <= 0 and n_w <= 0:
                self.close()
                raise IndexUnavailableError("Index is empty; run `wctx sync` or `wctx index` first")
            self.backend_name = "sqlite"
            return

        if self._backend_pref == "sqlite":
            raise IndexUnavailableError(f"SQLite FTS5 index missing at {db_file}")
        self._load_memory(gen_dir)

    def _load_memory(self, gen_dir: Path) -> None:
        sec_path = gen_dir / "sections.jsonl"
        page_path = gen_dir / "pages.jsonl"
        wiki_path = gen_dir / "wiki_sections.jsonl"

        sources_with_sec: set[str] = set()
        raw_l2: list[dict] = []
        if sec_path.is_file():
            with sec_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    src = row.get("source") or ""
                    if self._excluded(src):
                        continue
                    sources_with_sec.add(src)
                    raw_l2.append({
                        "kind": "section",
                        "source": src,
                        "heading": row.get("heading_path") or row.get("heading") or "",
                        "table_header": row.get("table_header") or "",
                        "line_start": row.get("line_start"),
                        "line_end": row.get("line_end"),
                        "page_num": None,
                        "mirror": row.get("mirror") or "",
                        "text": row.get("text") or "",
                    })

        if page_path.is_file():
            with page_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    src = row.get("source") or ""
                    if self._excluded(src) or src in sources_with_sec:
                        continue
                    txt = row.get("text") or ""
                    if not txt.strip():
                        continue
                    raw_l2.append({
                        "kind": "page",
                        "source": src,
                        "heading": row.get("page_label") or "",
                        "table_header": "",
                        "line_start": None,
                        "line_end": None,
                        "page_num": row.get("page_num"),
                        "mirror": row.get("mirror") or "",
                        "text": txt,
                    })

        src_sets: dict[str, set[str]] = defaultdict(set)
        all_srcs: set[str] = set()
        for idx, u in enumerate(raw_l2):
            src = u["source"]
            all_srcs.add(src)
            btoks = tokenize(u["text"])
            htoks = tokenize(u["heading"])
            ftoks = _source_filename_tokens(src)
            tf: dict[str, float] = defaultdict(float)
            for t in btoks:
                tf[t] += 1.0
            for t in htoks:
                tf[t] += self.HEADING_BOOST
            for t in ftoks:
                tf[t] += self.FILENAME_BOOST
            dl = max(1, len(btoks) + len(htoks))
            self.units.append(u)
            self.lengths.append(dl)
            self.body_tok_sets.append(set(btoks) | set(htoks) | set(ftoks))
            for tok, freq in tf.items():
                self.postings[tok][idx] = freq
                src_sets[tok].add(src)

        self.n_sources = len(all_srcs)
        self.avg_len = (sum(self.lengths) / len(self.lengths)) if self.lengths else 1.0
        self.df_sources = {t: len(s) for t, s in src_sets.items()}

        if wiki_path.is_file():
            w_src_sets: dict[str, set[str]] = defaultdict(set)
            all_w_srcs: set[str] = set()
            with wiki_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    wsrc = row.get("source") or ""
                    if self._excluded(wsrc):
                        continue
                    widx = len(self.wiki_units)
                    all_w_srcs.add(wsrc)
                    btoks = tokenize(row.get("text") or "")
                    htoks = tokenize(f"{row.get('title') or ''} {row.get('heading') or ''}")
                    tf_w: dict[str, float] = defaultdict(float)
                    for t in btoks:
                        tf_w[t] += 1.0
                    for t in htoks:
                        tf_w[t] += self.HEADING_BOOST
                    dl_w = max(1, len(btoks) + len(htoks))
                    self.wiki_units.append(row)
                    self.wiki_lengths.append(dl_w)
                    for tok, freq in tf_w.items():
                        self.wiki_postings[tok][widx] = freq
                        w_src_sets[tok].add(wsrc)
            self.wiki_n_sources = len(all_w_srcs)
            self.wiki_avg_len = (sum(self.wiki_lengths) / len(self.wiki_lengths)) if self.wiki_lengths else 1.0
            self.wiki_df_sources = {t: len(s) for t, s in w_src_sets.items()}

        if not self.units and not self.wiki_units:
            raise IndexUnavailableError("Index is empty; run `wctx sync` or `wctx index` first")

    # -- Public Search APIs ------------------------------------------------- #

    def _fetch_external_rrf_boosts(
        self,
        query_text: str,
        q_counts: dict[str, float],
        *,
        limit: int = 32,
    ) -> list[tuple[Any, float, float]]:
        if self.candidate_backend is None:
            return []
        q_str = query_text or " ".join(q_counts.keys())
        raw = self.candidate_backend.fetch_candidates(q_str, q_counts, limit=limit)
        if not raw:
            return []
        rrf_k = int(getattr(self.candidate_backend, "rrf_k", 60))
        rrf_scale = float(getattr(self.candidate_backend, "rrf_scale", 180.0))
        sem_floor = float(getattr(self.candidate_backend, "semantic_floor", 3.2))
        boosts: list[tuple[Any, float, float]] = []
        for rank, item in enumerate(raw):
            rrf_val = rrf_scale / (rrf_k + rank + 1)
            boosts.append((item, rrf_val, sem_floor))
        return boosts

    def search(
        self,
        query: str,
        *,
        k: int = 8,
        kind: str | None = None,
        max_per_source: int = 2,
        acl_filter: ACLFilter | None = None,
    ) -> list[dict]:
        if kind == "wiki":
            return self.search_wiki(query, k=k, max_per_source=max_per_source)
        q_toks, groups = tokenize_query(query)
        q_counts = {t: float(c) for t, c in Counter(q_toks).items()}
        if not q_counts and self.candidate_backend is None:
            return []
        return self.search_weighted(
            q_counts,
            groups,
            k=k,
            kind=kind,
            max_per_source=max_per_source,
            acl_filter=acl_filter,
            query_text=query,
        )

    def search_weighted(
        self,
        q_counts: dict[str, float],
        groups: list[set[str]],
        *,
        k: int = 8,
        kind: str | None = None,
        max_per_source: int = 2,
        acl_filter: ACLFilter | None = None,
        query_text: str = "",
    ) -> list[dict]:
        if k <= 0 or (not q_counts and self.candidate_backend is None):
            return []
        if acl_filter is not None and acl_filter.deny_all:
            return []
        if self.backend_name == "sqlite":
            return self._search_l2_sqlite(
                q_counts,
                groups,
                k=k,
                kind=kind,
                max_per_source=max_per_source,
                acl_filter=acl_filter,
                query_text=query_text,
            )
        return self._search_l2_memory(
            q_counts,
            groups,
            k=k,
            kind=kind,
            max_per_source=max_per_source,
            acl_filter=acl_filter,
            query_text=query_text,
        )

    def _search_l2_memory(
        self,
        q_counts: dict[str, float],
        groups: list[set[str]],
        *,
        k: int,
        kind: str | None,
        max_per_source: int,
        acl_filter: ACLFilter | None = None,
        query_text: str = "",
    ) -> list[dict]:
        if not self.units:
            return []
        n = self.n_sources or len(self.units)
        q_idf: dict[str, float] = {}
        q_df: dict[str, int] = {}
        for tok in q_counts:
            df = self.df_sources.get(tok, 0)
            if df > 0:
                q_df[tok] = df
                q_idf[tok] = math.log(1 + (n - df + 0.5) / (df + 0.5))

        ext_boosts = self._fetch_external_rrf_boosts(query_text, q_counts, limit=max(k * 2, 24))
        if not q_idf and not ext_boosts:
            return []

        ordered_q = list(q_counts)
        bridges = _detect_bridge_bigrams(ordered_q, q_df, n)
        chain_pairs = _chained_cjk_pairs(ordered_q)
        dist_groups, dist_tokens = _compute_distinctive_groups(
            groups, q_idf, q_df, n, self.COVERAGE_IDF_RATIO, bridge_bigrams=bridges
        )
        dist_group_idfs = [max(q_idf[t] for t in g) for g in dist_groups]
        dist_idf_sum = sum(dist_group_idfs) or 1.0
        scores: dict[int, float] = defaultdict(float)
        covered: dict[int, set[str]] = defaultdict(set)

        for tok, qw in q_counts.items():
            idf = q_idf.get(tok)
            if idf is None:
                continue
            eff_qw = qw * 0.35 if tok in bridges else qw
            is_dist = tok in dist_tokens
            for idx, tf in self.postings.get(tok, {}).items():
                u_meta = self.units[idx]
                if kind and u_meta.get("kind") != kind:
                    continue
                if acl_filter is not None and not acl_filter.allow_all:
                    if not acl_filter.allows_source(u_meta.get("source") or ""):
                        continue
                dl = self.lengths[idx] or 1
                denom = tf + self.K1 * (1 - self.B + self.B * dl / (self.avg_len or 1.0))
                scores[idx] += eff_qw * idf * (tf * (self.K1 + 1)) / denom
                if is_dist and tok in self.body_tok_sets[idx]:
                    covered[idx].add(tok)

        q_tok_set = set(q_counts)
        q_compact = _compact_filename_key(query_text)
        for idx in list(scores):
            cov = covered.get(idx, ())
            if dist_groups and cov:
                hit_idf = sum(
                    max(q_idf[t] for t in (g & cov))
                    for g in dist_groups
                    if g & cov
                )
                if hit_idf > 0.0:
                    scores[idx] *= 1 + self.COVERAGE_ALPHA * (hit_idf / dist_idf_sum)
            if chain_pairs:
                bset = self.body_tok_sets[idx]
                c_hits = sum(1 for a, b in chain_pairs if a in bset and b in bset)
                if c_hits:
                    scores[idx] *= 1.0 + min(self.MAX_CHAIN_COHESION_BONUS, self.CHAIN_COHESION_BONUS * c_hits)
            if q_compact and scores[idx] > 0.0:
                fname_mult = _filename_match_multiplier(self.units[idx].get("source") or "", q_tok_set, q_compact)
                if fname_mult > 1.0:
                    scores[idx] *= fname_mult

        hybrid_marked: set[int] = set()
        if ext_boosts:
            src_to_indices: dict[str, list[int]] = defaultdict(list)
            for idx, u_meta in enumerate(self.units):
                src_to_indices[u_meta.get("source") or ""].append(idx)
            for cand_ref, rrf_val, sem_floor in ext_boosts:
                resolved_idxs: list[int] = []
                if isinstance(cand_ref, int) and 1 <= cand_ref <= len(self.units):
                    resolved_idxs = [cand_ref - 1]
                elif isinstance(cand_ref, str):
                    resolved_idxs = src_to_indices.get(cand_ref, [])[:2]
                elif isinstance(cand_ref, dict):
                    cid = cand_ref.get("id")
                    csrc = str(cand_ref.get("source") or "")
                    cls = cand_ref.get("line_start")
                    if isinstance(cid, int) and 1 <= cid <= len(self.units):
                        resolved_idxs = [cid - 1]
                    elif csrc in src_to_indices:
                        pool = src_to_indices[csrc]
                        if isinstance(cls, int):
                            exact = [i for i in pool if self.units[i].get("line_start") == cls]
                            resolved_idxs = exact or pool[:1]
                        else:
                            resolved_idxs = pool[:2]
                for r_idx in resolved_idxs:
                    u_meta = self.units[r_idx]
                    src_val = u_meta.get("source") or ""
                    if self._excluded(src_val):
                        continue
                    if kind and u_meta.get("kind") != kind:
                        continue
                    if acl_filter is not None and not acl_filter.allow_all and not acl_filter.allows_source(src_val):
                        continue
                    if scores[r_idx] <= 0.0:
                        scores[r_idx] = sem_floor + rrf_val
                    else:
                        scores[r_idx] += rrf_val
                    hybrid_marked.add(r_idx)

        top_pairs = heapq.nlargest(max(k * 6, 40), scores.items(), key=lambda kv: (kv[1], -kv[0]))
        scored_meta = [(idx, sc, self.units[idx]) for idx, sc in top_pairs]
        picked = _dedup_per_source(scored_meta, k=k, max_per_source=max_per_source)
        qt_set = set(q_counts)
        out: list[dict] = []
        for idx, sc, meta in picked:
            u = dict(meta)
            u["score"] = round(sc, 4)
            u["matched"] = sorted(t for t in qt_set if idx in self.postings.get(t, ()))[:12]
            u["_q_idf"] = q_idf
            if idx in hybrid_marked:
                u["via_hybrid_rrf"] = True
            out.append(u)
        return out

    def _find_exact_stem_sources(
        self,
        con: sqlite3.Connection,
        q_compact: str,
        *,
        acl_filter: ACLFilter | None,
        limit: int = 3,
    ) -> list[str]:
        if len(q_compact) < 6 or self._closed:
            return []
        with self._unit_cache_lock:
            stems = self._source_stems
        if stems is None:
            loaded: list[tuple[str, str]] = []
            for (src,) in con.execute("SELECT DISTINCT source FROM units LIMIT 10000"):
                if not src:
                    continue
                stem_c, _ = _source_stem_info(src)
                if len(stem_c) >= 6:
                    loaded.append((src, stem_c))
            with self._unit_cache_lock:
                if self._source_stems is None:
                    self._source_stems = loaded
                stems = self._source_stems
        matched: list[tuple[int, str]] = []
        for src, stem_c in stems:
            if stem_c in q_compact or (len(q_compact) >= 10 and q_compact == stem_c):
                if self._excluded(src):
                    continue
                if acl_filter is not None and not acl_filter.allow_all and not acl_filter.allows_source(src):
                    continue
                matched.append((len(stem_c), src))
        matched.sort(key=lambda item: (-item[0], item[1]))
        return [src for _, src in matched[:limit]]

    def _search_l2_sqlite(
        self,
        q_counts: dict[str, float],
        groups: list[set[str]],
        *,
        k: int,
        kind: str | None,
        max_per_source: int,
        acl_filter: ACLFilter | None = None,
        query_text: str = "",
    ) -> list[dict]:
        ext_boosts = self._fetch_external_rrf_boosts(query_text, q_counts, limit=max(k * 2, 24))
        with self._borrow_con() as con:
            meta_map = dict(con.execute("SELECT key, value FROM meta").fetchall())
            n_units = int(meta_map.get("n_units", "0"))
            if n_units <= 0:
                return []
            n = int(meta_map.get("n_sources", "0")) or n_units
            avg_len = float(meta_map.get("avg_len", "1.0")) or 1.0

            unique_q = list(q_counts)
            rows = (
                con.execute(
                    f"SELECT tok, df_sources FROM vocab WHERE tok IN ({','.join('?' for _ in unique_q)})",
                    unique_q,
                ).fetchall()
                if unique_q
                else []
            )
            if not rows and not ext_boosts:
                return []

            q_idf: dict[str, float] = {}
            q_df: dict[str, int] = {}
            for tok, df in rows:
                if df > 0:
                    q_df[tok] = df
                    q_idf[tok] = math.log(1 + (n - df + 0.5) / (df + 0.5))
            if not q_idf and not ext_boosts:
                return []

            bridges = _detect_bridge_bigrams(unique_q, q_df, n)
            chain_pairs = _chained_cjk_pairs(unique_q)
            dist_groups, dist_tokens = _compute_distinctive_groups(
                groups, q_idf, q_df, n, self.COVERAGE_IDF_RATIO, bridge_bigrams=bridges
            )
            dist_group_idfs = [max(q_idf[t] for t in g) for g in dist_groups]
            dist_idf_sum = sum(dist_group_idfs) or 1.0

            use_fts_acl = bool(self._has_acl_pfx and acl_filter is not None and not acl_filter.allow_all and acl_filter.exact_fts)
            scoped_cols = self._has_acl_pfx
            bm25_expr = "bm25(fts_units, 3.0, 1.0, 0.0)" if scoped_cols else "bm25(fts_units, 3.0, 1.0)"
            need_legacy_acl_oversample = bool(
                acl_filter is not None and not acl_filter.allow_all and not use_fts_acl
            )
            stage1_or_limit = 2400 if need_legacy_acl_oversample else 800

            def _run_fts(lex_expr: str, limit_n: int) -> list[int]:
                if not lex_expr:
                    return []
                fts_q = (
                    acl_filter.wrap_fts_query(lex_expr, scoped_cols=scoped_cols)
                    if acl_filter is not None
                    else (f"({{head body}} : ({lex_expr}))" if scoped_cols else lex_expr)
                )
                return [
                    rid
                    for (rid,) in con.execute(
                        f"SELECT rowid FROM fts_units WHERE fts_units MATCH ? ORDER BY {bm25_expr} LIMIT ?",
                        (fts_q, limit_n),
                    )
                ]

            cand_set: set[int] = set()
            if q_idf:
                raw_probe = sorted(dist_tokens) if dist_tokens else list(q_idf)
                probe_toks = _prune_stage1_probe_tokens(
                    raw_probe,
                    q_df,
                    n,
                    max_df_ratio=self.HIGH_DF_BIGRAM_RATIO,
                    min_sources=self.HIGH_DF_PRUNE_MIN_SOURCES,
                )

                # 1. Conjunctive leapfrog first (`AND` across distinctive concept groups skips 90%+ postings in C)
                if len(dist_groups) >= 2:
                    and_clauses = [
                        "(" + " OR ".join(encode_fts_token(t) for t in sorted(g) if t in q_idf) + ")"
                        for g in dist_groups
                    ]
                    and_clauses = [c for c in and_clauses if c != "()"]
                    if len(and_clauses) >= 2:
                        # Cap at top-4 highest-IDF groups so noisy 6-group long queries don't over-constrain AND
                        if len(and_clauses) > 4:
                            ranked_g = sorted(
                                dist_groups,
                                key=lambda g: (max((q_idf.get(t, 0.0) for t in g), default=0.0), tuple(sorted(g))),
                                reverse=True,
                            )[:4]
                            and_clauses = [
                                "(" + " OR ".join(encode_fts_token(t) for t in sorted(g) if t in q_idf) + ")"
                                for g in ranked_g
                            ]
                        cand_set.update(_run_fts(" AND ".join(and_clauses), 400))

                # 2. Disjunctive rescue: if large vault already has rich multi-concept hits, probe top-3 rarest anchors;
                #    otherwise run full pruned OR probe (capped at 10 highest-IDF tokens on large vaults to avoid massive union scans).
                if n_units >= 5_000 and len(cand_set) >= max(k * 4, 120):
                    rare_anchors = sorted(probe_toks, key=lambda t: (q_df.get(t, n), -q_idf.get(t, 0.0), t))[:3]
                    if rare_anchors:
                        cand_set.update(_run_fts(" OR ".join(encode_fts_token(t) for t in rare_anchors), 300))
                else:
                    or_toks = (
                        sorted(probe_toks, key=lambda t: (-q_idf.get(t, 0.0), q_df.get(t, n), t))[:10]
                        if n_units >= 5_000 and len(probe_toks) > 10
                        else probe_toks
                    )
                    or_expr = " OR ".join(encode_fts_token(t) for t in or_toks)
                    cand_set.update(_run_fts(or_expr, stage1_or_limit))

                # 3. Large-corpus exact-phrase rescue when Stage-1 OR hit its cap
                if n_units >= 5_000 and len(cand_set) >= 600 and chain_pairs:
                    valid_phrases = [
                        f'"{encode_fts_token(a)} {encode_fts_token(b)}"'
                        for a, b in chain_pairs
                        if a in q_idf and b in q_idf
                    ]
                    if valid_phrases:
                        cand_set.update(_run_fts(" OR ".join(valid_phrases[:6]), 150))

                # 4. Under-filled fallback (`< k*2` candidates, or legacy 2-col index needing post-ACL breadth):
                #    broaden to all in-vocab query tokens for parity with memory backend.
                if (len(cand_set) < max(k * 2, 16) or need_legacy_acl_oversample) and len(q_idf) > len(probe_toks):
                    all_or = " OR ".join(encode_fts_token(t) for t in sorted(q_idf))
                    cand_set.update(_run_fts(all_or, stage1_or_limit))

            q_compact = _compact_filename_key(query_text)
            q_tok_set = set(q_counts)
            if q_compact:
                for stem_src in self._find_exact_stem_sources(con, q_compact, acl_filter=acl_filter, limit=3):
                    for (r_uid,) in con.execute(
                        "SELECT id FROM units WHERE source = ? ORDER BY id LIMIT 24",
                        (stem_src,),
                    ):
                        cand_set.add(r_uid)

            rrf_by_uid: dict[int, tuple[float, float]] = {}
            if ext_boosts:
                for cand_ref, rrf_val, sem_floor in ext_boosts:
                    resolved_uids: list[int] = []
                    if isinstance(cand_ref, int) and 1 <= cand_ref <= n_units:
                        resolved_uids = [cand_ref]
                    elif isinstance(cand_ref, str):
                        resolved_uids = [
                            r[0]
                            for r in con.execute(
                                "SELECT id FROM units WHERE source = ? ORDER BY id LIMIT 2", (cand_ref,)
                            ).fetchall()
                        ]
                    elif isinstance(cand_ref, dict):
                        cid = cand_ref.get("id")
                        csrc = str(cand_ref.get("source") or "")
                        cls = cand_ref.get("line_start")
                        if isinstance(cid, int) and 1 <= cid <= n_units:
                            resolved_uids = [cid]
                        elif csrc:
                            if isinstance(cls, int):
                                resolved_uids = [
                                    r[0]
                                    for r in con.execute(
                                        "SELECT id FROM units WHERE source = ? AND line_start = ? LIMIT 1",
                                        (csrc, cls),
                                    ).fetchall()
                                ]
                            if not resolved_uids:
                                resolved_uids = [
                                    r[0]
                                    for r in con.execute(
                                        "SELECT id FROM units WHERE source = ? ORDER BY id LIMIT 2",
                                        (csrc,),
                                    ).fetchall()
                                ]
                    for r_uid in resolved_uids:
                        cand_set.add(r_uid)
                        prev = rrf_by_uid.get(r_uid)
                        if prev is None:
                            rrf_by_uid[r_uid] = (rrf_val, sem_floor)
                        else:
                            rrf_by_uid[r_uid] = (prev[0] + rrf_val, max(prev[1], sem_floor))

            if not cand_set:
                return []

            c_ids = sorted(cand_set)
            cached_entries: list[tuple[int, tuple, dict[str, float], set[str]]] = []
            missing_ids: list[int] = []
            with self._unit_cache_lock:
                for cid in c_ids:
                    entry = self._unit_cache.get(cid)
                    if entry is not None:
                        self._unit_cache.move_to_end(cid)
                        meta_tuple, tf_map, body_set, _ = entry
                        cached_entries.append((cid, meta_tuple, tf_map, body_set))
                    else:
                        missing_ids.append(cid)

            u_rows: list[tuple] = []
            if missing_ids:
                for i in range(0, len(missing_ids), 500):
                    chunk_ids = missing_ids[i : i + 500]
                    c_ph = ",".join("?" for _ in chunk_ids)
                    u_rows.extend(
                        con.execute(
                            f"SELECT id, kind, source, heading, table_header, line_start, line_end, page_num, mirror, dl, tf_z, body_toks_z "
                            f"FROM units WHERE id IN ({c_ph})",
                            chunk_ids,
                        ).fetchall()
                    )

            decoded_entries: list[tuple[int, tuple, dict[str, float], set[str]]] = []
            to_cache: list[tuple[int, tuple, dict[str, float], set[str], int]] = []
            for uid, ukind, source, heading, table_header, ls, le, pnum, mirror, dl, tf_z, btoks_z in u_rows:
                tf_map: dict[str, float] = json.loads(zlib.decompress(tf_z).decode("utf-8"))
                body_set = set(json.loads(zlib.decompress(btoks_z).decode("utf-8")))
                meta_tuple = (ukind, source, heading, table_header, ls, le, pnum, mirror, dl)
                est_bytes = len(tf_z) * 6 + len(btoks_z) * 6 + 384
                decoded_entries.append((uid, meta_tuple, tf_map, body_set))
                to_cache.append((uid, meta_tuple, tf_map, body_set, est_bytes))
            if to_cache:
                self._put_cached_units(to_cache)

            scored_meta: list[tuple[int, float, dict]] = []
            matched_map: dict[int, list[str]] = {}
            for uid, meta_tuple, tf_map, body_set in (*cached_entries, *decoded_entries):
                ukind, source, heading, table_header, ls, le, pnum, mirror, dl = meta_tuple
                if kind and ukind != kind:
                    continue
                if self._excluded(source):
                    continue
                if acl_filter is not None and not acl_filter.allow_all and not acl_filter.allows_source(source):
                    continue
                sc = 0.0
                cov_toks: set[str] = set()
                matched_toks: list[str] = []
                norm_base = self.K1 * (1 - self.B + self.B * (dl or 1) / avg_len)
                for tok, qw in q_counts.items():
                    tf = tf_map.get(tok)
                    if not tf:
                        continue
                    idf = q_idf.get(tok)
                    if idf is None:
                        continue
                    eff_qw = qw * 0.35 if tok in bridges else qw
                    sc += eff_qw * idf * (tf * (self.K1 + 1)) / (tf + norm_base)
                    matched_toks.append(tok)
                    if tok in dist_tokens and tok in body_set:
                        cov_toks.add(tok)
                if sc > 0.0:
                    if dist_groups and cov_toks:
                        hit_idf = sum(
                            max(q_idf[t] for t in (g & cov_toks))
                            for g in dist_groups
                            if g & cov_toks
                        )
                        if hit_idf > 0.0:
                            sc *= 1 + self.COVERAGE_ALPHA * (hit_idf / dist_idf_sum)
                    if chain_pairs:
                        c_hits = sum(1 for a, b in chain_pairs if a in body_set and b in body_set)
                        if c_hits:
                            sc *= 1.0 + min(self.MAX_CHAIN_COHESION_BONUS, self.CHAIN_COHESION_BONUS * c_hits)
                    if q_compact:
                        fname_mult = _filename_match_multiplier(source, q_tok_set, q_compact)
                        if fname_mult > 1.0:
                            sc *= fname_mult
                rrf_entry = rrf_by_uid.get(uid)
                if rrf_entry is not None:
                    rrf_val, sem_floor = rrf_entry
                    sc = (sem_floor + rrf_val) if sc <= 0.0 else (sc + rrf_val)
                if sc <= 0.0:
                    continue
                meta_item: dict[str, Any] = {
                    "kind": ukind,
                    "source": source,
                    "heading": heading,
                    "table_header": table_header or "",
                    "line_start": ls,
                    "line_end": le,
                    "page_num": pnum,
                    "mirror": mirror,
                }
                if rrf_entry is not None:
                    meta_item["via_hybrid_rrf"] = True
                scored_meta.append((uid, sc, meta_item))
                matched_map[uid] = sorted(matched_toks)[:12]

            scored_meta.sort(key=lambda x: (-x[1], x[0]))
            picked = _dedup_per_source(scored_meta, k=k, max_per_source=max_per_source)
            if not picked:
                return []

            win_ids = [uid for uid, _, _ in picked]
            w_ph = ",".join("?" for _ in win_ids)
            text_map = {
                uid: zlib.decompress(tz).decode("utf-8")
                for uid, tz in con.execute(f"SELECT id, text_z FROM units WHERE id IN ({w_ph})", win_ids)
            }
            out: list[dict] = []
            for uid, sc, meta in picked:
                u = dict(meta)
                u["text"] = text_map.get(uid, "")
                u["score"] = round(sc, 4)
                u["matched"] = matched_map.get(uid, [])
                u["_q_idf"] = q_idf
                out.append(u)
            return out

    # -- Layer-3 Wiki Search ------------------------------------------------ #

    def search_wiki(self, query: str, *, k: int = 2, max_per_source: int = 1) -> list[dict]:
        q_toks, groups = tokenize_query(query)
        if not q_toks:
            return []
        q_counts = {t: float(c) for t, c in Counter(q_toks).items()}
        return self.search_wiki_weighted(q_counts, groups, k=k, max_per_source=max_per_source)

    def search_wiki_weighted(
        self,
        q_counts: dict[str, float],
        groups: list[set[str]],
        *,
        k: int = 2,
        max_per_source: int = 1,
    ) -> list[dict]:
        if not q_counts or k <= 0:
            return []
        if self.backend_name == "sqlite":
            return self._search_wiki_sqlite(q_counts, groups, k=k, max_per_source=max_per_source)
        return self._search_wiki_memory(q_counts, groups, k=k, max_per_source=max_per_source)

    def _search_wiki_memory(
        self, q_counts: dict[str, float], groups: list[set[str]], *, k: int, max_per_source: int
    ) -> list[dict]:
        if not self.wiki_units:
            return []
        n = self.wiki_n_sources or len(self.wiki_units)
        q_idf: dict[str, float] = {}
        q_df: dict[str, int] = {}
        for tok in q_counts:
            df = self.wiki_df_sources.get(tok, 0)
            if df > 0:
                q_df[tok] = df
                q_idf[tok] = math.log(1 + (n - df + 0.5) / (df + 0.5))
        if not q_idf:
            return []

        dist_groups, dist_tokens = _compute_distinctive_groups(groups, q_idf, q_df, n, self.COVERAGE_IDF_RATIO)
        scores: dict[int, float] = defaultdict(float)
        covered: dict[int, set[str]] = defaultdict(set)
        for tok, qw in q_counts.items():
            idf = q_idf.get(tok)
            if idf is None:
                continue
            is_dist = tok in dist_tokens
            for idx, tf in self.wiki_postings.get(tok, {}).items():
                dl = self.wiki_lengths[idx] or 1
                denom = tf + self.K1 * (1 - self.B + self.B * dl / (self.wiki_avg_len or 1.0))
                scores[idx] += qw * idf * (tf * (self.K1 + 1)) / denom
                if is_dist:
                    covered[idx].add(tok)

        for idx in list(scores):
            cov = covered.get(idx, ())
            if dist_groups and cov:
                hit_g = sum(1 for g in dist_groups if g & cov)
                if hit_g:
                    scores[idx] *= 1 + self.COVERAGE_ALPHA * (hit_g / len(dist_groups))
            w_fresh = self.wiki_units[idx].get("freshness")
            if w_fresh in {"stale", "missing"}:
                scores[idx] *= 0.5
            elif w_fresh == "unverified":
                scores[idx] *= 0.85
            if _is_wiki_footer_heading(self.wiki_units[idx].get("heading") or ""):
                scores[idx] *= 0.30

        ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        picked = _dedup_per_source([(i, s, self.wiki_units[i]) for i, s in ordered], k=k, max_per_source=max_per_source)
        qt_set = set(q_counts)
        out: list[dict] = []
        for idx, sc, meta in picked:
            u = dict(meta)
            u["kind"] = "wiki"
            u["score"] = round(sc, 4)
            u["matched"] = sorted(t for t in qt_set if idx in self.wiki_postings.get(t, ()))[:12]
            u["_q_idf"] = q_idf
            out.append(u)
        return out

    def _search_wiki_sqlite(
        self, q_counts: dict[str, float], groups: list[set[str]], *, k: int, max_per_source: int
    ) -> list[dict]:
        with self._borrow_con() as con:
            meta_map = dict(con.execute("SELECT key, value FROM wiki_meta").fetchall())
            n_units = int(meta_map.get("n_units", "0"))
            if n_units <= 0:
                return []
            n = int(meta_map.get("n_sources", "0")) or n_units
            avg_len = float(meta_map.get("avg_len", "1.0")) or 1.0

            unique_q = list(q_counts)
            ph = ",".join("?" for _ in unique_q)
            rows = con.execute(f"SELECT tok, df_sources FROM wiki_vocab WHERE tok IN ({ph})", unique_q).fetchall()
            if not rows:
                return []

            q_idf: dict[str, float] = {}
            q_df: dict[str, int] = {}
            for tok, df in rows:
                if df > 0:
                    q_df[tok] = df
                    q_idf[tok] = math.log(1 + (n - df + 0.5) / (df + 0.5))
            if not q_idf:
                return []

            dist_groups, dist_tokens = _compute_distinctive_groups(groups, q_idf, q_df, n, self.COVERAGE_IDF_RATIO)
            or_expr = " OR ".join(encode_fts_token(t) for t in sorted(q_idf))
            cand_ids = [
                rid for (rid,) in con.execute(
                    "SELECT rowid FROM fts_wiki WHERE fts_wiki MATCH ? ORDER BY bm25(fts_wiki) LIMIT 200",
                    (or_expr,),
                )
            ]
            if not cand_ids:
                return []

            c_ph = ",".join("?" for _ in cand_ids)
            w_rows = con.execute(
                f"SELECT id, source, title, heading, table_header, line_start, line_end, freshness, sources_json, dl, tf_z "
                f"FROM wiki_units WHERE id IN ({c_ph})",
                cand_ids,
            ).fetchall()

            scored_meta: list[tuple[int, float, dict]] = []
            matched_map: dict[int, list[str]] = {}
            for uid, source, title, heading, table_header, ls, le, freshness, sources_json, dl, tf_z in w_rows:
                srcs = json.loads(sources_json) if sources_json else []
                if self._excluded(source) or any(self._excluded(s) for s in srcs if isinstance(s, str)):
                    continue
                tf_map: dict[str, float] = json.loads(zlib.decompress(tf_z).decode("utf-8"))
                sc = 0.0
                cov_toks: set[str] = set()
                matched_toks: list[str] = []
                norm_base = self.K1 * (1 - self.B + self.B * (dl or 1) / avg_len)
                for tok, qw in q_counts.items():
                    tf = tf_map.get(tok)
                    if not tf:
                        continue
                    idf = q_idf.get(tok)
                    if idf is None:
                        continue
                    sc += qw * idf * (tf * (self.K1 + 1)) / (tf + norm_base)
                    matched_toks.append(tok)
                    if tok in dist_tokens:
                        cov_toks.add(tok)
                if sc <= 0.0:
                    continue
                if dist_groups and cov_toks:
                    hit_g = sum(1 for g in dist_groups if g & cov_toks)
                    if hit_g:
                        sc *= 1 + self.COVERAGE_ALPHA * (hit_g / len(dist_groups))
                if freshness in {"stale", "missing"}:
                    sc *= 0.5
                elif freshness == "unverified":
                    sc *= 0.85
                if _is_wiki_footer_heading(heading or ""):
                    sc *= 0.30
                scored_meta.append((uid, sc, {
                    "kind": "wiki",
                    "source": source,
                    "title": title,
                    "heading": heading,
                    "table_header": table_header or "",
                    "line_start": ls,
                    "line_end": le,
                    "freshness": freshness,
                    "sources": [s for s in srcs if isinstance(s, str)],
                }))
                matched_map[uid] = sorted(matched_toks)[:12]

            scored_meta.sort(key=lambda x: (-x[1], x[0]))
            picked = _dedup_per_source(scored_meta, k=k, max_per_source=max_per_source)
            if not picked:
                return []
            win_ids = [uid for uid, _, _ in picked]
            w_ph = ",".join("?" for _ in win_ids)
            text_map = {
                uid: zlib.decompress(tz).decode("utf-8")
                for uid, tz in con.execute(f"SELECT id, text_z FROM wiki_units WHERE id IN ({w_ph})", win_ids)
            }
            out: list[dict] = []
            for uid, sc, meta in picked:
                u = dict(meta)
                u["text"] = text_map.get(uid, "")
                u["score"] = round(sc, 4)
                u["matched"] = matched_map.get(uid, [])
                u["_q_idf"] = q_idf
                out.append(u)
            return out

    def get_wiki_sources(self, wiki_source: str) -> list[str]:
        """Return declared primary ``sources`` for a compiled Wiki page."""
        if self.backend_name == "sqlite":
            with self._borrow_con() as con:
                row = con.execute(
                    "SELECT sources_json FROM wiki_units WHERE source = ? LIMIT 1",
                    (wiki_source,),
                ).fetchone()
            if row and row[0]:
                try:
                    raw = json.loads(row[0])
                    if isinstance(raw, list):
                        return [s for s in raw if isinstance(s, str)]
                except ValueError:
                    return []
            return []
        for wu in self.wiki_units:
            if wu.get("source") == wiki_source:
                return [s for s in (wu.get("sources") or ()) if isinstance(s, str)]
        return []

    def sample_units(self, limit: int = 60) -> list[dict]:
        """Return up to ``limit`` primary units for automated smoke evaluation."""
        lim = max(1, int(limit))
        if self.backend_name != "sqlite":
            return list(self.units[:lim])
        with self._borrow_con() as con:
            rows = con.execute(
                "SELECT source, heading, table_header, text_z FROM units LIMIT ?",
                (lim,),
            ).fetchall()
        return [
            {
                "source": src,
                "heading": h,
                "table_header": th,
                "text": zlib.decompress(tz).decode("utf-8"),
            }
            for src, h, th, tz in rows
        ]

    def score_source_units(
        self,
        source: str,
        q_counts: dict[str, float],
        groups: list[set[str]],
        *,
        top_n: int = 1,
    ) -> list[dict]:
        """Targeted scoring of units within a single ``source`` (used for 1-hop Wiki provenance)."""
        if not source or not q_counts or self._excluded(source):
            return []
        if self.backend_name == "sqlite":
            with self._borrow_con() as con:
                meta_map = dict(con.execute("SELECT key, value FROM meta").fetchall())
                n = int(meta_map.get("n_sources", "0")) or 1
                avg_len = float(meta_map.get("avg_len", "1.0")) or 1.0
                unique_q = list(q_counts)
                ph = ",".join("?" for _ in unique_q)
                v_rows = con.execute(f"SELECT tok, df_sources FROM vocab WHERE tok IN ({ph})", unique_q).fetchall()
                q_idf = {t: math.log(1 + (n - df + 0.5) / (df + 0.5)) for t, df in v_rows if df > 0}
                q_df = {t: df for t, df in v_rows if df > 0}
                if not q_idf:
                    return []
                dist_groups, dist_tokens = _compute_distinctive_groups(groups, q_idf, q_df, n, self.COVERAGE_IDF_RATIO)
                u_rows = con.execute(
                    "SELECT id, kind, source, heading, table_header, line_start, line_end, page_num, mirror, dl, tf_z, body_toks_z, text_z "
                    "FROM units WHERE source = ?",
                    (source,),
                ).fetchall()
            candidates: list[tuple[float, dict]] = []
            for uid, ukind, src, heading, table_header, ls, le, pnum, mirror, dl, tf_z, btoks_z, text_z in u_rows:
                with self._unit_cache_lock:
                    cached = self._unit_cache.get(uid)
                    if cached is not None:
                        self._unit_cache.move_to_end(uid)
                        tf_map, body_set = cached[1], cached[2]
                    else:
                        tf_map = None
                        body_set = None
                if tf_map is None or body_set is None:
                    tf_map = json.loads(zlib.decompress(tf_z).decode("utf-8"))
                    body_set = set(json.loads(zlib.decompress(btoks_z).decode("utf-8")))
                    meta_tuple = (ukind, src, heading, table_header, ls, le, pnum, mirror, dl)
                    self._put_cached_units([(uid, meta_tuple, tf_map, body_set, len(tf_z) * 6 + len(btoks_z) * 6 + 384)])
                sc = 0.0
                cov: set[str] = set()
                matched: list[str] = []
                norm_base = self.K1 * (1 - self.B + self.B * (dl or 1) / avg_len)
                for tok, qw in q_counts.items():
                    if tok not in body_set:
                        continue
                    tf = tf_map.get(tok, 0.0)
                    idf = q_idf.get(tok)
                    if tf > 0 and idf is not None:
                        sc += qw * idf * (tf * (self.K1 + 1)) / (tf + norm_base)
                        matched.append(tok)
                        if tok in dist_tokens:
                            cov.add(tok)
                if sc <= 0.0:
                    continue
                if dist_groups and cov:
                    hit_g = sum(1 for g in dist_groups if g & cov)
                    if hit_g:
                        sc *= 1 + self.COVERAGE_ALPHA * (hit_g / len(dist_groups))
                candidates.append((sc, {
                    "kind": ukind,
                    "source": src,
                    "heading": heading,
                    "table_header": table_header or "",
                    "line_start": ls,
                    "line_end": le,
                    "page_num": pnum,
                    "mirror": mirror,
                    "text": zlib.decompress(text_z).decode("utf-8"),
                    "score": round(sc, 4),
                    "matched": sorted(matched)[:12],
                    "_q_idf": q_idf,
                }))
            candidates.sort(key=lambda x: (-x[0], str(x[1].get("source") or ""), int(x[1].get("line_start") or 0), int(x[1].get("page_num") or 0)))
            return [c[1] for c in candidates[:top_n]]

        # Memory fallback
        n = self.n_sources or max(1, len(self.units))
        q_idf = {
            t: math.log(1 + (n - self.df_sources[t] + 0.5) / (self.df_sources[t] + 0.5))
            for t in q_counts
            if self.df_sources.get(t, 0) > 0
        }
        if not q_idf:
            return []
        scored: list[tuple[float, dict]] = []
        for idx, u in enumerate(self.units):
            if u.get("source") != source:
                continue
            sc = 0.0
            matched = []
            dl = self.lengths[idx] or 1
            norm_base = self.K1 * (1 - self.B + self.B * dl / (self.avg_len or 1.0))
            for tok, qw in q_counts.items():
                if tok not in self.body_tok_sets[idx]:
                    continue
                tf = self.postings.get(tok, {}).get(idx, 0.0)
                idf = q_idf.get(tok)
                if tf > 0 and idf is not None:
                    sc += qw * idf * (tf * (self.K1 + 1)) / (tf + norm_base)
                    matched.append(tok)
            if sc > 0:
                copy_u = dict(u)
                copy_u["score"] = round(sc, 4)
                copy_u["matched"] = sorted(matched)[:12]
                copy_u["_q_idf"] = q_idf
                scored.append((sc, copy_u))
        scored.sort(key=lambda x: (-x[0], str(x[1].get("source") or ""), int(x[1].get("line_start") or 0), int(x[1].get("page_num") or 0)))
        return [x[1] for x in scored[:top_n]]

    def get_outgoing_singleton_edges(self, sources: Iterable[str]) -> dict[str, list[tuple[str, str]]]:
        """Return ``{src: [(target_source, edge_type), ...]}`` for resolved singleton explicit edges."""
        uniq = list(dict.fromkeys(s for s in sources if s))
        if not uniq or self.backend_name != "sqlite" or not self._has_doc_edges or self._closed:
            return {}
        out: dict[str, list[tuple[str, str]]] = {}
        missing: list[str] = []
        with self._unit_cache_lock:
            for src in uniq:
                cached = self._doc_edges_cache.get(src)
                if cached is not None:
                    out[src] = cached
                else:
                    missing.append(src)
        if missing and self._sqlite_path is not None and not self._closed:
            edge_prio = {"wikilink": 0, "md_link": 1, "std_citation": 2}
            fetched: dict[str, list[tuple[str, str]]] = {src: [] for src in missing}
            with self._borrow_con() as con:
                for i in range(0, len(missing), 100):
                    chunk = missing[i : i + 100]
                    ph = ",".join("?" for _ in chunk)
                    try:
                        rows = con.execute(
                            f"SELECT DISTINCT dl.src_source, dt.target_source, dl.edge_type "
                            f"FROM doc_links dl "
                            f"JOIN doc_link_candidates dlc ON dlc.target_key = dl.target_key AND dlc.is_singleton = 1 "
                            f"JOIN doc_targets dt ON dt.target_key = dl.target_key "
                            f"WHERE dl.src_source IN ({ph})",
                            chunk,
                        ).fetchall()
                    except sqlite3.Error:
                        rows = []
                    seen_pairs: dict[str, set[str]] = {}
                    for s_src, t_src, etype in rows:
                        s_str, t_str, e_str = str(s_src), str(t_src), str(etype)
                        if not t_str or t_str == s_str or self._excluded(t_str):
                            continue
                        seen_t = seen_pairs.setdefault(s_str, set())
                        if t_str in seen_t:
                            continue
                        seen_t.add(t_str)
                        fetched.setdefault(s_str, []).append((t_str, e_str))
            with self._unit_cache_lock:
                for src in missing:
                    edges = sorted(
                        fetched.get(src) or (),
                        key=lambda item: (edge_prio.get(item[1], 9), item[0]),
                    )
                    _lru_put(self._doc_edges_cache, src, edges, 2048)
                    out[src] = edges
        return out

    @staticmethod
    def _is_substantive_unit_text(txt: str) -> bool:
        non_h = [ln.strip() for ln in (txt or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if not non_h:
            return False
        if len(non_h) == 1 and re.match(r"^(?:标准编号|Standard\s+ID)\s*[:：]", non_h[0], re.IGNORECASE):
            return False
        return len(non_h) >= 2 or len(non_h[0]) >= 12

    def get_source_lead_unit(self, source: str, *, skip_heading_only: bool = True) -> dict | None:
        """Return the lead substantive unit for ``source`` when lexical term overlap is zero."""
        if not source or self._excluded(source) or self._closed:
            return None

        if self.backend_name == "sqlite":
            with self._borrow_con() as con:
                rows = con.execute(
                    "SELECT kind, source, heading, table_header, line_start, line_end, page_num, mirror, text_z "
                    "FROM units WHERE source = ? ORDER BY COALESCE(line_start, 0), COALESCE(page_num, 0), id LIMIT 4",
                    (source,),
                ).fetchall()
            if not rows:
                return None
            chosen = None
            first_u = None
            for ukind, src, heading, table_header, ls, le, pnum, mirror, text_z in rows:
                txt = zlib.decompress(text_z).decode("utf-8")
                u = {
                    "kind": ukind,
                    "source": src,
                    "heading": heading,
                    "table_header": table_header or "",
                    "line_start": ls,
                    "line_end": le,
                    "page_num": pnum,
                    "mirror": mirror,
                    "text": txt,
                    "score": 0.0,
                    "matched": [],
                    "_q_idf": {},
                }
                if first_u is None:
                    first_u = u
                if not skip_heading_only or self._is_substantive_unit_text(txt):
                    chosen = u
                    break
            return chosen or first_u

        first_u = None
        for u in self.units:
            if u.get("source") == source:
                copy_u = dict(u)
                copy_u["score"] = 0.0
                copy_u["matched"] = []
                copy_u["_q_idf"] = {}
                if first_u is None:
                    first_u = copy_u
                if not skip_heading_only or self._is_substantive_unit_text(copy_u.get("text") or ""):
                    return copy_u
        return first_u

    def get_source_outline(self, source: str, *, limit: int = 200) -> tuple[list[dict], int]:
        """Return indexed structural sections (headings + line/page ranges) for a document."""
        if not source or limit <= 0 or self._excluded(source):
            return [], 0
        if self.backend_name == "sqlite":
            with self._borrow_con() as con:
                row_cnt = con.execute("SELECT COUNT(*) FROM units WHERE source = ?", (source,)).fetchone()
                total = int(row_cnt[0] if row_cnt else 0)
                if total <= 0:
                    return [], 0
                rows = con.execute(
                    "SELECT kind, heading, line_start, line_end, page_num "
                    "FROM units WHERE source = ? "
                    "ORDER BY COALESCE(line_start, 0), COALESCE(page_num, 0), id LIMIT ?",
                    (source, int(limit)),
                ).fetchall()
            return [
                {
                    "kind": str(ukind or "section"),
                    "heading": str(heading or ""),
                    "line_start": ls,
                    "line_end": le,
                    "page_num": pnum,
                }
                for ukind, heading, ls, le, pnum in rows
            ], total

        matching = [u for u in self.units if u.get("source") == source]
        matching.sort(key=lambda u: (u.get("line_start") or 0, u.get("page_num") or 0))
        total = len(matching)
        return [
            {
                "kind": str(u.get("kind") or "section"),
                "heading": str(u.get("heading") or ""),
                "line_start": u.get("line_start"),
                "line_end": u.get("line_end"),
                "page_num": u.get("page_num"),
            }
            for u in matching[: int(limit)]
        ], total


# -- Bilingual Query Complexity Router -------------------------------------- #

COMPLEX_PATTERNS: list[tuple[str, str]] = [
    (r"对比|比较|差异|区别(?!是什么)|相比|不一致|哪个更好|优劣|\b(?:compare|comparison|versus|vs\.?|difference\s+between|trade-?offs?)\b", "compare"),
    (
        r"梳理|汇总|总结|归纳|盘点|罗列|列一下|列出全部|讲解|介绍|概述|全貌|来龙去脉|整体方案|全局|背景[与和及]需求|(?:详细|全面|系统地?)说明|"
        r"\b(?:summarize|summary|overview|walk\s+me\s+through|explain\s+the\s+overall|list\s+all|audit|architecture\s+of)\b",
        "aggregate",
    ),
    (r"为什么|原因|根因|排查|诊断|如何设计|设计方案|怎么处理|如何处理|\b(?:why\s+did|root\s+cause|troubleshoot|diagnose|how\s+to\s+design)\b", "reasoning"),
    (r"规划|路线图|演进|实施计划|怎么落地|\b(?:roadmap|migration\s+plan|rollout)\b", "planning"),
    (r"评估|评审|风险|可行性|论证|\b(?:evaluate|feasibility|risk\s+assessment)\b", "evaluation"),
    (r"分别|各自|两者|三者|多个|各方面|\b(?:respectively|both\s+.*\s+and)\b", "multi_entity"),
]

FACT_PATTERNS: list[tuple[str, str]] = [
    (r"是什么|什么是|含义|定义|概念|原理|\b(?:what\s+is|definition\s+of|meaning\s+of)\b", "definition"),
    (r"多少|多大|几[个种项]|数值|阈值|范围|取值|标准值|限值|\b(?:how\s+many|how\s+much|threshold|limit|timeout|range|default\s+value)\b", "value"),
    (r"哪个|哪些|哪几|何时|什么时候|多久|周期|\b(?:which|when|how\s+often)\b", "enumeration"),
    (r"是否|能不能|可不可以|有没有|是不是|\b(?:is\s+it|can\s+we|does\s+it|whether)\b", "verification"),
    (r"标准|规范|条款|依据|出处|规定|\b(?:standard|specification|clause|rfc)\b", "standard"),
]

MULTI_Q_RE = re.compile(r"[？?].*[？?]|并且|同时|顺便|另外|以及|\b(?:and\s+also|in\s+addition)\b", re.I)
_EN_MULTIHOP_CLAUSE_RE = re.compile(
    r",\s*(?:and|while|whereas|according\s+to|as\s+reported\s+by|reported\s+by)\b|"
    r"\b(?:according\s+to|as\s+reported\s+by|reported\s+by|article\s+(?:from|by|in|on)|report\s+(?:from|by|in|on))\b",
    re.I,
)
LENGTH_COMPLEX_ZH = 60
LENGTH_COMPLEX_EN = 160


def route(question: str) -> dict:
    q = (question or "").strip()
    if not q:
        return {"mode": "fact", "reason": ["empty_query"], "confidence": 0.0, "complex_hits": [], "fact_hits": []}

    complex_hits = [tag for pat, tag in COMPLEX_PATTERNS if re.search(pat, q, re.I)]
    fact_hits = [tag for pat, tag in FACT_PATTERNS if re.search(pat, q, re.I)]
    reasons: list[str] = []
    if complex_hits:
        reasons.append("complex:" + ",".join(complex_hits))
    if fact_hits:
        reasons.append("fact:" + ",".join(fact_hits))
    if MULTI_Q_RE.search(q):
        reasons.append("multi_question")
        if "multi_entity" not in complex_hits:
            complex_hits.append("multi_question")

    cjk_count = sum(1 for ch in q if "\u4e00" <= ch <= "\u9fff")
    len_limit = LENGTH_COMPLEX_ZH if cjk_count >= 4 else LENGTH_COMPLEX_EN
    if len(q) > len_limit:
        reasons.append(f"len>{len_limit}")
    if cjk_count < 4 and (
        (_EN_MULTIHOP_CLAUSE_RE.search(q) and len(q) >= 95)
        or (q.count(",") >= 2 and len(q) >= 115)
    ):
        if "en_multihop_clause" not in complex_hits:
            complex_hits.append("en_multihop_clause")
        reasons.append("complex:en_multihop_clause")

    pure_definition = fact_hits == ["definition"] and not complex_hits
    if complex_hits and not pure_definition:
        mode = "complex"
        conf = min(1.0, 0.5 + 0.15 * len(complex_hits))
    elif fact_hits:
        mode = "fact"
        conf = min(1.0, 0.5 + 0.15 * len(fact_hits))
    else:
        mode = "complex" if len(q) > len_limit else "fact"
        conf = 0.35
        reasons.append("length_fallback")

    return {
        "mode": mode,
        "reason": reasons,
        "confidence": round(conf, 2),
        "complex_hits": complex_hits,
        "fact_hits": fact_hits,
    }
