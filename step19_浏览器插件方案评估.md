# 浏览器插件方案评估：在现有单机工具上增加"当前视频一键转写"

评估日期：2026-11-27
约束前提：**保留单机工具形态、不升级为多租户服务**
目标能力：① 识别当前页面正在播放的视频；② 按钮点击后自动转写；③ 小型入口按钮跳转到现有前端面板

结论：**可行，且是几种候选方案中改动最小、体验最自然的方案。推荐 Manifest V3 浏览器扩展（Chrome / Edge）。**

---

## 一、为什么插件方案适合当前约束

你的约束"不做多租户"恰好消除了插件方案最大的安全顾虑：插件只需要和**本机的** `127.0.0.1:8000` 通信，不涉及账号、令牌、服务端鉴权、跨设备同步。它本质上是把"复制视频链接 → 粘贴到面板 → 点导入"这三步压缩成一次点击，不改变现有系统的任何核心逻辑。

现有系统已经具备了插件所需的全部后端能力：

- `POST /api/videos` 接受 `url` 字段，自动完成元数据解析、封面抓取、任务入队（`app/main.py:86-110`）
- `GET /` 提供单页面板，服务常驻 `127.0.0.1:8000`（`run_server.py:6`）
- 任务完成后自动生成 AI 总结，通过 SSE 推送到面板

也就是说，插件**不需要新增任何业务逻辑**，只做两件事：拿到当前视频 URL → 发一个 HTTP 请求。

### 需要改动的两处现状（已实测确认）

| 现状 | 影响 | 改动量 |
|---|---|---|
| 后端未配置 CORS（`app/main.py` 无 CORSMiddleware） | 扩展 origin 为 `chrome-extension://<id>`，跨域 POST 会被浏览器拦截 | 加 5 行中间件配置 |
| 前端无 URL 参数处理（`web/index.html` 无 `URLSearchParams`） | 跳转后无法自动选中刚提交的任务 | 加约 10 行 JS |

---

## 二、方案对比

| 方案 | 视频识别能力 | 开发成本 | 部署/维护成本 | 主要限制 | 适合场景 |
|---|---|---|---|---|---|
| **Manifest V3 扩展（推荐）** | 强：content script 可读页面 URL/DOM，background 可跨源请求 | 中（约 2–3 天可出可用版） | 低：本地加载或打包，无服务端 | HTTPS 页面→本地 HTTP 的通信需走 background；抖音信息流识别需实测 | 你当前需求的最佳匹配 |
| **油猴脚本（Tampermonkey）** | 强：`GM_xmlhttpRequest` 天然跨域，无需 background | 低（1 天） | 低，但依赖用户装脚本管理器 | 依赖第三方管理器；本地地址可能被脚本权限弹窗拦截；跨浏览器一致性差 | 快速验证、纯个人使用 |
| **Native Messaging（扩展直连本地进程）** | 强，且无需 HTTP/CORS | 高（需写本地 host 程序 + 注册表项） | 中高：安装时要配置注册表 | Windows 部署步骤多，升级时要同步更新 host | 对安全/隔离要求极高的场景 |
| **本地客户端 + 剪贴板/热键** | 弱：需用户先复制链接 | 中 | 中：常驻进程 | 交互割裂，仍需手动复制 | 无法装扩展的环境 |
| **书签小工具 bookmarklet** | 弱 | 极低 | 低 | 受页面 CSP 严格限制，跨源请求基本不可行 | 不推荐 |
| **Electron/Tauri 悬浮窗** | 中：需窗口检测 | 高 | 高：打包体积与更新机制 | 偏离"轻量插件"目标 | 需要桌面级能力时 |

**推荐 Manifest V3 扩展**，理由：它只依赖浏览器标准 API，不需要新的服务端形态，不引入账号与凭证，且能把三步操作压缩为一次点击。油猴脚本可作为"先验证流程通不通"的低成本替代，但不作为正式方案。

---

## 三、推荐方案的实现思路

### 1. 组件划分与数据流

