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

        def on_response(resp):
            try:
                u = resp.url
                if MEDIA_RE.search(u):
                    ct = (resp.headers or {}).get("content-type", "")
                    hits.append({"url": u, "status": resp.status, "content_type": ct})
            except Exception:
                pass

        page.on("response", on_response)

        print("打开首页（让浏览器自行生成签名 Cookie）…")
        try:
            await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
        except Exception as e:
            print(f"[警告] 首页加载异常：{str(e)[:120]}")

        print("打开视频页…")
        try:
            await page.goto(args.url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print(f"[警告] 视频页加载异常：{str(e)[:120]}")

        deadline = args.timeout
        waited = 0
        src = None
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
            if hits or src:
                print(f"[{waited}s] 已捕获媒体请求 {len(hits)} 条")
                if src:
                    print(f"video.src = {src[:120]}")
                break
            if "验证码" in title or "captcha" in title.lower():
                print(f"[{waited}s] 页面在验证码状态，请在窗口内完成验证…")
            else:
                print(f"[{waited}s] 等待中，标题：{title[:40]}")

        result = {
            "input": args.url,
            "title": await page.title(),
            "final_url": page.url,
            "video_src": src,
            "hits": hits,
        }
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"结果已写入：{OUT}")
        await ctx.close()


if __name__ == "__main__":
    asyncio.run(main())
