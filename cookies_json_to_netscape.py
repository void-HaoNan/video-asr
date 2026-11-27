#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
把浏览器扩展导出的 JSON Cookie 转成 yt-dlp 可用的 Netscape cookies.txt

支持格式：
  1) Cookie-Editor / EditThisCookie 导出：[{domain,name,value,path,secure,httpOnly,expirationDate}, ...]
  2) Playwright / Puppeteer：{"cookies":[...]} 或 [{name,value,domain,...}]

用法:
  python cookies_json_to_netscape.py <输入.json> <输出.txt> [--domain douyin.com]

安全提示：输出文件等价于账号凭据，不要提交到代码仓库、不要外发。
"""
import argparse
import json
import os
import sys
import time


def load_cookies(path):
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    if isinstance(data, dict):
        for k in ("cookies", "Cookies"):
            if k in data:
                return data[k]
        raise SystemExit("JSON 结构中找不到 cookies 数组")
    if isinstance(data, list):
        return data
    raise SystemExit("不认识的 JSON 结构")


def to_line(c):
    domain = (c.get("domain") or "").strip()
    if not domain:
        return None
    name = c.get("name") or ""
    value = c.get("value") or ""
    if not name:
        return None

    include_sub = "TRUE" if domain.startswith(".") else "FALSE"
    path = c.get("path") or "/"

    exp = c.get("expirationDate") or c.get("expires")
    if exp in (None, "", -1):
        exp = int(time.time()) + 365 * 86400
    else:
        try:
            exp = int(float(exp))
        except (TypeError, ValueError):
            exp = int(time.time()) + 365 * 86400

    secure = "TRUE" if c.get("secure") else "FALSE"
    prefix = "#HttpOnly_" if c.get("httpOnly") else ""
    return "\t".join([prefix + domain, include_sub, path, secure, str(exp), name, value])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--domain", default=None, help="只保留包含该字符串的域名，如 douyin.com")
    args = ap.parse_args()

    cookies = load_cookies(args.src)
    lines, seen, skipped = [], set(), 0
    for c in cookies:
        d = (c.get("domain") or "").lstrip(".")
        if args.domain and args.domain not in d:
            skipped += 1
            continue
        line = to_line(c)
        if not line:
            skipped += 1
            continue
        key = (c.get("domain"), c.get("name"))
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)

    os.makedirs(os.path.dirname(os.path.abspath(args.dst)), exist_ok=True)
    with open(args.dst, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n")
        f.write("# Generated from JSON export. Treat as credentials.\n\n")
        f.write("\n".join(lines) + "\n")

    try:
        os.chmod(args.dst, 0o600)
    except OSError:
        pass

    print(f"已写入: {args.dst}")
    print(f"保留 {len(lines)} 条，跳过 {skipped} 条")
    domains = sorted({(c.get('domain') or '') for c in cookies if (c.get('domain') or '') and (not args.domain or args.domain in c.get('domain'))})
    print("涉及域名:", ", ".join(domains[:10]))


if __name__ == "__main__":
    main()
