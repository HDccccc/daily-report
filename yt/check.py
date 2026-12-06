# -*- coding: utf-8 -*-
"""检查 YouTube 频道「Fubgun」有没有发布新视频，有新视频就推送到微信。

只认真正的投稿视频，直播回放和正在进行的直播一律跳过。
判断依据：视频页里的 "isLiveContent":true —— 直播回放和直播都带这个标记，
普通投稿视频不带。

首次运行只建立基线（把当前已有的视频记为「已见过」），不推送。
之后每次运行只推没见过的。

—— 关于「视频发了 4 小时才收到推送」——

根因不是抓取慢，是 GitHub Actions 的 schedule 在公共仓库上被严重节流：
workflow 里写 `*/30`，实测一天只真正触发 4~6 次，间隔能拉到 14 小时。
2026-12-06 那次视频 08:00 UTC 发布、12:19 UTC 才推出去，就是 03:22 → 12:19
这个 9 小时的触发空档造成的，代码本身没问题。

现在的做法：把「等 cron 叫我」换成「跑一次就一直盯着」。

每次触发后这个进程不退出，自己在内部每 5 分钟轮询一次，连续跑 LOOP_MINUTES
（默认 330 分钟 = 5h30m）再收工。一次运行就覆盖 5.5 小时，把发现延迟从
「几小时」压到 5 分钟级别，完全不依赖 GitHub 那个靠不住的分钟级 cron。

覆盖的连续性由 workflow 那侧兜：cron 排成每 2 小时一个（一天 12 个），
再加上收工前主动 dispatch 自己接力下一次，所以两次运行之间最多十几秒缝隙。
公共仓库的 Actions 分钟数免费，长跑不额外花钱。
"""
from __future__ import annotations

import html as htmllib
import io
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "last_seen.json"

CHANNEL_URL = "https://www.youtube.com/@Fubgun"
FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
FEED_URL_BUST = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}&_={ts}"
WATCH_URL = "https://www.youtube.com/watch?v={vid}"
WXPUSHER_URL = "https://wxpusher.zjiecode.com/api/send/message/simple-push"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
KEEP_IDS = 60

# 一次 workflow 运行里，进程自己轮询多久 / 每轮间隔
LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES") or 330)
INTERVAL = int(os.environ.get("CHECK_INTERVAL") or 300)
# 收尾余量：留 90 秒给 save_state，别撞 job 的 timeout-minutes
TAIL_GUARD = 90
# 单轮里连续失败超过这个次数就不再重试本轮
MAX_TRIES_PER_PASS = 3

# 不主动屏蔽代理：Actions 机器上没有代理，本机则常常需要走系统代理才能到
# youtube.com。用默认 opener，两条路子都对。
_OPENER = urllib.request.build_opener()


def http_get(url: str, timeout: int = 25, bust: bool = False) -> bytes:
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if bust:
        # YouTube 的 RSS 走 CDN，max-age=900。轮询间隔 5 分钟时这 15 分钟缓存
        # 就是白扔的延迟，所以抓 feed 时带 no-cache + 唯一参数强制回源。
        headers["Cache-Control"] = "no-cache"
        headers["Pragma"] = "no-cache"
    req = urllib.request.Request(url, headers=headers)
    with _OPENER.open(req, timeout=timeout) as r:
        return r.read()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def stamp() -> str:
    return now_utc().strftime("%Y-%m-%d %H:%M:%S")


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
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)
    return htmllib.unescape(s).strip()


def fetch_entries(channel_id: str) -> list[dict]:
    url = FEED_URL_BUST.format(cid=channel_id, ts=int(time.time()))
    raw = http_get(url, bust=True).decode("utf-8", "replace")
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


def push(title: str, video_id: str, published: str = "") -> bool:
    spt = (os.environ.get("WXPUSHER_SPT") or "").strip()
    if not spt:
        print("    [错误] 没有配置 WXPUSHER_SPT")
        return False
    link = WATCH_URL.format(vid=video_id) if video_id else ""
    body = "<h3>Fubgun 发新视频了</h3>" f"<p><b>{htmllib.escape(title)}</b></p>"
    if published:
        body += f"<p>发布：{htmllib.escape(published)}</p>"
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
        with _OPENER.open(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("code") == 1000:
            return True
        print(f"    [错误] WxPusher 返回：{data.get('msg', data)}")
        return False
    except Exception as e:  # noqa: BLE001
        print(f"    [错误] 推送请求失败：{e}")
        return False


def one_pass(state: dict) -> int:
    """跑一轮检查，返回本轮推送成功的条数。状态就地更新。"""
    seen: list[str] = list(state.get("seen") or [])
    seen_set = set(seen)
    first_run = not seen_set

    cid = state.get("channel_id")
    if not cid:
        cid = resolve_channel_id()
        if not cid:
            print("[错误] 拿不到频道 ID，频道页结构可能变了")
            return 0
        state["channel_id"] = cid
        print(f"频道 ID：{cid}")

    entries = fetch_entries(cid)
    if not entries:
        print("[错误] RSS 里没有条目，可能被限流或频道没有公开视频")
        return 0

    new = [e for e in entries if e["id"] not in seen_set]
    if not new:
        return 0

    print(f"[{stamp()}] RSS {len(entries)} 条，其中没见过的 {len(new)} 条")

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
            if push(e["title"], e["id"], e["published"]):
                pushed_ids.append(e["id"])
                print("    -> 已推送")
            else:
                print("    -> 推送失败，下一轮重试")

    if pushed_ids:
        state["seen"] = (pushed_ids + seen)[:KEEP_IDS]
        return len([i for i in pushed_ids if i not in seen_set])
    return 0


def main() -> int:
    # 手动点「运行」并勾选测试时，只发一条测试消息，用来确认密钥配对没有配对错
    test_flag = (os.environ.get("TEST_PUSH") or "").strip().lower()
    if test_flag in ("1", "true", "yes", "y"):
        print("测试模式：只发一条测试消息")
        ok = push("配置成功，以后有新视频会推到这里", "")
        print("测试推送成功" if ok else "测试推送失败，检查 WXPUSHER_SPT 是否正确")
        return 0 if ok else 1

    loop_minutes = max(0, LOOP_MINUTES)
    interval = max(60, INTERVAL)
    deadline = time.time() + loop_minutes * 60

    print(f"[{stamp()}] 开始轮询：共 {loop_minutes} 分钟，每 {interval} 秒一轮")
    state = load_state()

    total_pushed = 0
    rounds = 0
    while True:
        rounds += 1
        failures = 0
        while True:
            try:
                total_pushed += one_pass(state)
                break
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"[warn] 第 {rounds} 轮失败（{failures}/{MAX_TRIES_PER_PASS}）：{e}")
                if failures >= MAX_TRIES_PER_PASS:
                    break
                time.sleep(20)

        today = now_utc().date().isoformat()
        if state.get("heartbeat") != today:
            state["heartbeat"] = today
        state["last_check"] = now_utc().isoformat(timespec="seconds")
        state["rounds_today"] = rounds
        save_state(state)

        # 每轮打一行，日志里能看出它真的在盯着，而不是卡住了。
        left = deadline - time.time() - TAIL_GUARD
        print(
            f"[{stamp()}] 第 {rounds} 轮完成，剩余 {max(0, int(left // 60))} 分钟"
            f"（队列 {len(state.get('seen') or [])} 条）"
        )

        if left < interval:
            break
        time.sleep(interval)

    print(f"[{stamp()}] 收工：跑了 {rounds} 轮，本次共推送 {total_pushed} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
