# -*- coding: utf-8 -*-
"""AI 资讯采集器。

从白名单 RSS 源抓取 -> 去重 -> 剔除营销号关键词 -> 按分组输出候选清单。

用法:
    python collect.py                 # 抓取全部近期条目
    python collect.py --hours 24      # 只看最近 24 小时
    python collect.py --limit 80
"""
import argparse
import gzip
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT_DIR = BASE / "out"
# 注意：部分站点（MarkTechPost 等）会对完整 Chrome UA 返回 403，
# 简短 UA + 通配 Accept 反而最稳，不要"优化"成带 Safari 的长 UA。
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
# 顺序即优先级。口味口径（2026-10-04 第七版，在提问法基础上放开领域）：
# 用户追加三条：① 领域放开，不再限定 AI，只要「能上手用」就收；
# ② 「能直接用的东西」与「讲做法的干货」两种都要；③ 每条必须彻底翻译成大白话。
# 仍不要：行业动态 / 资本人事 / 产品评测榜单。原理与论文不排斥，但必须能落到实践。
# 「直接能用」排第一，因为用户今天明确留下的是「能直接下载来用的东西」。
ORDER = [
    "直接能用",
    "游戏与反检测",
    "外挂与绕过",
    "自动化与脚本",
    "讲做法",
    "工程与优化",
    "原理与论文",
    "安全与逆向",
    "社区共识",
    "官方发布",
    "媒体参考",
    "其他",
]
# 「破圈视野」不参与常规分组排序，单独输出为「◇ 破圈候选」，
# 用来每期固定掺入 1 条跳出信息茧房的内容。
COCOON_GROUP = "破圈视野"


def focus_score(text, focus_kw, avoid_kw):
    """按用户偏好打分：命中关注词加分，命中"不爱看"的词减分。"""
    low = norm(text)
    score = sum(1 for w in focus_kw if w and w in low)
    score -= sum(1 for w in avoid_kw if w and w in low)
    return score


def load_cfg():
    return json.loads((BASE / "config.json").read_text(encoding="utf-8"))


def set_proxy(url):
    """全局设置抓取代理。

    url 形如 "http://127.0.0.1:7890"（本机代理客户端默认端口），留空则不使用代理。
    设置后会切换 urllib 的全局 opener，fetch() 不需要改动。
    """
    url = (url or "").strip()
    if url:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": url, "https": url})
        )
    else:
        opener = urllib.request.build_opener()
    urllib.request.install_opener(opener)
    return url


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw


def fetch_retry(url, attempts=2, timeout=30):
    """抓取带重试。网络抖动或代理 502 时能救回一部分源。"""
    last = None
    for _ in range(attempts):
        try:
            return fetch(url, timeout)
        except Exception as exc:
            last = exc
            time.sleep(2)
    raise last


def norm(text):
    """统一弯引号、破折号等字符，否则 "Don\u2019t miss" 匹配不上黑名单里的 "don't miss"。"""
    table = {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": "-", "\u00a0": " ",
    }
    for src, dst in table.items():
        text = text.replace(src, dst)
    return text.lower()


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return " ".join(text.split())


def parse_dt(raw):
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    for fmt in (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            continue
    return None


def _parse_xml(raw):
    """解析 XML。部分中文站（如吾爱破解）用 GBK 声明，而 Python 自带的解析器只认
    UTF-8 / UTF-16，直接喂 bytes 会报「multi-byte encodings are not supported」。
    这里降级：先按原编码解成文本，把声明改写成 utf-8，再重新编码后解析。"""
    if isinstance(raw, (bytes, bytearray)):
        try:
            return ET.fromstring(raw)
        except (ET.ParseError, ValueError):
            head = raw[:300]
            m = re.search(rb"""encoding=["']([\w.-]+)["']""", head)
            enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
            text = raw.decode(enc, "replace")
            text = re.sub(r"""encoding=["'][^"']+["']""", 'encoding="utf-8"', text, count=1)
            return ET.fromstring(text.encode("utf-8"))
    return ET.fromstring(raw)


def parse_feed(raw):
    root = _parse_xml(raw)
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1] not in ("item", "entry"):
            continue
        rec = {"title": "", "link": "", "summary": "", "date": ""}
        for child in el:
            tag = child.tag.split("}")[-1]
            if tag == "title":
                rec["title"] = clean(child.text)
            elif tag == "link":
                href = child.get("href")
                rel = child.get("rel", "alternate")
                if href and (not rec["link"] or rel == "alternate"):
                    rec["link"] = href
                elif (child.text or "").strip() and not rec["link"]:
                    rec["link"] = child.text.strip()
            elif tag in ("description", "summary", "content") and not rec["summary"]:
                rec["summary"] = clean(child.text)
            elif tag in ("pubDate", "published", "updated", "date") and not rec["date"]:
                rec["date"] = (child.text or "").strip()
        if rec["title"]:
            out.append(rec)
    return out


