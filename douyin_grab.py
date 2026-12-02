#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
用本机 Edge（真实浏览器）打开抖音页面，截获视频直链。
会弹出可见窗口；若出现验证码，请在弹出的窗口里手动完成，脚本会自动继续。

用法:
  python douyin_grab.py "<视频页面URL>" [--timeout 120]
输出:
  tmp/media_urls.json  （直链与页面信息）
"""
import argparse
import asyncio
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
# 第2批-4：cookie 路径不再写死个人桌面；优先级：命令行 --cookie > 环境变量 > 项目内 cookies/douyin.json
COOKIE_JSON = ""

def resolve_cookie_path(cli_path=None):
    if cli_path:
        return cli_path
    env = os.environ.get("DOUYIN_COOKIE_JSON", "").strip()
    if env:
        return env
    return os.path.join(BASE, "cookies", "douyin.json")

PROFILE = os.path.join(BASE, "browser_profile")
OUT = os.path.join(BASE, "tmp", "media_urls.json")

SAME_SITE = {"no_restriction": "None", "lax": "Lax", "strict": "Strict", "none": "None"}


def load_cookies():
    if not os.path.isfile(COOKIE_JSON):
        return []
    with open(COOKIE_JSON, encoding="utf-8-sig") as file:
        data = json.load(file)
    items = data.get("cookies", data) if isinstance(data, dict) else data
    out = []
    for c in items:
        d = c.get("domain") or ""
        if "douyin" not in d:
            continue
        ck = {
            "name": c.get("name"),
            "value": c.get("value"),
            "domain": d,
            "path": c.get("path") or "/",
            "httpOnly": bool(c.get("httpOnly")),
            "secure": bool(c.get("secure")),
        }
        if c.get("expirationDate"):
            ck["expires"] = float(c["expirationDate"])
        ss = SAME_SITE.get((c.get("sameSite") or "").lower())
        if ss:
            ck["sameSite"] = ss
        out.append(ck)
    return out


MEDIA_RE = re.compile(r"(douyinvod|\.mp4|/video/tos/|aweme/v1/play)", re.I)
VIDEO_ID_RE = re.compile(r"/(?:video|note)/(\d+)")
MODAL_ID_RE = re.compile(r"[?&](?:modal_id|vid)=(\d+)")


def video_id(url):
    """从抖音页面 URL 中取作品 id；短链/首页等无法判断目标时返回空串。"""
    match = VIDEO_ID_RE.search(url or "") or MODAL_ID_RE.search(url or "")
    return match.group(1) if match else ""


def hit_video_id(hit):
    """媒体请求被捕获时页面正在播放的作品 id（优先用捕获时记录的字段）。"""
    return hit.get("page_video_id") or video_id(hit.get("page_url"))


class TargetMismatch(RuntimeError):
    """用户输入的作品与浏览器最终展示/记录的作品不一致。"""


def resolve_target_video_id(input_url="", final_url="", recorded_id=""):
    """确定目标作品 id：用户输入优先；输入与落地 URL 指向不同作品时直接失败。

    只信任最终 URL 会把“推荐流自动跳转/重定向到别的作品”误当成目标，因此
    输入 id 与 final_url id 同时存在且不一致时必须报错，而不是改绑。
    """
    input_id = video_id(input_url)
    final_id = video_id(final_url)
    recorded_id = str(recorded_id or "").strip()
    if input_id and recorded_id and input_id != recorded_id:
        raise TargetMismatch(f"输入作品 {input_id} 与记录作品 {recorded_id} 不一致")
    claimed = input_id or recorded_id
    if claimed and final_id and claimed != final_id:
        raise TargetMismatch(f"输入作品 {claimed} 被重定向到其他作品 {final_id}")
    return claimed or final_id


def _valid_src(src):
    """播放器 src 是否是可确认的播放证据（排除空值与占位地址）。"""
    if not isinstance(src, str):
        return False
    src = src.strip()
    return bool(src) and not src.startswith(("about:", "data:"))


def _downloadable_src(src):
    """可下载的播放器地址；blob: 只存在于页面 MediaSource，不能当成品回退。"""
    if not _valid_src(src):
        return False
    return not src.strip().lower().startswith("blob:")


def capture_ready(hits, src, page_url="", target_id=""):
    """等待循环的结束条件：目标作品有可下载命中，或目标页面有可下载播放地址。

    推荐流/广告的命中、首页自动播放的 src 都不能结束等待；blob: src 只能
    证明页面在播放，没有可下载命中时结束等待会得到空流，因此不算就绪。
    """
    page_id = video_id(page_url)
    target_id = target_id or page_id
    if not target_id:
        return False
    if _downloadable_src(src) and page_id == target_id:
        return True
    return any(hit_video_id(hit) == target_id for hit in hits or [])


def target_media_urls(data, target_url=None):
    """只返回目标视频页面播放期间捕获的媒体直链。

    首页、推荐流和广告的请求同样会命中 douyinvod，不能因为体积大就拿来用；
    没有页面归属信息的旧记录一律不信任。
    """
    input_url = target_url if video_id(target_url) else (data.get("input") or "")
    target_id = resolve_target_video_id(input_url, data.get("final_url"),
                                        data.get("target_video_id"))
    if not target_id:
        return []
    urls, seen = [], set()
    for hit in data.get("hits") or []:
        url = hit.get("url") or ""
        if "douyinvod" not in url or url in seen:
            continue
        if hit_video_id(hit) != target_id:
            continue
        seen.add(url)
        urls.append(url)
    return urls


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--cookie", default="", help="抖音 cookie JSON 路径（可选）")
    args = ap.parse_args()

    global COOKIE_JSON
    COOKIE_JSON = resolve_cookie_path(args.cookie)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    hits = []

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=PROFILE,
            channel="msedge",
            headless=False,
            viewport={"width": 1280, "height": 800},
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            await ctx.add_cookies(load_cookies())
        except Exception as e:
            print(f"[警告] Cookie 注入部分失败：{str(e)[:120]}")

        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        # 首页加载只用于生成签名 Cookie，期间推荐流/广告的媒体请求不能计入目标视频。
        capture = {"armed": False}

        def on_response(resp):
            if not capture["armed"]:
                return
            try:
                u = resp.url
                if MEDIA_RE.search(u):
                    ct = (resp.headers or {}).get("content-type", "")
                    page_url = page.url
                    hits.append({"url": u, "status": resp.status, "content_type": ct,
                                 "page_url": page_url, "page_video_id": video_id(page_url)})
            except Exception:
                pass

        page.on("response", on_response)

        print("打开首页（让浏览器自行生成签名 Cookie）…")
        try:
            await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
        except Exception as e:
            print(f"[警告] 首页加载异常：{str(e)[:120]}")
        hits.clear()                       # 首页推荐/广告流到此为止
        capture["armed"] = True

        print("打开视频页…")
        try:
            await page.goto(args.url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print(f"[警告] 视频页加载异常：{str(e)[:120]}")

        input_video_id = video_id(args.url)
        # 短链没有 id：以跳转落地页的作品作为目标，之后若再跳到别的作品视为重定向失败。
        landed_video_id = video_id(page.url)
        target_id = input_video_id or landed_video_id
        deadline = args.timeout
        waited = 0
        src = None
        ready = False
        while waited < deadline:
            await page.wait_for_timeout(3000)
            waited += 3
            title = await page.title()
            try:
                src = await page.evaluate(
                    "() => { const v = document.querySelector('video'); return v ? (v.currentSrc || v.src) : null }"
                )
            except Exception:
                src = None
            ready = capture_ready(hits, src, page.url, target_id)
            if ready:
                print(f"[{waited}s] 目标作品已就绪：媒体请求 {len(hits)} 条")
                if src:
                    print(f"video.src = {src[:120]}")
                break
            if "验证码" in title or "captcha" in title.lower():
                print(f"[{waited}s] 页面在验证码状态，请在窗口内完成验证…")
            else:
                print(f"[{waited}s] 等待目标作品媒体流，标题：{title[:40]}")

        final_url = page.url
        title = await page.title()
        try:
            target_video_id = resolve_target_video_id(args.url, final_url, landed_video_id)
        except TargetMismatch as e:
            # 明确失败：输入作品被重定向/跳转到别的作品时，绝不改绑并下载其他流。
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump({"input": args.url, "title": title, "final_url": final_url,
                           "target_video_id": "", "video_src": None, "hits": [],
                           "error": str(e)}, f, ensure_ascii=False, indent=2)
            print(f"[错误] {e}")
            await ctx.close()
            raise SystemExit(2)

        # 输出前再按目标作品过滤一次：页面在推荐流里跳转时也可能捕获到别的作品。
        if target_video_id:
            hits[:] = [h for h in hits if hit_video_id(h) == target_video_id]
        else:
            hits.clear()
        if not ready:
            print(f"[超时] 未等到目标作品 {target_video_id or '（无法识别）'} 的媒体流")
        # src 只有在目标页面上取得且可下载时才算目标作品的成品证据；blob: 不能回退。
        target_src = (src if _downloadable_src(src) and video_id(final_url) == target_video_id
                      else None)

        result = {
            "input": args.url,
            "title": title,
            "final_url": final_url,
            "target_video_id": target_video_id,
            "video_src": target_src,
            "hits": hits,
        }
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"结果已写入：{OUT}")
        await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
