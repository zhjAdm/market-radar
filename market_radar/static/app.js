const $ = (id) => document.getElementById(id);

let state = { items: [], settings: {}, history: [], markets: {}, presets: [] };
let toastTimer = null;

function toast(msg, isError = false) {
  const box = $("toast");
  const host = document.querySelector("dialog[open]") || document.body;
  if (box.parentElement !== host) host.appendChild(box);
  box.textContent = msg;
  box.className = isError ? "toast error" : "toast";
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    if (resp.status === 401) showLogin();
    throw new Error(data.detail || `请求失败 (${resp.status})`);
  }
  return data;
}

function showLogin() {
  $("login-view").hidden = false;
  $("app-view").hidden = true;
}

function showApp() {
  $("login-view").hidden = true;
  $("app-view").hidden = false;
}

function fmtTime(ts) {
  if (!ts) return "尚未刷新";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

function renderPresets() {
  const wrap = $("preset-chips");
  wrap.replaceChildren();
  for (const p of state.presets || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chip";
    btn.textContent = `+ ${p.name} (${p.symbol})`;
    btn.addEventListener("click", () => openModal(p, true));
    wrap.appendChild(btn);
  }
}

function renderItems() {
  const list = $("items-list");
  list.replaceChildren();
  if (!state.items.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = "还没有自选标的，可以点上方常用标的快速添加，或点「+ 自定义标的」。";
    list.appendChild(empty);
    return;
  }

  for (const item of state.items) {
    const card = document.createElement("article");
    card.className = item.enabled ? "item-card" : "item-card disabled";

    const top = document.createElement("div");
    top.className = "item-top";
    const left = document.createElement("div");
    const title = document.createElement("div");
    title.className = "item-title";
    title.textContent = item.name || item.symbol;
    const sub = document.createElement("div");
    sub.className = "item-sub";
    sub.textContent = `${item.symbol} · ${state.markets[item.market] || item.market}`;
    left.append(title, sub);
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = item.enabled ? "监控中" : "已暂停";
    top.append(left, badge);
    card.appendChild(top);

    const priceRow = document.createElement("div");
    priceRow.className = "price-row";
    const price = document.createElement("span");
    price.className = "price";
    price.textContent = item.last_price != null ? String(item.last_price) : "—";
    const chg = document.createElement("span");
    const pct = item.last_change_pct;
    chg.className = "chg " + (pct > 0 ? "up" : pct < 0 ? "down" : "");
    chg.textContent = pct != null ? `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%` : "";
    priceRow.append(price, chg);
    card.appendChild(priceRow);

    if (item.last_percentile != null) {
      const pInfo = document.createElement("div");
      pInfo.className = "item-sub";
      const peText = item.last_pe != null ? ` · PE ${item.last_pe}` : "";
      const pbText = item.last_pb != null ? ` · PB ${item.last_pb}` : "";
      pInfo.textContent = `5年分位 ${item.last_percentile.toFixed(1)}%${peText}${pbText}`;
      const meter = document.createElement("div");
      meter.className = "meter";
      const fill = document.createElement("div");
      const low = item.val_low_pct != null && item.last_percentile <= item.val_low_pct;
      const high = item.val_high_pct != null && item.last_percentile >= item.val_high_pct;
      fill.className = "meter-fill" + (low ? " low" : high ? " high" : "");
      fill.style.width = `${Math.max(3, Math.min(100, item.last_percentile))}%`;
      meter.appendChild(fill);
      card.append(pInfo, meter);
    }

    const rules = document.createElement("div");
    rules.className = "rules";
    const tags = [];
    if (item.price_above != null) tags.push(`≥ ${item.price_above}`);
    if (item.price_below != null) tags.push(`≤ ${item.price_below}`);
    if (item.change_pct_above != null) tags.push(`涨 ≥ ${item.change_pct_above}%`);
    if (item.change_pct_below != null) tags.push(`跌 ≤ ${item.change_pct_below}%`);
    if (item.grid_base != null && item.grid_step_pct != null) {
      tags.push(`网格 ${item.grid_base}±${item.grid_step_pct}%`);
    }
    if (item.val_low_pct != null) tags.push(`低估 ≤ ${item.val_low_pct}%`);
    if (item.val_high_pct != null) tags.push(`高估 ≥ ${item.val_high_pct}%`);
    for (const t of tags) {
      const span = document.createElement("span");
      span.className = "rule-tag";
      span.textContent = t;
      rules.appendChild(span);
    }
    if (tags.length) card.appendChild(rules);

    const panel = renderIndicatorPanel(item);
    if (panel) card.appendChild(panel);

    const itemRules = (state.rules || []).filter((r) => r.item_id === item.id);
    if (itemRules.length) {
      const sRow = document.createElement("div");
      sRow.className = "rules";
      for (const r of itemRules) {
        const span = document.createElement("button");
        span.type = "button";
        span.className = "rule-tag strategy" + (r.enabled ? "" : " off");
        span.textContent = r.description + (r.last_signal ? ` · ${r.last_signal}` : "");
        span.title = "点击管理或删除该策略";
        span.addEventListener("click", () => openStrategy(item));
        sRow.appendChild(span);
      }
      card.appendChild(sRow);
    }

    if (item.last_error) {
      const err = document.createElement("div");
      err.className = "item-err";
      err.textContent = `最近抓取失败：${item.last_error}`;
      card.appendChild(err);
    }

    const foot = document.createElement("div");
    foot.className = "item-foot";
    const ts = document.createElement("span");
    ts.className = "item-sub";
    ts.textContent = item.last_updated ? fmtTime(item.last_updated) : "未更新";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn sm";
    editBtn.textContent = "编辑规则";
    editBtn.addEventListener("click", () => openModal(item, false));
    const stratBtn = document.createElement("button");
    stratBtn.type = "button";
    stratBtn.className = "btn sm primary";
    stratBtn.textContent = "策略/回测";
    stratBtn.addEventListener("click", () => openStrategy(item));
    const btns = document.createElement("div");
    btns.className = "item-actions";
    btns.append(editBtn, stratBtn);
    foot.append(ts, btns);
    card.appendChild(foot);

    list.appendChild(card);
  }
}

function renderSettings() {
  const s = state.settings || {};
  $("set-bark-url").value = s.bark_url || "";
  $("set-bark-sound").value = s.bark_sound || "minuet";
  $("set-poll-interval").value = s.poll_interval_seconds || 60;
  $("set-digest-times").value = (s.digest_times || []).join(",");
  $("set-digest-enabled").checked = !!s.digest_enabled;
  $("set-respect-hours").checked = s.respect_market_hours !== false;
}

function renderHistory() {
  const list = $("history-list");
  list.replaceChildren();
  if (!state.history.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无推送记录。可在「Bark 与推送」页面点「发送测试推送」验证通道。";
    list.appendChild(p);
    return;
  }
  for (const h of state.history) {
    const row = document.createElement("div");
    row.className = "hist-row";
    const head = document.createElement("div");
    head.className = "hist-head";
    const left = document.createElement("strong");
    left.textContent = `[${h.kind}] ${h.title}`;
    const right = document.createElement("span");
    right.className = h.delivered ? "ok-tag" : "fail-tag";
    right.textContent = `${h.delivered ? "已送达" : "失败"} · ${fmtTime(h.created_at)}`;
    head.append(left, right);
    const body = document.createElement("p");
    body.className = "hist-body";
    body.textContent = h.body + (h.error ? `\n错误：${h.error}` : "");
    row.append(head, body);
    list.appendChild(row);
  }
}

function renderAll() {
  $("status-line").textContent = `v${state.version || ""} · 共 ${state.items.length} 个标的 · 最近刷新：${fmtTime(state.last_run_at)}`;
  $("btn-logout").hidden = !state.auth_required;
  renderPresets();
  renderItems();
  renderSettings();
  renderHistory();
}

async function loadState() {
  state = await api("/api/state");
  showApp();
  renderAll();
}

function openModal(item = {}, isNew = true) {
  $("modal-title").textContent = isNew ? "新增自选标的" : "编辑自选标的";
  $("item-id").value = isNew ? "" : item.id;
  $("item-market").value = item.market || "cn";
  $("item-symbol").value = item.symbol || "";
  $("item-name").value = item.name || "";
  $("item-cooldown").value = item.cooldown_minutes || 120;
  $("item-price-above").value = item.price_above ?? "";
  $("item-price-below").value = item.price_below ?? "";
  $("item-chg-above").value = item.change_pct_above ?? "";
  $("item-chg-below").value = item.change_pct_below ?? "";
  $("item-grid-base").value = item.grid_base ?? "";
  $("item-grid-step").value = item.grid_step_pct ?? "";
  $("item-val-low").value = item.val_low_pct ?? "";
  $("item-val-high").value = item.val_high_pct ?? "";
  $("item-enabled").checked = item.enabled !== 0 && item.enabled !== false;
  $("btn-delete-item").hidden = isNew;
  $("item-modal").showModal();
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.tab;
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.hidden = p.id !== `tab-${target}`;
    });
  });
});

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/login", {
      method: "POST",
      body: JSON.stringify({ password: $("login-password").value }),
    });
    $("login-password").value = "";
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" });
  showLogin();
});

