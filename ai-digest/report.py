# -*- coding: utf-8 -*-
"""把候选清单写成一份日报，格式对齐用户原有的《实用日报》。

三步走，和「一次成稿」的区别在于有料：
  1. 选条：让模型从几十条候选里按板块挑，返回编号
  2. 补料：逐条抓原文正文，避免只靠 100 字摘要瞎编
  3. 成条：逐条调用，每条写「一句话 / 白话拆解 / 你能怎么用」

输入：out/candidates.json
输出：一条 WxPusher HTML 消息 + 更新后的 state/seen_urls.json
"""
from __future__ import annotations

import datetime
import html
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "state" / "seen_urls.json"
KEEP_SEEN = 800

GLM_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
GLM_MODELS = ("glm-5.4", "glm-4.6", "glm-4.5")
PUSH_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 读者是谁、在乎什么。改这一段等于换人设。
VOICE = """读者是一个做自动化、爬虫、游戏逆向的技术人。他不懂学术名词，但动手能力强。
他关心三件事：这东西能不能装、装了有什么用、有什么坑。"""

PICK_PROMPT = """下面是一批今天抓到的候选。

请按板块挑出最值得写的，只返回 JSON，不要任何解释文字。

板块与名额：
- usable：4 条。能下载、能装上就跑的软件/脚本/开源项目/在线工具。必须是「有手就能用」的成品，不要中间件和库。
- attack：2 条。讲「怎么绕过、怎么改、怎么拿到不该拿的东西」的攻方技术内容，必须能讲清原理。
  注意：纯新闻（某某被破解、某某发了声明、漏洞通报）不算，除非里面有可讲的技术机制。
- defend：2 条。讲「怎么检测、怎么拦截」的守方技术内容，要能说清判据。
  纯处罚公告（封了多少号）不算，除非披露了识别手段。
- craft：1 条。别人怎么把一件事做成的经验、思路、踩坑记录。
- cocoon：1 条。跟技术无关的，用来跳出信息茧房的。

硬性要求：
1. 五类合计正好 10 条，不能重复使用同一个编号。
2. 不要行业动态、融资人事、模型跑分、产品评测榜单。
3. usable 尽量优先 Windows 上能用、或跨平台的。

返回格式（只返回这一行 JSON）：
{"usable":[1,5,9,12],"attack":[3,7],"defend":[4,8],"craft":[2],"cocoon":[6]}"""

ITEM_PROMPT = """请为下面这条内容写一段介绍，输出严格按格式的纯文本，不要 Markdown 标记，不要多余的话。

标题：{title}
来源：{source}
摘要：{summary}
正文节选：{body}

格式（三行，每行以标签开头）：
一句话：<不超过 30 字，说清它到底解决什么问题>
白话拆解：<150-300 字。先用生活里的东西打比方讲原理，再说它具体怎么做到的。不要复述标题。>
你能怎么用：<60-120 字。说清对读者有什么用，以及一两个真实的坑或限制。>

写作要求：
- 全中文大白话。专业词非用不可时，当场用一句人话解释。
- 不写「备受关注」「引发热议」「值得关注」这类空话。
- 不确定的地方就写「不明显」，绝对不要编造细节、数字、版本号。
- 正文和摘要都不足以支撑某一段时，宁可写短，不要凑字数。"""

BAN_WORDS = [
    "震惊", "必看", "速看", "免费领", "免费送", "限时免费", "月入", "副业", "搞钱",
    "割韭菜", "慌了", "揭秘", "内幕", "别再", "扫码", "私信", "加我", "加微信",
    "训练营", "包会", "0基础", "带货", "优惠券", "点击领取", "薅羊毛", "躺赚",
    "速抢", "手慢无", "限时", "特惠", "折扣", "仅需", "只需", "门票", "报名", "抢购", "秒杀",
]


def http(url: str, timeout: int = 20, data: bytes | None = None,
         headers: dict | None = None) -> bytes:
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h)
    with _OPENER.open(req, timeout=timeout) as r:
        return r.read()


def glm(messages: list[dict], max_tokens: int = 900, temp: float = 0.6) -> str | None:
    key = (os.environ.get("GLM_API_KEY") or "").strip()
    if not key:
        return None
    for model in GLM_MODELS:
        body = {
            "model": model,
            "messages": messages,
            "temperature": temp,
            "max_tokens": max_tokens,
        }
        try:
            raw = http(
                GLM_URL,
                timeout=240,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            )
            text = (json.loads(raw.decode("utf-8"))["choices"][0]["message"]["content"] or "").strip()
            if text:
                return text
            print(f"    [AI] {model} 返回空内容，换下一个")
        except Exception as e:  # noqa: BLE001
            print(f"    [AI] {model} 失败：{e}")
    return None


