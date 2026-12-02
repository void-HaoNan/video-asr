const VideoSites = (() => {
  const BILIBILI_PLAY = new Set(["p", "t"]);
  const DOUYIN_KEEP = new Set(["t", "list", "bvid", "avid", "modal_id", "video_id", "id", "v"]);

  function hostMatches(host, suffix) {
    return host === suffix || host.endsWith("." + suffix);
  }

  function queryString(url, keys) {
    const params = new URLSearchParams();
    for (const [key, value] of url.searchParams) {
      if (keys.has(key) && value !== "") params.append(key, value);
    }
    const text = params.toString();
    return text ? "?" + text : "";
  }

  function trimPath(pathname) {
    return pathname.replace(/\/+$/, "");
  }

  function youtubeId(url) {
    const path = trimPath(url.pathname);
    let id = path === "/watch" ? url.searchParams.get("v") : "";
    if (!id) {
      const match = url.pathname.match(/^\/(?:shorts|embed|live)\/([-_A-Za-z0-9]{6,})/);
      if (match) id = match[1];
    }
    return id && /^[-_A-Za-z0-9]+$/.test(id) ? id : "";
  }

  function bilibiliId(url) {
    const host = url.hostname.toLowerCase();
    const path = url.pathname.replace(/\/+$/, "");
    if (host.startsWith("search.") || path === "/search" || path.startsWith("/search/")) return "";
    const pathMatch = path.match(/^\/video\/(BV[0-9A-Za-z]{10}|av\d+)(?:\/|$)/i);
    let raw = pathMatch ? pathMatch[1] : "";
    if (!raw) {
      const bvid = (url.searchParams.get("bvid") || "").trim();
      if (/^BV[0-9A-Za-z]{10}$/i.test(bvid)) {
        raw = bvid;
      } else {
        const aid = (url.searchParams.get("avid") || url.searchParams.get("aid") || "").trim();
        if (/^\d+$/.test(aid)) raw = "av" + aid;
      }
    }
    if (!raw) return "";
    return /^av\d+$/i.test(raw) ? "av" + raw.slice(2) : "BV" + raw.slice(2);
  }

  function canonicalize(raw) {
    let url;
    try { url = new URL(raw); } catch { return ""; }
    if (url.protocol !== "http:" && url.protocol !== "https:") return "";
    const host = url.hostname.toLowerCase();

    if (hostMatches(host, "bilibili.com")) {
      const id = bilibiliId(url);
      if (!id) return "";
      return `https://www.bilibili.com/video/${id}${queryString(url, BILIBILI_PLAY)}`;
    }
    if (hostMatches(host, "b23.tv") || hostMatches(host, "bili2233.cn")) {
      const path = trimPath(url.pathname);
      return path ? `https://${host}${path}` : "";
    }
    if (hostMatches(host, "youtube.com") || hostMatches(host, "youtube-nocookie.com")) {
      const id = youtubeId(url);
      return id ? `https://www.youtube.com/watch?v=${id}` : "";
    }
    if (hostMatches(host, "youtu.be")) {
      const id = trimPath(url.pathname).replace(/^\//, "").split("/")[0];
      return id && /^[-_A-Za-z0-9]+$/.test(id) ? `https://www.youtube.com/watch?v=${id}` : "";
    }
    if (hostMatches(host, "douyin.com") || hostMatches(host, "iesdouyin.com")) {
      const modal = (url.searchParams.get("modal_id") || url.searchParams.get("video_id")
        || url.searchParams.get("aweme_id") || "").trim();
      if (modal) return `https://www.douyin.com/video/${modal.replace(/^\/+|\/+$/g, "")}`;
      const match = url.pathname.match(/\/(?:video|share\/video)\/(\d+)/);
      if (match) return `https://www.douyin.com/video/${match[1]}`;
      const path = trimPath(url.pathname);
      if (hostMatches(host, "v.douyin.com")) {
        return path ? `https://v.douyin.com${path}${queryString(url, DOUYIN_KEEP)}` : "";
      }
      if (/^\/note\/\d+/.test(path)) {
        return `https://www.douyin.com${path}${queryString(url, DOUYIN_KEEP)}`;
      }
      return "";
    }
    return "";
  }

  return {canonicalize};
})();
if (typeof module !== "undefined") module.exports = VideoSites;