```
用户在视频页点击插件按钮
        │
        ▼
[content script] 提取当前视频 URL（平台规则 + DOM 兜底）
        │  chrome.runtime.sendMessage({url, title})
        ▼
[background service worker] 
        │  ① 去重检查（chrome.storage 记录最近提交）
        │  ② POST http://127.0.0.1:8000/api/videos  {url, ocr_enabled}
        │  ③ 拿到 {id, title}
        ▼
[可选] chrome.tabs.create({url: 'http://127.0.0.1:8000/?id=<id>'})
        │
        ▼
[现有前端] 读取 ?id= 参数 → 自动 select(id) → SSE 实时显示转写 → 完成后自动出 AI 总结
```

关键点：**所有跨源请求必须由 background service worker 发起**，不能由 content script 直接在页面上下文里 `fetch`。原因：

- 页面 CSP 和同源策略会阻断 content script 对 `127.0.0.1` 的请求
- HTTPS 视频页向 `http://127.0.0.1` 发请求会触发混合内容拦截
- 扩展的 background 拥有独立的 `chrome-extension://` origin，配合 `host_permissions` 可合法访问本机地址，不受页面 CSP 影响

### 2. 视频 URL 识别策略（分平台）

| 平台 | 主要方式 | 难点与兜底 |
|---|---|---|
| **YouTube** | 解析 `location.href` 的 `v=` 参数；SPA 跳转用 `history.pushState` 监听 + `popstate` | 稳定，几乎无难点 |
| **B站** | 解析 `/video/BVxxx` 或 `/video/avxxx`；注意分P `?p=2` 与合集 | 稳定；监听 SPA 路由变化即可 |
| **抖音** | 单视频页解析 `/video/<aweme_id>`；信息流页面 URL 不含 ID，需从 DOM 找 `[data-aweme-id]` 或 video 元素容器属性 | **最大不确定性**：信息流滚动时当前视频变化但 URL 不变，需实测选择器；可作为 v1 限制，先支持单视频页 |

实现要点：

- 用 `MutationObserver` 监听 DOM 变化，配合 `location.href` 轮询（如 300ms）捕获 SPA 路由切换
- 优先取 `<video>` 元素对应的规范链接（部分页面 `og:url` meta 标签比地址栏更准）
- 识别失败时按钮置灰，并提示"未识别到视频，请打开视频详情页"

**抖音信息流的补充方案**：MV3 的 `webRequest.onResponseReceived` 读不到响应体，所以不能靠拦截接口拿 ID；可行的是 content script 注入 DOM 观察器，从视频容器节点属性提取。如果实测不可靠，v1 就明确只支持单视频详情页——这比做一个经常失效的功能好。

### 3. 必要的后端改动

在 `app/main.py` 增加 CORS 中间件（不需要鉴权，但要限定来源）：

```python
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="视频信息提取", docs_url="/api/docs")
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"chrome-extension://[a-p]{32}",  # 扩展 origin
    allow_origins=["http://127.0.0.1:8000", "http://localhost:8000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)
```

> `allow_origins=["*"]` 也能工作（当前无鉴权、无 Cookie），但限定来源更安全。扩展 ID 是 32 位 a–p 小写字母，用正则匹配即可，无需硬编码具体 ID。

### 4. 必要的插件 manifest 骨架

```json
{
  "manifest_version": 3,
  "name": "视频信息提取台",
  "version": "1.0.0",
  "permissions": ["activeTab", "scripting", "storage"],
  "host_permissions": [
    "http://127.0.0.1:8000/*",
    "http://localhost:8000/*",
    "https://www.bilibili.com/*",
    "https://www.youtube.com/*",
    "https://www.douyin.com/*"
  ],
  "background": { "service_worker": "background.js" },
  "action": { "default_popup": "popup.html" },
  "content_scripts": [{
    "matches": ["https://www.bilibili.com/*", "https://www.youtube.com/*", "https://www.douyin.com/*"],
    "js": ["content.js"]
  }]
}
```

注意点：

- `host_permissions` 必须把 `127.0.0.1` 和 `localhost` **都写上**，部分浏览器对两者视为不同 origin
- 权限最小化：只列这三个平台，不用 `<all_urls>`
- 不申请 `webRequest`、`tabs` 等敏感权限，减少安装时的权限警告

