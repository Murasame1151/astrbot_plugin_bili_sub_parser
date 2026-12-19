<div align="center">

<img src="logo.png" width="160" alt="BiliBili 订阅解析 Logo" />

# BiliBili 订阅解析

`astrbot_plugin_bili_sub_parser`

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.29.0-orange.svg)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)

</div>

为 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 打造的**自包含** Bilibili UP 主动态与直播订阅解析插件：集合 UP 主动态/直播轮询监控、B站媒体解析下载（视频 MP4 / 专栏长图 / 图文原图与实况图）与纯 Python PIL **B站粉风格**预览卡片渲染于一体，**无需联动任何外部解析插件**（可选只读探测并复用其他插件的 B站 Cookie）。

---

## 效果预览

### Web 订阅管理页面

> 支持按会话可视化增删改查订阅规则、查看 UP 主最近一条符合条件的消息与发布时间、一键测试三段式推送，以及实时诊断 B站 Cookie 登录态。

<p align="center">
  <img src="docs/images/preview-webui.webp" width="92%" alt="Web 订阅管理页面预览" />
</p>

### B站粉 PIL 预览卡片与专栏长图

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/preview-card-video.webp" width="380" alt="投稿视频预览卡片" /><br />
      <sub><b>投稿视频预览卡片</b>（高清封面、播放图标、时长、简介与粉色二维码）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/preview-card-dynamic.webp" width="380" alt="转发与图文动态预览卡片" /><br />
      <sub><b>转发 / 图文动态预览卡片</b>（嵌套原动态灰框与 1~9 宫格多图预览）</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/preview-card-live.webp" width="380" alt="直播开播预览卡片" /><br />
      <sub><b>直播开播预览卡片</b>（直播状态徽章、分区标签与实时封面）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/preview-article-long.webp" width="380" alt="专栏全文长图渲染预览" /><br />
      <sub><b>专栏 / Opus 全文长图</b>（按段落与插图顺序渲染，超 16000px 智能分页）</sub>
    </td>
  </tr>
</table>

---

## 核心特性

### 1. 三段式可独立开关推送（互不阻塞）
每次订阅命中更新时，按顺序最多发送 3 条消息，可在配置中分别自由开关（默认全开）：

- **消息 1（`push_header`）**：纯文字更新提示头 + 原链接 + `@` 提醒（如 `📣 UP 主 「xxx」 发布了新专栏动态:\nhttps://www.bilibili.com/...`、直播开播/下播与时长播报）；关闭此项时原链接与 `@` 提醒会自动顺位附着到实际发出的第一条消息。
- **消息 2（`push_preview_card`）**：**B站粉风格纯 Python PIL 预览卡片图**：包含 UP 主头像/挂件、UID 胶囊、类型与时间徽章、右上角粉色二维码、高清封面（视频叠加播放图标与时长、封面下方展示简介）/ 1~9 宫格预览、转发嵌套灰框。
- **消息 3（`push_parsed_media`）**：**深度解析出的媒体本体**：
  - **视频**：DASH 音视频并发下载 + `ffmpeg` 无损合并（无 `ffmpeg` 或 DASH 失败自动降级 HTML5 MP4）+ 音频按需转 AAC-LC 兼容 QQ，支持画质、编码优先级、屏蔽 PCDN 与时长/体积限制；
  - **专栏 / Opus 长文**：按段落顺序提取完整正文与插图，渲染为全文长图并使用webp压缩、按 `split_long_images` 智能分页（超过 `16000px` 在段落/图片边界自动切图）；
  - **图文与实况图**：发送原图或 LivePhoto 视频片段（失败回退静态图），QQ（`aiocqhttp`）多图达到 `forward_threshold` 自动合并转发；
  - **转发与直播**：转发动态同步解析原动态媒体本体；直播开播附带与封面不同的实时关键帧，直播下播自动跳过消息 3。

### 2. 完整订阅监控、LLM AI 摘要与 Cookie 复用
- **UID 级去重轮询与强力筛选**：8 种类型过滤（`video` / `draw` / `article` / `forward` / `lottery` / `live` / `live_end` / `forward_lottery`）+ 白名单/黑名单双正则（支持 `title:` / `body:` 作用域前缀）。
- **启动离线补推回溯保护**（`startup_catchup_minutes`，默认 `0`）：`0` 仅推启动后新动态；正数 `N` 回溯最近 `N` 分钟动态；`-1` 不限时间（直播开播/下播启动阶段始终仅同步状态、永不补推）。
- **AstrBot LLM AI 摘要**：支持 `enable_ai_summary` / `ai_summary_provider_id` / `ai_summary_prompt`，支持多模态图片理解、模型下拉选择与写入会话历史。
- **只读 Cookie 复用**：开启 `reuse_external_cookie`（默认开启）可自动读取其他已安装插件的 B站 Cookie；未获取到时依次回退至本插件 `/bili_login` 扫码凭据（含每日自动刷新维护）与 `sessdata` 配置。
- **Web 订阅管理页面**：Dashboard 侧边栏直接按会话可视化管理订阅、查询 UP 主资料、查看最近一条符合条件的消息与发布时间、一键触发三段式测试推送、实时诊断 B站 Cookie 登录态。

