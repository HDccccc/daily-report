# -*- coding: utf-8 -*-
"""Steam 热度日报：抓榜单 -> AI 整合 -> 推送微信。

全部走标准库，不装第三方包。密钥从环境变量读：
  WXPUSHER_SPT   WxPusher 应用令牌
  GLM_API_KEY    智谱开放平台 Key

设计原则：AI 那一步失败也要把原始数据推出去，不能因为模型抽风就当天断更。
"""
from __future__ import annotations

import datetime
import html
import json
import os
import sys
import time
import urllib.request

TOP_N = 30
CHART = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/"
DETAIL_CN = "https://store.steampowered.com/api/appdetails?appids={aid}&cc=cn&l=schinese"
DETAIL_US = "https://store.steampowered.com/api/appdetails?appids={aid}&cc=us&l=schinese"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

GLM_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
GLM_MODELS = ("glm-4-flash", "glm-4.7-flash", "glm-4-air")
PUSH_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"

# 显式禁用环境里的 http_proxy / https_proxy。
# 本机常残留一个指向失效端口的代理变量，urllib 会老老实实走它然后 502；
# 云端 runner 没有代理，用同一个 opener 也不受影响。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SYSTEM_PROMPT = """你是一个给游戏从业者写每日简报的编辑。读者关心的是：这款游戏为什么火、怎么赚钱。