def clean_text(s: str) -> str:
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_body(url: str, limit: int = 1800) -> str:
    """抓原文正文。抓不到就返回空串，交给模型按摘要写。"""
    try:
        text = clean_text(http(url, timeout=12).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return ""
    for junk in ("Skip to content", "Cookie", "Sign in"):
        text = text.replace(junk, "")
    return text[:limit]


def banned(title: str) -> bool:
    t = (title or "").lower()
    return any(w.lower() in t for w in BAN_WORDS)


def load_rows() -> list[dict]:
    p = BASE / "out" / "candidates.json"
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[错误] 读不到候选：{e}")
        return []
    return [r for r in rows
            if r.get("title") and r.get("link") and not banned(r["title"])]


def pick(rows: list[dict]) -> dict:
    listing = []
    for i, r in enumerate(rows, 1):
        summary = (r.get("summary") or "")[:120].replace("\n", " ")
        listing.append(
            f"{i}. [{r.get('group','其他')}] {r['title']}\n   {summary}\n   {r.get('source','')}"
        )
    prompt = PICK_PROMPT + "\n\n候选：\n" + "\n".join(listing)
    raw = glm(
        [{"role": "system", "content": VOICE}, {"role": "user", "content": prompt}],
        max_tokens=8000,
        temp=0.3,
    )
    if raw:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                plan = json.loads(m.group(0))
                if all(isinstance(plan.get(k), list)
                       for k in ("usable", "attack", "defend", "craft", "cocoon")):
                    return plan
            except Exception:  # noqa: BLE001
                pass
    print("[警告] 选条失败，退回按分数取")
    print("[DEBUG-pick]", repr(raw)[:600] if raw else "raw 为空")
    n = min(len(rows), 10)
    idx = list(range(1, n + 1))
    return {
        "usable": idx[0:4], "attack": idx[4:6], "defend": idx[6:8],
        "craft": idx[8:9], "cocoon": idx[9:10],
    }


def gen_item(row: dict) -> dict:
    body = fetch_body(row["link"])
    prompt = ITEM_PROMPT.format(
        title=row["title"],
        source=row.get("source", ""),
        summary=(row.get("summary") or "")[:400],
        body=body or "（没抓到正文，只有上面的摘要）",
    )
    raw = glm(
        [{"role": "system", "content": VOICE}, {"role": "user", "content": prompt}],
        max_tokens=6000,
        temp=0.65,
    ) or ""

    def grab(tag: str) -> str:
        m = re.search(r"\**" + tag + r"\**\s*[：:]\s*(.+)", raw)
        return m.group(1).strip().split("\n")[0].strip() if m else ""

    one, deep, use = grab("一句话"), grab("白话拆解"), grab("你能怎么用")
    if not one:
        print("[DEBUG-item]", repr(raw)[:400])
    if not (one or deep):
        one = (row.get("summary") or row["title"])[:60]
        deep = (row.get("summary") or "")[:200]
        use = "今天没写出解读，先看原文。"
    return {
        "title": row["title"], "source": row.get("source", ""), "link": row["link"],
        "one": one, "deep": deep, "use": use,
    }


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def section_html(items: list[dict], start: int, tag: str = "") -> str:
    parts = []
    n = start
    for it in items:
        parts.append(f"<p><b>{n}. {esc(tag + it['title'])}</b></p>")
        parts.append(f"<p><b>一句话</b>：{esc(it['one'])}</p>")
        parts.append(f"<p><b>白话拆解</b>：{esc(it['deep'])}</p>")
        parts.append(f"<p><b>你能怎么用</b>：{esc(it['use'])}</p>")
        parts.append(
            f'<p><span style="color:#888">{esc(it["source"])} · '
            f'<a href="{html.escape(it["link"])}">原文</a></span></p>'
        )
        n += 1
    return "".join(parts)


def build_html(picked: dict, extras: list[dict], when: str, day: str) -> str:
    total = sum(len(picked[k]) for k in ("usable", "attack", "defend", "craft", "cocoon"))
    out = [f"<h3>实用日报 · {day} {when}</h3>",
           f"<p>本期 {total} 条 + 1 条破圈。每条都用大白话讲，不出现专业术语。</p>",
           "<h3>能直接拿来用的</h3>",
           section_html(picked["usable"], 1)]

    out.append("<h3>猫鼠游戏：一边怎么改 / 一边怎么抓</h3>")
    out.append('<p><span style="color:#888">攻方只讲原理和攻击面，不给操作步骤。</span></p>')
    atk, dfd = picked["attack"], picked["defend"]
    seq = []
    for i in range(max(len(atk), len(dfd))):
        if i < len(atk):
            seq.append(("【攻】", atk[i]))
        if i < len(dfd):
            seq.append(("【守】", dfd[i]))
    base = len(picked["usable"]) + 1
    for i, (tag, it) in enumerate(seq):
        out.append(section_html([it], base + i, tag))

    start = base + len(seq)
    out.append("<h3>别人是怎么做的（能照着想）</h3>")
    out.append(section_html(picked["craft"], start))

    out.append("<h3>破圈一条</h3>")
    out.append(section_html(picked["cocoon"], start + len(picked["craft"])))

    if extras:
        out.append("<h3>加餐：顺手收藏</h3>")
        out.append("".join(
            f'<p>· {esc(e["title"])}（{esc(e["source"])}）'
            f'<a href="{html.escape(e["link"])}">原文</a></p>' for e in extras
        ))
    return "".join(out)


def push(summary: str, body: str) -> bool:
    spt = (os.environ.get("WXPUSHER_SPT") or "").strip()
    if not spt:
        print("[错误] 没有 WXPUSHER_SPT")
        return False
    payload = {"spt": spt, "content": body, "summary": summary[:60], "contentType": 2}
    try:
        raw = http(PUSH_URL, timeout=30,
                   data=json.dumps(payload).encode("utf-8"),
                   headers={"Content-Type": "application/json"})
        data = json.loads(raw.decode("utf-8"))
        ok = data.get("code") == 1000
        print(f"[推送] {'成功' if ok else '失败：' + str(data.get('msg', data))}")
        print(f"[长度] {len(body)} 字符")
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"[推送] 请求失败：{e}")
        return False


