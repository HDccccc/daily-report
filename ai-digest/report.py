# -*- coding: utf-8 -*-
"""把候选清单交给大模型，写成一份能直接看的日报，再推到微信。

输入：out/candidates.json（由 collect.py 生成）
输出：一条 WxPusher 消息 + 更新后的 state/seen_urls.json
"""
from __future__ import annotations

import datetime
import html
import json
import os
import sys
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "state" / "seen_urls.json"
KEEP_SEEN = 800

GLM_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
GLM_MODELS = ("glm-4-flash", "glm-4.7-flash", "glm-4-air")
PUSH_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SYSTEM_PROMPT = """你在给一个做自动化、爬虫、游戏逆向的技术人写每日简报。

他的口味，必须严格照做：
1. 只要「能上手用」和「讲清怎么做」的东西。行业动态、融资人事、产品评测榜单，一律不要。
2. 每条必须说人话：先说这东西是干嘛的，再说他为什么要看。术语非用不可时，当场一句话解释。
3. 不写"备受关注""引发热议""值得关注"这种空话。
4. 标题和链接必须从给定清单里原样照抄，一个字符都不许改，更不许自己编链接。
5. 输出纯 HTML 片段，只用 <h3> <p> <b> <a href="..."> 这几个标签，不要 <html> <body> <ul> <li>。
6. 全文控制在 1200 字以内。
7. 禁止出现营销词：限时、折扣、优惠、免费领、点击、扫码、加群、私信。"""

STRUCT_PROMPT = """请从下面这些候选里挑内容，按固定结构写今天的日报。

结构（四个小节，标题就用这四个）：
【今天能直接用的】3-4 条。能下载、能装上就跑：软件、脚本、开源项目、在线工具。
【攻防·猫鼠游戏】正好 2 条。一条讲防守方怎么检测/拦截，一条讲进攻方怎么绕过/反检测，两边必须一边一条。
【破圈一条】1 条。跟技术无关的，用来跳出信息茧房：科学、生物、太空、设计、社会议题都行。
【加餐收藏】1-2 条。今天用不上但值得存着：深度长文、原理剖析、冷门硬货。

每条格式：<p><b>名字</b> —— 这东西干嘛的、为什么值得看。<a href="原链接">原文</a></p>

如果某一类实在挑不出合适的，就写"今天这一类没有像样的"，不要拿别的凑数。"""


def load_candidates() -> list[dict]:
    p = BASE / "out" / "candidates.json"
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[错误] 读不到候选清单：{e}")
        return []
    return [r for r in rows if r.get("title") and r.get("link")]


def build_user_prompt(rows: list[dict]) -> str:
    # 优先关注排前面，控制总条数避免输入过长
    rows = sorted(rows, key=lambda r: r.get("score", 0), reverse=True)[:50]
    lines = [STRUCT_PROMPT, "", "候选清单："]
    for i, r in enumerate(rows, 1):
        summary = (r.get("summary") or "")[:140].replace("\n", " ")
        lines.append(
            f"#{i} [{r.get('group','其他')}] {r['title']}\n"
            f"    摘要：{summary}\n"
            f"    链接：{r['link']}"
        )
    return "\n".join(lines)


def ask_glm(user_prompt: str) -> str | None:
    key = (os.environ.get("GLM_API_KEY") or "").strip()
    if not key:
        print("[跳过 AI] 没有 GLM_API_KEY")
        return None
    for model in GLM_MODELS:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.8,
            "max_tokens": 2000,
        }
        try:
            req = urllib.request.Request(
                GLM_URL,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            )
            with _OPENER.open(req, timeout=120) as r:
                data = json.loads(r.read().decode("utf-8"))
            text = (data["choices"][0]["message"]["content"] or "").strip()
            print(f"[AI] {model} 返回 {len(text)} 字")
            return text
        except Exception as e:  # noqa: BLE001
            print(f"[AI] {model} 失败：{str(e)[:100]}")
    return None


def fallback_html(rows: list[dict]) -> str:
    parts = ["<h3>实用技术日报</h3>", "<p><b>今天模型没返回，先给命中最高的几条</b></p>"]
    for r in sorted(rows, key=lambda x: x.get("score", 0), reverse=True)[:8]:
        title = html.escape(r["title"])
        parts.append(
            f'<p><b>{title}</b><br>'
            f'<span style="color:#888">{html.escape(r.get("source",""))}</span> '
            f'<a href="{html.escape(r["link"])}">原文</a></p>'
        )
    return "".join(parts)


def push(summary: str, body: str) -> bool:
    spt = (os.environ.get("WXPUSHER_SPT") or "").strip()
    if not spt:
        print("[错误] 没有 WXPUSHER_SPT")
        return False
    payload = {"spt": spt, "content": body, "summary": summary[:60], "contentType": 2}
    req = urllib.request.Request(
        PUSH_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        ok = data.get("code") == 1000
        print(f"[推送] {'成功' if ok else '失败：' + str(data.get('msg', data))}")
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"[推送] 请求失败：{e}")
        return False


def update_seen(rows: list[dict]) -> None:
    try:
        old = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        old = []
    merged = []
    for u in [r["link"] for r in rows] + list(old):
        u = str(u).rstrip("/").lower()
        if u and u not in merged:
            merged.append(u)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(
        json.dumps(merged[:KEEP_SEEN], ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    print(f"[状态] 已记录 {min(len(merged), KEEP_SEEN)} 条历史链接")


def main() -> int:
    rows = load_candidates()
    if not rows:
        print("[错误] 候选是空的，今天可能所有源都没抓到")
        return 1
    print(f"候选 {len(rows)} 条")

    # 同一批候选只推一次：先按历史记录过滤
    try:
        seen = {str(u).rstrip("/").lower() for u in json.loads(STATE.read_text(encoding="utf-8"))}
    except Exception:
        seen = set()
    fresh = [r for r in rows if r["link"].rstrip("/").lower() not in seen]
    print(f"其中没推过的 {len(fresh)} 条")
    if not fresh:
        print("没有新内容，今天不推")
        return 0

    ai = ask_glm(build_user_prompt(fresh))
    body = ai if ai else fallback_html(fresh)
    day = datetime.date.today().strftime("%m-%d")
    if not push(f"实用技术日报 {day}", body):
        return 1
    update_seen(fresh)
    return 0


if __name__ == "__main__":
    sys.exit(main())