### 5. 前端跳转支持

在 `web/index.html` 的初始化逻辑中加入：

```js
const q = new URLSearchParams(location.search);
const target = q.get('id');
if (target) {
  // 等列表加载完成后自动选中
  loadList().then(() => select(target));
}
```

这样插件打开 `http://127.0.0.1:8000/?id=<id>` 时，面板会直接定位到刚提交的视频。

### 6. 失败提示（必须做）

插件 popup 要能区分并明确提示：

- `Failed to fetch` → "本地服务未启动，请先双击『视频信息提取台』快捷方式"
- HTTP 400 → "未识别到有效视频链接"
- 已有相同任务 → "该视频已在队列中/已处理，是否强制重跑？"
- 平台不支持 → "当前站点暂不支持，请在面板中手动粘贴链接"

---

## 四、可行性限制与风险

| 风险 | 说明 | 缓解方式 |
|---|---|---|
| **服务未启动** | 插件依赖本地服务常驻，用户可能没启动 | 明确的失败提示 + 一键打开说明；可考虑插件检测后引导 |
| **HTTPS → HTTP 混合内容** | 从 HTTPS 视频页直连 `http://127.0.0.1` 会被拦截 | 已通过 background 转发规避，不要在 content script 里 fetch |
| **host_permissions 静默拦截** | MV3 要求精确声明，缺失时请求在权限检查阶段就被掐断，控制台只显示 `net::ERR_FAILED` | 双写 `127.0.0.1` 与 `localhost`；开发时用扩展控制台排查 |
| **抖音信息流识别不稳** | URL 不变、容器结构可能改版 | v1 只支持单视频页；信息流作为后续增强并做降级提示 |
| **重复提交** | 同一视频多次点击会创建多个任务 | 插件侧用 `chrome.storage` 记录最近提交；根本解法是后端加 `platform_key` 唯一索引（见 step17 阶段 2） |
| **浏览器策略收紧** | 各版本对扩展访问本地网络的策略可能变化（如 PNA） | 实测目标浏览器版本；保留油猴脚本作为备用路径 |
| **权限信任成本** | 安装时用户会看到"读取网站数据"提示 | 权限最小化，附隐私说明：不上传数据、只与本机通信 |

**不需要担心的点**：因为不做多租户、不存用户凭证，插件不引入账号安全风险；它只是本机面板的一个快捷入口。

---

## 五、推荐落地步骤与验收标准

1. **第 1 步（半天）**：给后端加 CORS 中间件 + 前端加 `?id=` 参数支持。验收：浏览器控制台直接 `fetch('http://127.0.0.1:8000/api/videos', ...)` 成功返回。
2. **第 2 步（1 天）**：实现插件三件套（content.js 识别 URL、background.js 发请求、popup.html 两个按钮）。验收：在 B站/YouTube 视频页点击按钮，面板自动打开并选中新任务。
3. **第 3 步（1 天）**：补抖音单视频页支持 + 全平台失败提示 + 去重。验收：三类页面均可识别；服务未启动时提示清晰；重复点击不产生重复任务。
4. **第 4 步（可选，0.5 天）**：把"小型入口按钮"做成页面内固定定位的浮动按钮（而非仅扩展图标 popup）。注意不要遮挡页面内容，且遵守站点规则。

总开发量约 **2.5–3.5 天**，且不触碰现有转写/总结链路，回归风险很低。

---

## 六、明确不推荐的做法

- **不要在 content script 里直接 fetch 本地服务**——混合内容与 CSP 会让你浪费大量时间排查"没有发出去的请求"。
- **不要为了插件把服务改成 `0.0.0.0` 监听或加鉴权**——这会破坏单机工具形态，也违背你的约束。
- **不要把视频页面 DOM 抓取作为唯一识别手段**——URL 解析优先，DOM 只作兜底，页面改版时才不会全盘失效。
- **不要在 v1 承诺"信息流自动识别"**——这是当前最大的技术不确定性，先做单视频页，跑通后再评估。
