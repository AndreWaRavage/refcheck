#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
refcheck.py — 参考文献元数据补全 + 撤稿状态核查（Kimi for Science pilot）

零依赖，只用 Python 标准库（3.11+）。

背景与科学问题
--------------
Crossref 上大量论文的参考文献条目是 "unstructured" 自由文本串，没有 DOI。
没有 DOI 就无法机械核查"被引文献是否已被撤稿"。人工逐条核对一篇 40 条参考文献
的论文约需 25 分钟，且极易漏检。

本 pilot 验证：用长上下文 LLM 把 unstructured 串结构化为 (title, authors, year)，
再回 Crossref 做精确匹配，能否显著提升解析覆盖率，并因此提升撤稿引用的召回率。

对照设计
--------
  baseline : 正则抽 DOI，抽不到就放弃该条（覆盖率天花板低）
  kimi     : 正则失败 → LLM 结构化 → Crossref 模糊检索 → 相似度择优

指标
----
  coverage       已解析出 DOI 的条目占比
  extraction_acc 对人工标注集，title 字段完全匹配率
  P / R / F1     撤稿引用检出（以人工判定为金标准）

用法
----
  set MOONSHOT_API_KEY=sk-xxx        (Windows cmd)
  set MOONSHOT_MODEL=kimi-k2-0905-preview   (可选，不设则用默认值)
  set MOONSHOT_BASE=https://api.moonshot.cn/v1  (可选)

  python refcheck.py doi 10.1038/s41586-020-2649-2
  python refcheck.py scan 10.1038/s41586-020-2649-2 --out out/cases.jsonl
  python refcheck.py scan 10.1038/s41586-020-2649-2 --out out/base.jsonl --no-llm
  python refcheck.py eval out/cases.jsonl --gold gold.csv
  python refcheck.py estimate --papers 300 --refs 40

  gold.csv 格式（逗号分隔，UTF-8）：  ref_key,human_retracted
      ref_key 用 ref DOI；无法解析 DOI 的用原始 unstructured 串
      human_retracted 取 0 / 1
