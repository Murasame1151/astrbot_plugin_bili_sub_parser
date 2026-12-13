<div align="center">

<img src="logo.png" width="160" alt="BiliBili 订阅解析 Logo" />

# BiliBili 订阅解析

`astrbot_plugin_bili_sub_parser`

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.29.0-orange.svg)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)

</div>

为 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 打造的 Bilibili UP 主动态与直播订阅解析推送插件：基于 [astrbot_plugin_bilibili](https://github.com/Soulter/astrbot_plugin_bilibili) 的订阅监控体系构建，支持在触发视频 / 图文 / 专栏更新后自动联动已安装的兼容解析插件完成高质量媒体解析与发送（推荐搭配 [astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)）；未安装解析插件时也可独立运行并使用内置原生卡片推送，转发动态与直播通知始终保留原生渲染。

---

## 核心特性

- **完整订阅监控体系并增强筛选**
  - UID 级任务池去重轮询、类型过滤（`video` / `draw` / `article` / `forward` / `lottery` / `live` / `live_end` / `forward_lottery`）
  - **白名单（仅推送匹配）+ 黑名单（过滤排除）双正则筛选**，覆盖 **视频 / 图文 / 专栏 / 转发** 的标题与正文，支持 `title:`（仅匹配标题）与 `body:`（仅匹配正文）作用域前缀
  - 群聊 `@全体成员`（带群管理员权限与剩余次数校验）、`live_atall`、`@特定订阅者`（`at_sub` / `unat_sub`）
  - **启动离线补推回溯保护**（`startup_catchup_minutes`，默认 `0`）：`0` 表示仅推送插件启动后发布的新动态；正数 `N` 表示允许补推启动前最近 `N` 分钟内的漏推动态，更早的历史仅同步水位线；`-1` 表示不限发布时间按 `dynamic_limit` 补推（启动阶段不补推直播开播与下播通知，仅同步状态）
  - 动态推送后可选 AI 摘要（`enable_ai_summary` / `ai_summary_provider_id`）
  - AstrBot Dashboard 侧边栏 **Web 订阅管理页面**（可视化增删改查订阅、UP 主资料查询、查看各 UP 主最近一条符合条件的消息与发布时间、一键测试推送、自定义原生卡片头像）
- **可选联动兼容解析插件推送**
  - 订阅触发 **视频 (`DYNAMIC_TYPE_AV`)、图文/文字 (`DYNAMIC_TYPE_DRAW` / `DYNAMIC_TYPE_WORD`)、专栏 (`DYNAMIC_TYPE_ARTICLE`)** 后，自动探测并调用已安装的兼容解析插件执行解析与发送，直接共享其视频画质、编码、PCDN 过滤、转发阈值、长图分页等配置
  - 同一动态多会话订阅自动复用短期解析缓存，并处理音视频转码后的文件路径同步，避免重复下载
  - **无强依赖**：未安装兼容解析插件、未启用 B站解析或解析失败时，自动降级为内置原生卡片 / 纯文本推送，不漏推
- **转发与直播保留原生渲染**
  - **转发动态 (`DYNAMIC_TYPE_FORWARD`)** 与 **直播开播 / 下播（含直播时长统计）** 保留原有 HTML 卡片渲染 / 纯文本模板 / 合并转发节点推送逻辑
- **B站登录凭据优先复用**
  - 开启 `reuse_parser_credential`（默认开启）时，自动复用已联动解析插件的 B站登录态
  - 同时保留独立的 `/bili_login` 私聊扫码登录（含自动刷新维护）与 `sessdata` 配置作为兜底
- **零冲突设计**
  - 已剔除聊天 BV 号 / 小程序自动解析以及 Bangumi / 热门视频 LLM 工具，与各类链接解析插件共存不会重复解析

---

## 安装与推荐搭配

### 运行要求

1. AstrBot 版本 `>= 4.29.0`（支持新版插件视图 `views/` 与 `AstrBotPluginView` 管理页面）。
2. 若此前安装过原版 `astrbot_plugin_bilibili`，建议先停用或卸载，以免订阅指令（`/bili_sub_list`、`/bili_sub_del` 等）重名冲突。

### 推荐搭配（可选）

- 推荐同时安装并启用 **[astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)**（或同接口的衍生分支/兼容解析插件），并在其配置中启用 **B站解析器 (`bilibili`)**，即可获得更强的视频/图文/专栏长图解析能力。
- 本插件默认留空 `parser_plugin_name`，会自动探测已激活的兼容解析插件；若安装了多个解析插件，也可在配置中手动填写目标插件名称。
- **如不安装任何解析插件**，本插件依然可以正常工作，会自动使用内置的原生 HTML 卡片 / 纯文本推送。

> **兼容解析插件接口说明**：自动兼容新版 `service` 架构（如 `astrbot_plugin_parser v2.2+`，提供 `service.parse_url(url)` 与 `sender.send_parse_result(event, parse_res)`）及旧版架构（如 `v1.x`，提供 `parse_url(url)`、`parser_map`、`key_pattern_list` 与 `sender.send_parse_result`），完整保留解析插件原生的卡片渲染、专栏长图分页、音视频转码与 QQ 合并转发阈值体验。

### 安装方式

- **方式一：AstrBot 指令安装**
  ```text
  /plugin i https://github.com/Murasame1151/astrbot_plugin_bili_sub_parser
  ```
- **方式二：手动上传**
  1. 从本仓库下载源码压缩包（或点击 Releases 下载插件包）。
  2. 在 AstrBot Dashboard 的「插件管理 → 上传插件」中导入并重启/重载插件。

---

## 常用指令

| 指令 | 别名 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/bili_sub_list` | `/订阅列表` | 所有人 | 查看当前会话订阅列表 |
| `/bili_sub_del <UID>` | `/订阅删除` | 所有人 | 删除当前会话对指定 UP 主的订阅 |
| `/bili_sub_test <UID>` | `/订阅测试` | 所有人 | 拉取指定 UP 主最新动态并测试联动解析推送（不保存订阅） |
| `/bili_global_sub <UMO> <UID> [参数]` | `/全局订阅` | 管理员 | 为指定会话（UMO）添加订阅 |
| `/bili_global_del <UMO>` | `/全局删除` | 管理员 | 清空指定会话的全部订阅 |
| `/bili_global_list` | `/全局列表` | 管理员 | 查看所有会话订阅 |
| `/bili_login` | — | 管理员 | 私聊扫码登录 B站（独立凭据 / 兜底） |
| `/bili_logout` | — | 管理员 | 登出本插件独立保存的 B站凭据 |
| `/bili_card_style [样式名]` | `/卡片样式` | 管理员 | 切换原生卡片样式（`template_1` / `template_2` / `simple`） |

### 订阅参数说明

- **类型过滤（排除指定类型）**：`video`、`draw`、`article`、`forward`、`lottery`、`live`、`live_end`、`forward_lottery`
- **群聊提醒选项**：`at_all`、`live_atall`、`at_sub`、`unat_sub`（下播通知不会触发 `@`）
- **白名单正则（仅推送匹配）**：命令行以 `+` 开头（或在 Web 管理页的「仅推送匹配正则（白名单）」输入框填写）
- **黑名单正则（匹配即过滤）**：命令行直接填写非关键字正则（或在 Web 管理页的「过滤排除正则（黑名单）」输入框填写）

---

## 定向筛选示例（白名单正则）

支持在 **Web 订阅管理页面** 或指令中通过作用域前缀精确筛选：

- `title:周报`：仅匹配动态 / 专栏 / 视频的**标题**
- `body:关键词`：仅匹配**正文**
- `关键词`（无前缀）：标题或正文任意命中即可

**示例：只订阅某 UP 主标题含 `周报` 的专栏**

- **管理员全局命令行**：
  ```text
  /bili_global_sub <UMO> <UID> video draw forward live +title:周报
  ```
- **Web 订阅管理页**（推荐）：勾选「过滤视频 / 过滤图文 / 过滤转发 / 过滤直播」，在「仅推送匹配正则（白名单）」中填写 `title:周报`，保存后可直接在表格中查看该 UP 主最近一条符合条件的消息与发布时间，并点击行末「测试」按钮触发测试推送。
  - 若该 UP 主部分周报以带标题图文动态（`draw`）形式发布，可取消勾选「过滤图文」，仅靠 `title:周报` 即可同时覆盖专栏与带标题图文，并自动忽略无标题动态。

---

## 主要配置项

可在 AstrBot Dashboard 插件配置中调整以下常用参数：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enable_parser_push` | `true` | 是否开启兼容解析插件联动推送（未安装时可自动降级原生推送） |
| `parser_plugin_name` | `""` | 可选，指定兼容解析插件名；留空则自动探测 |
| `parser_push_types` | `["video", "draw", "article"]` | 交由解析插件推送的动态类型 |
| `parser_send_header` | `true` | 解析推送前是否附带更新提示头、原链接与 `@` 提醒 |
| `parser_fallback_to_native` | `true` | 未安装解析插件或解析失败时自动降级为原生推送 |
| `reuse_parser_credential` | `true` | 优先复用已联动解析插件的 B站登录凭据 |
| `startup_catchup_minutes` | `0` | 启动时离线补推回溯时长（分钟，仅作用于动态；不补推开播/下播）：`0` 仅推启动后新动态，正数 `N` 回溯 `N` 分钟，`-1` 不限时间 |
| `interval_secs` / `task_gap_secs` | `300` / `20` | 单 UP 主轮询周期（秒）与相邻任务最小间隔（秒） |
| `native_push_settings` | 折叠分组 | 插件自身原生渲染与推送设置（含 `rai`、`renderer_template`、`node` 及纯文本推送模板，用于转发/直播/降级） |
| `enable_ai_summary` / `ai_summary_provider_id` | `false` / `""` | 动态推送后是否调用 AI 生成摘要及可选摘要模型（留空使用当前会话默认模型） |

---

## 开源协议与致谢

本项目采用 **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** 开源协议发布。

### 上游代码复用与修改声明（AGPL-3.0 第 5 条）

- 本项目为基于 **[Soulter/astrbot_plugin_bilibili](https://github.com/Soulter/astrbot_plugin_bilibili)**（原作者：`Flartiny & Soulter` 及社区贡献者，协议：`AGPL-3.0`）的衍生作品，复用了其 UP 主订阅轮询框架、数据管理、B站扫码登录、HTML 卡片模板（含 `@ocetars` 设计的 `template_simple.html`）及 Web 订阅管理页面代码。
- 本项目进行的修改与二次开发，包括：仅保留订阅的核心功能，重命名插件命名空间并移除冲突功能、新增兼容解析插件运行时自动探测联动与多会话缓存、凭据复用、白名单与字段作用域正则筛选、启动时间戳增量推送保护等。完整修改说明详见 [NOTICE](NOTICE)。

### 推荐联动与致谢

- 感谢 **[Zhalstar/astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)**（作者：`饰乐`，协议：`AGPL-3.0`）提供强大的 B站媒体解析与发送能力，非常推荐与本插件搭配使用。本仓库不包含任何外部解析插件的源码，仅在运行时通过 AstrBot 插件机制可选动态联动。
