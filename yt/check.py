# -*- coding: utf-8 -*-
"""检查 YouTube 频道「Fubgun」有没有发布新视频，有新视频就推送到微信。

只认真正的投稿视频，直播回放和正在进行的直播一律跳过。
判断依据：视频页里的 "isLiveContent":true —— 直播回放和直播都带这个标记，
普通投稿视频不带。

首次运行只建立基线（把当前已有的视频记为「已见过」），不推送。
之后每次运行只推没见过的。
"""
from __future__ import annotations

import html as htmllib
import io
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "last_seen.json"

CHANNEL_URL = "https://www.youtube.com/@Fubgun"
FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
WATCH_URL = "https://www.youtube.com/watch?v={vid}"
WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
KEEP_IDS = 40


def http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_state() -> dict:
    try:
        with io.open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    with io.open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def resolve_channel_id() -> str | None:
    """从频道页里抠出 UC 开头的 channel_id。只做一次，之后存进状态文件。"""
    page = http_get(CHANNEL_URL).decode("utf-8", "replace")
    for pat in (r'"channelId":"(UC[\w-]{22})"', r'"externalId":"(UC[\w-]{22})"'):
        m = re.search(pat, page)
        if m:
            return m.group(1)
    return None


def unescape(s: str) -> str:
    s = re.sub(r"<!$$CDATA\[(.*?)$$\]>", r"\1", s, flags=re.S)
    return htmllib.unescape(s).strip()


def fetch_entries(channel_id: str) -> list[dict]:
    raw = http_get(FEED_URL.format(cid=channel_id)).decode("utf-8", "replace")
    out = []
    for block in re.findall(r"<entry>(.*?)</entry>", raw, re.S):
        m = re.search(r"<yt:videoId>([\w-]{11})</yt:videoId>", block)
        if not m:
            continue
        t = re.search(r"<title>(.*?)</title>", block, re.S)
        p = re.search(r"<published>(.*?)</published>", block)
        out.append(
            {
                "id": m.group(1),
                "title": unescape(t.group(1)) if t else "",
                "published": p.group(1).strip() if p else "",
            }
        )
    return out


def is_live_content(video_id: str) -> bool:
    """True = 直播回放或正在直播，应当跳过。"""
    try:
        page = http_get(WATCH_URL.format(vid=video_id)).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        # 抓不到页面时按普通视频处理：宁可多发一条，也不要漏掉真要的更新
        print(f"    [warn] 无法读取视频页（{str(e)[:60]}），按普通视频处理")
        return False
    return re.search(r'"isLiveContent"\s*:\s*true', page) is not None


def push(title: str, video_id: str) -> bool:
    spt = (os.environ.get("WXPUSHER_SPT") or "").strip()
    if not spt:
        print("    [错误] 没有配置 WXPUSHER_SPT")
        return False
    link = WATCH_URL.format(vid=video_id) if video_id else ""
    body = "<h3>Fubgun 发新视频了</h3>" f"<p><b>{htmllib.escape(title)}</b></p>"
    if link:
        body += f'<p><a href="{link}">{link}</a></p>'
    payload = {
        "spt": spt,
        "content": body,
        "summary": f"Fubgun 新视频：{title[:36]}",
        "contentType": 2,
    }
    req = urllib.request.Request(
        WXPUSHER_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("code") == 1000:
            return True
        print(f"    [错误] WxPusher 返回：{data.get('msg', data)}")
        return False
    except Exception as e:  # noqa: BLE001
        print(f"    [错误] 推送请求失败：{e}")
        return False


def main() -> int:
    # 手动点「运行」并勾选测试时，只发一条测试消息，用来确认密钥配对没有
    if (os.environ.get("TEST_PUSH") or "").strip() == "1":
        print("测试模式：只发一条测试消息")
        ok = push("配置成功，以后有新视频会推到这里", "")
        print("测试推送成功" if ok else "测试推送失败，检查 WXPUSHER_SPT 是否正确")
        return 0 if ok else 1

    state = load_state()
    seen: list[str] = list(state.get("seen") or [])
    seen_set = set(seen)
    first_run = not seen_set
    dirty = False

    cid = state.get("channel_id")
    if not cid:
        cid = resolve_channel_id()
        if not cid:
            print("[错误] 拿不到频道 ID，频道页结构可能变了")
            return 1
        state["channel_id"] = cid
        dirty = True
        print(f"频道 ID：{cid}")

    entries = fetch_entries(cid)
    if not entries:
        print("[错误] RSS 里没有条目，可能被限流或频道没有公开视频")
        return 1

    new = [e for e in entries if e["id"] not in seen_set]
    print(f"RSS {len(entries)} 条，其中没见过的 {len(new)} 条")

    pushed_ids: list[str] = []
    if first_run:
        print("首次运行，只建立基线，不推送")
        pushed_ids = [e["id"] for e in entries]
    else:
        for e in new:
            if is_live_content(e["id"]):
                print(f"  [跳过·直播] {e['title'][:50]}")
                pushed_ids.append(e["id"])
                continue
            print(f"  [新视频] {e['title'][:50]}")
            if push(e["title"], e["id"]):
                pushed_ids.append(e["id"])
                print("    -> 已推送")
            else:
                print("    -> 推送失败，下次重试")

    if pushed_ids:
        state["seen"] = (pushed_ids + seen)[:KEEP_IDS]
        dirty = True

    today = datetime.now(timezone.utc).date().isoformat()
    if state.get("heartbeat") != today:
        state["heartbeat"] = today
        dirty = True

    if dirty:
        state["last_check"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_state(state)
        print("状态已更新")
    else:
        print("无变化")

    return 0


if __name__ == "__&#8203;main__":
    sys.exit(main())