写作要求：
1. 全中文，大白话，不写行业黑话，不堆形容词。
2. 每条必须说清楚三件事：这是什么玩法、现在为什么这么多人玩、它的钱是怎么收的（买断/内购/DLC/订阅/皮肤）。
3. 不要写"备受期待""引发热议"这类空话。信息不确定的就直说"看不出"。
4. 输出纯 HTML 片段，只用 <h3> <p> <b> <span style="color:#888"> 这几个标签，不要 <html> <body> <ul>。
5. 总长度控制在 1500 字以内，微信里一屏能看完。
6. 不要出现营销词：限时、折扣、优惠、免费领、点击、扫码。"""


def http_json(url: str, timeout: int = 25, retry: int = 2):
    last = None
    for i in range(retry + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"}
            )
            with _OPENER.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            if i < retry:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"请求失败 {url[:70]}：{last}")


def fetch_chart() -> list[dict]:
    return http_json(CHART)["response"]["ranks"]


def fetch_detail(appid: int) -> dict | None:
    """国区没上架时回退美区，语言仍用中文，否则拿回来的是英文名。"""
    for tpl, region in ((DETAIL_CN, "cn"), (DETAIL_US, "us")):
        try:
            payload = http_json(tpl.format(aid=appid), retry=1)
        except Exception as e:  # noqa: BLE001
            print(f"  [warn] {appid} 详情失败：{str(e)[:60]}")
            continue
        node = payload.get(str(appid)) or {}
        if node.get("success"):
            data = node.get("data") or {}
            data["_region"] = region
            return data
    return None


def money_signals(d: dict) -> list[str]:
    out = []
    cats = [c.get("description", "") for c in d.get("categories", [])]
    gens = [g.get("description", "") for g in d.get("genres", [])]
    if d.get("is_free"):
        out.append("本体免费")
    if any("应用内购买" in c for c in cats):
        out.append("内购")
    dlc = d.get("dlc") or []
    if dlc:
        out.append(f"DLC×{len(dlc)}")
    if any("创意工坊" in c for c in cats):
        out.append("工坊UGC")
    if any("大型多人在线" in c for c in cats):
        out.append("MMO")
    if any("抢先体验" in g for g in gens):
        out.append("抢先体验")
    price = d.get("price_overview") or {}
    if price.get("final_formatted"):
        out.append(f"买断{price['final_formatted']}")
    elif price.get("initial_formatted"):
        out.append(f"原价{price['initial_formatted']}")
    elif not d.get("is_free"):
        out.append("国区无价")
    return out


def collect() -> dict:
    ranks = fetch_chart()[:TOP_N]
    print(f"榜单 {len(ranks)} 条，开始补详情")
    items = []
    fail = 0
    for i, row in enumerate(ranks, 1):
        appid = row["appid"]
        detail = fetch_detail(appid)
        if detail:
            fail = 0
        else:
            fail += 1
        rec = {
            "rank": row.get("rank"),
            "appid": appid,
            "peak": row.get("peak_in_game"),
            "last_week_rank": row.get("last_week_rank"),
            "rank_delta": (
                row["last_week_rank"] - row["rank"]
                if row.get("last_week_rank") and row.get("rank")
                else None
            ),
            "name": None,
            "genres": [],
            "signals": [],
            "price": None,
            "short_description": None,
        }
        if detail:
            rec.update(
                {
                    "name": detail.get("name"),
                    "genres": [g.get("description") for g in detail.get("genres", [])],
                    "signals": money_signals(detail),
                    "price": (detail.get("price_overview") or {}).get("final_formatted"),
                    "short_description": detail.get("short_description"),
                }
            )
        items.append(rec)
        peak = rec["peak"] if isinstance(rec["peak"], int) else 0
        print(f"  {i:2d}. {(rec['name'] or 'appid ' + str(appid))[:30]:30s} {peak:,}")
        if fail >= 6:
            print("[中止] 连续取不到详情，线路可能有问题")
            break
        if i < len(ranks):
            time.sleep(0.4)
    return {
        "date": datetime.date.today().isoformat(),
        "count": len(items),
        "items": items,
    }


def build_prompt(payload: dict) -> str:
    lines = [f"以下是今天 Steam 全球在线人数前 {payload['count']} 的游戏：", ""]
    for it in payload["items"][:20]:
        name = it["name"] or f"appid {it['appid']}"
        peak = it["peak"] if isinstance(it["peak"], int) else 0
        delta = it["rank_delta"]
        move = "新进榜" if it["last_week_rank"] is None else (
            f"上升{delta}位" if delta and delta > 0 else (f"下降{-delta}位" if delta and delta < 0 else "持平")
        )
        sig = "、".join(it["signals"]) or "未标价"
        genre = "/".join([g for g in (it["genres"] or []) if g][:2]) or "类型未知"
        desc = (it["short_description"] or "")[:90]
        lines.append(
            f"{it['rank']}. {name}｜峰值{peak:,}人｜{move}｜{genre}｜变现：{sig}｜简介：{desc}"
        )
    lines.append("")
    lines.append(
        "请挑 6-8 款最值得说的（优先：新进榜、排名大幅上升、变现模式特别、玩法有明显变化），"
        "写成今天的简报。开头一句话总结整体趋势，然后逐条点评，最后一句提醒最值得关注的一款。"
    )
    return "\n".join(lines)


def ask_glm(prompt: str) -> str | None:
    key = (os.environ.get("GLM_API_KEY") or "").strip()
    if not key:
        print("[跳过 AI] 没有 GLM_API_KEY")
        return None
    body = {
        "model": GLM_MODELS[0],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.7,
        "max_tokens": 1800,
    }
    for model in GLM_MODELS:
        body["model"] = model
        try:
            req = urllib.request.Request(
                GLM_URL,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                },
            )
            with _OPENER.open(req, timeout=90) as r:
                data = json.loads(r.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"].strip()
            print(f"[AI] {model} 返回 {len(text)} 字")
            return text
        except Exception as e:  # noqa: BLE001
            print(f"[AI] {model} 失败：{str(e)[:100]}")
    return None


def fallback_html(payload: dict) -> str:
    parts = ["<h3>Steam 热度日报</h3>", "<p><b>今日 Top 10</b></p>"]
    for it in payload["items"][:10]:
        name = html.escape(it["name"] or f"appid {it['appid']}")
        peaktxt = f"{it['peak'] / 10000:.1f}万" if isinstance(it["peak"], int) and it["peak"] >= 10000 else str(it["peak"])
        sig = "、".join(it["signals"]) or "—"
        parts.append(
            f"<p>{it['rank']}. <b>{name}</b> {peaktxt}<br>"
            f'<span style="color:#888">变现：{html.escape(sig)}</span></p>'
        )
    parts.append('<p style="color:#888">（今天模型没返回，先给原始榜单）</p>')
    return "".join(parts)


def push(summary: str, body: str) -> bool:
    spt = (os.environ.get("WXPUSHER_SPT") or "").strip()
    if not spt:
        print("[错误] 没有 WXPUSHER_SPT")
        return False
    payload = {
        "spt": spt,
        "content": body,
        "summary": summary[:60],
        "contentType": 2,
    }
    req = urllib.request.Request(
        PUSH_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8"))
        ok = data.get("code") == 1000
        print(f"[推送] {'成功' if ok else '失败：' + str(data.get('msg', data))}")
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"[推送] 请求失败：{e}")
        return False


def main() -> int:
    payload = collect()
    if not payload["items"]:
        print("[错误] 一条数据都没拿到")
        return 1

    os.makedirs("steam/data", exist_ok=True)
    with open(f"steam/data/{payload['date']}.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    ai = ask_glm(build_prompt(payload))
    body = ai if ai else fallback_html(payload)
    summary = f"Steam 热度日报 {payload['date'][5:]}"
    return 0 if push(summary, body) else 1


if __name__ == "__main__":
    sys.exit(main())