def update_seen(rows: list[dict]) -> None:
    try:
        old = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        old = []
    merged: list[str] = []
    for u in [r["link"] for r in rows] + list(old):
        u = str(u).rstrip("/").lower()
        if u and u not in merged:
            merged.append(u)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(merged[:KEEP_SEEN], ensure_ascii=False, indent=1) + "\n",
                     encoding="utf-8")
    print(f"[状态] 已记录 {min(len(merged), KEEP_SEEN)} 条历史链接")


def main() -> int:
    rows = load_rows()
    if not rows:
        print("[错误] 候选是空的")
        return 1
    try:
        seen = {str(u).rstrip("/").lower() for u in json.loads(STATE.read_text(encoding="utf-8"))}
    except Exception:
        seen = set()
    fresh = [r for r in rows if r["link"].rstrip("/").lower() not in seen]
    print(f"候选 {len(rows)} 条，没推过的 {len(fresh)} 条")
    if len(fresh) < 6:
        print("新内容太少，今天不推")
        return 0

    plan = pick(fresh)
    picked: dict[str, list[dict]] = {}
    used: set[int] = set()
    for key in ("usable", "attack", "defend", "craft", "cocoon"):
        picked[key] = []
        for i in plan.get(key, []):
            if not isinstance(i, int) or not (1 <= i <= len(fresh)) or i in used:
                continue
            used.add(i)
            picked[key].append(fresh[i - 1])
    print("选中：" + "，".join(f"{k}={len(v)}" for k, v in picked.items()))

    targets = [it for k in ("usable", "attack", "defend", "craft", "cocoon") for it in picked[k]]
    if not targets:
        print("[错误] 一条都没选中")
        return 1

    print(f"逐条成稿（{len(targets)} 条）")
    with ThreadPoolExecutor(max_workers=3) as pool:
        generated = list(pool.map(gen_item, targets))
    it = iter(generated)
    for key in ("usable", "attack", "defend", "craft", "cocoon"):
        picked[key] = [next(it) for _ in picked[key]]

    rest = [r for i, r in enumerate(fresh, 1) if i not in used]
    rest.sort(key=lambda r: int(r.get("score") or 0), reverse=True)
    extras = [{"title": r["title"], "source": r.get("source", ""), "link": r["link"]}
              for r in rest[:3]]

    now = datetime.datetime.now(datetime.timezone.utc)
    when = "早报" if now.hour < 6 else "晚报"
    day = (now + datetime.timedelta(hours=8)).strftime("%m-%d")
    body = build_html(picked, extras, when, day)

    # 试跑模式：只落盘看格式，不推送。排查格式问题时用。
    if (os.environ.get("DRY_RUN") or "") == "1":
        out = BASE / "out" / "digest-preview.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body, encoding="utf-8")
        print(f"[试跑] 已写出 {out}，{len(body)} 字符，未推送")
        return 0

    if not push(f"实用日报 {day} {when}", body):
        return 1
    update_seen(fresh)
    return 0


if __name__ == "__main__":
    sys.exit(main())
