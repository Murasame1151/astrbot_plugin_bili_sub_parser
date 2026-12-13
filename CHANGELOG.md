# 更新日志 (Changelog)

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
