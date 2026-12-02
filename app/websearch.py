# -*- coding: utf-8 -*-
"""联网搜索：Bing HTML 抓取（无需 API key），为总结提供外部背景知识。
失败时静默降级为空列表，绝不阻塞总结主流程。"""
import re
import html
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _fetch(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def search(query, limit=3, timeout=8):
    """返回 [{title,url,snippet}]；任何异常都返回空列表。

    snippet 缺失但 title/url 有效的结果也保留：摘要是可选信息，不应让
    整条来源消失。timeout 供 search_many 按剩余预算收窄单次请求。
    """
    query = (query or "").strip()
    if not query:
        return []
    try:
        q = urllib.parse.quote(query)
        # 必须用 cn.bing.com：www.bing.com 在此网络出口被降级为无关的热门内容
        doc = _fetch(f"https://cn.bing.com/search?q={q}&setlang=zh-cn&count={limit}",
                     timeout=timeout)
    except Exception:
        return []
    out = []
    # Bing 每条结果: <li class="b_algo"> ... <h2><a href="URL">TITLE</a></h2> ... <p>SNIPPET</p>
    for block in re.findall(r'<li class="b_algo".*?</li>', doc, re.S):
        m_url = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"', block)
        if not m_url:
            continue
        url = html.unescape(m_url.group(1))
        m_title = re.search(r'<h2[^>]*>\s*<a[^>]*>(.*?)</a>', block, re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", m_title.group(1))).strip() if m_title else url
        m_snip = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        snippet = html.unescape(re.sub(r"<[^>]+>", "", m_snip.group(1))).strip() if m_snip else ""
        snippet = re.sub(r"\s+", " ", snippet)
        if not url:
            continue
        out.append({"title": title[:120], "url": url[:500], "snippet": snippet[:280]})
        if len(out) >= limit:
            break
    return out


def search_many(queries, limit=3, max_total=8, budget_s=15.0):
    """多个查询去重合并，控制总量；用尽力而为的剩余预算避免检索拖慢总结。

    这里的 budget_s 是软预算：每次 socket timeout 按调用方给的剩余时间收窄，
    预算耗尽后不再发起新查询。但 urllib 的 timeout 只约束单次 socket 操作，
    DNS/连接/TLS/分多次读取仍可能让总墙钟超过 budget_s，因此它不是硬上限。
    """
    import time as _time
    deadline = _time.monotonic() + max(0.0, float(budget_s))
    seen, out = set(), []
    for q in queries:
        remaining_s = deadline - _time.monotonic()
        remaining_n = max_total - len(out)
        if remaining_s <= 0 or remaining_n <= 0:
            break
        for r in search(q, limit=min(limit, remaining_n),
                        timeout=min(8.0, remaining_s)):
            key = r["url"]
            if key in seen:
                continue
            seen.add(key)
            r["query"] = q
            out.append(r)
            if len(out) >= max_total:
                return out
    return out


def format_for_prompt(results):
    """把搜索结果拼成给大模型的上下文文本。"""
    if not results:
        return ""
    lines = ["【联网检索到的背景资料（仅供辅助理解，可能与视频内容无关，请谨慎引用）】"]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']}\n   来源: {r.get('url','')}\n   摘要: {r.get('snippet','')[:260]}")
    return "\n".join(lines)


if __name__ == "__main__":
    for r in search("Claude AI Anthropic 提示词 工程", 2):
        print(r["title"], "|", r["url"][:70])