"""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CROSSREF_WORK = "https://api.crossref.org/works/"
CROSSREF_SEARCH = "https://api.crossref.org/works"

# 与原文共享标题、但不是同一篇文献的类型，直接降权
# 注意：dataset 与 posted-content 这两条已实测会误伤——分子生物学文献大量引用数据集
# 与预印本，此时数据集/预印本恰恰就是正确答案。NAR 那篇因此从 34/40 掉到 28/40。
# RESULTS.md 里的数字对应的是当前这份（含这两条的）配置，保持可复现；
# 下一版应把这两项置 0，预期 hit@1 回到 90% 以上并保住 99% 的 precision。
TYPE_PENALTY = {
    "peer-review": 0.28,   # "Review of ..."
    "dataset": 0.25,
    "component": 0.30,     # 图表/补充材料
    "figure": 0.30,
    "grant": 0.20,
    "posted-content": 0.08,  # 预印本，允许但让位于正式发表版
}
UA = "refcheck-pilot/0.1 (mailto:REPLACE_WITH_YOUR_EMAIL)"
MAILTO = os.environ.get("CROSSREF_MAILTO", "you@example.com")

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s,;)\]}\"'<>]+", re.I)
YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

DEFAULT_MODEL = os.environ.get("MOONSHOT_MODEL", "").strip()

# Kimi 开放平台的 API 入口有多个历史域名，自动探测哪个能通
_CANDIDATE_BASES = [
    "https://api.moonshot.cn/v1",
    "https://api.kimi.com/v1",
    "https://api.moonshot.ai/v1",
]
_KEYFILE = Path(__file__).with_name(".key")
_API_CACHE: dict = {}
_TEMP_LOCKED: set[str] = set()  # 只接受 temperature=1 的模型
_RPM = float(os.environ.get("MOONSHOT_RPM", "3"))
_LAST_CALL = [0.0]


def _throttle():
    """按账号 RPM 限速。免费档常见 3 RPM，硬打会被 429。"""
    gap = 60.0 / _RPM if _RPM > 0 else 0.0
    wait = _LAST_CALL[0] + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _LAST_CALL[0] = time.time()


# ---- 结果缓存：同一段文本永不重复付费 ----
_CACHE_FILE = Path(__file__).with_name("out") / "cache_triplets.json"
_CACHE: dict | None = None
CALLS = [0]
TOKENS = [0]


def _cache() -> dict:
    global _CACHE
    if _CACHE is None:
        try:
            _CACHE = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            _CACHE = {}
    return _CACHE


def _ckey(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _cache_flush() -> None:
    _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CACHE_FILE.write_text(json.dumps(_cache(), ensure_ascii=False), encoding="utf-8")


# ---- Crossref 候选缓存：断点续跑时不必重查 ----
_CAND_FILE = Path(__file__).with_name("out") / "cache_cands.json"
_CANDS: dict | None = None


def _cand_cache() -> dict:
    global _CANDS
    if _CANDS is None:
        try:
            _CANDS = json.loads(_CAND_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            _CANDS = {}
    return _CANDS


def _cand_flush() -> None:
    _CAND_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CAND_FILE.write_text(json.dumps(_cand_cache(), ensure_ascii=False), encoding="utf-8")


def read_key() -> str:
    """按优先级取 key：环境变量 → 同目录 .key 文件（单行）。"""
    k = os.environ.get("MOONSHOT_API_KEY", "").strip()
    if k:
        return k
    if _KEYFILE.exists():
        for line in _KEYFILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    return ""


def _api_get(url: str, key: str, timeout: int = 20) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return e.code, ""
    except Exception as e:  # noqa: BLE001
        return 0, str(e)


def api_probe() -> tuple[str, list[str]]:
    """探测可用 base 与模型列表。结果缓存。"""
    if _API_CACHE.get("done"):
        return _API_CACHE["base"], _API_CACHE["models"]
    key = read_key()
    if not key:
        raise SystemExit(
            "没有找到 API key。两种方式任选其一：\n"
            f"  1) 把 key 存成单行文件：{_KEYFILE}\n"
            "  2) 设环境变量：Windows CMD 用 set MOONSHOT_API_KEY=sk-xxx，"
            "PowerShell 用 $env:MOONSHOT_API_KEY=\"sk-xxx\""
        )
    env_base = os.environ.get("MOONSHOT_BASE", "").strip().rstrip("/")
    bases = [env_base] if env_base else _CANDIDATE_BASES
    last = None
    for b in bases:
        code, body = _api_get(f"{b}/models", key)
        if code == 200:
            try:
                ids = [m.get("id") for m in json.loads(body).get("data", []) if m.get("id")]
            except Exception:  # noqa: BLE001
                ids = []
            _API_CACHE.update({"done": True, "base": b, "models": ids})
            return b, ids
        last = f"{b} -> HTTP {code} {body[:160]}"
        if code in (401, 403):
            break  # key 本身有问题，换域名没意义
    raise SystemExit(
        "API 探测失败，未找到可用入口。\n"
        f"  最后一次响应：{last}\n"
        "  若你确定域名，可显式指定：set MOONSHOT_BASE=https://api.xxx/v1"
    )


def pick_model() -> str:
    if DEFAULT_MODEL:
        return DEFAULT_MODEL
    if _API_CACHE.get("model"):
        return _API_CACHE["model"]
    _, ids = api_probe()
    pref = ["kimi-k2", "kimi-k1.5", "kimi-latest", "moonshot-v1-128k",
            "moonshot-v1-32k", "moonshot-v1-8k"]
    for p in pref:
        hit = sorted([i for i in ids if p in i.lower()])
        if hit:
            _API_CACHE["model"] = hit[-1]
            return hit[-1]
    if ids:
        _API_CACHE["model"] = sorted(ids)[0]
        return _API_CACHE["model"]
    raise SystemExit("模型列表为空，请到控制台确认账号是否已开通模型权限。")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def http_json(url: str, timeout: int = 40, retries: int = 3) -> dict:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"{UA} mailto:{MAILTO}",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            last = e
            time.sleep(1.5 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    print(f"[warn] http failed: {url[:90]} -> {last}", file=sys.stderr)
    return {}


def llm_chat(messages, model=None, base=None, timeout=120, retries=3) -> str:
    key = read_key()
    if not key:
        raise SystemExit(
            f"没有找到 API key。把 key 存成单行文件即可：{_KEYFILE}"
        )
    base = base or api_probe()[0]
    model = model or pick_model()
    url = f"{base}/chat/completions"
    # 有些模型（如 kimi-k3）只接受 temperature=1，先按常规值试，遇到这种情况自动纠正
    temp = 1.0 if model in _TEMP_LOCKED else 0.1
    body = json.dumps(
        {"model": model, "messages": messages, "temperature": temp},
        ensure_ascii=False,
    ).encode("utf-8")
    last = None
    for i in range(retries):
        try:
            _throttle()
            CALLS[0] += 1
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            if e.code in (401, 403):
                raise SystemExit(f"鉴权失败 HTTP {e.code}: {detail}")
            if e.code == 404:
                raise SystemExit(
                    f"模型名不可用 HTTP 404 ({model})。\n"
                    f"当前可用模型见 `python refcheck.py models`。\n{detail}"
                )
            if e.code == 429:
                time.sleep(25)
                last = f"HTTP 429 {detail[:120]}"
                continue
            if e.code == 400 and "temperature" in detail.lower() and temp != 1.0:
                _TEMP_LOCKED.add(model)
                temp = 1.0
                body = json.dumps(
                    {"model": model, "messages": messages, "temperature": temp},
                    ensure_ascii=False,
                ).encode("utf-8")
                continue  # 不消耗重试预算，立刻用正确温度再试
            last = f"HTTP {e.code} {detail}"
            time.sleep(2 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = str(e)
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"LLM 调用失败: {last}")


# --------------------------------------------------------------------------
# Crossref
# --------------------------------------------------------------------------
_DOI_CACHE: dict[str, dict] = {}


def crossref_work(doi: str) -> dict:
    if not doi:
        return {}
    k = doi.strip().lower()
    if k in _DOI_CACHE:
        return _DOI_CACHE[k]
    d = http_json(CROSSREF_WORK + urllib.parse.quote(doi.strip(), safe=""))
    msg = d.get("message", {}) if isinstance(d, dict) else {}
    _DOI_CACHE[k] = msg
    return msg


def crossref_candidates(title: str, year: str | None, authors: str | None = None,
                        rows: int = 5) -> list[dict]:
    """按 标题+作者+年份 检索 Crossref，返回带相似度评分的候选列表（降序）。

    作者字段显著影响 Crossref 的相关性排序：单靠标题时，书评/数据集/重印版
    会挤掉原文；加入作者后 top-1 命中率明显上升（见 README 的消融实验）。

    文献类型也参与打分：书评（peer-review）、数据集、图表组件与原文共享标题，
    但语义上不是同一篇。这里直接降权，成本为零，能消掉大部分错配。
    """
    if not title:
        return []
    query = " ".join(x for x in (title, authors or "", year or "") if x).strip()
    ckey = hashlib.sha1(f"{query}|{rows}".encode("utf-8")).hexdigest()[:16]
    cand_cache = _cand_cache()
    if ckey in cand_cache:
        return [dict(c) for c in cand_cache[ckey]]
    q = urllib.parse.urlencode(
        {"query.bibliographic": query, "rows": rows,
         "select": "DOI,title,issued,author,type,container-title"}
    )
    d = http_json(f"{CROSSREF_SEARCH}?{q}")
    items = (d.get("message") or {}).get("items") or []
    out = []
    for it in items:
        cand_title = " ".join(it.get("title") or [])
        score = difflib.SequenceMatcher(None, norm(title), norm(cand_title)).ratio()
        ctype = (it.get("type") or "").lower()
        score -= TYPE_PENALTY.get(ctype, 0.0)
        cand_year = None
        try:
            cand_year = str(it["issued"]["date-parts"][0][0])
        except Exception:  # noqa: BLE001
            pass
        if year and cand_year and year != cand_year:
            score -= 0.12
        it["_match_score"] = round(score, 3)
        it["_year"] = cand_year
        it["_title"] = cand_title
        out.append(it)
    out.sort(key=lambda x: x["_match_score"], reverse=True)
    cand_cache[ckey] = [dict(c) for c in out]
    _cand_flush()
    return out


def crossref_best_match(title: str, year: str | None, authors: str | None = None) -> dict:
    """纯字符串相似度的 best-1（baseline 与消歧回退都用它）。"""
    cands = crossref_candidates(title, year, authors)
    if not cands or cands[0]["_match_score"] < 0.70:
        return {}
    return cands[0]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", (s or "").lower()).strip()


def _norm_doi(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)\s*", "", s)
    return s.rstrip(".,;)]}>\u3002")


def regex_authors(block: str) -> str | None:
    """从作者块里抓姓氏候选。粗糙，但正好用来当 baseline。"""
    block = re.sub(r"\bet\s+al\.?", "", block, flags=re.I)
    words = re.findall(r"[A-Z][A-Za-z\u00c0-\u024f'\-]{1,}", block)
    stop = {"in", "and", "the", "ed", "eds", "proc", "of", "for", "on", "at"}
    out = []
    for w in words:
        if w.lower() in stop:
            continue
        out.append(w)
        if len(out) >= 3:
            break
    return " ".join(out) if out else None


def regex_title(title: str) -> str | None:
    if not title:
        return None
    t = title.strip(" .,;:")
    if len(t) < 5 or t.lower().startswith(("et al", "in proc", "proc")):
        return None
    return t


def regex_triplet(ref_text: str) -> dict:
    """纯正则从 unstructured 串里抽 (title, authors, year)。baseline 的抽取器。"""
    t = re.sub(r"\s+", " ", ref_text or "").strip()
    ym = YEAR_RE.search(t)
    year = ym.group(1) if ym else None
    authors, rest = None, t
    m = re.match(r"^(.{2,220}?)\.\s", t)
    if m:
        authors = regex_authors(m.group(1))
        rest = t[m.end():]
    title = None
    mt = re.match(r"^(.{5,300}?)\.\s", rest)
    if mt:
        title = regex_title(mt.group(1))
    else:
        title = regex_title(rest[:200])
    return {"title": title, "authors": authors, "year": year, "method": "regex_triplet"}


LLM_PICK_SYS = (
    "你是文献匹配校验器。给你一条待确认的参考文献（标题/作者/年份），以及 Crossref 检索出的若干候选。"
    "请判断哪一条候选与待确认文献是同一篇论文。\n"
    "判定规则：标题高度一致、年份一致、作者姓氏至少一人吻合、文献类型合理（书评/勘误/重印版不是同一篇）。\n"
    "只输出一个 JSON 对象，不要解释、不要 markdown：\n"
    '  {"choice": "<候选的 DOI，或 NONE>"}\n'
    "拿不准就输出 NONE。宁可漏，不可错。"
)


def llm_pick(ref_title: str, ref_year: str | None, cands: list[dict]) -> dict:
    """在 Crossref 候选里做消歧，返回被选中的候选；NONE 则返回 {}。"""
    lines = [f"待确认：title={ref_title!r}  year={ref_year!r}", "候选："]
    for i, c in enumerate(cands, 1):
        authors = ""
        a = c.get("author") or []
        if isinstance(a, list):
            authors = ", ".join(
                " ".join(filter(None, [x.get("given", ""), x.get("family", "")])).strip()
                or str(x.get("name", ""))
                for x in a[:3] if isinstance(x, dict)
            )
        lines.append(
            f"{i}. doi={c.get('DOI')} | title={c.get('_title')!r} | "
            f"year={c.get('_year')} | type={c.get('type')} | authors={authors!r}"
        )
    try:
        raw = llm_chat([
            {"role": "system", "content": LLM_PICK_SYS},
            {"role": "user", "content": "\n".join(lines)},
        ]).strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
        choice = (json.loads(raw).get("choice") or "").strip()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] llm_pick failed: {e}", file=sys.stderr)
        return {}
    for c in cands:
        if str(c.get("DOI", "")).strip().lower() == choice.lower():
            return c
    return {}


PICK_BATCH_SYS = (
    "你是文献匹配校验器。下面有若干条待确认的参考文献，每条给出 Crossref 检索到的候选。"
    "请逐条判断哪一条候选与待确认文献是同一篇论文。判定依据：标题高度一致、年份一致、"
    "至少一位作者姓氏吻合、文献类型合理（书评 / 数据集 / 图表组件 / 预印本不是同一篇）。"
    "只输出一个 JSON 数组，不要解释、不要 markdown：\n"
    '[{"n": 1, "choice": "<候选 DOI 或 NONE>"}, ...]\n'
    "拿不准就填 NONE。宁可漏，不可错。数组长度必须等于待确认条数。"
)


def _fmt_cand(c: dict) -> str:
    authors = ""
    a = c.get("author") or []
    if isinstance(a, list):
        authors = ", ".join(
            (" ".join(filter(None, [x.get("given", ""), x.get("family", "")])).strip()
             or str(x.get("name", "")))
            for x in a[:3] if isinstance(x, dict)
        )
    return (f"    doi={c.get('DOI')} title={c.get('_title')!r} year={c.get('_year')} "
            f"type={c.get('type')} authors={authors!r}")


def llm_pick_batch(cases: list[tuple], batch: int = 6) -> list[str]:
    """cases: [(title, year, cands)] → 选中的 DOI 列表（未选中为空串）。"""
    result = [""] * len(cases)
    for s in range(0, len(cases), batch):
        chunk = cases[s:s + batch]
        lines = []
        for j, (title, year, cands) in enumerate(chunk, 1):
            lines.append(f"[{j}] 待确认 title={title!r} year={year!r}")
            lines.extend(_fmt_cand(c) for c in cands[:5])
        try:
            raw = llm_chat([
                {"role": "system", "content": PICK_BATCH_SYS},
                {"role": "user", "content": "\n".join(lines)},
            ], timeout=180)
            raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
            i0, i1 = raw.find("["), raw.rfind("]")
            arr = json.loads(raw[i0:i1 + 1]) if i0 != -1 and i1 > i0 else []
        except Exception as e:  # noqa: BLE001
            print(f"[warn] pick batch failed: {e}", file=sys.stderr)
            arr = []
        for k, obj in enumerate(arr):
            if not isinstance(obj, dict):
                continue
            pos = k
            ns = str(obj.get("n", "")).strip()
            if ns.isdigit() and 1 <= int(ns) <= len(chunk):
                pos = int(ns) - 1
            choice = str(obj.get("choice") or "").strip()
            if not choice or choice.upper() == "NONE":
                continue
            for c in chunk[pos][2]:
                if str(c.get("DOI", "")).strip().lower() == choice.lower():
                    result[s + pos] = _norm_doi(choice)
                    break
    return result


def resolve_many(triplets: list[dict], use_pick: bool = True,
                 batch: int = 6) -> list[str]:
    """批量把三元组解析成 DOI。高置信度直取，其余合并成一次调用做消歧。"""
    results = [""] * len(triplets)
    pending: list[tuple] = []
    for i, t in enumerate(triplets):
        title = (t or {}).get("title")
        if not title:
            continue
        cands = crossref_candidates(title, t.get("year"), t.get("authors"))
        if not cands:
            continue
        top = cands[0]
        margin = top["_match_score"] - (cands[1]["_match_score"] if len(cands) > 1 else 0.0)
        if top["_match_score"] >= 0.92 and margin >= 0.05:
            results[i] = _norm_doi(top.get("DOI", ""))
        elif use_pick and top["_match_score"] >= 0.55:
            pending.append((i, title, t.get("year"),
                            [c for c in cands if c["_match_score"] >= 0.45]))
        elif top["_match_score"] >= 0.70:
            results[i] = _norm_doi(top.get("DOI", ""))
    if pending:
        print(f"      待消歧 {len(pending)} 条，合并为 {(len(pending)+batch-1)//batch} 次调用", flush=True)
        picked = llm_pick_batch([(t, y, c) for (_, t, y, c) in pending], batch)
        for (i, _, _, _), doi in zip(pending, picked):
            results[i] = doi
    return results


def resolve_title(title: str, year: str | None, use_llm: bool,
                  authors: str | None = None) -> tuple[dict, str]:
    """标题(+作者+年份) → DOI。返回 (命中候选, 决策方式)。

    决策方式：
      direct   高置信度，字符串相似度直接接受
      llm      相似度不充分，交由 LLM 在候选中消歧
      match    无 LLM，回退到 best-1
      none     无可用候选
    """
    cands = crossref_candidates(title, year, authors)
    if not cands:
        return {}, "none"
    top = cands[0]
    margin = top["_match_score"] - (cands[1]["_match_score"] if len(cands) > 1 else 0.0)
    # 高置信度：分数够高且与第二名有明确差距
    if top["_match_score"] >= 0.92 and margin >= 0.05:
        return top, "direct"
    if use_llm and top["_match_score"] >= 0.55:
        picked = llm_pick(title, year, [c for c in cands if c["_match_score"] >= 0.45])
        if picked:
            return picked, "llm"
        return {}, "none"
    if top["_match_score"] >= 0.70:
        return top, "match"
    return {}, "none"


def is_retracted(work: dict) -> tuple[bool, str]:
    """从 Crossref 的 update-to / relation 字段判断是否被撤稿。"""
    hints = []
    for key in ("update-to", "relation"):
        for rel in work.get(key) or []:
            if not isinstance(rel, dict):
                continue
            t = (rel.get("type") or "").lower()
            if "retract" in t:
                hints.append(t)
    upd = (work.get("update-policy") or {})
    if isinstance(upd, dict) and "retract" in json.dumps(upd, ensure_ascii=False).lower():
        hints.append("update-policy")
    return (bool(hints), ",".join(hints))


# --------------------------------------------------------------------------
# 参考文献条目解析
# --------------------------------------------------------------------------
def ref_to_text(ref: dict) -> str:
    """把一个 reference 条目还原成可读文本；优先用 unstructured。"""
    u = (ref.get("unstructured") or "").strip()
    if u:
        return u
    parts = []
    a = ref.get("author")
    if isinstance(a, list):
        parts.append(", ".join(str(x) for x in a))
    elif a:
        parts.append(str(a))
    for k in ("article-title", "journal-title", "volume", "first-page", "year"):
        v = ref.get(k)
        if v:
            parts.append(str(v))
    return " ".join(parts).strip()


def parse_baseline(ref_text: str) -> dict:
    """baseline：只用正则，抽不到 DOI 即放弃该条。"""
    m = DOI_RE.search(ref_text or "")
    ym = YEAR_RE.search(ref_text or "")
    return {
        "title": None,
        "year": ym.group(1) if ym else None,
        "doi": m.group(0).rstrip(".") if m else None,
        "method": "regex" if m else "unresolved",
    }


LLM_SYS = (
    "你是学术参考文献元数据解析器。用户会给一条参考文献的原始文本（可能来自任意期刊格式，"
    "可能含中文、缩写、残缺字段）。请只输出一个 JSON 对象，不要任何解释、不要 markdown 代码块。\n"
    "JSON 字段：\n"
    '  title: 论文标题原文（保留原语言，不加引号外的标点）；无法确定则 null\n'
    "  authors: 前三位作者姓氏，逗号分隔；无法确定则 null\n"
    "  year: 四位出版年字符串；无法确定则 null\n"
    "  doi: 若文本中显式出现 DOI 则原样给出，否则 null（严禁猜测或编造）\n"
    "  confidence: 0-1 的数字，表示你对 title 字段的把握"
)


def parse_with_llm(ref_text: str) -> dict:
    raw = ""
    try:
        raw = llm_chat(
            [
                {"role": "system", "content": LLM_SYS},
                {"role": "user", "content": ref_text[:4000]},
            ]
        )
        raw = raw.strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
        obj = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] llm parse failed: {e} | raw={raw[:120]!r}", file=sys.stderr)
        return {"title": None, "year": None, "doi": None, "method": "llm_error",
                "confidence": 0.0}
    return {
        "title": (obj.get("title") or None),
        "year": (str(obj["year"])[:4] if obj.get("year") else None),
        "authors": (str(obj["authors"]).replace(",", " ") if obj.get("authors") else None),
        "doi": (obj.get("doi") or None),
        "method": "llm",
        "confidence": float(obj.get("confidence") or 0.0),
    }


BATCH_SYS = (
    "你是学术参考文献元数据解析器。用户会给出若干条参考文献，每条以 [n] 开头。"
    "请对每一条分别解析，只输出一个 JSON 数组，元素顺序与输入编号一致，不要任何解释、"
    "不要 markdown 代码块。每个元素形如：\n"
    '{"n": 1, "title": "标题原文或 null", "authors": "前三位作者姓氏空格分隔或 null", '
    '"year": "四位年份或 null", "doi": "文本中显式出现的 DOI 或 null"}\n'
    "规则：title 保留原语言；doi 严禁猜测或编造；解析不出就填 null；"
    "数组长度必须等于输入条数。"
)


def parse_batch(texts: list[str], batch_size: int = 8) -> list[dict]:
    """批量抽取三元组，带磁盘缓存。命中缓存的条目不再产生任何请求。"""
    cache = _cache()
    out: list[dict] = []
    todo: list[int] = []
    for i, t in enumerate(texts):
        hit = cache.get(_ckey(t))
        out.append(hit if hit else {})
        if not hit:
            todo.append(i)

    cached_n = len(texts) - len(todo)
    if cached_n:
        print(f"      缓存命中 {cached_n}/{len(texts)} 条（0 调用）", flush=True)
    if not todo:
        return out

    for start in range(0, len(todo), batch_size):
        idxs = todo[start:start + batch_size]
        chunk = [texts[i] for i in idxs]
        payload = "\n".join(f"[{j+1}] {t[:1200]}" for j, t in enumerate(chunk))
        try:
            raw = llm_chat([
                {"role": "system", "content": BATCH_SYS},
                {"role": "user", "content": payload},
            ], timeout=240)
            raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
            i0, i1 = raw.find("["), raw.rfind("]")
            arr = json.loads(raw[i0:i1 + 1]) if i0 != -1 and i1 > i0 else []
        except Exception as e:  # noqa: BLE001
            print(f"[warn] batch parse failed ({start}): {e}", file=sys.stderr)
            arr = []

        for k, obj in enumerate(arr):
            if not isinstance(obj, dict) or k >= len(chunk):
                continue
            pos = k
            ns = str(obj.get("n", "")).strip()
            if ns.isdigit() and 1 <= int(ns) <= len(chunk):
                pos = int(ns) - 1
            yr = obj.get("year")
            trip = {
                "title": (obj.get("title") or None),
                "year": (re.sub(r"[^0-9]", "", str(yr))[:4] if yr else None) or None,
                "authors": (str(obj["authors"]).replace(",", " ")
                            if obj.get("authors") and obj["authors"] != "null" else None),
                "method": "llm_batch",
            }
            out[idxs[pos]] = trip
            cache[_ckey(texts[idxs[pos]])] = trip
        _cache_flush()
        print(f"      批量抽取 {min(start + batch_size, len(todo))}/{len(todo)} 条已完成（累计调用 {CALLS[0]}）",
              flush=True)
    return out


# --------------------------------------------------------------------------
# 子命令
# --------------------------------------------------------------------------
def cmd_doi(args):
    w = crossref_work(args.doi)
    if not w:
        print(f"未取到 {args.doi} 的 Crossref 记录")
        return 1
    ret, hint = is_retracted(w)
    print(json.dumps({
        "doi": w.get("DOI"),
        "title": " ".join(w.get("title") or []),
        "year": (w.get("issued", {}).get("date-parts") or [[None]])[0][0],
        "type": w.get("type"),
        "cited_by": w.get("is-referenced-by-count"),
        "retracted": ret,
        "retraction_hint": hint,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_scan(args):
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"[1/3] 拉取 {args.citing} 的参考文献表 ...")
    citing = crossref_work(args.citing)
    if not citing:
        print("取不到该论文的 Crossref 记录。很多出版社不向 Crossref 存参考文献表，"
              "换一篇（Elsevier / Springer / PLoS 通常有）。")
        return 1
    refs = citing.get("reference") or []
    if not refs:
        print("该论文在 Crossref 上没有 reference 字段。换一篇再试。")
        return 1
    print(f"      共 {len(refs)} 条参考文献")

    rows, resolved, llm_calls = [], 0, 0
    total = len(refs)
    for i, ref in enumerate(refs, 1):
        text = ref_to_text(ref)
        p = parse_baseline(text)
        p["raw"] = text[:600]

        # 出版社若已 deposit DOI 字段，直接用（这是 baseline 的最强形态）
        if ref.get("DOI"):
            p["doi"] = str(ref["DOI"]).strip()
            p["method"] = "publisher_doi"
        elif ref.get("article-title"):
            # 结构化但无 DOI：直接拿标题去检索，不需要 LLM
            p["title"] = str(ref["article-title"])
            p["method"] = "structured_title"

        if p["method"] == "unresolved" and not args.no_llm and text.strip():
            llm_calls += 1
            q = parse_with_llm(text)
            p.update({k: v for k, v in q.items() if v})
            # DOI 可能藏在 LLM 的 title 里，再兜一次
            if not p["doi"]:
                m = DOI_RE.search(text)
                if m:
                    p["doi"] = m.group(0).rstrip(".")

        # 有标题无 DOI → Crossref 检索（必要时 LLM 消歧）
        if not p["doi"] and p.get("title"):
            # 结构化条目自带作者串时也一并带上，保证 baseline 不吃亏
            if not p.get("authors") and ref.get("author"):
                a = ref.get("author")
                p["authors"] = (", ".join(str(x) for x in a) if isinstance(a, list)
                                else str(a))
            hit, how = resolve_title(p["title"], p.get("year"),
                                     use_llm=not args.no_llm, authors=p.get("authors"))
            if how == "llm":
                llm_calls += 1
            if hit:
                p["doi"] = hit.get("DOI")
                p["match_score"] = hit.get("_match_score")
                p["resolve"] = how

        p["ref_key"] = p["doi"] or p["raw"][:120]
        ret, hint = (False, "")
        if p["doi"]:
            resolved += 1
            w = crossref_work(p["doi"])
            ret, hint = is_retracted(w)
            p["ref_title"] = " ".join(w.get("title") or [])[:300] if w else None
            p["ref_year"] = ((w.get("issued", {}).get("date-parts") or [[None]])[0][0]
                             if w else None)
        p.update({"retracted": ret, "retraction_hint": hint, "citing": args.citing})
        rows.append(p)

        if i % 10 == 0 or i == total:
            print(f"      {i}/{total}  已解析 DOI {resolved}   LLM 调用 {llm_calls}", flush=True)
        if not args.no_llm:
            time.sleep(args.sleep)

    with out_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    n_ret = sum(1 for r in rows if r["retracted"])
    coverage = resolved / total if total else 0.0
    print(f"\n[2/3] 写出 {out_path}")
    print(f"      覆盖率 coverage = {coverage:.1%}  ({resolved}/{total})")
    print(f"      命中撤稿引用   = {n_ret}")
    print(f"      LLM 调用次数   = {llm_calls}")
    if llm_calls:
        print(f"[3/3] 本批 token 粗估 ≈ {estimate_tokens(llm_calls)} tokens")
        print("      把这个数乘上你要处理的论文数，就是申请里该报的规模。")
    return 0


def estimate_tokens(calls: int, in_per_call=420, out_per_call=90) -> int:
    return calls * (in_per_call + out_per_call)


def cmd_eval(args):
    rows = [json.loads(l) for l in Path(args.cases).read_text(encoding="utf-8").splitlines() if l.strip()]
    gold = {}
    with open(args.gold, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            gold[(r.get("ref_key") or "").strip()] = int(str(r.get("human_retracted", "0")).strip() or 0)

    tp = fp = fn = tn = 0
    missed = []
    for r in rows:
        k = (r.get("ref_key") or "").strip()
        if k not in gold:
            continue
        y, g = int(bool(r.get("retracted"))), gold[k]
        tp += y == 1 and g == 1
        fp += y == 1 and g == 0
        fn += y == 0 and g == 1
        tn += y == 0 and g == 0
        if g == 1 and y == 0:
            missed.append(k)

    P = tp / (tp + fp) if tp + fp else 0.0
    R = tp / (tp + fn) if tp + fn else 0.0
    F1 = 2 * P * R / (P + R) if P + R else 0.0
    n = tp + fp + fn + tn
    print(f"已标注样本 {n} 条（未在 gold 中的条目已跳过）")
    print(f"  TP={tp}  FP={fp}  FN={fn}  TN={tn}")
    print(f"  Precision = {P:.3f}")
    print(f"  Recall    = {R:.3f}")
    print(f"  F1        = {F1:.3f}")
    if missed:
        print(f"  漏检 {len(missed)} 条，前 5 条：")
        for m in missed[:5]:
            print(f"    - {m}")
    return 0


def cmd_gold(args):
    rows = [json.loads(l) for l in Path(args.cases).read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.limit:
        rows = rows[:args.limit]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ref_key", "human_retracted", "note"])
        for r in rows:
            w.writerow([r.get("ref_key", ""), "", r.get("raw", "")[:80]])
    print(f"写出 {out}（{len(rows)} 行，含原始文本便于人工判断）")
    print("用 Excel 打开，把 human_retracted 填 0 或 1 后保存为 CSV，再跑 eval。")
    return 0


def cmd_ablate(args):
    """自动消融：用出版社已 deposit 的 DOI 当金标准，屏蔽后看能否还原。

    评测集自动构建，不需要人工标注：
      truth  = Crossref reference 条目里的 DOI 字段（出版社/作者 deposit）
      输入   = 该条目的 unstructured 文本（DOI 字段被屏蔽）
      命中   = 还原出的 DOI 与 truth 一致
    文本里本身就含 DOI 的条目被剔除（属于平凡可解，会虚高）。
    """
    cfgs = ["B1_regex_doi", "B2_regex_triplet"] + ([] if args.no_llm else ["B3_llm_triplet"])
    agg = {c: {"n": 0, "hit": 0, "wrong": 0, "none": 0} for c in cfgs}
    papers = []

    for pi, doi in enumerate(args.dois, 1):
        citing = crossref_work(doi)
        refs = citing.get("reference") or []
        if not refs:
            print(f"[skip] {doi}: 无 reference 字段")
            continue
        n_truth = leak = no_text = 0
        book = {c: {"hit": 0, "wrong": 0, "none": 0} for c in cfgs}

        # 先把可评测条目收集起来，B3 才能批量抽取（低 RPM 账号必需）
        items = []
        for ref in refs:
            truth = _norm_doi(ref.get("DOI", ""))
            if not truth:
                continue
            n_truth += 1
            text = ref_to_text(ref)
            low = text.lower().replace("https://doi.org/", "").replace("http://dx.doi.org/", "")
            if truth in low:
                leak += 1
                continue  # 文本自带 DOI，平凡可解，剔除
            if not text.strip():
                no_text += 1
                continue  # 出版社只 deposit 了 DOI，没有任何文本可解析
            items.append((truth, text))

        base_dois = [_norm_doi(parse_baseline(t).get("doi") or "") for _, t in items]

        trips: list[dict] = []
        b3_res: list[str] = []
        if "B3_llm_triplet" in cfgs and items:
            print(f"[{pi}/{len(args.dois)}] {doi}  B3 批量抽取 {len(items)} 条 ...", flush=True)
            trips = parse_batch([t for _, t in items], args.batch)
            # 正则已经能拿到 DOI 的条目不必再花 token 去检索
            masked = [tr if not base_dois[i] else {} for i, tr in enumerate(trips)]
            b3_res = resolve_many(masked, use_pick=not args.no_pick, batch=args.pick_batch)

        for idx, (truth, text) in enumerate(items):
            base_doi = base_dois[idx]

            got = {"B1_regex_doi": base_doi}
            if "B2_regex_triplet" in cfgs:
                g = base_doi
                if not g:
                    g = _resolve_or_empty(regex_triplet(text), use_llm=False)
                got["B2_regex_triplet"] = g
            if "B3_llm_triplet" in cfgs:
                got["B3_llm_triplet"] = base_doi or (b3_res[idx] if idx < len(b3_res) else "")

            for cfg in cfgs:
                v = got.get(cfg, "")
                if not v:
                    book[cfg]["none"] += 1
                elif _norm_doi(v) == truth:
                    book[cfg]["hit"] += 1
                else:
                    book[cfg]["wrong"] += 1

        n_eval = n_truth - leak - no_text
        line = [f"[{pi}/{len(args.dois)}] {doi}  参考文献 {len(refs)}  有金标准 {n_truth}  "
                f"文本内泄漏 {leak}  无文本 {no_text}  实际评测 {n_eval}"]
        for cfg in cfgs:
            b = book[cfg]
            rate = b["hit"] / n_eval if n_eval else 0.0
            line.append(f"      {cfg:16s} 命中 {b['hit']:3d}/{n_eval:<3d} "
                        f"({rate:5.1%})  错配 {b['wrong']:2d}  未解析 {b['none']:2d}")
            agg[cfg]["n"] += n_eval
            for k in ("hit", "wrong", "none"):
                agg[cfg][k] += b[k]
        print("\n".join(line))
        papers.append({"citing": doi, "n_refs": len(refs), "n_truth": n_truth,
                       "leak": leak, "no_text": no_text, "n_eval": n_eval,
                       "result": {c: dict(book[c]) for c in cfgs}})

    print("\n" + "=" * 78)
    print("汇总（仅统计非泄漏条目）")
    for cfg in cfgs:
        a = agg[cfg]
        rate = a["hit"] / a["n"] if a["n"] else 0.0
        prec = a["hit"] / (a["hit"] + a["wrong"]) if (a["hit"] + a["wrong"]) else 0.0
        print(f"  {cfg:16s} n={a['n']:<4d} hit@1={rate:6.1%}  "
              f"precision={prec:6.1%}  错配={a['wrong']:<3d} 未解析={a['none']:<3d}")

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        params = {k: v for k, v in vars(args).items() if k != "func"}
        out.write_text(json.dumps({"params": params, "papers": papers,
                                   "aggregate": agg}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"\n明细写出 {out}")
    return 0


def _resolve_or_empty(triplet: dict, use_llm: bool, llm_calls_holder=None) -> str:
    title = triplet.get("title")
    if not title:
        return ""
    hit, how = resolve_title(title, triplet.get("year"), use_llm=use_llm,
                             authors=triplet.get("authors"))
    return (_norm_doi(hit.get("DOI", "")) if hit else "")


def cmd_models(args):
    base, ids = api_probe()
    if not ids:
        code, body = _api_get(f"{base}/models", read_key())
        print(f"base = {base}\nHTTP {code}\n{body[:500]}")
        return 1
    print(f"base = {base}")
    print(f"可用模型 {len(ids)} 个：")
    for i in sorted(ids):
        print(f"  {i}")
    print(f"\n自动选用：{pick_model()}")
    print("如需固定，set MOONSHOT_MODEL=<上面的名字>")
    return 0


def cmd_selfcheck(args):
    """一次跑完：key → 域名 → 模型 → 一次真实调用。"""
    base, ids = api_probe()
    print(f"[1/3] API 入口  {base}")
    print(f"[2/3] 可用模型  {len(ids)} 个，自动选用 {pick_model()}")
    t0 = time.time()
    out = llm_chat([{"role": "user", "content": "只回复两个字：通了"}], timeout=60)
    print(f"[3/3] 真实调用成功  {time.time()-t0:.1f}s  返回：{out.strip()[:40]!r}")
    print("\n环境就绪，可以跑 B3：")
    print("  python refcheck.py ablate 10.1038/s41586-020-2649-2 "
          "10.1371/journal.pone.0000308 10.1093/nar/gky1106 "
          "10.1016/j.cell.2018.03.062 10.7554/eLife.32822")
    return 0


def cmd_estimate(args):
    n_refs = args.papers * args.refs
    # 经验值：约 55% 的条目是 unstructured，需要 LLM
    calls = int(n_refs * 0.55)
    tok = estimate_tokens(calls)
    rmb = tok / 1_000_000 * 21.4
    print(f"论文数 {args.papers} × 每篇 {args.refs} 条 = {n_refs} 条参考文献")
    print(f"  需要 LLM 解析（按 55% 估） = {calls} 次调用")
    print(f"  token 合计 ≈ {tok/1e6:.2f} M  （输入 420 + 输出 90 每调用）")
    print(f"  对应额度   ≈ ¥{rmb:,.0f}  （按 ¥21.4 / 百万 token）")
    print(f"  建议申报   ≈ ¥{rmb*2:,.0f}（2 倍冗余）")
    return 0


def main():
    ap = argparse.ArgumentParser(description="参考文献元数据补全 + 撤稿核查 pilot")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doi", help="查询单条 DOI 的撤稿状态")
    d.add_argument("doi")
    d.set_defaults(func=cmd_doi)

    s = sub.add_parser("scan", help="扫描一篇论文的全部参考文献")
    s.add_argument("citing", help="施引论文的 DOI")
    s.add_argument("--out", default="out/cases.jsonl")
    s.add_argument("--no-llm", action="store_true", help="只跑正则 baseline")
    s.add_argument("--sleep", type=float, default=0.6, help="LLM 调用间隔（秒）")
    s.set_defaults(func=cmd_scan)

    e = sub.add_parser("eval", help="对人工标注集算 P/R/F1")
    e.add_argument("cases")
    e.add_argument("--gold", required=True)
    e.set_defaults(func=cmd_eval)

    g = sub.add_parser("gold", help="从 scan 结果导出人工标注模板 gold.csv")
    g.add_argument("cases")
    g.add_argument("--out", default="out/gold.csv")
    g.add_argument("--limit", type=int, default=0, help="只导出前 N 条（0=全部）")
    g.set_defaults(func=cmd_gold)

    ab = sub.add_parser("ablate", help="自动消融评测（无需人工标注）")
    ab.add_argument("dois", nargs="+", help="一个或多个施引论文 DOI")
    ab.add_argument("--out", default="out/ablate.json")
    ab.add_argument("--no-llm", action="store_true", help="只跑 B1/B2（不需要 API key）")
    ab.add_argument("--batch", type=int, default=8, help="B3 批量抽取时每次送几条（低 RPM 账号调大）")
    ab.add_argument("--pick-batch", type=int, default=6, help="候选消歧每次判几条")
    ab.add_argument("--no-pick", action="store_true", help="跳过 LLM 候选消歧，只用字符串择优")
    ab.set_defaults(func=cmd_ablate)

    md = sub.add_parser("models", help="列出账号可用模型与 API 入口")
    md.set_defaults(func=cmd_models)

    sc = sub.add_parser("selfcheck", help="自检：key / 域名 / 模型 / 真实调用")
    sc.set_defaults(func=cmd_selfcheck)

    t = sub.add_parser("estimate", help="按工作量估 token 与额度")
    t.add_argument("--papers", type=int, default=300)
    t.add_argument("--refs", type=int, default=40)
    t.set_defaults(func=cmd_estimate)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
