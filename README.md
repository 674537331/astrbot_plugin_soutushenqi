# AstrBot 搜图神器插件 (astrbot_plugin_soutushenqi)

🎨 **v3.0 全面重构版** —— 零浏览器依赖、轻量高速多图源 + VLM 视觉优选智能搜图插件，为 AstrBot 提供更快、更准、不配错图的图片搜索与百科自动配图能力。

<div align="center">

[![Moe Counter](https://count.getloli.com/get/@astrbot_plugin_soutushenqi?theme=moebooru)](https://github.com/674537331/astrbot_plugin_soutushenqi)

</div>

---

## 🚀 v3.0 重大升级亮点

* **⚡ 彻底去 Playwright 化（默认零浏览器依赖）**：
  * 依赖精简至仅 `aiohttp + Pillow`，秒级安装、极低内存、Docker / ARM / 低配 VPS 全环境友好；
  * 响应耗时从 v2 的 `20~40s` 降至 **`3~6s`**；
  * 内置可插拔多图源路由（**Bing Async** / **360 搜图** / **Wallhaven** / **Wikimedia Commons**），按 `general / wiki / anime / wallpaper` 智能分流；仍可选开启优化版 `soutushenqi.com` Playwright 扩展图源。
* **🏎️ 两阶段流式管道（缩略图选图 + 原图按需下载）**：
  * 阶段一仅并发拉取轻量缩略图（每张 15~30KB，几乎零防盗链）经 **dHash + 汉明距离** 去重后送交 VLM 筛选；
  * 阶段二根据 VLM 返回的 **Top-K 排序**仅下载目标原图，若第 1 名原图 403/超时/分辨率不达标，自动无缝顺延第 2、3 名，带宽与内存开销降低约 **90%**；
  * 关闭 VLM 时走直出快车道，凑齐目标张数立即取消其余挂起任务。
* **🧠 更高准确率的 VLM 裁判与纠错闭环**：
  * 拼图升级为 **`ImageOps.pad` 等比留白**（不再裁切长图/立绘/横幅主体）+ `448px` 高清格 + 网格分割线 + 独立顶部编号条，并同步注入**图片来源标题**辅助判别细分实体；
  * 支持 **`collage`（九宫格拼图）** 与 **`multi_image`（多图直传）** 两种看图模式；
  * 结构化输出 `ranked_indices + confidence(1~5) + reason + refined_keyword`，支持**匹配失败自动改词重搜 1 轮**；
  * **彻底解决配错图痛点**：支持 `discard` 严格模式（百科配图宁缺毋滥直接放弃；主动搜图未命中则明确告知并暂存首图，用户可回复让 LLM 或通过 `/搜图备选` 发送备选图）。
* **🛡️ 全面对齐 AstrBot v4 现代规范 & 全平台支持**：
  * 自动兼容 AstrBot `v4.10+ ~ v4.30+` 公共 API（`astrbot.api` / `context.llm_generate`），使用纯内存 `base64://` 传图，告别磁盘临时文件；
  * 解除 `aiocqhttp` 平台锁定，支持 AstrBot 全聊天平台；
  * 保留动图 GIF，自动压缩超大原图，内置 SSRF DNS 校验与安全 3 跳重定向、短时查询缓存。

---

## 📦 安装方法

### 前置要求
* AstrBot `>= 4.10.0`
* Python `>= 3.10`

### 依赖库
仅需两个轻量依赖（AstrBot 会自动安装）：
* `aiohttp`
* `Pillow`

> 如需启用可选的旧版 `soutushenqi.com` 浏览器图源，可自行执行 `pip install playwright && playwright install chromium`，并在配置面板开启 `enable_soutushenqi_browser`。

### 安装步骤
1. 在 AstrBot WebUI 插件市场中搜索 `搜图神器` 直接安装，或手动克隆：
   ```bash
   cd AstrBot/data/plugins/
   git clone https://github.com/674537331/astrbot_plugin_soutushenqi.git
   ```
2. 重载插件并在 WebUI 配置面板按需调整参数即可。

---

## 🎮 使用指南

### 1. 指令模式（支持多图与精确描述）
* 基础搜图：`/搜图 歼35A战斗机`
* 关键词 + 视觉描述：`/搜图 最终幻想14 | 水晶塔夜景高清图`
* 一次搜多张（1~4 张）：`/搜图 -n 3 初音未来壁纸` 或 `/搜图 布偶猫 x3`
* 查看未匹配时的暂存备选首图：`/搜图备选`

![指令模式示例](https://raw.githubusercontent.com/674537331/astrbot_plugin_soutushenqi/main/assets/demo_cmd.jpg)

### 2. 自然语言模式
直接和机器人聊天即可：
* *“帮我找一张初音未来的高清壁纸”*
* *“找 3 张布偶猫的照片给我看看”*
* 若未找到足够贴合的图，可直接回复 *“那把备选首图发出来看看吧”*，LLM 会自动调用 `send_last_fallback_image` 下发缓存首图。

![自然语言模式示例](https://raw.githubusercontent.com/674537331/astrbot_plugin_soutushenqi/main/assets/demo_nl.jpg)

### 3. 百科自动配图模式
提问明确实体（如 *“歼35战斗机是什么？介绍一下”*）时，Bot 会静默检索并筛选高清配图一并发送；若未能找到高置信度匹配图，将自动放弃发图以避免张冠李戴。

![百科配图模式示例](https://raw.githubusercontent.com/674537331/astrbot_plugin_soutushenqi/main/assets/demo_wiki.jpg)

---

## 🔧 配置说明 (WebUI 面板)

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `enable_cmd_vlm_selection` | `true` | 【指令搜图】是否启用 VLM 视觉优选 |
| `enable_nl_search_vlm_selection` | `true` | 【自然语言搜图】是否启用 VLM 视觉优选 |
| `enable_explanation_image` | `true` | 【解释附图】解答明确实体时是否允许自动配图 |
| `enable_explanation_vlm_selection` | `true` | 【解释附图】是否启用 VLM 视觉优选（v3 缩略图优选耗时低，建议开启） |
| `vlm_provider_id` | （空） | 视觉比对使用的 Provider ID，留空则沿用当前会话 Provider |
| `vlm_input_mode` | `collage` | `collage`（九宫格留白拼图）或 `multi_image`（多图直传） |
| `vlm_min_confidence` | `3` | VLM 最低采纳置信度（1~5），低于此分数视为不匹配 |
| `enable_vlm_retry` | `true` | 首轮未命中时，是否使用 VLM 给出的优化关键词自动重搜 1 轮 |
| `search_miss_strategy` | `discard` | 【主动搜图】未命中策略：`discard`（抛弃并暂存备选）或 `fallback`（直接发首图） |
| `explanation_miss_strategy` | `discard` | 【解释附图】未命中策略：`discard`（宁缺毋滥直接放弃）或 `fallback`（发首图） |
| `notify_on_explanation` | `false` | 【解释附图】是否在检索前发送过渡提示（默认静默防刷屏） |
| `batch_size` | `9` | 单批次候选缩略图数量（2~16） |
| `min_resolution` | `500` | 最终发送原图的最小宽高阈值（像素） |
| `max_send_size_mb` | `4` | 单张发送图片体积上限（MB），超限自动压缩 |
| `enable_soutushenqi_browser` | `false` | 可选开启 Playwright `soutushenqi.com` 附加图源 |

---

## 📁 项目结构

```text
astrbot_plugin_soutushenqi/
├── main.py             # 插件主入口（指令、FunctionTool、备选缓存、Prompt 注入）
├── pipeline.py         # 两阶段流式管线（缩略图优选、Top-K 故障转移、改词重试、TTL 缓存）
├── vlm.py              # VLM 裁判模块（llm_generate + base64:// 内存传图 + 结构化解析）
├── image_ops.py        # 图像处理模块（dHash 汉明去重、ImageOps.pad 网格拼图、发送压缩）
├── downloader.py       # SSRF 防护异步下载器（安全 DNS、3 跳安全重定向、防盗链 Referer）
├── models.py           # 核心数据结构与配置归一化
├── sources/            # 可插拔多图源包
│   ├── __init__.py     # 分类路由与聚合器 (SourceRouter)
│   ├── base.py         # 抽象图源基类与安全 URL 校验
│   ├── bing.py         # Bing Async 异步主力图源
│   ├── so360.py        # 360 搜图 JSON 备用图源
│   ├── wallhaven.py    # Wallhaven 官方壁纸/二次元 API 图源
│   ├── wikimedia.py    # Wikimedia Commons 百科图源
│   └── soutushenqi.py  # 可选旧版 Playwright 图源（懒加载、拦截静态资源、早停）
├── tests/
│   └── test_core.py    # 单元测试套件
├── metadata.yaml       # 插件元数据 (v3.0.0)
├── _conf_schema.json   # AstrBot 可视化配置 Schema
└── requirements.txt    # 轻量依赖列表 (aiohttp, Pillow)
```

---

## 🤝 致谢

* [@RC-CHN](https://github.com/RC-CHN) - `astrbot_plugin_pic_search` 架构灵感

## 📄 许可证

本项目采用 **AGPL-3.0 License** 开源协议 - 详见 [LICENSE](LICENSE) 文件。

---

如果您发现这个插件对您有所帮助，欢迎点一个 ⭐ **Star**！
