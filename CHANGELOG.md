# 更新日志 (Changelog)

## [2.0.0] - 2026-12-16

### 架构重构（轻量化自包含）
- 彻底移除跨插件联动解析与外部无头浏览器 HTML 模板渲染，内置完整的自包含 B站解析器、流式下载器（DASH + ffmpeg 合并 / HTML5 MP4 降级 / AAC-LC 音频转码 / 屏蔽 PCDN / 时长与体积校验）、长图智能分页与纯 Python PIL 渲染器。
- 精简依赖：移除 `jinja2`、`curl_cffi`、`qrcode_terminal`，新增 `msgspec`、`apilmoji`；扫码登录统一改用 `aiohttp`，Windows 下自动切回 `aiohttp`；保留只读探测复用其他插件 B站 Cookie（`reuse_external_cookie`）及旧 `bili_sub.json` 向下兼容。

### 三段式推送与预览卡片
- 实现 3 条可独立开关的推送管线：`push_header`（纯文字提示头、原链接与 `@提醒`）、`push_preview_card`（B站粉风格 PIL 预览卡片）、`push_parsed_media`（下载视频 MP4 / 专栏全文长图分页 / 图文原图与实况图 / 直播关键帧，QQ 达阈值自动合并转发），并支持转发直播动态与多会话产物缓存及临时文件自动清理。
- 关闭 `push_header` 时，`@提醒` 与原链接自动顺位附着到实际发出的第一条消息（合并转发或首条为视频时自动补发极简前置消息）。
- 优化预览卡片排版：视频卡片不展示动态话题标签，在封面下方展示简介（超长省略）；开启 `push_parsed_media` 时统一显示下一条发送完整媒体的提示条；预览卡与媒体下载分阶段准备，避免大视频下载阻塞前两段消息。

### 配置与 Web 订阅管理页
- 将配置项重组为 4 大折叠分组（推送与订阅、解析与下载、凭据与网络、AI 摘要），支持旧版配置平滑迁移并自动清理废弃键。
- 精简 Web 订阅管理页，移除联动解析插件卡片与自定义头像面板；新增「+ 在此会话添加」快捷按钮（自动锁定当前会话 UMO），保留 Cookie 登录态诊断、最近匹配预览与三段式测试推送。

### 裁剪与稳定性优化
- 保留 AstrBot LLM AI 摘要，移除 B站自带 AI 总结、评论区、旧 3 套 HTML 模板、自定义头像及 `/bili_card_style` 等冗余功能，并精简清理全项目重复代码结构。
- 增强解析与轮询稳定性：修复 `msgspec.Struct` 可变默认值及 B站空字段容错，完善动态/直播有限重试（最多 3 轮）、无媒体正常推进水位线、`dynamic_limit` 不丢新动态分页、纯文字头快速路径及缺失 `Content-Length` 时的合并体积校验，并补充离线回归测试。

---

## [1.2.0] - 2026-12-14

### 新增
- AI 摘要新增模型下拉选择配置项（`ai_summary_provider_id`），留空时自动使用当前会话默认聊天模型。

### 变更
- 将插件自身原生解析/渲染与推送相关配置项（`rai`、`renderer_template`、`node`、`plain_push_template`、`plain_push_forward_template`）收纳至折叠分组 `native_push_settings`，支持旧配置自动迁移。
- 将 `only_push_after_startup` 与 `reconnect_silent` 合并升级为 `startup_catchup_minutes`（启动时离线补推回溯时长，仅针对动态，启动阶段不补推开播与下播通知），移除旧重连静默机制，支持旧配置自动迁移。

---

## [1.1.0] - 2026-12-13

### 新增
- Web 订阅管理页为每个 UP 主展示最近一条符合过滤条件的消息摘要与发布时间（无论是否实际推送），支持跳转原链接与刷新拉取。
- Web 订阅管理页每个 UP 主操作区新增「测试」按钮，效果同 `/bili_sub_test`，可直接向对应会话触发测试推送。

### 移除
- 移除 `/bili_sub`（`/订阅动态`）和 `/bili_sub_status`（`/订阅状态`）指令及相关代码逻辑。

### 变更
- 更新 `README.md` 与 `metadata.yaml` 中的指令和功能说明。

---

## [1.0.1] - 2026-12-12

### 修复与适配
- 适配 AstrBot `>= 4.29.0` 发布规范：Web 管理页面由 `pages/` 迁移至 `views/`，前端适配 `AstrBotPluginView`。
- 补充 `metadata.yaml` 发布字段（`short_desc`、`social_link`、`category`、`tags`、`views`），版本号更新为 `1.0.1`，同步更新中英文 i18n 与 README。
- 移除已废弃的 `@register` 装饰器及 `astrbot.api.all` 通配符导入。

---

## [1.0.0] - 2026-12-12

### 新增
- 基于 `Soulter/astrbot_plugin_bilibili`（AGPL-3.0）创建独立插件 `astrbot_plugin_bili_sub_parser`，移除聊天链接自动解析与 LLM 工具，避免与独立解析插件冲突。
- 新增兼容解析插件动态联动（自动探测 v1/v2 接口、多会话缓存、失败自动降级原生推送），转发动态与直播通知保留原生卡片/纯文本推送。
- 支持优先复用联动解析插件的 B站登录态，并保留 `/bili_login` 扫码登录（含自动刷新）与 `sessdata` 兜底。
- 新增白名单正则、黑名单正则（支持 `title:` / `body:` 作用域前缀）以及 `only_push_after_startup` 启动后增量推送保护。
- 提供 Web 订阅管理页面，支持按会话管理订阅、UP 主资料查询、联动与登录态诊断检测以及自定义原生卡片头像。
- 保留 UID 去重轮询、类型过滤、群聊 `@全体成员` / `live_atall` / `@特定订阅者`、重连静默、AI 摘要及 3 套原生卡片模板。