---

## 安装与环境要求

1. **AstrBot 版本** `>= 4.29.0`。
2. **可选系统工具 `ffmpeg` / `ffprobe`**：安装后支持 B站 DASH 高画质音视频合并、AAC-LC 音频转码与实况图 `.mov` 转 MP4；未安装时视频下载将自动降级尝试 HTML5 MP4。
3. **安装方式**：
   ```text
   /plugin i https://github.com/Murasame1151/astrbot_plugin_bili_sub_parser
   ```
   或下载源码压缩包在 AstrBot Dashboard「插件管理 → 上传插件」中导入。
4. 若从 v1.x 升级：原有 `bili_sub.json` 订阅数据 100% 向下兼容，启动时会自动迁移 `reuse_parser_credential` 等旧配置键并清理废弃项。

---

## 常用指令

| 指令 | 别名 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/bili_sub_list` | `/订阅列表` | 所有人 | 查看当前会话订阅列表 |
| `/bili_sub_del <UID>` | `/订阅删除` | 所有人 | 删除当前会话对指定 UP 主的订阅 |
| `/bili_sub_test <UID>` | `/订阅测试` | 所有人 | 拉取指定 UP 主最新符合条件动态并执行三段式测试推送（不保存订阅） |
| `/bili_global_sub <UMO> <UID> [参数]` | `/全局订阅` | 管理员 | 为指定会话（UMO）添加订阅 |
| `/bili_global_del <UMO>` | `/全局删除` | 管理员 | 清空指定会话的全部订阅 |
| `/bili_global_list` | `/全局列表` | 管理员 | 查看所有会话订阅 |
| `/bili_login` | — | 管理员 | 私聊扫码登录 B站（本插件独立凭据 / 兜底） |
| `/bili_logout` | — | 管理员 | 登出本插件独立保存的 B站凭据 |

### 订阅参数与定向筛选
- **类型过滤**：`video`、`draw`、`article`、`forward`、`lottery`、`live`、`live_end`、`forward_lottery`
- **群聊提醒**：`at_all`、`live_atall`（命令行），以及 WebUI 中的 `@指定订阅者`（下播不触发 `@`）
- **白/黑名单正则**：支持 `title:`（仅标题）、`body:`（仅正文）或无前缀（标题+正文）；命令行白名单以 `+` 开头（如 `+title:周报`）。

---

## 主要配置项

插件配置按 4 大折叠分组归类，旧版顶层配置启动时会自动平滑迁移：

| 分组 | 包含配置项 | 说明 |
| --- | --- | --- |
| **推送与订阅** (`push_sub_settings`) | `push_header`、`push_preview_card`、`push_parsed_media`、`split_long_images`、`forward_threshold`、`interval_secs`、`task_gap_secs`、`startup_catchup_minutes`、`dynamic_limit`、`recent_dynamic_cache`、`render_cache_limit` | 三段式推送开关、16000px 长图智能分页、QQ 合并转发阈值（默认 `3`）、轮询周期（`300s`/`20s`）、启动离线补推回溯时长与多会话缓存上限 |
| **解析与下载** (`bilibili_parse_settings`) | `video_quality`、`video_codec_list`、`block_pcdn`、`source_max_minute`、`source_max_size`、`download_timeout`、`download_retry_times` | 视频最高画质（`720P`）、编码优先级（`AVC/HEV/AV1`）、屏蔽 PCDN、时长/体积上限（`10` 分钟 / `100` MB）、超时与重试 |
| **凭据与网络** (`auth_network_settings`) | `reuse_external_cookie`、`sessdata`、`proxy` | 只读复用其他插件 B站 Cookie（默认开启）、兜底 `sessdata` 与请求/下载代理地址 |
| **AI 摘要** (`ai_summary_settings`) | `enable_ai_summary`、`ai_summary_provider_id`、`ai_summary_prompt` | AstrBot LLM AI 摘要（支持模型下拉选择与自定义提示词） |

---

## 开源协议与上游致谢

本项目采用 **[GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)** 开源协议发布。完整修改与归属说明见 [NOTICE](NOTICE)。

本项目融合并二次开发了以下两个 AGPL-3.0 开源项目的核心能力：
- **[Soulter/astrbot_plugin_bilibili](https://github.com/Soulter/astrbot_plugin_bilibili)**（作者：`Flartiny & Soulter` 等）：提供 UP 主动态/直播轮询框架、订阅数据管理、扫码登录与凭据维护、B站粉视觉风格灵感及 Web 订阅管理页面基础。
- **[Zhalstar/astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)**（作者：`饰乐` 等）：提供自包含 B站解析器与 `msgspec` 数据模型、`aiohttp` 下载器与 DASH/ffmpeg 合并转码方案、长图智能分页算法及字体/播放按钮资源。