$("btn-new-item").addEventListener("click", () => openModal({}, true));
$("btn-close-modal").addEventListener("click", () => $("item-modal").close());

$("item-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = $("item-id").value;
  const payload = {
    market: $("item-market").value,
    symbol: $("item-symbol").value.trim(),
    name: $("item-name").value.trim(),
    cooldown_minutes: Number($("item-cooldown").value || 120),
    price_above: $("item-price-above").value,
    price_below: $("item-price-below").value,
    change_pct_above: $("item-chg-above").value,
    change_pct_below: $("item-chg-below").value,
    grid_base: $("item-grid-base").value,
    grid_step_pct: $("item-grid-step").value,
    val_low_pct: $("item-val-low").value,
    val_high_pct: $("item-val-high").value,
    enabled: $("item-enabled").checked,
  };
  try {
    if (id) {
      await api(`/api/items/${id}`, { method: "PUT", body: JSON.stringify(payload) });
      toast("标的规则已更新");
    } else {
      await api("/api/items", { method: "POST", body: JSON.stringify(payload) });
      toast("标的已添加");
    }
    $("item-modal").close();
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-delete-item").addEventListener("click", async () => {
  const id = $("item-id").value;
  if (!id) return;
  try {
    await api(`/api/items/${id}`, { method: "DELETE" });
    $("item-modal").close();
    toast("标的已删除");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-refresh").addEventListener("click", async () => {
  const btn = $("btn-refresh");
  btn.disabled = true;
  btn.textContent = "刷新中…";
  try {
    const res = await api("/api/refresh", { method: "POST" });
    state.items = res.items;
    state.rules = res.rules;
    state.history = res.history;
    state.last_run_at = res.last_run_at;
    renderAll();
    toast(`已刷新 ${res.checked} 个标的，触发 ${res.triggered} 条提醒`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新行情";
  }
});

$("btn-digest").addEventListener("click", async () => {
  const btn = $("btn-digest");
  btn.disabled = true;
  try {
    await api("/api/digest", { method: "POST" });
    toast("简报已发送到 iPhone Bark");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const times = $("set-digest-times").value
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  try {
    state.settings = await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        bark_url: $("set-bark-url").value.trim(),
        bark_sound: $("set-bark-sound").value,
        poll_interval_seconds: Number($("set-poll-interval").value || 60),
        digest_times: times,
        digest_enabled: $("set-digest-enabled").checked,
        respect_market_hours: $("set-respect-hours").checked,
      }),
    });
    renderSettings();
    toast("推送设置已保存");
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-test-bark").addEventListener("click", async () => {
  const btn = $("btn-test-bark");
  btn.disabled = true;
  try {
    await api("/api/test-bark", {
      method: "POST",
      body: JSON.stringify({ bark_url: $("set-bark-url").value.trim() }),
    });
    toast("测试推送已发送，请查看 iPhone 通知");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

// ---------------- Quant: indicator panel ----------------

function parseJSON(text) {
  try { return text ? JSON.parse(text) : {}; } catch { return {}; }
}

function renderIndicatorPanel(item) {
  const s = parseJSON(item.last_indicators);
  if (!s || !s.bars) return null;
  const panel = document.createElement("div");
  panel.className = "ind-panel";
  const macdMeta = {
    "金叉区·零轴上": ["金叉·零轴上", "强势偏多", "水上金叉：多头趋势延续，买卖力道偏强"],
    "金叉区·零轴下": ["金叉·零轴下", "水下反弹", "水下金叉：下跌后的反弹或筑底信号，仍需观察"],
    "死叉区·零轴上": ["死叉·零轴上", "高位回调", "水上死叉：上涨后的回调信号，注意止盈或减仓"],
    "死叉区·零轴下": ["死叉·零轴下", "弱势偏空", "水下死叉：空头趋势延续，短期偏弱"],
  }[s.macd_state] || [null, "", "平滑异同移动平均线：衡量近期上涨/下跌动量与强弱拐点"];
  const cells = [
    ["趋势", s.trend, s.trend === "多头" ? "up" : s.trend === "空头" ? "down" : "", "", "多头=上涨趋势，空头=下跌趋势，震荡=横盘"],
    ["RSI14", s.rsi14, s.rsi14 != null && s.rsi14 <= 30 ? "low" : s.rsi14 >= 70 ? "high" : "", "", "短期冷热温度计：<30 超卖偏冷，>70 超买偏热"],
    ["MACD（动量）", macdMeta[0], s.macd_state && s.macd_state.startsWith("金叉") ? "up" : "down", macdMeta[1], macdMeta[2]],
    ["布林%B", s.boll_pct_b != null ? `${s.boll_pct_b}%` : null, s.boll_pct_b != null && s.boll_pct_b <= 0 ? "low" : s.boll_pct_b >= 100 ? "high" : "", "", "价格在布林通道中的位置：<0% 跌破下轨，>100% 突破上轨"],
    ["ATR%", s.atr_pct != null ? `${s.atr_pct}%` : null, "", "", "平均每日波动幅度，数值越大代表日常起伏越大"],
    ["距52周高", s.drawdown_52w != null ? `${s.drawdown_52w}%` : null, s.drawdown_52w != null && s.drawdown_52w <= -15 ? "low" : "", "", "当前价格相比近一年最高点的回撤幅度"],
    ["MA20/60", s.ma20 != null && s.ma60 != null ? `${fmtNum(s.ma20)} / ${fmtNum(s.ma60)}` : null, "", "", "近20日均价 / 近60日均价"],
    ["KDJ·J", s.kdj_j, s.kdj_j != null && s.kdj_j < 0 ? "low" : s.kdj_j > 100 ? "high" : "", "", "短线灵敏情绪指标：<0 偏冷超跌，>100 偏热超买"],
    ["ADX", s.adx14, s.adx14 != null && s.adx14 >= 25 ? "up" : "", "", "趋势强度（不分涨跌）：>25 趋势明显，<20 震荡横盘"],
  ];
  for (const [k, v, cls, sub, tip] of cells) {
    const cell = document.createElement("div");
    cell.className = "ind-cell";
    cell.title = tip;
    const kk = document.createElement("span");
    kk.className = "ind-k";
    kk.textContent = k;
    const vv = document.createElement("span");
    vv.className = "ind-v " + (v == null ? "" : cls || "");
    vv.textContent = v == null ? "—" : String(v);
    cell.append(kk, vv);
    if (sub) {
      const ss = document.createElement("span");
      ss.className = "ind-sub";
      ss.textContent = sub;
      cell.appendChild(ss);
    }
    panel.appendChild(cell);
  }
  panel.title = `指标基于 ${s.bars} 根日线，截至 ${s.date}`;
  return panel;
}

function fmtNum(v) {
  if (v == null) return "—";
  const n = Number(v);
  if (Math.abs(n) >= 100) return n.toFixed(1);
  if (Math.abs(n) >= 10) return n.toFixed(2);
  return n.toFixed(3);
}

function fmtPct(v, withSign = true) {
  if (v == null) return "—";
  return `${withSign && v > 0 ? "+" : ""}${Number(v).toFixed(2)}%`;
}

function pctClass(v) {
  return v == null ? "" : v > 0 ? "pos" : v < 0 ? "neg" : "";
}

// ---------------- Quant: strategy rules & backtest ----------------

let strategyItem = null;

function templateByKey(key) {
  return (state.templates || []).find((t) => t.key === key);
}

function openStrategy(item) {
  strategyItem = item;
  $("strategy-title").textContent = `策略规则与回测 · ${item.name || item.symbol}`;
  const sel = $("rule-template");
  sel.replaceChildren();
  for (const t of state.templates || []) {
    const opt = document.createElement("option");
    opt.value = t.key;
    opt.textContent = `【${t.category}】${t.name}`;
    sel.appendChild(opt);
  }
  resetRuleForm();
  renderStrategyRules();
  $("backtest-result").hidden = true;
  $("strategy-modal").showModal();
}

function resetRuleForm() {
  $("rule-id").value = "";
  $("strategy-form-title").textContent = "添加策略";
  $("rule-template").disabled = false;
  $("rule-cooldown").value = 240;
  $("rule-enabled").checked = true;
  $("btn-rule-reset").hidden = true;
  renderParamFields($("rule-template").value, {});
}

function renderParamFields(templateKey, values) {
  const t = templateByKey(templateKey);
  const wrap = $("rule-params");
  wrap.replaceChildren();
  $("rule-desc").textContent = t ? t.description : "";
  if (!t) return;
  for (const p of t.params) {
    const label = document.createElement("label");
    label.textContent = p.label;
    let input;
    if (p.options) {
      input = document.createElement("select");
      for (const o of p.options) {
        const opt = document.createElement("option");
        opt.value = o.value;
        opt.textContent = o.label;
        input.appendChild(opt);
      }
    } else {
      input = document.createElement("input");
      input.type = "number";
      input.step = p.integer ? "1" : "any";
      if (p.min != null) input.min = p.min;
      if (p.max != null) input.max = p.max;
    }
    input.dataset.param = p.key;
    const val = values[p.key] ?? p.default;
    input.value = val;
    // Smart grid: default base to the latest price for convenience.
    if (templateKey === "smart_grid" && p.key === "base" && !values.base && strategyItem?.last_price) {
      input.value = strategyItem.last_price;
    }
    label.appendChild(input);
    wrap.appendChild(label);
  }
}

function collectParams() {
  const params = {};
  $("rule-params").querySelectorAll("[data-param]").forEach((el) => {
    params[el.dataset.param] = el.tagName === "SELECT" ? el.value : el.value === "" ? null : Number(el.value);
  });
  return params;
}

function renderStrategyRules() {
  const list = $("strategy-rules");
  list.replaceChildren();
  const rules = (state.rules || []).filter((r) => strategyItem && r.item_id === strategyItem.id);
  if (!rules.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "尚未配置策略。选择下方模板、调整参数，可先「回测一下」再保存。";
    list.appendChild(p);
    return;
  }
  for (const r of rules) {
    const row = document.createElement("div");
    row.className = "rule-row";
    const main = document.createElement("div");
    main.className = "rule-main";
    const name = document.createElement("div");
    name.className = "rule-name";
    name.textContent = (r.enabled ? "" : "【已暂停】") + r.description;
    const meta = document.createElement("div");
    meta.className = "rule-meta";
    meta.textContent = `冷却 ${r.cooldown_minutes} 分钟 · ` +
      (r.last_signal ? `最近信号：${r.last_signal}（${fmtTime(r.last_signal_at)}）` : "暂无信号");
    main.append(name, meta);

    const btns = document.createElement("div");
    btns.className = "rule-btns";
    const mk = (text, cls, fn) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = `btn sm ${cls}`;
      b.textContent = text;
      b.addEventListener("click", fn);
      return b;
    };
    btns.append(
      mk("编辑", "", () => editRule(r)),
      mk(r.enabled ? "暂停" : "启用", "", () => toggleRule(r)),
      mk("删除", "danger", () => deleteRule(r)),
    );
    row.append(main, btns);
    list.appendChild(row);
  }
}

function editRule(r) {
  $("rule-id").value = r.id;
  $("strategy-form-title").textContent = `编辑策略 #${r.id}`;
  $("rule-template").value = r.template;
  $("rule-template").disabled = true;
  $("rule-cooldown").value = r.cooldown_minutes;
  $("rule-enabled").checked = !!r.enabled;
  $("btn-rule-reset").hidden = false;
  renderParamFields(r.template, r.params || {});
}

async function reloadRules() {
  const data = await api("/api/state");
  state = data;
  renderAll();
  if (strategyItem) {
    strategyItem = state.items.find((i) => i.id === strategyItem.id) || strategyItem;
    renderStrategyRules();
  }
}

async function toggleRule(r) {
  try {
    await api(`/api/rules/${r.id}`, { method: "PUT", body: JSON.stringify({ enabled: !r.enabled }) });
    await reloadRules();
  } catch (err) { toast(err.message, true); }
}

async function deleteRule(r) {
  if (!confirm(`删除策略「${r.template_name}」？`)) return;
  try {
    await api(`/api/rules/${r.id}`, { method: "DELETE" });
    toast("策略已删除");
    if ($("rule-id").value === String(r.id)) resetRuleForm();
    await reloadRules();
  } catch (err) { toast(err.message, true); }
}

$("rule-template").addEventListener("change", () => renderParamFields($("rule-template").value, {}));
$("btn-rule-reset").addEventListener("click", resetRuleForm);
$("btn-close-strategy").addEventListener("click", () => $("strategy-modal").close());

$("strategy-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!strategyItem) return;
  const submitBtn = e.submitter || $("strategy-form").querySelector('button[type="submit"]');
  if (submitBtn) submitBtn.disabled = true;
  const id = $("rule-id").value;
  const payload = {
    template: $("rule-template").value,
    params: collectParams(),
    cooldown_minutes: Number($("rule-cooldown").value || 240),
    enabled: $("rule-enabled").checked,
  };
  try {
    if (id) {
      await api(`/api/rules/${id}`, { method: "PUT", body: JSON.stringify(payload) });
      toast("策略已更新");
    } else {
      await api(`/api/items/${strategyItem.id}/rules`, { method: "POST", body: JSON.stringify(payload) });
      toast("策略已添加，下一轮轮询开始监控");
    }
    resetRuleForm();
    await reloadRules();
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
});

$("btn-backtest").addEventListener("click", async () => {
  if (!strategyItem) return;
  const btn = $("btn-backtest");
  btn.disabled = true;
  btn.textContent = "回测中…";
  try {
    const res = await api("/api/backtest", {
      method: "POST",
      body: JSON.stringify({
        item_id: strategyItem.id,
        template: $("rule-template").value,
        params: collectParams(),
        fee_pct: Number($("rule-fee").value || 0),
      }),
    });
    renderBacktest(res);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "回测一下";
  }
});

function statBox(k, v, sub, cls = "") {
  const box = document.createElement("div");
  box.className = "bt-stat";
  const kk = document.createElement("div");
  kk.className = "k";
  kk.textContent = k;
  const vv = document.createElement("div");
  vv.className = `v ${cls}`;
  vv.textContent = v;
  box.append(kk, vv);
  if (sub) {
    const ss = document.createElement("div");
    ss.className = "s";
    ss.textContent = sub;
    box.appendChild(ss);
  }
  return box;
}

function makeTable(headers, rows) {
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  const table = document.createElement("table");
  table.className = "bt";
  const thead = document.createElement("thead");
  const htr = document.createElement("tr");
  for (const h of headers) {
    const th = document.createElement("th");
    th.textContent = h;
    htr.appendChild(th);
  }
  thead.appendChild(htr);
  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    for (const cell of row) {
      const td = document.createElement("td");
      if (cell && typeof cell === "object") {
        td.textContent = cell.text;
        if (cell.cls) td.className = cell.cls;
      } else {
        td.textContent = cell == null ? "—" : String(cell);
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.append(thead, tbody);
  wrap.appendChild(table);
  return wrap;
}

function renderBacktest(res) {
  const box = $("backtest-result");
  box.replaceChildren();
  box.hidden = false;

  const head = document.createElement("div");
  head.className = "sub-head";
  head.textContent = `回测：${res.template_name} · ${res.start} → ${res.end}（${res.bars} 根日线）`;
  box.appendChild(head);

  if (res.pair) {
    const p = res.pair;
    const sum = document.createElement("div");
    sum.className = "bt-summary";
    sum.append(
      statBox("策略总收益", fmtPct(p.total_return), `年化 ${fmtPct(p.cagr)}`, pctClass(p.total_return)),
      statBox("持有不动", fmtPct(p.buy_hold.total_return), `年化 ${fmtPct(p.buy_hold.cagr)}`, pctClass(p.buy_hold.total_return)),
      statBox("最大回撤", fmtPct(p.max_drawdown, false), `持有 ${fmtPct(p.buy_hold.max_drawdown, false)}`),
      statBox("交易胜率", p.win_rate != null ? `${p.win_rate}%` : "—", `${p.closed_trades} 笔平仓 · 持仓 ${p.exposure}% 时间`),
    );
    box.appendChild(sum);
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = `买卖对回测：买入信号收盘进场、卖出信号收盘离场，仅做多，单边手续费 ${p.fee_pct}%，不含滑点。`;
    box.appendChild(note);
    if (p.recent_trades.length) {
      box.appendChild(makeTable(
        ["进场日", "进场价", "离场日", "离场价", "收益"],
        p.recent_trades.map((t) => [
          t.entry_date, fmtNum(t.entry), t.open ? `${t.exit_date}（持仓中）` : t.exit_date,
          fmtNum(t.exit), { text: fmtPct(t.ret), cls: pctClass(t.ret) },
        ]),
      ));
    }
  }

  const hs = res.horizons;
  const statRows = [];
  for (const s of res.signals) {
    for (const h of hs) {
      const st = s.stats[String(h)];
      const base = res.baseline[String(h)];
      statRows.push([
        `${s.label}（${s.count} 次）`,
        `${h} 日后`,
        { text: fmtPct(st.avg), cls: pctClass(st.avg) },
        { text: fmtPct(st.median), cls: pctClass(st.median) },
        st.win_rate != null ? `${st.win_rate}%` : "—",
        { text: fmtPct(base.avg), cls: pctClass(base.avg) },
      ]);
    }
  }
  const sh = document.createElement("div");
  sh.className = "sub-head";
  sh.textContent = "信号后表现（与任意一天买入的基准对比）";
  box.append(sh, makeTable(["信号", "周期", "平均收益", "中位数", "胜率*", "基准平均"], statRows));
  const fn = document.createElement("p");
  fn.className = "muted";
  fn.textContent = "*胜率：买入类信号=之后上涨的比例；卖出类信号=之后下跌的比例；提示类信号=之后上涨的比例。";
  box.appendChild(fn);

  const recent = [];
  for (const s of res.signals) {
    for (const o of s.recent.slice(0, 8)) {
      recent.push([
        o.date, s.label, fmtNum(o.close),
        ...hs.map((h) => ({ text: fmtPct(o.fwd[String(h)]), cls: pctClass(o.fwd[String(h)]) })),
        { text: fmtPct(o.adverse_20), cls: pctClass(o.adverse_20) },
      ]);
    }
  }
  recent.sort((a, b) => (a[0] < b[0] ? 1 : -1));
  if (recent.length) {
    const rh = document.createElement("div");
    rh.className = "sub-head";
    rh.textContent = "最近信号明细";
    box.append(rh, makeTable(["日期", "信号", "收盘", ...hs.map((h) => `${h}日`), "20日最不利"], recent.slice(0, 15)));
  } else {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "该参数在历史区间内没有产生任何信号，可尝试放宽阈值。";
    box.appendChild(p);
  }
  box.scrollIntoView({ behavior: "smooth", block: "start" });
}

(async function init() {
  try {
    const auth = await api("/api/auth/status");
    if (auth.auth_required && !auth.authenticated) {
      showLogin();
    } else {
      await loadState();
    }
  } catch {
    showLogin();
  }
})();