def dedupe_key(title):
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]", "", title).lower()[:60]


def parse_hn_algolia(raw):
    """解析 Hacker News 官方搜索接口（Algolia）返回的 JSON。

    为什么不用 hnrss.org：那批源会被本机代理整段 502，且只能按时间倒序、
    无法「按相关性」捞外挂/逆向这类低频题材。Algolia 是 HN 官方搜索后端，
    支持关键词相关性排序 + created_at_i 时间过滤，稳定且不挑 UA。
    """
    j = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw)
    out = []
    for h in j.get("hits", []):
        title = clean(h.get("title") or "")
        if not title:
            continue
        link = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID','')}"
        bits = []
        if h.get("points") is not None:
            bits.append(f"HN {h['points']} 赞")
        if h.get("num_comments"):
            bits.append(f"{h['num_comments']} 条讨论")
        body = clean(h.get("story_text") or "")
        if body:
            bits.append(body)
        out.append(
            {
                "title": title,
                "link": link,
                "summary": " · ".join(bits)[:400],
                "date": h.get("created_at") or "",
            }
        )
    return out


URL_RE = re.compile(r"https?://[^\s)\]<>\"'，。；]+")


def used_links(out_dir, exclude=None):
    """跨期去重：读仓库里保存过的链接清单。

    云端每次都是干净检出，没有历史日报可扫，所以把「已经推过哪些链接」
    单独存成状态文件，由工作流在跑完后提交回仓库。
    """
    p = BASE / "state" / "seen_urls.json"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {str(u).rstrip("/").lower() for u in raw if u}
    except Exception:
        return set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=0, help="只保留最近 N 小时，0 表示不限")
    ap.add_argument("--limit", type=int, default=0, help="最多保留条数，0 表示用配置值")
    ap.add_argument("--no-history", action="store_true", help="不做跨期去重（历史日报里出现过的链接仍会进候选）")
    args = ap.parse_args()

    cfg = load_cfg()
    ban = [norm(w) for w in cfg.get("ban_words", [])]
    focus_kw = [norm(w) for w in cfg.get("focus_keywords", [])]
    avoid_kw = [norm(w) for w in cfg.get("avoid_keywords", [])]
    limit = args.limit or cfg.get("max_items", 60)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=args.hours) if args.hours else None

    seen = set()
    used = set() if args.no_history else used_links(OUT_DIR)
    skipped_used = 0
    rows = []
    report = []

    # 并发抓取：源多且常有一批被代理挡住（502 / 超时），串行时每个源要硬等 20~60 秒，
    # 整轮能拖到十几分钟。并发后总耗时约等于最慢的那个源。
    def grab(src):
        # hnrss.org 会整段时间整体 502（代理侧），此时重试毫无意义且每个源要拖 30+30 秒，
        # 对它单独用短超时 + 不重试。
        is_hn = "hnrss.org" in src["url"]
        url = src["url"]
        # Algolia 源用 {since} 占位符把「最近 N 天」编进查询参数（默认 30 天）。
        if "{since}" in url:
            days = int(src.get("since_days", 30))
            url = url.replace("{since}", str(int(time.time()) - days * 86400))
        try:
            data = fetch_retry(url, attempts=1 if is_hn else 2, timeout=10 if is_hn else 20)
            if src.get("type") == "hn_algolia":
                return parse_hn_algolia(data), None
            return parse_feed(data), None
        except Exception as exc:
            return None, str(exc)[:50]

    for s in cfg["sources"]:
        if s.get("enabled", True) is False:
            report.append((s["name"], "SKIP", 0, "已停用"))
    live = [s for s in cfg["sources"] if s.get("enabled", True) is not False]
    fetched = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(grab, s): s for s in live}
        for fut in as_completed(futs):
            src = futs[fut]
            fetched[src["name"]] = fut.result()

    for src in cfg["sources"]:
        if src.get("enabled", True) is False:
            continue
        items, err = fetched.get(src["name"], (None, "未抓取"))
        if items is None:
            report.append((src["name"], "FAIL", 0, err or ""))
            continue
        src_limit = src.get("limit")
        # require_any：站点内容太泛时（游戏站、新闻站），只收命中这些词中的任意一个的条目
        src_req = [norm(w) for w in src.get("require_any", [])]
        kept = 0
        for item in items:
            title = item["title"]
            key = dedupe_key(title)
            if not key or key in seen:
                continue
            low = norm(f"{title} {item['summary']}")
            if any(word in low for word in ban):
                continue
            if src_req and not any(word in low for word in src_req):
                continue
            if used and item["link"].rstrip("/").lower() in used:
                skipped_used += 1
                continue
            dt = parse_dt(item["date"])
            # 外挂/逆向这类低频题材，一天内常常一条都没有，硬套 --hours 会让整组长期空着。
            # 这类源在配置里标 ignore_hours，靠「跨期去重」保证不重复推送。
            if cutoff and dt and dt < cutoff and not src.get("ignore_hours"):
                continue
            seen.add(key)
            rows.append(
                {
                    "title": title,
                    "link": item["link"],
                    "summary": item["summary"][:400],
                    "source": src["name"],
                    "group": src.get("group", "其他"),
                    "dt": dt.isoformat() if dt else "",
                    "score": focus_score(f"{title} {item['summary']}", focus_kw, avoid_kw),
                }
            )
            kept += 1
            if src_limit and kept >= src_limit:
                break
        report.append((src["name"], "OK", kept, ""))

    rows.sort(key=lambda r: r["dt"], reverse=True)
    rows = rows[:limit]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "candidates.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 命中用户偏好的条目：写日报时优先从这里挑
    focus_rows = [r for r in rows if r["score"] > 0]
    focus_rows.sort(key=lambda r: r["score"], reverse=True)

    # 破圈候选：来自「破圈视野」组、且不撞用户"不爱看"词的内容，
    # 每期固定掺 1 条，防止信息茧房。
    cocoon_cfg = cfg.get("cocoon_break", {}) or {}
    cocoon_rows = []
    if cocoon_cfg.get("enabled", True):
        cocoon_groups = set(cocoon_cfg.get("groups", [COCOON_GROUP]))
        cand = [r for r in rows if r["group"] in cocoon_groups]
        if cocoon_cfg.get("exclude_avoid", True):
            cand = [r for r in cand if r["score"] >= 0]
        cand.sort(key=lambda r: r["dt"], reverse=True)
        cocoon_rows = cand[: int(cocoon_cfg.get("pick", 4))]

    lines = ["# 实用资讯候选清单", "", f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]
    if focus_rows:
        lines.append(f"## ★ 优先关注（命中偏好词，共 {len(focus_rows)} 条）")
        lines.append("")
        for r in focus_rows[:20]:
            lines.append(
                f"- **★{r['score']} {r['title']}**  \n"
                f"  `{r['source']}` / `{r['group']}` {r['dt'][:16]}  \n  {r['link']}"
            )
            if r["summary"]:
                lines.append(f"  > {r['summary'][:200]}")
        lines.append("")
    if cocoon_rows:
        lines.append(f"## ◇ 破圈候选（跳出信息茧房，共 {len(cocoon_rows)} 条）")
        lines.append("每期从这里固定挑 1 条，放在日报末尾的「## 破圈一条」。")
        lines.append("")
        for r in cocoon_rows:
            lines.append(
                f"- **{r['title']}**  \n"
                f"  `{r['source']}` {r['dt'][:16]}  \n  {r['link']}"
            )
            if r["summary"]:
                lines.append(f"  > {r['summary'][:200]}")
        lines.append("")
    for group in ORDER:
        if group in (cocoon_cfg.get("groups", []) if isinstance(cocoon_cfg, dict) else []):
            continue
        group_rows = [r for r in rows if r["group"] == group]
        if not group_rows:
            continue
        group_rows.sort(key=lambda r: r["score"], reverse=True)
        lines.append(f"## {group}（{len(group_rows)} 条）")
        lines.append("")
        for r in group_rows:
            mark = f" ★{r['score']}" if r["score"] > 0 else ""
            lines.append(
                f"- **{r['title']}**{mark}  \n  `{r['source']}` {r['dt'][:16]}  \n  {r['link']}"
            )
            if r["summary"]:
                lines.append(f"  > {r['summary'][:180]}")
        lines.append("")
    (OUT_DIR / "candidates.md").write_text("\n".join(lines), encoding="utf-8")

    print(f"共采集 {len(rows)} 条（其中 {len(focus_rows)} 条命中偏好，{len(cocoon_rows)} 条破圈候选）-> {OUT_DIR / 'candidates.md'}")
    if skipped_used:
        print(f"  跨期去重：跳过 {skipped_used} 条已在历史日报中推送过的条目")
    for name, status, kept, err in report:
        print(f"  [{status}] {name}: {kept} 条 {err}")


if __name__ == "__main__":
    sys.exit(main())
