(() => {
  "use strict";

  const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
  const $ = (selector) => document.querySelector(selector);
  const state = { subscriptions: [], selectedUmo: null, search: "", sessionSearch: "", upCache: new Map(), previewStatus: new Map(), testingKeys: new Set(), editing: null, returnFocus: null, confirmAction: null, logoFile: null, logoPreviewUrl: "" };
  const typeNames = {
    video: "过滤视频", draw: "过滤图文", article: "过滤专栏",
    forward: "过滤转发", lottery: "过滤抽奖", live: "过滤直播",
    live_end: "仅过滤下播", forward_lottery: "过滤转发抽奖"
  }; 

  const pushTypeNames = { video: "视频", draw: "图文", article: "专栏" };
  const matchedTypeNames = {
    DYNAMIC_TYPE_AV: "视频",
    DYNAMIC_TYPE_DRAW: "图文",
    DYNAMIC_TYPE_WORD: "文字",
    DYNAMIC_TYPE_ARTICLE: "专栏",
    DYNAMIC_TYPE_FORWARD: "转发",
    LIVE: "直播"
  };

  const elements = {
    connection: $("#connection-state"), loading: $("#loading-state"), table: $("#table-wrap"), empty: $("#empty-state"),
    body: $("#subscription-body"), sessionList: $("#session-list"), sessionCount: $("#session-count"),
    resultCount: $("#result-count"), caption: $("#selected-session-caption"), deleteSession: $("#delete-session-button"),
    drawer: $("#subscription-drawer"), drawerBackdrop: $("#drawer-backdrop"), form: $("#subscription-form"), formMessage: $("#form-message"),
    drawerTitle: $("#drawer-title"), drawerKicker: $("#drawer-kicker"), upPreview: $("#up-preview"),
    logoPreview: $("#logo-preview"), logoStatus: $("#logo-status"), logoInput: $("#logo-file"), logoFileName: $("#logo-file-name"),
    chooseLogo: $("#choose-logo"), uploadLogo: $("#upload-logo"), resetLogo: $("#reset-logo"),
    parserBadge: $("#parser-badge"), parserSummary: $("#parser-summary"), parserMeta: $("#parser-meta"), parserHint: $("#parser-hint"), checkParserBtn: $("#check-parser-btn"),
    loginBadge: $("#login-badge"), loginSummary: $("#login-summary"), loginActiveNote: $("#login-active-note"), loginMeta: $("#login-meta"), loginHint: $("#login-hint"), checkLoginBtn: $("#check-login-btn"),
    confirm: $("#confirm-dialog"), confirmTitle: $("#confirm-title"), confirmDescription: $("#confirm-description")
  };

  function unwrap(response) {
    if (response && typeof response === "object" && "data" in response) return response.data;
    return response;
  }

  function apiGet(route) {
    if (!bridge || typeof bridge.apiGet !== "function") throw new Error("AstrBot Plugin View bridge 不可用。");
    return bridge.apiGet(route);
  }

  function apiUpload(route, file) {
    if (!bridge || typeof bridge.upload !== "function") throw new Error("当前 AstrBot 版本不支持文件上传。");
    return bridge.upload(route, file);
  }

  function apiPost(route, payload) {
    if (!bridge || typeof bridge.apiPost !== "function") throw new Error("AstrBot Plugin View bridge 不可用。");
    return bridge.apiPost(route, payload);
  }

  function setConnection(kind, text) {
    elements.connection.className = `connection-state ${kind || ""}`;
    elements.connection.innerHTML = "<i></i> ";
    elements.connection.append(document.createTextNode(text));
  }

  function text(value, fallback = "—") {
    return value === undefined || value === null || value === "" ? fallback : String(value);
  }

  function listOf(value) {
    if (Array.isArray(value)) return value;
    if (typeof value === "string") return value.split(",").map((item) => item.trim()).filter(Boolean);
    return [];
  }

  function readSubscriptions(payload) {
    const data = unwrap(payload);
    if (Array.isArray(data)) return data.map((item) => normalizeRecord(item));
    if (Array.isArray(data?.sessions)) {
      return data.sessions.flatMap((session) => {
        const rows = Array.isArray(session?.subscriptions) ? session.subscriptions : [];
        return rows.map((item) => normalizeRecord(item, session.umo));
      });
    }
    const source = data && (data.subscriptions || data.items || data.records);
    if (Array.isArray(source)) return source.map((item) => normalizeRecord(item));
    const sessions = source && typeof source === "object" ? source : (data && typeof data === "object" ? data : {});
    return Object.entries(sessions).flatMap(([umo, records]) => {
      const rows = Array.isArray(records) ? records : (records && (records.subscriptions || records.items)) || [];
      return Array.isArray(rows) ? rows.map((item) => normalizeRecord(item, umo)) : [];
    });
  }

  function rowKey(umo, uid) {
    return `${umo}::${uid}`;
  }

  function normalizeMatched(raw) {
    if (!raw || typeof raw !== "object") return null;
    const dynId = text(raw.dyn_id, "");
    const type = text(raw.type, "");
    const title = text(raw.title, "");
    const content = text(raw.text, "");
    const url = text(raw.url, "");
    const pubTs = Number.isFinite(Number(raw.pub_ts)) ? Math.max(0, Number(raw.pub_ts)) : 0;
    if (!dynId && !title && !content && !url && !pubTs) return null;
    return { dynId, type, title, text: content, url, pubTs };
  }

  function formatMessageTime(ts) {
    if (!Number.isFinite(Number(ts)) || Number(ts) <= 0) return { short: "时间未知", full: "" };
    const date = new Date(Number(ts) * 1000);
    if (Number.isNaN(date.getTime())) return { short: "时间未知", full: "" };
    const pad = (n) => String(n).padStart(2, "0");
    const y = date.getFullYear();
    const m = pad(date.getMonth() + 1);
    const d = pad(date.getDate());
    const hh = pad(date.getHours());
    const mm = pad(date.getMinutes());
    const ss = pad(date.getSeconds());
    return { short: `${y}-${m}-${d} ${hh}:${mm}`, full: `${y}-${m}-${d} ${hh}:${mm}:${ss}` };
  }

  function isSafeHttpUrl(url) {
    return typeof url === "string" && /^https?:\/\//i.test(url.trim());
  }

  function normalizeRecord(record, fallbackUmo = "") {
    const row = record || {};
    return {
      umo: text(row.umo || row.sub_user || row.session || fallbackUmo, ""),
      uid: text(row.uid || row.up_uid || row.mid || row.user_id, ""),
      upName: row.up_name || row.name || row.uname || row.up?.name || "",
      filterTypes: listOf(row.filter_types || row.types || row.dynamic_types),
      filterRegex: Array.isArray(row.filter_regex) ? row.filter_regex.join("\n") : text(row.filter_regex || row.regex || row.filter, ""),
      includeRegex: Array.isArray(row.include_regex) ? row.include_regex.join("\n") : text(row.include_regex, ""),
      atAll: Boolean(row.at_all),
      liveAtall: Boolean(row.live_atall),
      atSubUsers: listOf(row.at_sub_users),
      lastMatched: normalizeMatched(row.last_matched),
      raw: row
    };
  }

  function getSessions() {
    const counts = new Map();
    state.subscriptions.forEach((row) => counts.set(row.umo, (counts.get(row.umo) || 0) + 1));
    return [...counts.entries()].map(([umo, count]) => ({ umo, count })).sort((a, b) => a.umo.localeCompare(b.umo, "zh-CN"));
  }

  function formatCheckTime(ts) {
    if (!Number.isFinite(Number(ts)) || Number(ts) <= 0) return "";
    return new Date(Number(ts) * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  }

  function setPill(el, kind, label) {
    if (!el) return;
    el.className = `status-pill ${kind || "off"}`;
    el.textContent = label;
  }

  function credentialSourceLabel(source, parserName) {
    switch (source) {
      case "parser": return `复用 ${parserName || "解析插件"}`;
      case "local_qr": return "本插件扫码 (/bili_login)";
      case "local_sessdata": return "本插件配置 sessdata";
      default: return "未配置";
    }
  }

  function renderDiagnostics(statusPayload) {
    const status = unwrap(statusPayload) || {};
    const enablePush = status.enable_parser_push !== false;
    const found = Boolean(status.parser_plugin_found);
    const ready = Boolean(status.bilibili_parser_ready);
    const pluginName = text(status.parser_plugin_name, "自动探测");
    const configuredName = text(status.configured_parser_plugin_name, "");
    const apiModeMap = { v2_service: "v2 service", v1_legacy: "v1 兼容" };
    const apiModeLabel = apiModeMap[status.parser_api_mode] || "";
    const pushTypes = listOf(status.parser_push_types).map((t) => pushTypeNames[t] || t);
    const fallbackNative = status.parser_fallback_to_native !== false;

    if (!enablePush) {
      setPill(elements.parserBadge, "off", "联动已关闭");
      elements.parserSummary.textContent = "已在插件配置中关闭解析插件联动，当前所有动态均使用内置原生推送。";
    } else if (ready) {
      setPill(elements.parserBadge, "ok", "已就绪");
      elements.parserSummary.textContent = `已联动 ${pluginName}${apiModeLabel ? `（${apiModeLabel}）` : ""}，订阅触发${pushTypes.length ? ` ${pushTypes.join(" / ")} ` : " "}更新后将交由其原样解析发送。`;
    } else if (found) {
      setPill(elements.parserBadge, "warn", "B站解析未就绪");
      elements.parserSummary.textContent = `已发现 ${pluginName}，但其 B站解析器未启用或尚未完成初始化${fallbackNative ? "，当前将自动降级为原生推送。" : "。"}`;
    } else {
      setPill(elements.parserBadge, "warn", "未检测到");
      elements.parserSummary.textContent = `未检测到已激活的兼容解析插件${fallbackNative ? "，当前将自动使用内置原生卡片推送。" : "，且未开启原生降级。"}`;
    }

    elements.parserMeta.replaceChildren();
    addChip(elements.parserMeta, configuredName ? `指定插件: ${configuredName}` : "发现方式: 自动探测");
    if (found) addChip(elements.parserMeta, `当前插件: ${pluginName}`, ready ? "ok" : "warn");
    if (apiModeLabel) addChip(elements.parserMeta, `接口: ${apiModeLabel}`);
    if (pushTypes.length) addChip(elements.parserMeta, `委托类型: ${pushTypes.join(" / ")}`);
    addChip(elements.parserMeta, fallbackNative ? "失败降级: 开启" : "失败降级: 关闭");
    if (elements.parserHint) {
      elements.parserHint.textContent = found
        ? "支持自动识别 v2 service 与 v1 兼容解析插件。"
        : "可安装兼容的解析插件并启用 B站解析器。";
    }

    const credSource = status.credential_source || "none";
    const credConfigured = Boolean(status.credential_configured);
    const parserCredDetected = Boolean(status.parser_credential_detected);
    const reuseParserCred = status.reuse_parser_credential !== false;
    const check = status.last_credential_check || null;
    const parserCheck = check?.parser || null;
    const activeCheck = check?.active || null;
    const checkedTime = formatCheckTime(check?.checked_at);

    elements.loginActiveNote.hidden = true;
    elements.loginActiveNote.textContent = "";

    if (check && parserCheck) {
      const targetCheck = (found || parserCredDetected) ? parserCheck : activeCheck;
      const targetLabel = (found || parserCredDetected) ? `解析插件 (${pluginName})` : "当前生效凭据";
      if (targetCheck?.status === "valid") {
        setPill(elements.loginBadge, "ok", "Cookie 有效");
        elements.loginSummary.textContent = `${targetLabel} B站登录态有效：${targetCheck.message}`;
      } else if (targetCheck?.status === "invalid") {
        setPill(elements.loginBadge, "err", "Cookie 已失效");
        elements.loginSummary.textContent = `${targetLabel} ${targetCheck.message}，建议重新扫码或更新 Cookie。`;
      } else if (targetCheck?.status === "missing") {
        if (activeCheck?.status === "valid") {
          setPill(elements.loginBadge, "ok", "本地凭据有效");
          elements.loginSummary.textContent = `解析插件未配置 B站 Cookie；当前订阅轮询正在使用本地凭据（${activeCheck.message}）。`;
        } else {
          setPill(elements.loginBadge, "off", "未配置 Cookie");
          elements.loginSummary.textContent = "未在解析插件或本插件中检测到 B站登录 Cookie，建议登录以降低接口风控。";
        }
      } else {
        setPill(elements.loginBadge, "warn", "校验异常");
        elements.loginSummary.textContent = `${targetLabel} ${targetCheck?.message || "登录态校验异常"}`;
      }

      if ((found || parserCredDetected) && credSource !== "parser" && activeCheck) {
        const activeDesc = activeCheck.status === "valid"
          ? `有效（${activeCheck.message}）`
          : (activeCheck.message || "未配置");
        elements.loginActiveNote.textContent = `当前订阅轮询生效凭据（${credentialSourceLabel(credSource, pluginName)}）：${activeDesc}`;
        elements.loginActiveNote.hidden = false;
      }
    } else if (parserCredDetected) {
      setPill(elements.loginBadge, "ok", "已读取 · 待校验");
      elements.loginSummary.textContent = `已检测到 ${pluginName} 的 B站 Cookie${credSource === "parser" ? "（当前订阅轮询正在复用）" : ""}，点击「检测登录状态」可实时校验有效性。`;
    } else if (credConfigured) {
      setPill(elements.loginBadge, "warn", "待校验");
      elements.loginSummary.textContent = `${found ? `未读取到 ${pluginName} 的 B站 Cookie；` : ""}当前订阅轮询使用${credentialSourceLabel(credSource, pluginName)}，点击「检测登录状态」可实时校验。`;
    } else {
      setPill(elements.loginBadge, "off", "未配置");
      elements.loginSummary.textContent = "未检测到解析插件或本插件的 B站登录凭据，建议在解析插件配置 Cookie 或私聊机器人使用 /bili_login 登录。";
    }

    elements.loginMeta.replaceChildren();
    if (parserCheck) {
      const pKind = parserCheck.status === "valid" ? "ok" : (parserCheck.status === "invalid" ? "err" : (parserCheck.status === "error" ? "warn" : ""));
      const pText = parserCheck.status === "valid" ? "解析插件 Cookie: 有效"
        : parserCheck.status === "invalid" ? "解析插件 Cookie: 已失效"
        : parserCheck.status === "error" ? "解析插件 Cookie: 校验异常"
        : "解析插件 Cookie: 未配置";
      addChip(elements.loginMeta, pText, pKind);
    } else {
      addChip(elements.loginMeta, parserCredDetected ? "解析插件 Cookie: 已检测到" : "解析插件 Cookie: 未检测到", parserCredDetected ? "ok" : "");
    }
    addChip(elements.loginMeta, `轮询凭据: ${credentialSourceLabel(credSource, pluginName)}`, credConfigured ? "ok" : "");
    addChip(elements.loginMeta, reuseParserCred ? "优先复用解析凭据: 开启" : "优先复用解析凭据: 关闭");
    if (checkedTime) addChip(elements.loginMeta, `校验时间: ${checkedTime}`);
    if (elements.loginHint) {
      elements.loginHint.textContent = checkedTime
        ? `上次实时校验：${checkedTime}（不返回明文 Cookie）。`
        : "点击按钮将联网校验 Cookie 是否有效，不返回明文凭据。";
    }
  }

  async function runDiagnosticsCheck(checkLogin) {
    const btn = checkLogin ? elements.checkLoginBtn : elements.checkParserBtn;
    const idleText = checkLogin ? "检测登录状态" : "重新检测";
    elements.checkParserBtn.disabled = true;
    elements.checkLoginBtn.disabled = true;
    btn.textContent = checkLogin ? "正在校验…" : "正在检测…";
    try {
      const data = await apiPost("diagnostics/check", { check_login: checkLogin });
      renderDiagnostics(data);
      const unwrapped = unwrap(data) || {};
      if (checkLogin) {
        const pStatus = unwrapped.last_credential_check?.parser?.status;
        const aStatus = unwrapped.last_credential_check?.active?.status;
        if (pStatus === "valid" || aStatus === "valid") toast("B站登录态检测完成：Cookie 有效。");
        else if (pStatus === "invalid" || aStatus === "invalid") toast("检测到 B站 Cookie 已失效，请重新登录。", true);
        else if (pStatus === "missing" && aStatus === "missing") toast("未检测到可用的 B站 Cookie。", true);
        else toast("B站登录态检测请求异常，请查看状态卡片提示。", true);
      } else {
        toast(unwrapped.bilibili_parser_ready ? `已检测到就绪的解析插件：${unwrapped.parser_plugin_name}` : "解析插件状态已刷新。");
      }
    } catch (error) {
      console.error("诊断检测失败", error);
      toast(error.message || "检测失败，请稍后重试。", true);
    } finally {
      elements.checkParserBtn.disabled = false;
      elements.checkLoginBtn.disabled = false;
      btn.textContent = idleText;
    }
  }

  function updateStats(statusPayload) {
    const status = unwrap(statusPayload) || {};
    const sessions = getSessions();
    const uniqueUps = new Set(state.subscriptions.map((row) => row.uid).filter(Boolean));
    const notifications = state.subscriptions.filter((row) => row.atAll || row.liveAtall || row.atSubUsers.length).length;
    const value = (keys, fallback) => keys.map((key) => status[key]).find((item) => Number.isFinite(Number(item))) ?? fallback;
    $("#stat-subscriptions").textContent = value(["subscription_count", "subscriptions", "total_subscriptions"], state.subscriptions.length);
    $("#stat-sessions").textContent = value(["session_count", "sessions", "active_sessions"], sessions.length);
    $("#stat-ups").textContent = value(["up_count", "ups", "upstream_count"], uniqueUps.size);
    $("#stat-notifications").textContent = value(["notification_count", "notifications"], notifications);
  }

  function renderSessions() {
    const sessions = getSessions();
    const query = state.sessionSearch.toLocaleLowerCase();
    const visible = sessions.filter((session) => session.umo.toLocaleLowerCase().includes(query));
    elements.sessionList.replaceChildren();
    elements.sessionCount.textContent = sessions.length;
    if (!sessions.length) {
      const empty = document.createElement("p"); empty.className = "field-hint"; empty.textContent = "暂无可管理的会话。"; elements.sessionList.append(empty); return;
    }
    visible.forEach((session) => {
      const option = document.createElement("button");
      option.type = "button"; option.className = "session-option"; option.role = "option";
      option.setAttribute("aria-selected", String(session.umo === state.selectedUmo)); option.dataset.umo = session.umo;
      const name = document.createElement("span"); name.textContent = session.umo;
      const count = document.createElement("small"); count.textContent = `${session.count} 条订阅`;
      option.append(name, count); elements.sessionList.append(option);
    });
    if (!visible.length) { const empty = document.createElement("p"); empty.className = "field-hint"; empty.textContent = "未找到会话。"; elements.sessionList.append(empty); }
  }

  function addChip(container, label, style) {
    const chip = document.createElement("span"); chip.className = `chip ${style || ""}`; chip.textContent = label; container.append(chip);
  }

  function renderTable() {
    const sessionRows = state.subscriptions.filter((row) => row.umo === state.selectedUmo);
    const query = state.search.toLocaleLowerCase();
    const rows = sessionRows.filter((row) => [row.uid, row.upName, row.includeRegex, row.filterRegex, row.lastMatched?.title || "", row.lastMatched?.text || "", ...row.filterTypes].join(" ").toLocaleLowerCase().includes(query));
    elements.caption.textContent = state.selectedUmo || "选择一个会话";
    elements.deleteSession.disabled = !state.selectedUmo || !sessionRows.length;
    elements.resultCount.textContent = state.selectedUmo ? `显示 ${rows.length} / ${sessionRows.length} 条` : "";
    elements.body.replaceChildren();
    elements.loading.hidden = true;
    elements.table.hidden = !rows.length;
    elements.empty.hidden = Boolean(rows.length) || !state.selectedUmo;
    if (!rows.length) {
      if (state.selectedUmo && query) { elements.empty.querySelector("h3").textContent = "没有匹配的订阅"; elements.empty.querySelector("p").textContent = "换个关键词，或新建一条规则。"; }
      else { elements.empty.querySelector("h3").textContent = "这里还没有订阅"; elements.empty.querySelector("p").textContent = "新建一条规则，开始接收 UP 主动态。"; }
      return;
    }
    rows.forEach((row) => {
      const tr = document.createElement("tr");
      const key = rowKey(row.umo, row.uid);
      const up = document.createElement("td"); const upBox = document.createElement("div"); upBox.className = "up-cell";
      const avatar = document.createElement("span"); avatar.className = "avatar"; avatar.textContent = (row.upName || row.uid || "?").slice(0, 1).toUpperCase();
      const details = document.createElement("div"); const name = document.createElement("strong"); name.textContent = row.upName || "UP 主信息待加载";
      const uid = document.createElement("small"); uid.textContent = `UID ${row.uid || "未知"}`; details.append(name, uid); upBox.append(avatar, details); up.append(upBox);
      const types = document.createElement("td"); const typesBox = document.createElement("div"); typesBox.className = "chips";
      (row.filterTypes.length ? row.filterTypes : ["全部动态"]).forEach((type) => addChip(typesBox, typeNames[type] || type)); types.append(typesBox);
      const regexParts = [];
      if (row.includeRegex) regexParts.push(`仅推送: ${row.includeRegex.replace(/\n+/g, " / ")}`);
      if (row.filterRegex) regexParts.push(`过滤: ${row.filterRegex.replace(/\n+/g, " / ")}`);
      const regexSummary = regexParts.join("；");
      const regex = document.createElement("td"); regex.className = "muted-cell"; regex.title = regexSummary; regex.textContent = regexSummary || "未设置";
      const alerts = document.createElement("td"); const alertBox = document.createElement("div"); alertBox.className = "chips";
      if (row.atAll) addChip(alertBox, "@全体", "all"); if (row.liveAtall) addChip(alertBox, "开播 @全体", "live"); if (row.atSubUsers.length) addChip(alertBox, `@${row.atSubUsers.length} 人`); if (!alertBox.children.length) addChip(alertBox, "普通推送"); alerts.append(alertBox);

      const matchedTd = document.createElement("td");
      const matchedBox = document.createElement("div");
      matchedBox.className = "matched-cell";
      const previewState = state.previewStatus.get(key);
      if (row.lastMatched) {
        const meta = document.createElement("div");
        meta.className = "matched-meta";
        const typeLabel = matchedTypeNames[row.lastMatched.type] || "动态";
        addChip(meta, typeLabel, row.lastMatched.type === "LIVE" ? "live" : "matched-type");
        const timeInfo = formatMessageTime(row.lastMatched.pubTs);
        const timeEl = document.createElement("time");
        timeEl.className = "matched-time";
        timeEl.textContent = timeInfo.short;
        if (timeInfo.full) timeEl.title = `发布时间: ${timeInfo.full}`;
        meta.append(timeEl);

        const displayTitle = row.lastMatched.title || "";
        const displayText = row.lastMatched.text || "";
        const headline = displayTitle && displayText && displayText !== displayTitle
          ? `${displayTitle} · ${displayText}`
          : (displayTitle || displayText || "（无正文内容）");
        const tooltip = [displayTitle, displayText].filter(Boolean).join("\n");

        let contentEl;
        if (isSafeHttpUrl(row.lastMatched.url)) {
          contentEl = document.createElement("a");
          contentEl.className = "matched-link";
          contentEl.href = row.lastMatched.url;
          contentEl.target = "_blank";
          contentEl.rel = "noopener noreferrer";
        } else {
          contentEl = document.createElement("span");
          contentEl.className = "matched-text";
        }
        contentEl.textContent = headline;
        if (tooltip) contentEl.title = tooltip;
        matchedBox.append(meta, contentEl);
      } else {
        const emptyMsg = document.createElement("span");
        emptyMsg.className = "matched-empty";
        if (previewState === "loading") emptyMsg.textContent = "正在获取最近动态…";
        else if (previewState === "checked") emptyMsg.textContent = "近期无符合条件的消息";
        else if (previewState === "error") emptyMsg.textContent = "获取失败，可刷新重试";
        else emptyMsg.textContent = "暂无记录";
        matchedBox.append(emptyMsg);
      }
      matchedTd.append(matchedBox);

      const actions = document.createElement("td"); const actionBox = document.createElement("div"); actionBox.className = "row-actions";
      const isTesting = state.testingKeys.has(key);
      [
        [isTesting ? "测试中…" : "测试", "test", "拉取该 UP 主最新一条符合条件的动态并测试推送到当前会话", isTesting],
        ["编辑", "edit", "编辑订阅规则", false],
        ["删除", "delete", "删除此条订阅", false]
      ].forEach(([label, action, title, disabled]) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = `row-action ${action}`;
        button.textContent = label;
        button.title = title;
        button.disabled = Boolean(disabled);
        button.dataset.action = action;
        button.dataset.umo = row.umo;
        button.dataset.uid = row.uid;
        actionBox.append(button);
      });
      actions.append(actionBox);
      tr.append(up, types, regex, alerts, matchedTd, actions); elements.body.append(tr);
    });
  }

  async function hydratePreviews(umo = state.selectedUmo, { force = false } = {}) {
    if (!umo) return;
    const targets = state.subscriptions.filter((row) => row.umo === umo && row.uid);
    if (!targets.length) return;
    let markedLoading = false;
    targets.forEach((row) => {
      const key = rowKey(umo, row.uid);
      if (force || !row.lastMatched) {
        state.previewStatus.set(key, "loading");
        markedLoading = true;
      }
    });
    if (markedLoading && umo === state.selectedUmo) renderTable();
    try {
      const data = unwrap(await apiPost("subscriptions/previews", { umo, force })) || {};
      const previews = data.previews || {};
      state.subscriptions.forEach((row) => {
        if (row.umo !== umo) return;
        const info = previews[row.uid];
        if (!info) return;
        const key = rowKey(umo, row.uid);
        row.lastMatched = normalizeMatched(info.last_matched);
        state.previewStatus.set(key, info.fetched ? "checked" : "error");
      });
    } catch (error) {
      console.error("拉取最近匹配消息失败", error);
      targets.forEach((row) => {
        const key = rowKey(umo, row.uid);
        if (!row.lastMatched) state.previewStatus.set(key, "error");
      });
    } finally {
      if (umo === state.selectedUmo) renderTable();
    }
  }

  async function testSubscription(umo, uid) {
    const key = rowKey(umo, uid);
    if (state.testingKeys.has(key)) return;
    state.testingKeys.add(key);
    renderTable();
    try {
      const data = unwrap(await apiPost("subscriptions/test", { umo, uid })) || {};
      if (data.last_matched) {
        const matched = normalizeMatched(data.last_matched);
        state.subscriptions.forEach((row) => {
          if (row.umo === umo && row.uid === uid) row.lastMatched = matched;
        });
        state.previewStatus.set(key, "checked");
      }
      toast(data.message || `已触发 UID ${uid} 的测试推送。`);
    } catch (error) {
      console.error("测试推送失败", error);
      toast(error.message || "测试推送失败，请稍后重试。", true);
    } finally {
      state.testingKeys.delete(key);
      renderTable();
    }
  }

  async function fetchUp(uid) {
    if (!uid) return null;
    if (state.upCache.has(uid)) return state.upCache.get(uid);
    const data = unwrap(await apiGet(`up/${encodeURIComponent(uid)}`)) || {};
    const name = data.name || data.uname || data.nickname || data.user?.name || "";
    state.upCache.set(uid, name);
    return name;
  }

  async function hydrateUpNames() {
    const pending = [...new Set(state.subscriptions
      .filter((row) => row.umo === state.selectedUmo && row.uid && !row.upName)
      .map((row) => row.uid))].slice(0, 25);
    await Promise.allSettled(pending.map(async (uid) => {
      const name = await fetchUp(uid);
      if (name) state.subscriptions.forEach((row) => { if (row.uid === uid) row.upName = name; });
    }));
  }

  function renderLogo(payload) {
    const data = unwrap(payload) || {};
    elements.logoStatus.className = "logo-status";
    if (data.data_url) elements.logoPreview.src = data.data_url;
    elements.resetLogo.disabled = !data.customized;
    elements.logoStatus.textContent = data.customized
      ? `已使用自定义图片${data.width && data.height ? `（${data.width}×${data.height}）` : ""}`
      : "当前使用插件默认图片";
  }

  async function loadLogo() {
    try {
      renderLogo(await apiGet("logo"));
    } catch (error) {
      elements.logoStatus.textContent = error.message || "无法读取当前图片";
      elements.logoStatus.className = "logo-status error-text";
    }
  }

  function handleLogoFile(event) {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.size > 5 * 1024 * 1024) {
      elements.logoStatus.textContent = "图片不能超过 5 MB。";
      elements.logoStatus.className = "logo-status error-text";
      event.target.value = "";
      return;
    }
    if (state.logoPreviewUrl) URL.revokeObjectURL(state.logoPreviewUrl);
    state.logoFile = file;
    state.logoPreviewUrl = URL.createObjectURL(file);
    elements.logoPreview.src = state.logoPreviewUrl;
    elements.logoFileName.textContent = file.name;
    elements.uploadLogo.disabled = false;
    elements.logoStatus.className = "logo-status";
    elements.logoStatus.textContent = "已选择图片，点击上传并应用。";
  }

  async function uploadLogo() {
    if (!state.logoFile) return;
    elements.uploadLogo.disabled = true;
    elements.chooseLogo.disabled = true;
    elements.logoStatus.className = "logo-status";
    elements.logoStatus.textContent = "正在上传并处理…";
    try {
      renderLogo(await apiUpload("logo/upload", state.logoFile));
      elements.logoFileName.textContent = "未选择新图片";
      elements.logoInput.value = "";
      if (state.logoPreviewUrl) URL.revokeObjectURL(state.logoPreviewUrl);
      state.logoFile = null; state.logoPreviewUrl = "";
      toast("渲染头像已更新。");
    } catch (error) {
      elements.logoStatus.className = "logo-status error-text";
      elements.logoStatus.textContent = error.message || "上传失败，请稍后重试。";
    } finally {
      elements.chooseLogo.disabled = false;
      elements.uploadLogo.disabled = !state.logoFile;
    }
  }

  async function resetLogo() {
    try {
      renderLogo(await apiPost("logo/reset", {}));
      elements.logoFileName.textContent = "未选择新图片";
      elements.logoInput.value = "";
      if (state.logoPreviewUrl) URL.revokeObjectURL(state.logoPreviewUrl);
      state.logoFile = null; state.logoPreviewUrl = "";
      elements.uploadLogo.disabled = true;
      toast("已恢复默认渲染头像。");
    } catch (error) {
      toast(error.message || "恢复默认头像失败，请稍后重试。", true);
    }
  }

  async function load({ forcePreviews = false } = {}) {
    elements.loading.hidden = false; elements.table.hidden = true; elements.empty.hidden = true;
    setConnection("", "正在同步");
    try {
      const [subscriptions, status] = await Promise.all([apiGet("subscriptions"), apiGet("status")]);
      state.subscriptions = readSubscriptions(subscriptions).filter((row) => row.umo && row.uid);
      const sessions = getSessions();
      if (!sessions.some((item) => item.umo === state.selectedUmo)) state.selectedUmo = sessions[0]?.umo || null;
      updateStats(status); renderDiagnostics(status); renderSessions(); renderTable(); setConnection("connected", "已同步");
      hydrateUpNames().then(() => { renderTable(); renderSessions(); }).catch(() => {});
      hydratePreviews(state.selectedUmo, { force: forcePreviews }).catch(() => {});
    } catch (error) {
      console.error("无法读取订阅数据", error); setConnection("error", "连接失败");
      elements.loading.hidden = true; elements.empty.hidden = false;
      elements.empty.querySelector("h3").textContent = "无法读取订阅"; elements.empty.querySelector("p").textContent = error.message || "请确认插件页面 bridge 可用后重试。";
      toast("读取订阅失败，请稍后重试。", true);
    }
  }

  function openDrawer(record = null, trigger = document.activeElement) {
    state.editing = record; state.returnFocus = trigger; elements.form.reset(); elements.formMessage.hidden = true;
    elements.drawerTitle.textContent = record ? "编辑订阅" : "添加订阅"; $("#drawer-kicker").textContent = record ? "更新规则" : "新建规则";
    const umo = elements.form.elements.umo, uid = elements.form.elements.uid;
    umo.disabled = Boolean(record); uid.disabled = Boolean(record);
    if (record) {
      umo.value = record.umo; uid.value = record.uid; elements.form.elements.include_regex.value = record.includeRegex; elements.form.elements.filter_regex.value = record.filterRegex;
      elements.form.elements.at_all.checked = record.atAll; elements.form.elements.live_atall.checked = record.liveAtall;
      elements.form.elements.at_sub_users.value = record.atSubUsers.join(", "); elements.upPreview.textContent = record.upName ? `已识别：${record.upName}` : `UID ${record.uid}`;
      [...elements.form.querySelectorAll("input[name=filter_types]")].forEach((input) => { input.checked = record.filterTypes.includes(input.value); });
    } else elements.upPreview.textContent = "输入 UID 后可查找 UP 主。";
    elements.drawer.hidden = false; elements.drawerBackdrop.hidden = false; document.body.style.overflow = "hidden";
    requestAnimationFrame(() => (record ? elements.form.elements.include_regex : umo).focus());
  }

  function closeDrawer() {
    elements.drawer.hidden = true; elements.drawerBackdrop.hidden = true; document.body.style.overflow = ""; state.editing = null;
    if (state.returnFocus && typeof state.returnFocus.focus === "function") state.returnFocus.focus();
  }

  function showFormMessage(message) { elements.formMessage.textContent = message; elements.formMessage.hidden = false; }

  async function lookupUp() {
    const uid = elements.form.elements.uid.value.trim();
    if (!/^\d+$/.test(uid)) return showFormMessage("请输入仅包含数字的 UP 主 UID。");
    elements.formMessage.hidden = true; elements.upPreview.textContent = "正在查找…";
    try { const name = await fetchUp(uid); elements.upPreview.textContent = name ? `已识别：${name}` : "未返回 UP 主名称，但可继续保存。"; }
    catch (error) { elements.upPreview.textContent = "查找失败，请检查 UID 后重试。"; }
  }

  function payloadFromForm() {
    const form = elements.form.elements; const record = state.editing;
    return {
      umo: (record ? record.umo : form.umo.value).trim(), uid: (record ? record.uid : form.uid.value).trim(),
      filter_types: [...elements.form.querySelectorAll("input[name=filter_types]:checked")].map((input) => input.value),
      include_regex: form.include_regex.value.split("\n").map((value) => value.trim()).filter(Boolean),
      filter_regex: form.filter_regex.value.split("\n").map((value) => value.trim()).filter(Boolean), at_all: form.at_all.checked, live_atall: form.live_atall.checked,
      at_sub_users: form.at_sub_users.value.split(",").map((value) => value.trim()).filter(Boolean)
    };
  }

  async function saveSubscription(event) {
    event.preventDefault(); elements.formMessage.hidden = true;
    const payload = payloadFromForm();
    if (!payload.umo || !payload.uid) return showFormMessage("请填写会话 UMO 与 UP 主 UID。");
    if (!/^\d+$/.test(payload.uid)) return showFormMessage("UP 主 UID 只能包含数字。");
    const save = $("#save-subscription"); save.disabled = true; save.textContent = "正在保存…";
    try {
      await apiPost(state.editing ? "subscriptions/update" : "subscriptions/create", payload);
      toast(state.editing ? "订阅规则已更新。" : "订阅已创建。"); closeDrawer(); await load();
    } catch (error) { console.error("保存订阅失败", error); showFormMessage(error.message || "保存失败，请稍后重试。"); }
    finally { save.disabled = false; save.textContent = "保存订阅"; }
  }

  function confirm({ title, description, action, buttonText = "确认删除" }) {
    state.confirmAction = action; state.returnFocus = document.activeElement; elements.confirmTitle.textContent = title; elements.confirmDescription.textContent = description; $("#confirm-ok").textContent = buttonText; elements.confirm.hidden = false;
    requestAnimationFrame(() => $("#confirm-cancel").focus());
  }

  function closeConfirm() { elements.confirm.hidden = true; state.confirmAction = null; if (state.returnFocus?.focus) state.returnFocus.focus(); }

  async function deleteOne(umo, uid) {
    try { await apiPost("subscriptions/delete", { umo, uid }); toast("订阅已删除。"); await load(); }
    catch (error) { console.error("删除订阅失败", error); toast(error.message || "删除失败，请稍后重试。", true); }
  }

  async function deleteSession(umo) {
    try { await apiPost("sessions/delete-all", { umo }); toast("该会话的订阅已清空。"); await load(); }
    catch (error) { console.error("清空会话失败", error); toast(error.message || "清空失败，请稍后重试。", true); }
  }

  function toast(message, isError = false) { const item = document.createElement("div"); item.className = `toast${isError ? " error" : ""}`; item.textContent = message; $("#toast-region").append(item); window.setTimeout(() => item.remove(), 4200); }

  $("#create-button").addEventListener("click", (event) => openDrawer(null, event.currentTarget));
  document.querySelectorAll(".empty-create").forEach((button) => button.addEventListener("click", (event) => openDrawer(null, event.currentTarget)));
  $("#refresh-button").addEventListener("click", () => { load({ forcePreviews: true }); loadLogo(); });
  elements.checkParserBtn.addEventListener("click", () => runDiagnosticsCheck(false));
  elements.checkLoginBtn.addEventListener("click", () => runDiagnosticsCheck(true));
  elements.chooseLogo.addEventListener("click", () => elements.logoInput.click());
  elements.logoInput.addEventListener("change", handleLogoFile);
  elements.uploadLogo.addEventListener("click", uploadLogo);
  elements.resetLogo.addEventListener("click", () => confirm({ title: "恢复默认渲染头像？", description: "将删除当前自定义图片，后续卡片恢复使用插件默认头像。", action: resetLogo, buttonText: "恢复默认" }));
  $("#session-filter").addEventListener("input", (event) => { state.sessionSearch = event.target.value; renderSessions(); });
  $("#subscription-search").addEventListener("input", (event) => { state.search = event.target.value; renderTable(); });
  elements.sessionList.addEventListener("click", (event) => { const option = event.target.closest("[data-umo]"); if (!option) return; state.selectedUmo = option.dataset.umo; state.search = ""; $("#subscription-search").value = ""; renderSessions(); renderTable(); hydrateUpNames().then(() => renderTable()).catch(() => {}); hydratePreviews(state.selectedUmo).catch(() => {}); });
  elements.body.addEventListener("click", (event) => { const button = event.target.closest("button[data-action]"); if (!button) return; const row = state.subscriptions.find((item) => item.umo === button.dataset.umo && item.uid === button.dataset.uid); if (button.dataset.action === "test") testSubscription(button.dataset.umo, button.dataset.uid); if (button.dataset.action === "edit" && row) openDrawer(row, button); if (button.dataset.action === "delete") confirm({ title: "删除这条订阅？", description: `将停止向当前会话推送 UID ${button.dataset.uid} 的动态，此操作无法撤销。`, action: () => deleteOne(button.dataset.umo, button.dataset.uid) }); });
  elements.deleteSession.addEventListener("click", () => { const count = state.subscriptions.filter((row) => row.umo === state.selectedUmo).length; confirm({ title: "清空此会话的订阅？", description: `将删除「${state.selectedUmo}」中的 ${count} 条订阅规则，此操作无法撤销。`, action: () => deleteSession(state.selectedUmo), buttonText: "清空会话" }); });
  $("#close-drawer").addEventListener("click", closeDrawer); $("#cancel-drawer").addEventListener("click", closeDrawer); elements.drawerBackdrop.addEventListener("click", closeDrawer); elements.form.addEventListener("submit", saveSubscription); $("#lookup-up").addEventListener("click", lookupUp);
  $("#confirm-cancel").addEventListener("click", closeConfirm); $("#confirm-ok").addEventListener("click", async () => { const action = state.confirmAction; closeConfirm(); if (action) await action(); });
  document.addEventListener("keydown", (event) => { if (event.key !== "Escape") return; if (!elements.confirm.hidden) closeConfirm(); else if (!elements.drawer.hidden) closeDrawer(); });

  async function initialize() {
    if (!bridge) {
      setConnection("error", "Bridge 不可用");
      return;
    }
    try {
      await bridge.ready();
      await Promise.all([load(), loadLogo()]);
    } catch (error) {
      console.error("Plugin Page 初始化失败", error);
      setConnection("error", "连接失败");
      elements.loading.hidden = true;
      elements.empty.hidden = false;
      elements.empty.querySelector("h3").textContent = "页面初始化失败";
      elements.empty.querySelector("p").textContent = error.message || "请刷新页面后重试。";
    }
  }

  initialize();
})();
