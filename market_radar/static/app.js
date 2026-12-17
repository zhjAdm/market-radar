const $ = (id) => document.getElementById(id);

let state = { items: [], holdings: [], holdings_summary: {}, portfolio_ai_diagnosis: null, settings: {}, history: [], markets: {}, presets: [], current_user: null, users: [] };
let discoverState = { scanned_at: 0, categories: {}, universe_size: 0, items: [] };
let fundRotState = { scanned_at: 0, universe_size: 0, defensive_mode: false, advice: "", items: [] };
let discoverCategory = "all";
let discoverOnlyNew = true;
let watchlistSort = "default";
let holdingsAssetFilter = "all"; // "all" | "stock" | "fund"
let watchlistAssetFilter = "all"; // "all" | "stock" | "fund"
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

function renderRecBox(rec, advice = null) {
  if ((!rec || rec.score == null) && !advice) return null;
  const box = document.createElement("div");
  const tone = (advice && advice.tone) || (rec && rec.tone) || "neutral";
  box.className = `rec-box ${tone}`;
  const head = document.createElement("div");
  head.className = "rec-head";
  const scoreEl = document.createElement("span");
  scoreEl.className = "rec-score";
  if (advice && advice.label) {
    const scorePart = rec && rec.score != null ? ` · 综合 ${rec.score}分` : "";
    scoreEl.textContent = `${advice.label}${scorePart}`;
  } else {
    scoreEl.textContent = `综合评估 ${rec.score}分 · ${rec.level}`;
  }
  head.appendChild(scoreEl);
  box.appendChild(head);

  if (advice && advice.reason) {
    const advSum = document.createElement("div");
    advSum.className = "rec-summary";
    advSum.textContent = advice.reason;
    box.appendChild(advSum);
  } else if (rec && rec.summary) {
    const sum = document.createElement("div");
    sum.className = "rec-summary";
    sum.textContent = rec.summary;
    box.appendChild(sum);
  }
  if (rec && rec.reasons && rec.reasons.length) {
    const row = document.createElement("div");
    row.className = "rec-reasons";
    for (const r of rec.reasons) {
      const tag = document.createElement("span");
      tag.className = "rec-reason";
      tag.textContent = r;
      row.appendChild(tag);
    }
    box.appendChild(row);
  }
  return box;
}

function renderWatchlistBar() {
  const bar = $("watchlist-bar");
  const summary = $("watchlist-summary");
  if (!state.items.length) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  let good = 0, hold = 0, high = 0;
  for (const it of state.items) {
    const s = it.recommendation?.score;
    if (s == null) continue;
    if (s >= 62) good++;
    else if (s <= 38) high++;
    else hold++;
  }
  summary.replaceChildren();
  const pills = [
    { text: `偏低/重点关注 ${good}`, cls: "rec-pill good" },
    { text: `中性观望 ${hold}`, cls: "rec-pill" },
    { text: `偏高/高位警惕 ${high}`, cls: high > 0 ? "rec-pill warn" : "rec-pill" },
  ];
  for (const p of pills) {
    const el = document.createElement("span");
    el.className = p.cls;
    el.textContent = p.text;
    summary.appendChild(el);
  }
}

function sortedItems() {
  const arr = [...state.items];
  if (watchlistSort === "score_desc") {
    arr.sort((a, b) => (b.recommendation?.score ?? -1) - (a.recommendation?.score ?? -1));
  } else if (watchlistSort === "score_asc") {
    arr.sort((a, b) => (a.recommendation?.score ?? 999) - (b.recommendation?.score ?? 999));
  }
  return arr;
}

function renderItems() {
  renderWatchlistBar();
  const list = $("items-list");
  list.replaceChildren();
  const allItems = sortedItems();
  const stockItems = allItems.filter((it) => it.market !== "fund");
  const fundItems = allItems.filter((it) => it.market === "fund");

  const filterBar = $("watchlist-filter-bar");
  if (filterBar) {
    filterBar.replaceChildren();
    const opts = [
      ["all", `全部 (${allItems.length})`],
      ["stock", `📈 股票/ETF (${stockItems.length})`],
      ["fund", `🏦 场外基金 (${fundItems.length})`],
    ];
    for (const [key, label] of opts) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = watchlistAssetFilter === key ? "chip active" : "chip";
      btn.textContent = label;
      btn.addEventListener("click", () => {
        watchlistAssetFilter = key;
        renderItems();
      });
      filterBar.appendChild(btn);
    }
  }

  if (!allItems.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = "还没有自选标的，可以点上方常用标的快速添加，或点「+ 自定义标的」。";
    list.appendChild(empty);
    return;
  }

  const groups = [];
  if (watchlistAssetFilter !== "fund" && stockItems.length) {
    groups.push({ key: "stock", title: "📈 股票与场内 ETF", items: stockItems });
  }
  if (watchlistAssetFilter !== "stock" && fundItems.length) {
    groups.push({ key: "fund", title: "🏦 场外公募基金", items: fundItems });
  }
  if (!groups.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = watchlistAssetFilter === "fund" ? "当前没有场外基金自选标的。" : "当前没有股票 / 场内 ETF 自选标的。";
    list.appendChild(empty);
    return;
  }

  for (const g of groups) {
    const sec = document.createElement("div");
    sec.className = "asset-group";
    const head = document.createElement("div");
    head.className = g.key === "fund" ? "asset-group-head fund" : "asset-group-head";
    const title = document.createElement("div");
    title.className = "asset-group-title";
    title.textContent = `${g.title}（${g.items.length}只）`;
    head.appendChild(title);
    const grid = document.createElement("div");
    grid.className = "grid";
    for (const item of g.items) {
      grid.appendChild(_buildWatchlistCard(item));
    }
    sec.append(head, grid);
    list.appendChild(sec);
  }
}

function _buildWatchlistCard(item) {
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

    const recBox = renderRecBox(item.recommendation, item.action_advice);
    if (recBox) card.appendChild(recBox);

    const tStrip = renderIntradayTStrip(item.intraday_t);
    if (tStrip) card.appendChild(tStrip);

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
    const buyBtn = document.createElement("button");
    buyBtn.type = "button";
    buyBtn.className = "btn sm";
    buyBtn.textContent = "买入进持仓";
    buyBtn.addEventListener("click", () => {
      openHoldingModal({
        symbol: item.symbol,
        market: item.market,
        name: item.name || item.symbol,
        avg_cost: item.last_price ?? "",
      }, true);
    });

    const btns = document.createElement("div");
    btns.className = "item-actions";
    btns.append(buyBtn, editBtn, stratBtn);
    foot.append(ts, btns);
    card.appendChild(foot);

    return card;
}

function renderSettings() {
  const s = state.settings || {};
  const isAdmin = state.current_user?.role === "admin";
  $("set-bark-url").value = s.bark_url || "";
  $("set-bark-sound").value = s.bark_sound || "minuet";
  $("set-poll-interval").value = s.poll_interval_seconds || 60;
  $("set-digest-times").value = (s.digest_times || []).join(",");
  $("set-digest-enabled").checked = !!s.digest_enabled;
  $("set-respect-hours").checked = s.respect_market_hours !== false;
  $("set-respect-holidays").checked = s.respect_holidays !== false;
  $("set-skip-digest-holidays").checked = s.skip_digest_on_holidays !== false;
  if ($("set-push-action-advice")) $("set-push-action-advice").checked = !!s.push_action_advice;

  const ch = s.custom_holidays || {};
  $("set-holidays-all").value = (ch.all || []).join("\n");
  $("set-holidays-cn").value = (ch.cn || []).join("\n");
  $("set-holidays-hk").value = (ch.hk || []).join("\n");
  $("set-holidays-us").value = (ch.us || []).join("\n");

  $("sys-settings-hint").hidden = isAdmin;
  for (const id of [
    "set-poll-interval",
    "set-respect-hours",
    "set-respect-holidays",
    "set-holidays-all",
    "set-holidays-cn",
    "set-holidays-hk",
    "set-holidays-us",
  ]) {
    $(id).disabled = !isAdmin;
  }
  $("btn-sync-holidays").hidden = !isAdmin;

  const syncEl = $("holiday-sync-status");
  const meta = state.holiday_sync || {};
  const parts = [];
  for (const [m, label] of [["cn", "A股"], ["hk", "港股"]]) {
    const info = meta[m];
    if (!info) continue;
    if (info.synced_at) {
      parts.push(`${label}已缓存 ${info.count} 天（${fmtTime(info.synced_at)}）`);
    } else if (info.error) {
      parts.push(`${label}同步失败（使用内置兜底）`);
    }
  }
  syncEl.textContent = parts.length
    ? `每周自动同步 · ${parts.join(" · ")}`
    : "美股/黄金/外汇按规则自动计算；A股/港股支持每周自动在线同步（当前使用内置日历）。";

  const statusWrap = $("market-status-pills");
  statusWrap.replaceChildren();
  const statusMap = state.market_status || {};
  for (const [m, label] of Object.entries(state.markets || {})) {
    const info = statusMap[m];
    if (!info) continue;
    const pill = document.createElement("span");
    pill.className = "rec-pill " + (info.open ? "good" : info.holiday ? "warn" : "");
    pill.textContent = `${label.split(" / ")[0]}：${info.reason}`;
    statusWrap.appendChild(pill);
  }

  const upWrap = $("upcoming-holidays");
  upWrap.replaceChildren();
  const upcoming = state.upcoming_holidays || [];
  if (!upcoming.length) {
    const empty = document.createElement("span");
    empty.className = "muted";
    empty.textContent = "未来 90 天内暂无工作日休市安排。";
    upWrap.appendChild(empty);
  } else {
    for (const h of upcoming) {
      const tag = document.createElement("span");
      tag.className = "rule-tag";
      const mLabel = (state.markets[h.market] || h.market).split(" / ")[0];
      tag.textContent = `${h.date} · ${mLabel} · ${h.name}`;
      upWrap.appendChild(tag);
    }
  }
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

function renderDiscover() {
  const status = $("discover-status");
  const catsWrap = $("discover-cats");
  const list = $("discover-list");

  const cats = discoverState.categories || {};
  catsWrap.replaceChildren();
  const entries = [["all", "全部"], ...Object.entries(cats)];
  for (const [key, label] of entries) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chip" + (discoverCategory === key ? " active" : "");
    btn.textContent = label;
    btn.addEventListener("click", () => {
      discoverCategory = key;
      renderDiscover();
    });
    catsWrap.appendChild(btn);
  }

  if (!discoverState.items || !discoverState.items.length) {
    status.textContent = `内置 ${discoverState.universe_size || 22} 只主流宽基/红利/行业/跨境/黄金 ETF，点击右侧「扫描全市场机会」开始实时打分（仅供参考）`;
    list.replaceChildren();
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = "尚未扫描机会榜单。点击上方「扫描全市场机会」，系统将自动拉取各标的近5年价格分位与技术指标并按性价比排序。";
    list.appendChild(empty);
    return;
  }

  status.textContent = `共扫描 ${discoverState.items.length} 只标的 · 更新于 ${fmtTime(discoverState.scanned_at)} · 按综合推荐分从高到低排序（仅供参考）`;
  list.replaceChildren();

  const holdingKeys = new Set(
    (state.holdings || [])
      .filter((h) => Number(h.shares || 0) > 0)
      .map((h) => `${String(h.symbol).toUpperCase()}|${h.market}`)
  );
  const watchKeys = new Set(
    (state.items || []).map((i) => `${String(i.symbol).toUpperCase()}|${i.market}`)
  );

  let filtered = discoverCategory === "all"
    ? discoverState.items
    : discoverState.items.filter((x) => x.category === discoverCategory);

  if (discoverOnlyNew) {
    filtered = filtered.filter((x) => {
      const k = `${String(x.symbol).toUpperCase()}|${x.market}`;
      return !holdingKeys.has(k) && !watchKeys.has(k) && !x.in_watchlist;
    });
  }

  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = discoverOnlyNew
      ? "当前分类下的机会标的均已持仓或已在自选中，取消勾选「仅看未关注的新机会」可查看全部。"
      : "该分类下暂无标的。";
    list.appendChild(empty);
    return;
  }

  filtered.forEach((it, idx) => {
    const itemKey = `${String(it.symbol).toUpperCase()}|${it.market}`;
    const inHolding = holdingKeys.has(itemKey);
    const inWatch = watchKeys.has(itemKey) || !!it.in_watchlist;
    const card = document.createElement("article");
    card.className = "item-card";

    const top = document.createElement("div");
    top.className = "item-top";
    const left = document.createElement("div");
    const title = document.createElement("div");
    title.className = "item-title";
    const rank = document.createElement("span");
    rank.className = "rank-tag" + (idx < 3 ? " top" : "");
    rank.textContent = `#${idx + 1}`;
    title.append(rank, document.createTextNode(it.name || it.symbol));
    const sub = document.createElement("div");
    sub.className = "item-sub";
    sub.textContent = `${it.symbol} · ${it.category_name || it.category} · ${state.markets[it.market] || it.market}`;
    left.append(title, sub);
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = inHolding ? "已持仓" : inWatch ? "已自选" : "新机会";
    top.append(left, badge);
    card.appendChild(top);

    const priceRow = document.createElement("div");
    priceRow.className = "price-row";
    const price = document.createElement("span");
    price.className = "price";
    price.textContent = it.price != null ? String(it.price) : "—";
    const chg = document.createElement("span");
    const pct = it.change_pct;
    chg.className = "chg " + (pct > 0 ? "up" : pct < 0 ? "down" : "");
    chg.textContent = pct != null ? `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%` : "";
    priceRow.append(price, chg);
    card.appendChild(priceRow);

    if (it.percentile != null) {
      const pInfo = document.createElement("div");
      pInfo.className = "item-sub";
      pInfo.textContent = `近5年价格分位 ${it.percentile.toFixed(1)}%`;
      const meter = document.createElement("div");
      meter.className = "meter";
      const fill = document.createElement("div");
      fill.className = "meter-fill" + (it.percentile <= 20 ? " low" : it.percentile >= 80 ? " high" : "");
      fill.style.width = `${Math.max(3, Math.min(100, it.percentile))}%`;
      meter.appendChild(fill);
      card.append(pInfo, meter);
    }

    const recBox = renderRecBox(it.recommendation);
    if (recBox) card.appendChild(recBox);

    if (it.error) {
      const err = document.createElement("div");
      err.className = "item-err";
      err.textContent = `抓取失败：${it.error}`;
      card.appendChild(err);
    }

    const foot = document.createElement("div");
    foot.className = "item-foot";
    const indMeta = document.createElement("span");
    indMeta.className = "item-sub";
    const ind = it.indicators || {};
    const bits = [];
    if (ind.trend) bits.push(`趋势:${ind.trend}`);
    if (ind.rsi14 != null) bits.push(`RSI:${ind.rsi14}`);
    if (ind.boll_pct_b != null) bits.push(`%B:${ind.boll_pct_b}%`);
    indMeta.textContent = bits.join(" · ") || "—";

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = it.in_watchlist ? "btn sm" : "btn sm primary";
    addBtn.textContent = it.in_watchlist ? "已在自选" : "+ 加入自选";
    addBtn.disabled = !!it.in_watchlist;
    addBtn.addEventListener("click", async () => {
      addBtn.disabled = true;
      try {
        await api("/api/items", {
          method: "POST",
          body: JSON.stringify({
            symbol: it.symbol,
            market: it.market,
            name: it.name,
            val_low_pct: it.val_low_pct ?? 20,
            val_high_pct: it.val_high_pct ?? 80,
            enabled: true,
          }),
        });
        it.in_watchlist = true;
        toast(`已将 ${it.name} 加入自选`);
        await loadState();
        renderDiscover();
      } catch (err) {
        addBtn.disabled = false;
        toast(err.message, true);
      }
    });
    const buyRecBtn = document.createElement("button");
    buyRecBtn.type = "button";
    buyRecBtn.className = "btn sm";
    buyRecBtn.textContent = "记录买入";
    buyRecBtn.addEventListener("click", () => {
      openHoldingModal({
        symbol: it.symbol,
        market: it.market,
        name: it.name,
        avg_cost: it.price ?? "",
      }, true);
    });

    const discBtns = document.createElement("div");
    discBtns.className = "item-actions";
    discBtns.append(buyRecBtn, addBtn);
    foot.append(indMeta, discBtns);
    card.appendChild(foot);
    list.appendChild(card);
  });
}

async function loadFundRotation(forceScan = false) {
  const btn = $("btn-scan-fund-rot");
  if (forceScan) {
    btn.disabled = true;
    btn.textContent = "扫描中…";
  }
  try {
    fundRotState = await api(forceScan ? "/api/fund-rotation/scan" : "/api/fund-rotation", {
      method: forceScan ? "POST" : "GET",
    });
    renderFundRotation();
    if (forceScan) toast(`基金轮动扫描完成，共评估 ${fundRotState.items.length} 只基金`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (forceScan) {
      btn.disabled = false;
      btn.textContent = "扫描基金轮动";
    }
  }
}

function renderFundRotation() {
  const status = $("fund-rot-status");
  const adviceBox = $("fund-rot-advice");
  const list = $("fund-rot-list");
  list.replaceChildren();

  if (!fundRotState.items || !fundRotState.items.length) {
    status.textContent = `内置 ${fundRotState.universe_size || 8} 只低相关性主流场外基金（宽基/红利/成长/港美/黄金/短债），点击右侧「扫描基金轮动」生成轮动与定投倍率建议`;
    adviceBox.hidden = true;
    return;
  }

  status.textContent = `更新于 ${fmtTime(fundRotState.scanned_at)} · 每 1–2 周调仓一次，避开 7 天 1.5% 短期赎回费（仅供参考）`;
  adviceBox.hidden = false;
  adviceBox.className = "rec-box " + (fundRotState.defensive_mode ? "warn" : "good");
  adviceBox.textContent = fundRotState.advice || "";

  fundRotState.items.forEach((it, idx) => {
    const card = document.createElement("article");
    card.className = "item-card";

    const top = document.createElement("div");
    top.className = "item-top";
    const left = document.createElement("div");
    const title = document.createElement("div");
    title.className = "item-title";
    const rank = document.createElement("span");
    const isPick = it.signal === "hold" || it.signal === "defensive";
    rank.className = "rank-tag" + (isPick ? " top" : "");
    rank.textContent = `#${idx + 1}`;
    title.append(rank, document.createTextNode(it.name || it.symbol));
    const sub = document.createElement("div");
    sub.className = "item-sub";
    sub.textContent = `${it.symbol} · ${it.role || "场外基金"}`;
    left.append(title, sub);
    const badge = document.createElement("span");
    badge.className = "rec-pill " + (isPick ? (it.signal === "defensive" ? "warn" : "good") : "");
    badge.textContent = it.signal_label || "观望";
    top.append(left, badge);
    card.appendChild(top);

    const priceRow = document.createElement("div");
    priceRow.className = "price-row";
    const price = document.createElement("span");
    price.className = "price";
    price.textContent = it.price != null ? String(it.price) : "—";
    const chg = document.createElement("span");
    const pct = it.change_pct;
    chg.className = "chg " + (pct > 0 ? "up" : pct < 0 ? "down" : "");
    chg.textContent = pct != null ? `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%` : "";
    priceRow.append(price, chg);
    card.appendChild(priceRow);

    const tags = document.createElement("div");
    tags.className = "rules";
    const itemsMeta = [
      it.ret_20d != null ? `20日 ${it.ret_20d >= 0 ? "+" : ""}${it.ret_20d}%` : null,
      it.ret_60d != null ? `60日 ${it.ret_60d >= 0 ? "+" : ""}${it.ret_60d}%` : null,
      it.momentum_score != null ? `动量分 ${it.momentum_score}` : null,
      it.dca_label ? `定投 ${it.dca_label}` : null,
      it.percentile != null ? `5年分位 ${it.percentile}%` : null,
    ].filter(Boolean);
    for (const txt of itemsMeta) {
      const span = document.createElement("span");
      span.className = "rule-tag";
      span.textContent = txt;
      tags.appendChild(span);
    }
    if (tags.children.length) card.appendChild(tags);

    if (it.error) {
      const err = document.createElement("div");
      err.className = "item-err";
      err.textContent = `抓取失败：${it.error}`;
      card.appendChild(err);
    }

    const foot = document.createElement("div");
    foot.className = "item-foot";
    const note = document.createElement("span");
    note.className = "item-sub";
    note.textContent = it.above_ma20 === true ? "站上 MA20" : it.above_ma20 === false ? "低于 MA20" : "";
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = it.in_watchlist ? "btn sm" : "btn sm primary";
    addBtn.textContent = it.in_watchlist ? "再次添加" : "+ 加入自选";
    addBtn.addEventListener("click", () => {
      openModal({
        symbol: it.symbol,
        market: "fund",
        name: it.name,
        val_low_pct: 20,
        val_high_pct: 80,
      }, true);
    });
    const buyRotBtn = document.createElement("button");
    buyRotBtn.type = "button";
    buyRotBtn.className = "btn sm";
    buyRotBtn.textContent = "记录买入";
    buyRotBtn.addEventListener("click", () => {
      openHoldingModal({
        symbol: it.symbol,
        market: "fund",
        name: it.name,
        avg_cost: it.price ?? "",
      }, true);
    });
    const rotBtns = document.createElement("div");
    rotBtns.className = "item-actions";
    rotBtns.append(buyRotBtn, addBtn);
    foot.append(note, rotBtns);
    card.appendChild(foot);
    list.appendChild(card);
  });
}

async function loadDiscover(forceScan = false) {
  const btn = $("btn-scan-rec");
  if (forceScan) {
    btn.disabled = true;
    btn.textContent = "扫描中…";
  }
  try {
    discoverState = await api(forceScan ? "/api/recommendations/scan" : "/api/recommendations", {
      method: forceScan ? "POST" : "GET",
    });
    renderDiscover();
    if (forceScan) toast(`扫描完成，共评估 ${discoverState.items.length} 只标的`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (forceScan) {
      btn.disabled = false;
      btn.textContent = "扫描全市场机会";
    }
  }
}

function renderUsers() {
  const isAdmin = state.current_user?.role === "admin";
  const tabBtn = $("tab-btn-users");
  tabBtn.hidden = !isAdmin;
  if (!isAdmin) {
    if (!$("tab-users").hidden) {
      document.querySelector('.tab[data-tab="watchlist"]')?.click();
    }
    return;
  }
  const users = state.users || [];
  $("users-count").textContent = `共 ${users.length} 个账号`;
  const list = $("users-list");
  list.replaceChildren();
  for (const u of users) {
    const row = document.createElement("div");
    row.className = "rule-row";
    const main = document.createElement("div");
    main.className = "rule-main";
    const name = document.createElement("div");
    name.className = "rule-name";
    const isSelf = u.id === state.current_user?.id;
    name.textContent = `${u.username}${isSelf ? "（当前）" : ""} · ${u.role === "admin" ? "管理员" : "普通用户"} · ${u.enabled ? "已启用" : "已禁用"}`;
    const meta = document.createElement("div");
    meta.className = "rule-meta";
    meta.textContent = `自选 ${u.item_count ?? 0} 个 · ${u.has_bark ? "已配置 Bark" : "未配置 Bark"} · 创建于 ${fmtTime(u.created_at)}`;
    main.append(name, meta);

    const btns = document.createElement("div");
    btns.className = "rule-btns";

    const resetBtn = document.createElement("button");
    resetBtn.type = "button";
    resetBtn.className = "btn sm";
    resetBtn.textContent = "重置密码";
    resetBtn.addEventListener("click", async () => {
      const pwd = window.prompt(`为用户「${u.username}」设置新密码（至少 6 位）：`);
      if (!pwd) return;
      try {
        await api(`/api/users/${u.id}`, { method: "PUT", body: JSON.stringify({ password: pwd }) });
        toast(`已重置 ${u.username} 的密码`);
      } catch (err) {
        toast(err.message, true);
      }
    });
    btns.appendChild(resetBtn);

    if (!isSelf) {
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "btn sm";
      toggleBtn.textContent = u.enabled ? "禁用" : "启用";
      toggleBtn.addEventListener("click", async () => {
        try {
          await api(`/api/users/${u.id}`, { method: "PUT", body: JSON.stringify({ enabled: !u.enabled }) });
          toast(u.enabled ? `已禁用 ${u.username}` : `已启用 ${u.username}`);
          await loadState();
        } catch (err) {
          toast(err.message, true);
        }
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn sm danger";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async () => {
        if (!window.confirm(`确定删除用户「${u.username}」及其所有自选、策略与推送记录？`)) return;
        try {
          await api(`/api/users/${u.id}`, { method: "DELETE" });
          toast(`已删除用户 ${u.username}`);
          await loadState();
        } catch (err) {
          toast(err.message, true);
        }
      });
      btns.append(toggleBtn, delBtn);
    }

    row.append(main, btns);
    list.appendChild(row);
  }
}

function renderAll() {
  const u = state.current_user;
  const userTag = u ? `${u.username}${u.role === "admin" ? " (管理员)" : ""} · ` : "";
  const activeHoldings = (state.holdings || []).filter((h) => Number(h.shares || 0) > 0).length;
  $("status-line").textContent = `${userTag}v${state.version || ""} · 持仓 ${activeHoldings} 只 · 自选 ${state.items.length} 只 · 最近刷新：${fmtTime(state.last_run_at)}`;
  $("btn-logout").hidden = !state.auth_required;
  renderHoldings();
  renderPresets();
  renderItems();
  renderSettings();
  renderHistory();
  renderUsers();
  renderLiveBoard();
}

async function loadState() {
  state = await api("/api/state");
  showApp();
  renderAll();
  if (!$("tab-tracking").hidden) await loadTracking();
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

function closeMobileSidebar() {
  $("app-sidebar")?.classList.remove("open");
  if ($("sidebar-backdrop")) $("sidebar-backdrop").hidden = true;
}

$("btn-mobile-menu")?.addEventListener("click", () => {
  $("app-sidebar")?.classList.add("open");
  if ($("sidebar-backdrop")) $("sidebar-backdrop").hidden = false;
});
$("btn-close-sidebar")?.addEventListener("click", closeMobileSidebar);
$("sidebar-backdrop")?.addEventListener("click", closeMobileSidebar);

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.tab;
    if ($("page-title") && btn.dataset.title) {
      $("page-title").textContent = btn.dataset.title;
    }
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.hidden = p.id !== `tab-${target}`;
    });
    closeMobileSidebar();
    if (target === "tracking") {
      loadTracking();
    } else if (target === "discover") {
      loadFundRotation(false);
      loadDiscover(false);
    } else if (target === "quant") {
      loadQuantLab();
    } else if (target === "brain") {
      loadBrainOverview();
    }
  });
});

$("watchlist-sort").addEventListener("change", (e) => {
  watchlistSort = e.target.value;
  renderItems();
});

$("btn-scan-fund-rot").addEventListener("click", () => loadFundRotation(true));

$("btn-push-fund-rot").addEventListener("click", async () => {
  const btn = $("btn-push-fund-rot");
  btn.disabled = true;
  btn.textContent = "推送中…";
  try {
    await api("/api/fund-rotation/push", { method: "POST" });
    toast("基金轮动建议已推送到 Bark");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "推送到 Bark";
  }
});

$("btn-scan-rec").addEventListener("click", () => loadDiscover(true));

$("btn-push-rec").addEventListener("click", async () => {
  const btn = $("btn-push-rec");
  btn.disabled = true;
  btn.textContent = "推送中…";
  try {
    await api("/api/recommendations/push", { method: "POST", body: JSON.stringify({ top_n: 5 }) });
    toast("今日机会 Top 5 已推送到 Bark");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "推送 Top 5 到 Bark";
  }
});

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/login", {
      method: "POST",
      body: JSON.stringify({
        username: $("login-username").value.trim() || "admin",
        password: $("login-password").value,
      }),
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

$("btn-password").addEventListener("click", () => {
  $("pwd-old").value = "";
  $("pwd-new").value = "";
  $("pwd-confirm").value = "";
  $("password-modal").showModal();
});
$("btn-close-password").addEventListener("click", () => $("password-modal").close());

$("password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const newPwd = $("pwd-new").value;
  if (newPwd !== $("pwd-confirm").value) {
    toast("两次输入的新密码不一致", true);
    return;
  }
  try {
    await api("/api/me/password", {
      method: "POST",
      body: JSON.stringify({
        old_password: $("pwd-old").value,
        new_password: newPwd,
      }),
    });
    $("password-modal").close();
    toast("登录密码已更新");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

$("user-create-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const created = await api("/api/users", {
      method: "POST",
      body: JSON.stringify({
        username: $("new-user-name").value.trim(),
        password: $("new-user-pass").value,
        role: $("new-user-role").value,
      }),
    });
    $("new-user-name").value = "";
    $("new-user-pass").value = "";
    $("new-user-role").value = "user";
    toast(`已创建用户 ${created.username}`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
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

function parseHolidayLines(text) {
  return String(text || "")
    .split(/[,，\n;；]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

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
        respect_holidays: $("set-respect-holidays").checked,
        skip_digest_on_holidays: $("set-skip-digest-holidays").checked,
    push_action_advice: $("set-push-action-advice") ? $("set-push-action-advice").checked : false,
        custom_holidays: {
          all: parseHolidayLines($("set-holidays-all").value),
          cn: parseHolidayLines($("set-holidays-cn").value),
          hk: parseHolidayLines($("set-holidays-hk").value),
          us: parseHolidayLines($("set-holidays-us").value),
        },
      }),
    });
    await loadState();
    toast("推送与节假日设置已保存");
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-sync-holidays").addEventListener("click", async () => {
  const btn = $("btn-sync-holidays");
  btn.disabled = true;
  btn.textContent = "同步中…";
  try {
    const res = await api("/api/holidays/sync", { method: "POST" });
    state.market_status = res.market_status;
    state.upcoming_holidays = res.upcoming_holidays;
    state.holiday_sync = res.holiday_sync;
    renderSettings();
    const r = res.results || {};
    const okParts = [];
    if (r.cn?.ok) okParts.push(`A股 ${r.cn.synced_count} 天`);
    if (r.hk?.ok) okParts.push(`港股 ${r.hk.synced_count} 天`);
    if (okParts.length) {
      toast(`节假日同步完成：${okParts.join("，")}`);
    } else {
      toast("在线同步失败，已保留内置日历兜底", true);
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即同步节假日";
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

function renderIntradayTStrip(it) {
  if (!it) return null;
  const buyRange = it.t_buy_range || (it.t_buy_price != null ? `≤${it.t_buy_price}` : "—");
  const sellRange = it.t_sell_range || (it.t_sell_price != null ? `≥${it.t_sell_price}` : "—");
  const buybackTxt = it.t_buyback_target != null ? ` · 接回目标价 ${it.t_buyback_target}` : "";
  const pivotTip =
    it.pivot_s1 && it.pivot_r1
      ? `（Pivot 支撑 S1: ${it.pivot_s1} / 压力 R1: ${it.pivot_r1}）`
      : "";
  if (
    it.signal === "t_buy" ||
    it.signal === "t_sell" ||
    it.signal === "avoid_knife" ||
    it.signal === "t_buyback" ||
    it.signal === "t_take_profit" ||
    it.signal === "t_hold_open"
  ) {
    const box = document.createElement("div");
    box.className = `rec-box ${it.tone || "neutral"}`;
    box.title = `${it.reason}${pivotTip}`;
    const hd = document.createElement("div");
    hd.className = "rec-score";
    hd.textContent = `${it.label}（${it.anchor_source} ${it.anchor_price} · ${it.vwap_dev_pct >= 0 ? "+" : ""}${it.vwap_dev_pct}%）· 买入区间 ${buyRange} · 卖出区间 ${sellRange}${buybackTxt}`;
    const sub = document.createElement("div");
    sub.className = "rec-summary";
    sub.textContent = it.reason;
    box.append(hd, sub);
    return box;
  }
  const line = document.createElement("div");
  line.className = "holding-rules-line";
  line.title = `${it.reason}${pivotTip}`;
  if (it.signal === "unsuitable" || it.signal === "t_quota_used") {
    line.textContent = it.signal === "t_quota_used" ? `${it.label} · ${it.reason}` : it.label;
  } else {
    const ctxTxt = it.t_context && it.t_context.summary_line ? ` · ${it.t_context.summary_line}` : "";
    line.textContent = `${it.label} · ${it.anchor_source} ${it.anchor_price} · 买入区间 ${buyRange} · 卖出区间 ${sellRange}${buybackTxt}${ctxTxt}`;
  }
  return line;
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
  const isFund = item.market === "fund";
  const fmtRet = (v) => (v != null ? `${v >= 0 ? "+" : ""}${v}%` : null);
  const retCls = (v) => (v != null ? (v > 0 ? "up" : v < 0 ? "down" : "") : "");
  const dcaCls = (lbl) => (lbl && (lbl.includes("2.0x") || lbl.includes("1.5x")) ? "low" : lbl && lbl.includes("0.5x") ? "high" : "");
  const volSharpeVal =
    s.ann_vol_1y != null && s.sharpe_1y != null
      ? `${s.ann_vol_1y}% / ${s.sharpe_1y}`
      : s.ann_vol_1y != null
      ? `${s.ann_vol_1y}%`
      : null;
  const volSharpeCls = s.sharpe_1y != null ? (s.sharpe_1y >= 1.0 ? "up" : s.sharpe_1y < 0 ? "down" : "") : "";
  const cells = isFund
    ? [
        ["趋势", s.trend, s.trend === "多头" ? "up" : s.trend === "空头" ? "down" : "", "", "基于 MA20/MA60 判断中长期趋势：多头/空头/震荡"],
        ["智能定投", s.dca_label || null, dcaCls(s.dca_label), "", "基于 MA250 年线偏离度的建议定投倍率"],
        ["年线偏离", fmtRet(s.ma250_dev), s.ma250_dev != null && s.ma250_dev <= -5 ? "low" : s.ma250_dev != null && s.ma250_dev >= 15 ? "high" : "", "", "当前净值相对 MA250 年线的偏离幅度：负值越多越适合低吸加码"],
        ["近20日", fmtRet(s.ret_20d), retCls(s.ret_20d), "", "近 20 个交易日累计涨跌幅（动量轮动核心指标）"],
        ["近60日", fmtRet(s.ret_60d), retCls(s.ret_60d), "", "近 60 个交易日（约一季度）累计涨跌幅"],
        ["近1年", fmtRet(s.ret_250d), retCls(s.ret_250d), "", "近 250 个交易日（约 1 年）累计涨跌幅"],
        ["距52周高", s.drawdown_52w != null ? `${s.drawdown_52w}%` : null, s.drawdown_52w != null && s.drawdown_52w <= -15 ? "low" : "", "", "当前净值相比近一年最高净值的回撤幅度"],
        ["1年最大回撤", s.max_dd_1y != null ? `${s.max_dd_1y}%` : null, s.max_dd_1y != null && s.max_dd_1y <= -20 ? "high" : "", "", "近一年任意高点到低点的最大跌幅，用于评估仓位风险"],
        ["波动 / 夏普", volSharpeVal, volSharpeCls, "", "近1年年化波动率 / 夏普比率（>1 性价比优秀，波动越高起伏越大）"],
      ]
    : [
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
  const isFund = item.market === "fund";
  const scopeTag = isFund ? "场外公募基金策略" : "股票 / 场内 ETF 策略";
  $("strategy-title").textContent = `策略规则与回测 · ${item.name || item.symbol}（${scopeTag}）`;
  const sel = $("rule-template");
  sel.replaceChildren();
  const templates = (state.templates || []).filter((t) => {
    const scope = t.asset_scope || "all";
    return isFund ? scope !== "exchange" : scope !== "fund";
  });
  templates.sort((a, b) => {
    const pref = isFund ? "fund" : "exchange";
    return ((a.asset_scope === pref ? 0 : 1) - (b.asset_scope === pref ? 0 : 1));
  });
  for (const t of templates) {
    const opt = document.createElement("option");
    opt.value = t.key;
    const star = (isFund && t.asset_scope === "fund")
      ? "⭐ 基金专用 · "
      : (!isFund && t.asset_scope === "exchange" ? "⚡ 场内专用 · " : "");
    opt.textContent = `${star}【${t.category}】${t.name}`;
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
        slippage_bps: Number($("rule-slip").value || 0),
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
      if (cell instanceof Node) {
        td.appendChild(cell);
      } else if (cell && typeof cell === "object") {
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
    note.textContent = `信号后下一根日线开盘模拟成交，允许零碎份额。单边手续费 ${p.fee_pct}%，滑点 ${p.slippage_bps} bp。持有基准按同样成本入场。`;
    box.appendChild(note);
    const h = res.holdout;
    if (h) sum.append(statBox("末段 20% 独立起算", fmtPct(h.total_return), `${h.start} 起 · 基准 ${fmtPct(h.buy_hold.total_return)} · 超额 ${fmtPct(h.excess_pct)}`));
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

// --- Quant Research Lab (V0.1) ---

let quantState = { snapshots: [], runs: [] };

const QUANT_ASSET_LABELS = {
  a_share: "A股",
  etf: "场内ETF",
  mutual_fund: "场外公募",
};

const QUANT_NATURE_LABELS = {
  synthetic: "合成 / 受控夹具数据（非实盘历史）",
  simulated: "仿真前向数据",
  historical: "历史行情",
};

function currentQuantSnapshot() {
  const sid = $("q-snapshot")?.value;
  return (quantState.snapshots || []).find((s) => s.snapshot_id === sid) || quantState.snapshots[0] || null;
}

function renderQuantSnapshotMeta() {
  const snap = currentQuantSnapshot();
  const metaEl = $("quant-snap-meta");
  const degEl = $("quant-degradation");
  const allocGrid = $("q-alloc-grid");
  const dcaSel = $("q-dca-instrument");
  if (!snap) {
    metaEl.textContent = "暂无数据快照，可点击右上角「重置受控样本」生成。";
    degEl.hidden = true;
    allocGrid.replaceChildren();
    dcaSel.replaceChildren();
    return;
  }
  const q = snap.quality || {};
  const nature = QUANT_NATURE_LABELS[snap.data_nature] || snap.data_nature;
  metaEl.textContent =
    `快照 ${snap.snapshot_id} · 数据性质：${nature} · 标的 ${q.instrument_count ?? 0} 只 / 日线 ${q.bar_count ?? 0} 条 / 净值 ${q.nav_count ?? 0} 条 / 公司行动 ${q.corporate_action_count ?? 0} 笔 · 校验和 ${String(snap.checksum || "").slice(0, 12)}`;

  const notes = q.degradation_notes || [];
  if (notes.length) {
    degEl.hidden = false;
    degEl.textContent = `数据降级与边界说明：${notes.join("；")}`;
  } else {
    degEl.hidden = true;
  }

  const insts = snap.instruments || [];
  const ruleSelect = $("q-watch-rule");
  ruleSelect.replaceChildren();
  for (const r of state.rules || []) {
    const item = state.items.find((i) => i.id === r.item_id && i.market === "cn");
    const tpl = (state.templates || []).find((t) => t.key === r.template);
    if (!item || !tpl || !["buy", "sell"].every((side) => tpl.signals.some((s) => s.side === side))) continue;
    const inst = insts.find((i) => i.symbol === item.symbol && ["etf", "a_share"].includes(i.asset_class));
    if (!inst) continue;
    const opt = new Option(`${item.symbol} · ${r.description} #${r.id}`, r.id);
    opt.dataset.instrument = inst.instrument_id;
    ruleSelect.add(opt);
  }
  if (!ruleSelect.length) ruleSelect.add(new Option("请先对快照内的标的添加双向自选策略", ""));
  allocGrid.replaceChildren();
  dcaSel.replaceChildren();
  const defaultW = insts.length ? (1 / insts.length).toFixed(2) : "0";
  for (const inst of insts) {
    const lbl = document.createElement("label");
    const tag = QUANT_ASSET_LABELS[inst.asset_class] || inst.asset_class;
    const sc = inst.share_class ? ` ${inst.share_class}类` : "";
    lbl.textContent = `${inst.instrument_id}（${tag}${sc}）权重`;
    const inp = document.createElement("input");
    inp.type = "number";
    inp.step = "any";
    inp.min = "0";
    inp.max = "1";
    inp.value = defaultW;
    inp.dataset.allocId = inst.instrument_id;
    lbl.appendChild(inp);
    allocGrid.appendChild(lbl);

    const opt = document.createElement("option");
    opt.value = inst.instrument_id;
    opt.textContent = `${inst.instrument_id} · ${tag}${sc}`;
    dcaSel.appendChild(opt);
  }
}

function renderQuantNavChart(navActual, benchmarkNav) {
  if (!navActual || navActual.length < 2) return null;
  const W = 720, H = 220, padL = 54, padR = 16, padT = 18, padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const stratPts = navActual.map((n) => ({ d: n.nav_date, v: Number(n.unit_nav) }));
  const bmMap = new Map((benchmarkNav || []).map((n) => [n.nav_date, Number(n.unit_nav)]));
  const bmPts = stratPts.map((p) => (bmMap.has(p.d) ? bmMap.get(p.d) : null));
  const hasBm = bmPts.some((v) => v != null);

  const allVals = [...stratPts.map((p) => p.v), ...bmPts.filter((v) => v != null), 1.0];
  let minV = Math.min(...allVals);
  let maxV = Math.max(...allVals);
  if (maxV - minV < 0.005) {
    minV -= 0.01;
    maxV += 0.01;
  } else {
    const pad = (maxV - minV) * 0.08;
    minV -= pad;
    maxV += pad;
  }

  const xOf = (i) => padL + (i / (stratPts.length - 1)) * plotW;
  const yOf = (v) => padT + (1 - (v - minV) / (maxV - minV)) * plotH;

  const stratPath = stratPts
    .map((p, i) => `${i === 0 ? "M" : "L"}${xOf(i).toFixed(1)},${yOf(p.v).toFixed(1)}`)
    .join(" ");

  let bmPath = "";
  if (hasBm) {
    let started = false;
    bmPath = bmPts
      .map((v, i) => {
        if (v == null) return "";
        const cmd = started ? "L" : "M";
        started = true;
        return `${cmd}${xOf(i).toFixed(1)},${yOf(v).toFixed(1)}`;
      })
      .filter(Boolean)
      .join(" ");
  }

  const y1 = yOf(1.0).toFixed(1);
  const midIdx = Math.floor((stratPts.length - 1) / 2);

  const wrap = document.createElement("div");
  wrap.style.margin = "12px 0";
  const head = document.createElement("div");
  head.className = "sub-head";
  head.textContent = hasBm ? "单位净值曲线（实线：策略 · 虚线：L2 基准）" : "单位净值曲线（时间加权）";
  wrap.appendChild(head);

  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.style.width = "100%";
  svg.style.height = "auto";
  svg.style.display = "block";
  svg.style.background = "rgba(127, 127, 127, 0.05)";
  svg.style.borderRadius = "8px";

  const addEl = (tag, attrs, text = null) => {
    const el = document.createElementNS(svgNS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
    if (text != null) el.textContent = text;
    svg.appendChild(el);
  };

  // Horizontal 1.000 reference line
  addEl("line", { x1: padL, y1: y1, x2: W - padR, y2: y1, stroke: "#94a3b8", "stroke-dasharray": "4,4", "stroke-width": "1" });
  // Y-axis labels
  addEl("text", { x: padL - 6, y: padT + 4, "text-anchor": "end", fill: "#64748b", "font-size": "11" }, maxV.toFixed(3));
  addEl("text", { x: padL - 6, y: Number(y1) + 4, "text-anchor": "end", fill: "#64748b", "font-size": "11" }, "1.000");
  addEl("text", { x: padL - 6, y: H - padB, "text-anchor": "end", fill: "#64748b", "font-size": "11" }, minV.toFixed(3));
  // X-axis date labels
  addEl("text", { x: padL, y: H - 8, "text-anchor": "start", fill: "#64748b", "font-size": "11" }, stratPts[0].d);
  addEl("text", { x: xOf(midIdx).toFixed(1), y: H - 8, "text-anchor": "middle", fill: "#64748b", "font-size": "11" }, stratPts[midIdx].d);
  addEl("text", { x: W - padR, y: H - 8, "text-anchor": "end", fill: "#64748b", "font-size": "11" }, stratPts[stratPts.length - 1].d);

  if (bmPath) {
    addEl("path", { d: bmPath, fill: "none", stroke: "#f59e0b", "stroke-width": "2", "stroke-dasharray": "6,4" });
  }
  addEl("path", { d: stratPath, fill: "none", stroke: "#2563eb", "stroke-width": "2.2" });

  wrap.appendChild(svg);
  return wrap;
}

function renderQuantRunDetail(run) {
  const card = $("quant-report-card");
  const title = $("quant-report-title");
  const sub = $("quant-report-sub");
  const body = $("quant-report-body");
  card.hidden = false;
  body.replaceChildren();

  const m = run.metrics || {};
  const nature = QUANT_NATURE_LABELS[run.data_nature] || run.data_nature;
  title.textContent = `复跑研究报告 · ${run.run_id}`;
  sub.textContent =
    `策略：${run.strategy_name || "custom"} | 数据性质：${nature} | 验证等级：${run.verification_level || "L1"} | 引擎：${run.engine_version} | 指纹：${String(run.fingerprint || "").slice(0, 16)}`;

  if (run.degradation_notes && run.degradation_notes.length) {
    const box = document.createElement("div");
    box.className = "rec-box neutral";
    box.style.marginBottom = "10px";
    box.textContent = `降级说明：${run.degradation_notes.join("；")}`;
    body.appendChild(box);
  }

  const sum = document.createElement("div");
  sum.className = "bt-summary";
  const recDays = m.max_drawdown_recovery_days != null ? `恢复 ${m.max_drawdown_recovery_days}天` : "期末未恢复";
  sum.append(
    statBox("期末总权益", `¥${m.ending_equity ?? "—"}`, `费用 ¥${m.total_fees ?? "0"} · 闲置息 ¥${m.idle_cash_interest ?? "0"}`),
    statBox("时间加权收益", fmtPct(m.total_return_pct), `CAGR ${m.cagr_pct != null ? fmtPct(m.cagr_pct) : "—"}`, pctClass(m.total_return_pct)),
    statBox("最大回撤", fmtPct(m.max_drawdown_pct, false), `${recDays} · 年化波动 ${m.annual_volatility_pct != null ? m.annual_volatility_pct + "%" : "—"}`),
    statBox("风险收益比", `Sharpe ${m.sharpe ?? "—"}`, `Sortino ${m.sortino ?? "—"} · Calmar ${m.calmar ?? "—"}`),
    statBox("现金流 XIRR", m.xirr_pct != null ? fmtPct(m.xirr_pct) : "—", `换手 ${m.turnover_pct ?? 0}% · 资金利用 ${m.capital_utilization_pct ?? 0}%`, pctClass(m.xirr_pct)),
    statBox("执行统计", `成交 ${m.fill_count ?? 0} / 申赎 ${m.fund_app_count ?? 0}`, `拒单 ${m.rejected_order_count ?? 0} · 顺延 ${m.deferred_order_count ?? 0}`),
  );
  body.appendChild(sum);

  const chart = renderQuantNavChart(run.nav_actual, m.benchmark_nav);
  if (chart) body.appendChild(chart);

  if (m.benchmark_name) {
    const bmBox = document.createElement("div");
    bmBox.className = "rec-box good";
    bmBox.style.margin = "10px 0";
    const bits = [`L2 基准对照：${m.benchmark_name}`];
    if (m.benchmark_return_pct != null) bits.push(`基准收益 ${fmtPct(m.benchmark_return_pct)}`);
    if (m.holdout_start) bits.push(`末段 20% 自 ${m.holdout_start} 独立起算 · 收益 ${fmtPct(m.holdout_return_pct)} · 基准 ${fmtPct(m.holdout_benchmark_pct)} · 回撤 ${fmtPct(m.holdout_drawdown_pct)}`);
    if (m.excess_return_pct != null) bits.push(`超额收益 ${fmtPct(m.excess_return_pct)}`);
    if (m.benchmark_xirr_pct != null) bits.push(`基准 XIRR ${fmtPct(m.benchmark_xirr_pct)}`);
    if (m.xirr_excess_pct != null) bits.push(`XIRR 超额 ${fmtPct(m.xirr_excess_pct)}`);
    bmBox.textContent = bits.join(" · ");
    body.appendChild(bmBox);
  }

  if (run.orders && run.orders.length) {
    const h = document.createElement("div");
    h.className = "sub-head";
    h.textContent = `订单明细（${run.orders.length} 笔）`;
    body.append(
      h,
      makeTable(
        ["订单号", "标的", "方向", "计划日", "成交份/股", "状态", "原因 / 规则版本"],
        run.orders.map((o) => [
          o.order_id,
          o.instrument_id,
          o.side,
          o.scheduled_date,
          o.filled_shares,
          o.status,
          o.reject_reason ? `${o.reject_reason} (${o.rule_version})` : (o.rule_version || "—"),
        ]),
      ),
    );
  }

  if (run.fills && run.fills.length) {
    const h = document.createElement("div");
    h.className = "sub-head";
    h.textContent = `场内成交明细（${run.fills.length} 笔）`;
    body.append(
      h,
      makeTable(
        ["成交日", "标的", "方向", "成交价", "股/份", "成交额", "佣金/印花税/过户费", "资金净变动"],
        run.fills.map((f) => [
          f.trade_date,
          f.instrument_id,
          f.side,
          f.price,
          f.shares,
          f.gross_amount,
          `${f.commission} / ${f.stamp_duty} / ${f.transfer_fee}`,
          f.net_cash_delta,
        ]),
      ),
    );
  }

  if (run.fund_applications && run.fund_applications.length) {
    const h = document.createElement("div");
    h.className = "sub-head";
    h.textContent = `场外公募申赎明细（${run.fund_applications.length} 笔）`;
    body.append(
      h,
      makeTable(
        ["标的", "方向", "净值日", "确认日", "到账日", "确认净值", "确认份额", "费用", "状态"],
        run.fund_applications.map((a) => [
          a.instrument_id,
          a.side,
          a.effective_nav_date,
          a.confirm_date,
          a.settle_date,
          a.priced_nav || "—",
          a.confirmed_shares,
          a.fee,
          a.status,
        ]),
      ),
    );
  }

  if (run.nav_actual && run.nav_actual.length) {
    const tail = run.nav_actual.slice(-8);
    const decMap = Object.fromEntries((run.nav_decision || []).map((n) => [n.nav_date, n]));
    const h = document.createElement("div");
    h.className = "sub-head";
    h.textContent = "双口径日终净值（最近 8 日）";
    body.append(
      h,
      makeTable(
        ["日期", "事后真实权益", "事后单位净值", "决策时点权益", "持仓市值", "现金合计"],
        tail.map((n) => {
          const d = decMap[n.nav_date];
          return [n.nav_date, n.total_equity, n.unit_nav, d ? d.total_equity : "—", n.market_value, n.cash_total];
        }),
      ),
    );
  }

  card.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderQuantRuns() {
  const list = $("quant-runs-list");
  const cnt = $("quant-runs-count");
  list.replaceChildren();
  const runs = quantState.runs || [];
  cnt.textContent = `共 ${runs.length} 条记录`;
  if (!runs.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.textContent = "暂无回测记录，请在上方配置参数后点击「运行回测并生成报告」。";
    list.appendChild(empty);
    return;
  }
  for (const r of runs) {
    const row = document.createElement("div");
    row.className = "rule-row";
    const info = document.createElement("div");
    const m = r.metrics || {};
    const title = document.createElement("div");
    title.className = "item-title";
    title.textContent = `${r.strategy_name || "custom"} · ${r.snapshot_id}`;
    const sub = document.createElement("div");
    sub.className = "muted";
    sub.textContent =
      `${r.run_id} · 收益 ${fmtPct(m.total_return_pct)} · 回撤 ${fmtPct(m.max_drawdown_pct, false)} · XIRR ${m.xirr_pct != null ? fmtPct(m.xirr_pct) : "—"} · ${fmtTime(r.created_at)}`;
    info.append(title, sub);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn sm";
    btn.textContent = "查看报告";
    btn.addEventListener("click", async () => {
      try {
        const res = await api(`/api/quant/runs/${encodeURIComponent(r.run_id)}`);
        renderQuantRunDetail(res.run);
      } catch (err) {
        toast(err.message, true);
      }
    });
    row.append(info, btn);
    list.appendChild(row);
  }
}

function renderQuantValuation(indices) {
  const grid = $("quant-val-grid");
  if (!grid) return;
  grid.replaceChildren();
  for (const idx of indices || []) {
    const cls = idx.zone === "低估区" ? "up" : (idx.zone === "高估区" ? "down" : "");
    grid.appendChild(
      statBox(
        `${idx.index_name} · ${idx.zone}`,
        `PE ${idx.pe_ttm} (${idx.pe_percentile}%)`,
        `PB ${idx.pb} (${idx.pb_percentile}%) · 股债ERP ${idx.erp}% (分位 ${idx.erp_percentile}%)`,
        cls,
      ),
    );
  }
}

async function loadQuantLab() {
  try {
    const [snapsRes, runsRes, valRes, facRes] = await Promise.all([
      api("/api/quant/snapshots"),
      api("/api/quant/runs"),
      api("/api/quant/valuation"),
      api("/api/quant/factors"),
    ]);
    quantState.snapshots = snapsRes.snapshots || [];
    quantState.runs = runsRes.runs || [];
    renderQuantValuation(valRes.indices || []);
    const flSel = $("fl-factor");
    if (flSel && !flSel.options.length) {
      for (const f of facRes.factors || []) {
        const opt = document.createElement("option");
        opt.value = f.key;
        opt.textContent = `${f.name} · ${f.formula}`;
        flSel.appendChild(opt);
      }
      flSel.value = "quality_roe";
    }
    const sel = $("q-snapshot");
    const prev = sel.value;
    sel.replaceChildren();
    for (const s of quantState.snapshots) {
      const opt = document.createElement("option");
      opt.value = s.snapshot_id;
      opt.textContent = `${s.snapshot_id} (${s.data_nature})`;
      sel.appendChild(opt);
    }
    if (prev && quantState.snapshots.some((s) => s.snapshot_id === prev)) {
      sel.value = prev;
    }
    renderQuantSnapshotMeta();
    renderQuantRuns();
  } catch (err) {
    toast(`加载量化研究模块失败：${err.message}`, true);
  }
}

$("q-snapshot")?.addEventListener("change", () => {
  renderQuantSnapshotMeta();
  const sid = $("q-snapshot").value;
  const selected = quantState.snapshots.find((s) => s.snapshot_id === sid);
  if (selected?.data_nature === "historical" && selected.first_bar) {
    $("q-start-date").value = selected.first_bar;
    $("q-end-date").value = selected.last_bar;
  } else if (sid.startsWith("v02_") || sid.startsWith("v03_")) {
    $("q-start-date").value = "2026-01-05";
    $("q-end-date").value = "2026-06-30";
  } else {
    $("q-start-date").value = "2026-04-01";
    $("q-end-date").value = "2026-06-30";
  }
});

$("q-strategy")?.addEventListener("change", (e) => {
  const st = e.target.value;
  $("q-bh-box").hidden = st !== "buy_and_hold";
  $("q-rot-box").hidden = st !== "etf_rotation";
  $("q-watch-box").hidden = st !== "watch_template";
  $("q-mf-box").hidden = st !== "multifactor_a_share";
  $("q-dca-box").hidden = st !== "regular_dca" && st !== "smart_dca";
  $("q-sdca-mode-wrap").hidden = st !== "smart_dca";
  if (st === "regular_dca" || st === "smart_dca") {
    $("q-initial-cash").value = $("q-dca-amount").value || "2000";
  } else {
    $("q-initial-cash").value = "100000";
  }
  if (st === "etf_rotation") {
    const v2 = quantState.snapshots.find((s) => s.snapshot_id.startsWith("v02_"));
    if (v2 && !quantState.snapshots.some((s) => s.snapshot_id === $("q-snapshot").value && s.data_nature === "historical")) {
      $("q-snapshot").value = v2.snapshot_id;
      $("q-start-date").value = "2026-01-05";
      $("q-end-date").value = "2026-06-30";
      renderQuantSnapshotMeta();
    }
  } else if (st === "multifactor_a_share") {
    const v3 = quantState.snapshots.find((s) => s.snapshot_id.startsWith("v03_"));
    if (v3) {
      $("q-snapshot").value = v3.snapshot_id;
      $("q-start-date").value = "2026-01-05";
      $("q-end-date").value = "2026-06-30";
      renderQuantSnapshotMeta();
    }
  }
});

$("btn-quant-reload")?.addEventListener("click", () => loadQuantLab());

$("btn-quant-fetch-real")?.addEventListener("click", async () => {
  const btn = $("btn-quant-fetch-real");
  btn.disabled = true;
  btn.textContent = "拉取中…";
  try {
    const dividends = $("q-dividends").value.trim().split(/\r?\n/).filter(Boolean).map((line) => {
      const [symbol, ex_date, cash_per_share] = line.split(",").map((v) => v.trim());
      return { symbol, ex_date, cash_per_share };
    });
    const res = await api("/api/quant/snapshots/fetch-real-etf", { method: "POST", body: JSON.stringify({ days: 1300, dividends }) });
    const s = res.snapshot || {};
    toast(`已冻结真实未复权 ETF 快照：${s.snapshot_id}（${(s.fetched_symbols || []).length} 只）`);
    await loadQuantLab();
    if (s.snapshot_id) {
      $("q-snapshot").value = s.snapshot_id;
      $("q-snapshot").dispatchEvent(new Event("change"));
      if (s.errors?.length) toast(s.errors.join(" · "), true);
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "拉取真实 ETF 快照";
  }
});

$("btn-quant-seed")?.addEventListener("click", async () => {
  try {
    await api("/api/quant/snapshots/seed-controlled", { method: "POST" });
    toast("V0.1 / V0.2 受控样本快照已刷新");
    await loadQuantLab();
  } catch (err) {
    toast(err.message, true);
  }
});

$("quant-run-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("btn-quant-run");
  btn.disabled = true;
  btn.textContent = "回测运行中…";
  try {
    const strategy = $("q-strategy").value;
    const payload = {
      snapshot_id: $("q-snapshot").value,
      strategy,
      start_date: $("q-start-date").value,
      end_date: $("q-end-date").value,
      initial_cash: $("q-initial-cash").value,
      fill_price_mode: $("q-fill-mode").value,
      idle_cash_annual_rate_pct: $("q-idle-rate")?.value || "0",
      slippage_bps: $("q-slippage-bps")?.value || "0",
      params: {},
    };
    if (strategy === "watch_template") {
      const opt = $("q-watch-rule").selectedOptions[0];
      const r = (state.rules || []).find((v) => v.id === Number(opt?.value));
      if (!r) throw new Error("未找到匹配的自选策略");
      payload.params = { instrument_id: opt.dataset.instrument, template: r.template, settings: r.params };
    } else if (strategy === "buy_and_hold") {
      const allocations = {};
      document.querySelectorAll("#q-alloc-grid input[data-alloc-id]").forEach((inp) => {
        const v = Number(inp.value);
        if (v > 0) allocations[inp.dataset.allocId] = String(v);
      });
      payload.params = { allocations };
    } else if (strategy === "etf_rotation") {
      payload.params = {
        validate_tail: $("q-validate-tail").checked,
        lookback_days: Number($("q-rot-lookback").value || 20),
        top_k: Number($("q-rot-topk").value || 2),
        ma_trend_filter: Number($("q-rot-ma").value || 0),
        rebalance_freq: $("q-rot-freq").value,
        min_listing_days: Number($("q-rot-minlist").value || 20),
      };
    } else if (strategy === "multifactor_a_share") {
      payload.params = {
        top_n: Number($("q-mf-topn").value || 3),
        rebalance_freq: $("q-mf-freq").value,
        neutralize: $("q-mf-neutralize").value === "true",
        factor_weights: {
          value_ep: Number($("q-mf-w-ep").value || 0),
          quality_roe: Number($("q-mf-w-roe").value || 0),
          low_vol_20d: Number($("q-mf-w-vol").value || 0),
        },
      };
    } else if (strategy === "smart_dca") {
      payload.params = {
        instrument_id: $("q-dca-instrument").value,
        base_amount: $("q-dca-amount").value,
        mode: $("q-sdca-mode").value,
        frequency: $("q-dca-freq").value,
        day_of_month: Number($("q-dca-dom").value || 6),
        on_blocked: $("q-dca-blocked").value,
      };
    } else {
      payload.params = {
        instrument_id: $("q-dca-instrument").value,
        amount_per_period: $("q-dca-amount").value,
        frequency: $("q-dca-freq").value,
        day_of_month: Number($("q-dca-dom").value || 6),
        on_blocked: $("q-dca-blocked").value,
      };
    }
    const res = await api("/api/quant/runs", { method: "POST", body: JSON.stringify(payload) });
    toast(`回测完成（${res.verification_level || "L1"}）：${res.run_id}`);
    const detail = await api(`/api/quant/runs/${encodeURIComponent(res.run_id)}`);
    renderQuantRunDetail(detail.run);
    await loadQuantLab();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "运行回测并生成报告";
  }
});

$("btn-run-factor-lab")?.addEventListener("click", async () => {
  const btn = $("btn-run-factor-lab");
  const box = $("fl-result");
  btn.disabled = true;
  btn.textContent = "检验中…";
  try {
    const res = await api("/api/quant/factor-lab", {
      method: "POST",
      body: JSON.stringify({
        factor_key: $("fl-factor").value,
        forward_days: Number($("fl-fwd").value || 10),
        neutralize: $("fl-neutralize").value === "true",
      }),
    });
    const r = res.result;
    box.hidden = false;
    box.replaceChildren();
    const sum = document.createElement("div");
    sum.className = "bt-summary";
    sum.append(
      statBox("因子均值 Rank IC", r.mean_rank_ic != null ? String(r.mean_rank_ic) : "—", `ICIR ${r.icir ?? "—"} · 样本期数 ${r.periods_evaluated}`),
      statBox("多空分组差 (Q5-Q1)", r.long_short_spread_pct != null ? fmtPct(r.long_short_spread_pct) : "—", `前瞻 ${r.forward_days} 交易日`, pctClass(r.long_short_spread_pct)),
      statBox("平均覆盖率", `${r.avg_coverage_pct}%`, r.neutralized ? "已做行业+市值中性化" : "未做中性化"),
    );
    box.appendChild(sum);
    const qEntries = Object.entries(r.quantile_returns_pct || {});
    if (qEntries.length) {
      box.appendChild(
        makeTable(
          ["分组", "期均前瞻收益"],
          qEntries.map(([k, v]) => [k, { text: fmtPct(v), cls: pctClass(v) }]),
        ),
      );
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "运行单因子分组检验";
  }
});

// --- My Holdings (Purchased Positions Monitoring) ---

function _calcHoldingsSubtotal(items) {
  let cost = 0;
  let val = 0;
  let valCost = 0;
  let hasVal = false;
  for (const h of items) {
    const c = Number(h.cost_amount || 0);
    cost += c;
    if (h.market_value != null) {
      val += Number(h.market_value);
      valCost += c;
      hasVal = true;
    }
  }
  const pnl = hasVal ? val - valCost : null;
  const pnlPct = hasVal && valCost > 0 ? (pnl / valCost) * 100 : null;
  return { cost, val: hasVal ? val : null, pnl, pnlPct };
}

function renderHoldings() {
  const sumEl = $("holdings-summary");
  const list = $("holdings-list");
  if (!sumEl || !list) return;

  const holdings = state.holdings || [];
  const active = holdings.filter((h) => Number(h.shares || 0) > 0);
  const stockHoldings = active.filter((h) => h.market !== "fund");
  const fundHoldings = active.filter((h) => h.market === "fund");

  const filterBar = $("holdings-filter-bar");
  if (filterBar) {
    filterBar.replaceChildren();
    const opts = [
      ["all", `全部 (${active.length})`],
      ["stock", `📈 股票与场内ETF (${stockHoldings.length})`],
      ["fund", `🏦 场外公募基金 (${fundHoldings.length})`],
    ];
    for (const [key, label] of opts) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = holdingsAssetFilter === key ? "chip active" : "chip";
      btn.textContent = label;
      btn.addEventListener("click", () => {
        holdingsAssetFilter = key;
        renderHoldings();
      });
      filterBar.appendChild(btn);
    }
  }

  const visibleItems = holdingsAssetFilter === "stock"
    ? stockHoldings
    : (holdingsAssetFilter === "fund" ? fundHoldings : active);
  const subStats = _calcHoldingsSubtotal(visibleItems);
  const s = holdingsAssetFilter === "all"
    ? (state.holdings_summary || {})
    : {
        active_count: visibleItems.length,
        total_cost: subStats.cost,
        total_value: subStats.val,
        total_pnl: subStats.pnl,
        total_pnl_pct: subStats.pnlPct,
      };
  const scopeLabel = holdingsAssetFilter === "stock"
    ? "股票/ETF"
    : (holdingsAssetFilter === "fund" ? "场外基金" : "全部持仓");

  sumEl.replaceChildren();
  sumEl.append(
    statBox(`${scopeLabel}总成本`, s.total_cost != null ? `¥${Number(s.total_cost).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}` : "¥0.00", `持有 ${s.active_count ?? 0} 只标的`),
    statBox(`${scopeLabel}当前市值`, s.total_value != null ? `¥${Number(s.total_value).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}` : "—", holdingsAssetFilter === "fund" ? "场外净值估算" : "实时行情/净值估值"),
    statBox(
      `${scopeLabel}浮盈亏`,
      s.total_pnl != null ? `${s.total_pnl >= 0 ? "+" : ""}¥${Number(s.total_pnl).toLocaleString("zh-CN", { minimumFractionDigits: 2 })}` : "—",
      s.total_pnl_pct != null ? `收益率 ${fmtPct(s.total_pnl_pct)}` : "刷新行情后显示",
      pctClass(s.total_pnl_pct),
    ),
  );

  renderPortfolioAiBox($("holdings-portfolio-ai"), active);

  list.replaceChildren();
  if (!active.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = "还没有记录已买入的持仓。点击右上角「+ 记录买入」，或在「自选监控 / 发现新机会」中点击「买入进持仓」即可开启止盈、止损与移动止盈 Bark 自动监控。";
    list.appendChild(empty);
    return;
  }

  const groups = [];
  if (holdingsAssetFilter !== "fund" && stockHoldings.length) {
    groups.push({ key: "stock", title: "📈 股票与场内 ETF", items: stockHoldings });
  }
  if (holdingsAssetFilter !== "stock" && fundHoldings.length) {
    groups.push({ key: "fund", title: "🏦 场外公募基金", items: fundHoldings });
  }
  if (!groups.length) {
    const empty = document.createElement("div");
    empty.className = "card muted";
    empty.textContent = holdingsAssetFilter === "fund" ? "当前没有场外公募基金持仓。" : "当前没有股票 / 场内 ETF 持仓。";
    list.appendChild(empty);
    return;
  }

  for (const g of groups) {
    const sec = document.createElement("div");
    sec.className = "asset-group";
    const head = document.createElement("div");
    head.className = g.key === "fund" ? "asset-group-head fund" : "asset-group-head";

    const title = document.createElement("div");
    title.className = "asset-group-title";
    title.textContent = `${g.title}（${g.items.length}只）`;

    const st = _calcHoldingsSubtotal(g.items);
    const meta = document.createElement("div");
    meta.className = "asset-group-meta";
    const costSpan = document.createElement("span");
    costSpan.textContent = `成本 ¥${st.cost.toLocaleString("zh-CN", { minimumFractionDigits: 2 })}`;
    const valSpan = document.createElement("span");
    valSpan.textContent = `市值 ${st.val != null ? "¥" + st.val.toLocaleString("zh-CN", { minimumFractionDigits: 2 }) : "—"}`;
    const pnlSpan = document.createElement("span");
    pnlSpan.className = pctClass(st.pnlPct);
    pnlSpan.style.fontWeight = "600";
    pnlSpan.textContent = st.pnl != null
      ? `盈亏 ${st.pnl >= 0 ? "+" : ""}¥${st.pnl.toLocaleString("zh-CN", { minimumFractionDigits: 2 })} (${fmtPct(st.pnlPct)})`
      : "盈亏 —";
    meta.append(costSpan, valSpan, pnlSpan);

    head.append(title, meta);
    const grid = document.createElement("div");
    grid.className = "grid";
    for (const h of g.items) {
      grid.appendChild(_buildHoldingCard(h));
    }
    sec.append(head, grid);
    list.appendChild(sec);
  }
}

function _buildHoldingCard(h) {
    const card = document.createElement("article");
    card.className = h.enabled ? "item-card holding-card" : "item-card holding-card disabled";

    // Band 1: Title + concise sub-meta + unified CN red-up/green-down PnL pill
    const top = document.createElement("div");
    top.className = "item-top";
    const left = document.createElement("div");
    left.style.minWidth = "0";
    const title = document.createElement("div");
    title.className = "item-title";
    title.textContent = h.name || h.symbol;
    title.title = h.name || h.symbol;
    const sub = document.createElement("div");
    sub.className = "item-sub";
    const mShort = (state.markets[h.market] || h.market).split(" ")[0];
    const daysTxt = h.holding_days != null ? ` · 持有${h.holding_days}天` : "";
    sub.textContent = `${h.symbol} · ${mShort}${daysTxt}`;
    left.append(title, sub);

    const badge = document.createElement("span");
    const pnlCls = h.pnl_pct > 0 ? "up" : h.pnl_pct < 0 ? "down" : "";
    badge.className = "rec-pill" + (pnlCls ? ` ${pnlCls}` : "");
    badge.textContent = h.pnl_pct != null ? fmtPct(h.pnl_pct) : "待刷新";
    top.append(left, badge);
    card.appendChild(top);

    // Band 2: Price + PnL amount + trend pill + single concise position line (with breakeven % when losing)
    const priceRow = document.createElement("div");
    priceRow.className = "price-row";
    const px = document.createElement("span");
    px.className = "price";
    px.textContent = h.last_price != null ? String(h.last_price) : "—";
    const pnlEl = document.createElement("span");
    pnlEl.className = "chg " + pctClass(h.pnl_amount);
    pnlEl.textContent =
      h.pnl_amount != null
        ? `${h.pnl_amount >= 0 ? "+" : ""}¥${Number(h.pnl_amount).toFixed(2)}`
        : "";
    priceRow.append(px, pnlEl);
    const hInd = parseJSON(h.last_indicators);
    if (hInd && hInd.trend) {
      const trendPill = document.createElement("span");
      const tCls = hInd.trend === "多头" ? "up" : hInd.trend === "空头" ? "down" : "";
      trendPill.className = "rec-pill" + (tCls ? ` ${tCls}` : "");
      trendPill.style.marginLeft = "auto";
      trendPill.textContent = hInd.trend;
      trendPill.title = "基于 MA20/MA60 判断中长期趋势：多头 / 空头 / 震荡";
      priceRow.appendChild(trendPill);
    }
    card.appendChild(priceRow);

    const posInfo = document.createElement("div");
    posInfo.className = "holding-meta-line";
    const mvTxt = h.market_value != null ? `市值 ¥${Number(h.market_value).toFixed(0)}` : `成本 ¥${Number(h.cost_amount || 0).toFixed(0)}`;
    const beTxt = h.loss_diagnosis ? ` · 回本需 +${h.loss_diagnosis.breakeven_gain_pct}%` : "";
    posInfo.textContent = `成本 ${h.avg_cost} × ${h.shares} 份 · ${mvTxt}${beTxt}`;
    card.appendChild(posInfo);

    // Inline mini trend sparkline (click to open full live intraday/NAV chart)
    if (h.sparkline && h.sparkline.length >= 2) {
      const spWrap = renderSparklineSvg(h.sparkline, h.avg_cost, (h.pnl_pct ?? 0) >= 0);
      spWrap.title = "点击查看实时分时 / 走势大图";
      spWrap.addEventListener("click", () =>
        openLiveChartModal({
          symbol: h.symbol,
          market: h.market,
          name: h.name || h.symbol,
          avgCost: h.avg_cost,
          intradayT: h.intraday_t,
        }),
      );
      card.appendChild(spWrap);
    }

    // Band 3: Single unified action banner (no duplicated text)
    if (h.action_advice && h.action_advice.label) {
      const advBox = document.createElement("div");
      advBox.className = `rec-box ${h.action_advice.tone || "neutral"}`;
      const aHead = document.createElement("div");
      aHead.className = "rec-score";
      aHead.textContent = h.action_advice.label;
      const aSub = document.createElement("div");
      aSub.className = "rec-summary";
      aSub.textContent = h.action_advice.reason;
      advBox.append(aHead, aSub);
      card.appendChild(advBox);
    }

    const hTStrip = renderIntradayTStrip(h.intraday_t);
    if (hTStrip) card.appendChild(hTStrip);

    // Open half-leg T trades (waiting to buy back or sell high)
    if (h.open_t_status && h.open_t_status.length) {
      for (const ot of h.open_t_status) {
        const otBox = document.createElement("div");
        otBox.className = `rec-box ${ot.tone || "neutral"}`;
        otBox.style.cursor = "pointer";
        otBox.title = "点击填入成交价完成闭环";
        otBox.addEventListener("click", () => openHoldingTModal(h));
        const oh = document.createElement("div");
        oh.className = "rec-score";
        oh.textContent = ot.label;
        const os = document.createElement("div");
        os.className = "rec-summary";
        os.textContent = ot.summary;
        otBox.append(oh, os);
        card.appendChild(otBox);
      }
    }

    // Active adopted recovery plan progress strip on the card
    if (h.recovery_plan && h.recovery_progress) {
      const rp = h.recovery_progress;
      const rpTone = rp.status === "recovered" ? "good" : (rp.status === "triggered" || rp.status === "blocked_7d") ? "warn" : "neutral";
      const rpBox = document.createElement("div");
      rpBox.className = `rec-box ${rpTone}`;
      rpBox.style.cursor = "pointer";
      rpBox.title = "点击查看回本计划详情与打卡进度";
      rpBox.addEventListener("click", () => openHoldingCalcModal(h));

      const rpHead = document.createElement("div");
      rpHead.className = "rec-score";
      rpHead.textContent = `📌 ${rp.short_title} · ${rp.done_steps}/${rp.total_steps} 步 · 回本 ${rp.breakeven_progress_pct}%`;

      const rpMeter = document.createElement("div");
      rpMeter.className = "meter";
      rpMeter.style.margin = "5px 0";
      const rpFill = document.createElement("div");
      rpFill.className = "meter-fill " + (rp.status === "recovered" ? "low" : rp.status === "triggered" ? "high" : "");
      const pctBar = Math.max(rp.breakeven_progress_pct || 0, rp.steps_pct || 0);
      rpFill.style.width = `${Math.min(100, Math.max(4, pctBar))}%`;
      rpMeter.appendChild(rpFill);

      const rpSub = document.createElement("div");
      rpSub.className = "rec-summary";
      rpSub.textContent = rp.summary;

      rpBox.append(rpHead, rpMeter, rpSub);
      card.appendChild(rpBox);
    }

    // Compact single-line risk rules summary (replaces noisy multi-row gray pills)
    const ruleParts = [];
    const rpMeta = h.action_advice?.risk_profile;
    if (rpMeta && rpMeta.style_label) {
      const volTxt = rpMeta.ann_vol_1y != null ? ` · 年波${rpMeta.ann_vol_1y}%` : "";
      ruleParts.push(`${rpMeta.style_label}${volTxt}`);
    }
    if (h.take_profit_pct != null) ruleParts.push(`止盈 +${h.take_profit_pct}%`);
    if (h.stop_loss_pct != null) ruleParts.push(`止损 -${Math.abs(h.stop_loss_pct)}%`);
    if (h.trailing_stop_pct != null) ruleParts.push(`移动止盈 ${h.trailing_stop_pct}%`);
    if (h.market === "fund" && h.fund_lots && h.fund_lots.any_free && h.fund_lots.locked_shares > 0) {
      ruleParts.push(`免罚可卖 ${h.fund_lots.free_shares} 份`);
    }
    if (h.t_summary && h.t_summary.count > 0) {
      const tp = h.t_summary.total_profit;
      ruleParts.push(`做T ${h.t_summary.count}次 · 降本 ${tp >= 0 ? "+" : ""}¥${tp}`);
    }
    if (!h.recovery_plan && h.loss_diagnosis && h.loss_diagnosis.best_plan && h.loss_diagnosis.best_plan.short_title) {
      ruleParts.push(`最优回本：${h.loss_diagnosis.best_plan.short_title}`);
    }
    if (ruleParts.length) {
      const rl = document.createElement("div");
      rl.className = "holding-rules-line";
      rl.textContent = ruleParts.join(" · ");
      card.appendChild(rl);
    }

    if (h.ai_holding_diagnosis) {
      const d = h.ai_holding_diagnosis;
      const dBox = document.createElement("div");
      dBox.className = `ai-holding-tip${(d.guardrail_notes && d.guardrail_notes.length) ? " blocked" : ""}`;
      const dHead = document.createElement("div");
      dHead.className = "ai-holding-tip-head";
      const dTitle = document.createElement("span");
      dTitle.className = "ai-holding-tip-title";
      const dConf = d.confidence != null ? ` · 置信${Math.round(Number(d.confidence) * 100)}%` : "";
      const dTime = d.as_of ? ` · ${d.as_of}` : "";
      dTitle.textContent = `🤖 AI持仓研判：${d.action_label || d.action}${dConf}${dTime}`;
      const reBtn = document.createElement("button");
      reBtn.type = "button";
      reBtn.className = "ai-holding-tip-link";
      reBtn.textContent = "重新研判";
      reBtn.addEventListener("click", () => runSingleHoldingAiDiagnose(h, reBtn));
      dHead.append(dTitle, reBtn);
      dBox.appendChild(dHead);

      if (d.summary) {
        const sLine = document.createElement("div");
        sLine.className = "ai-holding-tip-body";
        sLine.textContent = d.summary;
        dBox.appendChild(sLine);
      }
      if (d.action_plan && d.action_plan.length) {
        const pLine = document.createElement("div");
        pLine.className = "ai-holding-tip-body";
        pLine.textContent = `执行建议：${d.action_plan.join("；")}`;
        dBox.appendChild(pLine);
      }
      if (d.risk_warning) {
        const wLine = document.createElement("div");
        wLine.className = "item-sub";
        wLine.textContent = `风险提示：${d.risk_warning}`;
        dBox.appendChild(wLine);
      }
      card.appendChild(dBox);
    }

    if (h.ai_decision) {
      const ai = h.ai_decision;
      const aiBox = document.createElement("div");
      aiBox.className = `ai-holding-tip${ai.guardrail_status === "blocked" ? " blocked" : ""}`;
      const head = document.createElement("div");
      head.className = "ai-holding-tip-head";
      const title = document.createElement("span");
      title.className = "ai-holding-tip-title";
      const confTxt = ai.confidence != null ? ` · 置信${Math.round(Number(ai.confidence) * 100)}%` : "";
      const gTxt = ai.guardrail_status === "blocked" ? "（风控已拦截）" : (ai.guardrail_status === "adjusted" ? "（风控已修正）" : "");
      title.textContent = `🧠 AI投委会：${ai.action_label || ai.action}${confTxt}${gTxt}`;
      const link = document.createElement("button");
      link.type = "button";
      link.className = "ai-holding-tip-link";
      link.textContent = "查看辩论";
      link.addEventListener("click", () => {
        activeBrainRunId = ai.run_id || null;
        document.querySelector('.tab[data-tab="brain"]')?.click();
      });
      head.append(title, link);
      aiBox.appendChild(head);

      if (ai.t_buy_ref || ai.t_sell_ref || ai.t_buyback_ref) {
        const tline = document.createElement("div");
        tline.className = "ai-holding-tip-body";
        const bbPart = ai.t_buyback_ref ? ` · 接回目标价 ${ai.t_buyback_ref}` : "";
        tline.textContent = `⚡ 做T价格区间：买入 ${ai.t_buy_ref || "—"} · 卖出 ${ai.t_sell_ref || "—"}${bbPart}`;
        aiBox.appendChild(tline);
      }
      if (ai.reason) {
        const rline = document.createElement("div");
        rline.className = "ai-holding-tip-body";
        rline.textContent = ai.reason;
        aiBox.appendChild(rline);
      }
      if (ai.guardrail_note) {
        const gline = document.createElement("div");
        gline.className = ai.guardrail_status === "blocked" ? "item-err" : "item-sub";
        gline.textContent = `风控：${ai.guardrail_note}`;
        aiBox.appendChild(gline);
      }
      card.appendChild(aiBox);
    }

    if (h.last_error) {
      const err = document.createElement("div");
      err.className = "item-err";
      err.textContent = `刷新失败：${h.last_error}`;
      card.appendChild(err);
    }

    // Band 4: Clean, bottom-aligned single-row action bar
    const foot = document.createElement("div");
    foot.className = "holding-foot";

    const tradeBtn = document.createElement("button");
    tradeBtn.type = "button";
    tradeBtn.className = "btn sm primary";
    tradeBtn.textContent = "加减仓";
    tradeBtn.addEventListener("click", () => openHoldingTradeModal(h));
    foot.appendChild(tradeBtn);

    if (h.loss_diagnosis || h.recovery_plan) {
      const calcBtn = document.createElement("button");
      calcBtn.type = "button";
      calcBtn.className = "btn sm";
      calcBtn.textContent = h.recovery_plan ? "回本进度" : "回本策略";
      calcBtn.addEventListener("click", () => openHoldingCalcModal(h));
      foot.appendChild(calcBtn);
    }

    if (h.market === "fund") {
      const convBtn = document.createElement("button");
      convBtn.type = "button";
      convBtn.className = "btn sm";
      convBtn.textContent = "转换";
      convBtn.addEventListener("click", () => openHoldingConvertModal(h));
      foot.appendChild(convBtn);
    } else {
      const tBtn = document.createElement("button");
      tBtn.type = "button";
      tBtn.className = "btn sm";
      tBtn.textContent = "记做T";
      tBtn.addEventListener("click", () => openHoldingTModal(h));
      foot.appendChild(tBtn);
    }

    const aiDiagBtn = document.createElement("button");
    aiDiagBtn.type = "button";
    aiDiagBtn.className = "btn sm";
    aiDiagBtn.textContent = "🧠 AI研判";
    aiDiagBtn.addEventListener("click", () => runSingleHoldingAiDiagnose(h, aiDiagBtn));
    foot.appendChild(aiDiagBtn);

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn sm ghost";
    editBtn.style.marginLeft = "auto";
    editBtn.textContent = "设置";
    editBtn.addEventListener("click", () => openHoldingModal(h, false));
    foot.appendChild(editBtn);

    card.appendChild(foot);
    return card;
}

function syncHoldingFormByMarket() {
  const m = $("h-market").value;
  const isFund = m === "fund";
  $("h-kind-stock")?.classList.toggle("active", !isFund);
  $("h-kind-fund")?.classList.toggle("active", isFund);
  $("h-symbol-label").textContent = isFund ? "基金代码（6位数字）" : "股票 / ETF 代码";
  $("h-symbol").placeholder = isFund ? "如 020603 / 110011" : "如 601939 / 510300 / QQQ";
  $("h-name").placeholder = isFund ? "如 易方达优质精选（可留空自动补全）" : "如 建设银行 / 沪深300ETF（可留空）";
  $("h-date-label").textContent = isFund ? "确认日期（必填，按FIFO算7天免惩罚费）" : "买入日期（可选）";
  $("h-buy-date").required = isFund;
  $("h-cost-label").textContent = isFund ? "确认净值 / 持仓成本净值" : "买入成本价（元/股）";
  $("h-cost").placeholder = isFund ? "如 1.1303" : "如 12.05";
  $("h-shares-label").textContent = isFund ? "持有份额（份）" : "持有股数 / 份数";
  $("h-shares").placeholder = isFund ? "如 8426.34" : "如 1000（A股/ETF为100整数倍）";
  $("h-amount-label").textContent = isFund ? "买入金额（填金额自动算份额）" : "投入总金额（自动计算/可反算）";
  $("h-kind-hint").textContent = isFund
    ? "场外公募：支持填「确认净值 + 买入金额」自动算份额；后续每次加仓会按各自确认日期独立计算 FIFO 7 天免惩罚费。"
    : "股票 / ETF：按股数或份数核算成本与盈亏，默认开启目标止盈、止损线与移动止盈回撤监控。";
}

function openHoldingModal(h = {}, isNew = true) {
  $("holding-modal-title").textContent = isNew ? "记录买入（加入持仓监控）" : "编辑持仓与监控规则";
  $("h-id").value = isNew ? "" : h.id;
  $("h-market").value = h.market || "cn";
  $("h-symbol").value = h.symbol || "";
  $("h-name").value = h.name || "";
  $("h-buy-date").value = h.buy_date || new Date().toISOString().slice(0, 10);
  $("h-cost").value = h.avg_cost ?? "";
  $("h-shares").value = h.shares ?? "";
  const c = Number(h.avg_cost || 0);
  const sh = Number(h.shares || 0);
  $("h-amount").value = c > 0 && sh > 0 ? (c * sh).toFixed(2) : "";
  $("h-tp").value = h.take_profit_pct ?? (isNew ? "15" : "");
  $("h-sl").value = h.stop_loss_pct ?? (isNew ? "8" : "");
  $("h-ts").value = h.trailing_stop_pct ?? (isNew ? "5" : "");
  $("h-cooldown").value = h.cooldown_minutes || 120;
  $("h-notes").value = h.notes || "";
  $("h-enabled").checked = h.enabled !== 0 && h.enabled !== false;
  $("btn-delete-holding").hidden = isNew;
  syncHoldingFormByMarket();
  $("holding-modal").showModal();
}

async function openHoldingTradeModal(h) {
  const isFund = h.market === "fund";
  $("ht-title").textContent = `${h.name || h.symbol} · ${isFund ? "申购加仓 / 赎回减仓" : "加仓 / 减仓"}`;
  $("ht-id").value = h.id;
  $("ht-id").dataset.market = h.market || "cn";
  $("ht-side").value = "buy";
  $("ht-date").value = new Date().toISOString().slice(0, 10);
  $("ht-date-label").textContent = isFund ? "确认日期（独立起算 FIFO 7 天）" : "交易日期";
  $("ht-price-label").textContent = isFund ? "确认净值" : "成交价（元/股）";
  $("ht-shares-label").textContent = isFund ? "变动份额（份）" : "变动股数 / 份数";
  $("ht-amount-label").textContent = isFund ? "申购/赎回金额（可反算份额）" : "变动金额（可反算股数）";
  $("ht-price").value = h.last_price ?? h.avg_cost ?? "";
  $("ht-shares").value = "";
  $("ht-amount").value = "";
  $("ht-note").value = "";
  const txnsBox = $("ht-txns-list");
  txnsBox.replaceChildren();
  const lotsBox = $("ht-lots-list");
  if (lotsBox) {
    lotsBox.replaceChildren();
    if (h.market === "fund" && h.fund_lots && h.fund_lots.lots && h.fund_lots.lots.length) {
      $("ht-lots-wrap").hidden = false;
      lotsBox.appendChild(
        makeTable(
          ["买入日期", "剩余份额", "已持有", "7天免惩罚费状态"],
          h.fund_lots.lots.map((l) => [
            l.buy_date,
            l.shares,
            `${l.days_held} 天`,
            l.free ? "✅ 已满7天(免1.5%费)" : `⏳ ${l.unlock_date} 解锁(差${l.days_left}天)`,
          ]),
        ),
      );
    } else if ($("ht-lots-wrap")) {
      $("ht-lots-wrap").hidden = true;
    }
  }
  $("holding-trade-modal").showModal();
  try {
    const res = await api(`/api/holdings/${h.id}/txns`);
    const txns = res.txns || [];
    if (!txns.length) {
      txnsBox.textContent = "暂无记录";
    } else {
      txnsBox.appendChild(
        makeTable(
          ["日期", "方向", "成交价", "份额", "备注", "操作"],
          txns.slice(0, 20).map((t) => {
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn sm danger";
            delBtn.textContent = "删除";
            delBtn.addEventListener("click", async () => {
              if (!confirm(`确定删除 ${t.txn_date} 这笔 ${t.side === "buy" ? "买入" : "卖出"} ${t.shares} 份记录？系统将自动重算份额与均价。`)) {
                return;
              }
              try {
                const delRes = await api(`/api/holdings/${h.id}/txns/${t.id}`, { method: "DELETE" });
                toast("已删除该笔记录并自动重算持仓均价");
                await loadState();
                const updated = (delRes.holdings || []).find((x) => x.id === h.id) || delRes.holding;
                if (updated) openHoldingTradeModal(updated);
                else $("holding-trade-modal").close();
              } catch (err) {
                toast(err.message, true);
              }
            });
            return [
              t.txn_date,
              t.side === "buy" ? "买入/加仓" : "卖出/减仓",
              t.price,
              t.shares,
              t.note || "—",
              delBtn,
            ];
          }),
        ),
      );
    }
  } catch {
    txnsBox.textContent = "加载记录失败";
  }
}

$("btn-new-holding")?.addEventListener("click", () => openHoldingModal({}, true));
$("btn-close-holding")?.addEventListener("click", () => $("holding-modal").close());
$("btn-close-ht")?.addEventListener("click", () => $("holding-trade-modal").close());

$("h-kind-stock")?.addEventListener("click", () => {
  if ($("h-market").value === "fund") $("h-market").value = "cn";
  syncHoldingFormByMarket();
});
$("h-kind-fund")?.addEventListener("click", () => {
  $("h-market").value = "fund";
  syncHoldingFormByMarket();
});
$("h-market")?.addEventListener("change", syncHoldingFormByMarket);

function _syncAmountToShares(costId, sharesId, amountId, isFund) {
  const px = Number($(costId).value);
  const amt = Number($(amountId).value);
  if (px > 0 && amt > 0) {
    $(sharesId).value = isFund ? (amt / px).toFixed(2) : String(Math.floor(amt / px));
  }
}
function _syncSharesToAmount(costId, sharesId, amountId) {
  const px = Number($(costId).value);
  const sh = Number($(sharesId).value);
  if (px > 0 && sh > 0) {
    $(amountId).value = (px * sh).toFixed(2);
  }
}

$("h-amount")?.addEventListener("input", () => _syncAmountToShares("h-cost", "h-shares", "h-amount", $("h-market").value === "fund"));
$("h-shares")?.addEventListener("input", () => _syncSharesToAmount("h-cost", "h-shares", "h-amount"));
$("h-cost")?.addEventListener("input", () => {
  if ($("h-shares").value) _syncSharesToAmount("h-cost", "h-shares", "h-amount");
  else if ($("h-amount").value) _syncAmountToShares("h-cost", "h-shares", "h-amount", $("h-market").value === "fund");
});

$("ht-amount")?.addEventListener("input", () => _syncAmountToShares("ht-price", "ht-shares", "ht-amount", $("ht-id").dataset.market === "fund"));
$("ht-shares")?.addEventListener("input", () => _syncSharesToAmount("ht-price", "ht-shares", "ht-amount"));
$("ht-price")?.addEventListener("input", () => {
  if ($("ht-shares").value) _syncSharesToAmount("ht-price", "ht-shares", "ht-amount");
  else if ($("ht-amount").value) _syncAmountToShares("ht-price", "ht-shares", "ht-amount", $("ht-id").dataset.market === "fund");
});

async function runPortfolioAiDiagnose(btn) {
  const origText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "整体研判中…";
  }
  try {
    const res = await api("/api/brain/holdings/diagnose-portfolio", { method: "POST" });
    const pd = res.portfolio_diagnosis || {};
    toast(`AI 整体持仓研判完成：${pd.overall_label || "已更新"}`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
}

function renderPortfolioAiBox(container, activeHoldings) {
  if (!container) return;
  container.replaceChildren();
  if (!activeHoldings || !activeHoldings.length) return;

  const pd = state.portfolio_ai_diagnosis;
  if (!pd) {
    const promptBox = document.createElement("div");
    promptBox.className = "ai-holding-tip";
    const head = document.createElement("div");
    head.className = "ai-holding-tip-head";
    const title = document.createElement("span");
    title.className = "ai-holding-tip-title";
    title.textContent = "🧭 AI 整体持仓研判（区分 A股/场内 与 场外公募基金）";
    const goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.className = "ai-holding-tip-link";
    goBtn.textContent = "立即生成";
    goBtn.addEventListener("click", () => runPortfolioAiDiagnose(goBtn));
    head.append(title, goBtn);
    const sub = document.createElement("div");
    sub.className = "ai-holding-tip-body";
    sub.textContent = "点击「立即生成」或顶部「🧭 AI 整体研判」，由大模型从组合集中度、A股/场内策略与场外基金7天定投框架分别给出研判与调仓建议。";
    promptBox.append(head, sub);
    container.appendChild(promptBox);
    return;
  }

  const box = document.createElement("div");
  box.className = `ai-holding-tip${pd.overall_stance === "high_risk" ? " blocked" : ""}`;

  const head = document.createElement("div");
  head.className = "ai-holding-tip-head";
  const title = document.createElement("span");
  title.className = "ai-holding-tip-title";
  const confTxt = pd.confidence != null ? ` · 置信${Math.round(Number(pd.confidence) * 100)}%` : "";
  const timeTxt = pd.as_of ? ` · ${pd.as_of}` : "";
  title.textContent = `🧭 AI 整体持仓研判：${pd.overall_label || "组合研判"}${confTxt}${timeTxt}`;
  const reBtn = document.createElement("button");
  reBtn.type = "button";
  reBtn.className = "ai-holding-tip-link";
  reBtn.textContent = "重新研判";
  reBtn.addEventListener("click", () => runPortfolioAiDiagnose(reBtn));
  head.append(title, reBtn);
  box.appendChild(head);

  const bd = pd.breakdown || {};
  if (bd.a_share || bd.fund) {
    const aStats = bd.a_share || {};
    const fStats = bd.fund || {};
    const bdLine = document.createElement("div");
    bdLine.className = "holding-rules-line";
    bdLine.style.marginTop = "4px";
    const parts = [];
    if (aStats.count != null) {
      parts.push(`📈 A股/场内 ${aStats.count}只 · 占比 ${aStats.weight_pct ?? 0}% · 盈亏 ${fmtPct(aStats.pnl_pct ?? 0)}`);
    }
    if (fStats.count != null) {
      parts.push(`🏦 场外基金 ${fStats.count}只 · 占比 ${fStats.weight_pct ?? 0}% · 盈亏 ${fmtPct(fStats.pnl_pct ?? 0)}`);
    }
    bdLine.textContent = parts.join("  |  ");
    box.appendChild(bdLine);
  }

  if (pd.overall_summary) {
    const sum = document.createElement("div");
    sum.className = "ai-holding-tip-body";
    sum.style.marginTop = "6px";
    sum.textContent = pd.overall_summary;
    box.appendChild(sum);
  }

  // Split panels for A-share/exchange vs Off-exchange mutual funds
  const splitGrid = document.createElement("div");
  splitGrid.style.display = "grid";
  splitGrid.style.gridTemplateColumns = holdingsAssetFilter === "all" ? "repeat(auto-fit, minmax(260px, 1fr))" : "1fr";
  splitGrid.style.gap = "10px";
  splitGrid.style.marginTop = "8px";

  const _buildBucketCard = (icon, heading, view) => {
    const card = document.createElement("div");
    card.style.padding = "8px 10px";
    card.style.borderRadius = "8px";
    card.style.background = "rgba(127, 127, 127, 0.08)";
    const h = document.createElement("div");
    h.className = "ai-holding-tip-title";
    h.textContent = `${icon} ${heading}：${view?.label || "观望"}`;
    card.appendChild(h);
    if (view?.summary) {
      const s = document.createElement("div");
      s.className = "ai-holding-tip-body";
      s.style.marginTop = "4px";
      s.textContent = view.summary;
      card.appendChild(s);
    }
    if (view?.actions && view.actions.length) {
      const a = document.createElement("div");
      a.className = "item-sub";
      a.style.marginTop = "4px";
      a.textContent = `建议：${view.actions.join("；")}`;
      card.appendChild(a);
    }
    return card;
  };

  if (holdingsAssetFilter !== "fund" && pd.a_share_view) {
    splitGrid.appendChild(_buildBucketCard("📈", "A股 / 场内股票与ETF", pd.a_share_view));
  }
  if (holdingsAssetFilter !== "stock" && pd.fund_view) {
    splitGrid.appendChild(_buildBucketCard("🏦", "场外公募基金", pd.fund_view));
  }
  if (splitGrid.childElementCount > 0) {
    box.appendChild(splitGrid);
  }

  if (pd.rebalance_suggestions && pd.rebalance_suggestions.length) {
    const reb = document.createElement("div");
    reb.className = "ai-holding-tip-body";
    reb.style.marginTop = "8px";
    reb.textContent = `⚖️ 组合调仓建议：${pd.rebalance_suggestions.join("；")}`;
    box.appendChild(reb);
  }
  if (pd.risk_warning) {
    const rw = document.createElement("div");
    rw.className = "item-sub";
    rw.style.marginTop = "4px";
    rw.textContent = `风险提示：${pd.risk_warning}`;
    box.appendChild(rw);
  }
  container.appendChild(box);
}

$("btn-ai-diagnose-portfolio")?.addEventListener("click", async () => {
  await runPortfolioAiDiagnose($("btn-ai-diagnose-portfolio"));
});

async function runSingleHoldingAiDiagnose(h, btn) {
  const origText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "研判中…";
  }
  try {
    const res = await api(`/api/brain/holdings/${h.id}/diagnose`, {
      method: "POST",
      body: JSON.stringify({ refresh_quote: false }),
    });
    const d = res.diagnosis || {};
    toast(`${h.name || h.symbol} AI 研判完成：${d.action_label || d.action || "已更新"}`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
}

$("btn-ai-diagnose-holdings")?.addEventListener("click", async () => {
  const btn = $("btn-ai-diagnose-holdings");
  btn.disabled = true;
  btn.textContent = "AI 研判中…";
  try {
    const res = await api("/api/brain/holdings/diagnose-all", {
      method: "POST",
      body: JSON.stringify({ refresh_quote: false }),
    });
    const errPart = res.errors && res.errors.length ? `，失败 ${res.errors.length} 只` : "";
    toast(`AI 持仓研判完成：成功 ${res.count || 0} 只${errPart}`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "🧠 AI 研判全部";
  }
});

$("btn-refresh-holdings")?.addEventListener("click", async () => {
  const btn = $("btn-refresh-holdings");
  btn.disabled = true;
  btn.textContent = "刷新中…";
  try {
    const res = await api("/api/holdings/refresh", { method: "POST" });
    toast(`持仓刷新完成：检查 ${res.result.checked} 只，触发 ${res.result.triggered} 条提醒`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新持仓";
  }
});

$("holding-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = $("h-id").value;
  const payload = {
    market: $("h-market").value,
    symbol: $("h-symbol").value.trim(),
    name: $("h-name").value.trim(),
    buy_date: $("h-buy-date").value,
    avg_cost: Number($("h-cost").value),
    shares: Number($("h-shares").value),
    take_profit_pct: $("h-tp").value === "" ? null : Number($("h-tp").value),
    stop_loss_pct: $("h-sl").value === "" ? null : Number($("h-sl").value),
    trailing_stop_pct: $("h-ts").value === "" ? null : Number($("h-ts").value),
    cooldown_minutes: Number($("h-cooldown").value || 120),
    notes: $("h-notes").value.trim(),
    enabled: $("h-enabled").checked,
  };
  try {
    if (id) {
      await api(`/api/holdings/${id}`, { method: "PUT", body: JSON.stringify(payload) });
      toast("持仓与监控规则已更新");
    } else {
      await api("/api/holdings", { method: "POST", body: JSON.stringify(payload) });
      toast("已记录买入并加入持仓监控");
    }
    $("holding-modal").close();
    await loadState();
    renderDiscover();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-delete-holding")?.addEventListener("click", async () => {
  const id = $("h-id").value;
  if (!id || !window.confirm("确定删除这条持仓记录及其加减仓流水？")) return;
  try {
    await api(`/api/holdings/${id}`, { method: "DELETE" });
    $("holding-modal").close();
    toast("已删除持仓记录");
    await loadState();
    renderDiscover();
  } catch (err) {
    toast(err.message, true);
  }
});

$("holding-trade-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = $("ht-id").value;
  try {
    await api(`/api/holdings/${id}/trade`, {
      method: "POST",
      body: JSON.stringify({
        side: $("ht-side").value,
        txn_date: $("ht-date").value,
        price: Number($("ht-price").value),
        shares: Number($("ht-shares").value),
        note: $("ht-note").value.trim(),
      }),
    });
    $("holding-trade-modal").close();
    toast("加减仓记录已保存");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

let lastHoldingSim = null;

function openHoldingCalcModal(h) {
  lastHoldingSim = null;
  const isFund = h.market === "fund";
  $("hc-title").textContent = `${h.name || h.symbol} · ${isFund ? "基金亏损诊断与回本策略" : "亏损诊断与补仓试算"}`;
  $("hc-id").value = h.id;
  $("hc-id").dataset.market = h.market || "cn";
  $("hc-mode").value = "forward";
  $("hc-amount-wrap").hidden = false;
  $("hc-target-wrap").hidden = true;
  if ($("hc-amount-label")) $("hc-amount-label").textContent = isFund ? "计划申购金额（RMB）" : "计划补仓金额（RMB）";
  if ($("hc-price-label")) $("hc-price-label").textContent = isFund ? "预估净值（默认最新净值）" : "预计补仓价（默认现价）";
  if ($("hc-fee-wrap")) $("hc-fee-wrap").hidden = !isFund;
  if ($("hc-fee-rate")) $("hc-fee-rate").value = isFund ? "0" : "";
  $("hc-amount").value = Math.max(500, Math.round((h.cost_amount || 2000) * 0.5));
  $("hc-target-loss").value = h.pnl_pct != null ? Math.max(1, (Math.abs(h.pnl_pct) / 2).toFixed(1)) : "5";
  $("hc-price").value = h.last_price ?? h.avg_cost ?? "";
  $("hc-result").hidden = true;
  $("hc-result").replaceChildren();
  $("btn-hc-apply").hidden = true;

  const diagEl = $("hc-diagnosis");
  const presetsBox = $("hc-presets");
  presetsBox.replaceChildren();
  const ld = h.loss_diagnosis;
  const activePlan = h.recovery_plan;
  const activeProg = h.recovery_progress;

  const _adoptPlan = async (planKey) => {
    try {
      const res = await api(`/api/holdings/${h.id}/recovery-plan`, {
        method: "POST",
        body: JSON.stringify({ plan_key: planKey }),
      });
      toast("已采纳回本计划并开启关键点 Bark 盯盘");
      await loadState();
      const refreshed = (res.holdings || []).find((x) => x.id === h.id) || res.holding;
      if (refreshed) openHoldingCalcModal(refreshed);
    } catch (err) {
      toast(err.message, true);
    }
  };

  if (ld) {
    diagEl.hidden = false;
    diagEl.className = `rec-box ${ld.tone || "neutral"}`;
    diagEl.replaceChildren();
    const head = document.createElement("div");
    head.className = "rec-score";
    head.textContent = `${ld.verdict_label}（${ld.severity} · 回本需涨 +${ld.breakeven_gain_pct}%）`;
    const sug = document.createElement("div");
    sug.className = "rec-summary";
    sug.textContent = ld.suggestion;
    const rs = document.createElement("div");
    rs.className = "rec-reasons";
    if (ld.profile_label) {
      const ptag = document.createElement("span");
      ptag.className = "rec-reason";
      ptag.textContent = `规则：${ld.profile_label}`;
      rs.appendChild(ptag);
    }
    for (const r of ld.reasons || []) {
      const tag = document.createElement("span");
      tag.className = "rec-reason";
      tag.textContent = r;
      rs.appendChild(tag);
    }
    diagEl.append(head, sug, rs);
  } else if (activePlan) {
    diagEl.hidden = false;
    diagEl.className = "rec-box good";
    diagEl.replaceChildren();
    const head = document.createElement("div");
    head.className = "rec-score";
    head.textContent = "🎉 当前持仓已浮盈回本";
    const sug = document.createElement("div");
    sug.className = "rec-summary";
    sug.textContent = "原回本计划已达成，你可以点击下方「结束计划」清理盯盘状态。";
    diagEl.append(head, sug);
  } else {
    diagEl.hidden = true;
  }

  // Active recovery plan progress & interactive milestone checklist
  if (activePlan && activeProg) {
    const ah = document.createElement("div");
    ah.className = "sub-head";
    ah.style.display = "flex";
    ah.style.justifyContent = "space-between";
    ah.style.alignItems = "center";
    const ahTxt = document.createElement("span");
    ahTxt.textContent = `📌 正在执行：${activePlan.short_title}（${activeProg.done_steps}/${activeProg.total_steps} 步 · 回本进度 ${activeProg.breakeven_progress_pct}%）`;
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn sm ghost";
    cancelBtn.textContent = activeProg.recovered ? "结束计划" : "取消盯盘";
    cancelBtn.addEventListener("click", async () => {
      try {
        await api(`/api/holdings/${h.id}/recovery-plan`, { method: "DELETE" });
        toast("已结束回本计划");
        await loadState();
        const refreshed = (state.holdings || []).find((x) => x.id === h.id);
        if (refreshed && refreshed.loss_diagnosis) openHoldingCalcModal(refreshed);
        else $("holding-calc-modal").close();
      } catch (err) {
        toast(err.message, true);
      }
    });
    ah.append(ahTxt, cancelBtn);

    const aBox = document.createElement("div");
    const aTone = activeProg.status === "recovered" ? "good" : (activeProg.status === "triggered" || activeProg.status === "blocked_7d") ? "warn" : "neutral";
    aBox.className = `rec-box ${aTone}`;
    aBox.style.marginBottom = "12px";

    const aSummary = document.createElement("div");
    aSummary.className = "rec-score";
    aSummary.textContent = activeProg.summary;

    const aMeter = document.createElement("div");
    aMeter.className = "meter";
    aMeter.style.margin = "6px 0 10px";
    const aFill = document.createElement("div");
    aFill.className = "meter-fill " + (activeProg.recovered ? "low" : activeProg.status === "triggered" ? "high" : "");
    aFill.style.width = `${Math.min(100, Math.max(4, Math.max(activeProg.breakeven_progress_pct || 0, activeProg.steps_pct || 0)))}%`;
    aMeter.appendChild(aFill);

    aBox.append(aSummary, aMeter);

    for (const stp of activeProg.steps || []) {
      const row = document.createElement("div");
      row.style.display = "flex";
      row.style.justifyContent = "space-between";
      row.style.alignItems = "center";
      row.style.gap = "8px";
      row.style.padding = "6px 0";
      row.style.borderTop = "1px solid var(--border)";

      const info = document.createElement("div");
      info.style.fontSize = "13px";
      const op = stp.direction === "lte" ? "≤" : "≥";
      const qtyTxt = stp.amount ? ` · 约 ¥${stp.amount}` : (stp.shares ? ` · 约 ${stp.shares} 份` : "");
      let statusTxt = "";
      if (stp.done) statusTxt = ` ✅ 已完成${stp.done_at ? ` (${stp.done_at})` : ""}`;
      else if (stp.triggered) statusTxt = " 🔔 已触达！";
      else if (stp.blocked_7d) statusTxt = " ⏳ 已到价但未满7天";
      else if (stp.distance_pct != null) statusTxt = `（距目标 ${stp.distance_pct > 0 ? "+" : ""}${stp.distance_pct}%）`;

      info.textContent = `${stp.label} · 目标 ${op}${stp.target_price}${qtyTxt}${statusTxt}`;
      if (stp.done) info.style.opacity = "0.65";

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = stp.done ? "btn sm ghost" : (stp.triggered ? "btn sm primary" : "btn sm");
      toggleBtn.textContent = stp.done ? "撤销" : "标记已完成";
      toggleBtn.addEventListener("click", async () => {
        try {
          const res = await api(`/api/holdings/${h.id}/recovery-plan/step`, {
            method: "POST",
            body: JSON.stringify({ step_id: stp.id, done: !stp.done }),
          });
          toast(stp.done ? "已撤销完成状态" : "已打卡完成该步骤");
          await loadState();
          const refreshed = (res.holdings || []).find((x) => x.id === h.id) || res.holding;
          if (refreshed) openHoldingCalcModal(refreshed);
        } catch (err) {
          toast(err.message, true);
        }
      });

      row.append(info, toggleBtn);
      aBox.appendChild(row);
    }
    presetsBox.append(ah, aBox);
  }

  if (ld) {
    const _makeAdoptBtn = (planKey) => {
      const isCurrent = activePlan && activePlan.plan_key === planKey;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = isCurrent ? "btn sm" : "btn sm primary";
      btn.textContent = isCurrent ? "✓ 正在盯盘此方案" : "采纳并开启盯盘";
      btn.disabled = !!isCurrent;
      if (!isCurrent) btn.addEventListener("click", () => _adoptPlan(planKey));
      return btn;
    };

    if (ld.best_plan) {
      const aiWrap = document.createElement("div");
      aiWrap.className = "ai-holding-tip";
      aiWrap.style.marginBottom = "10px";
      const aiHead = document.createElement("div");
      aiHead.className = "ai-holding-tip-head";
      const aiTitle = document.createElement("span");
      aiTitle.className = "ai-holding-tip-title";
      aiTitle.textContent = "🧠 AI 复核回本策略（按需调用大模型）";
      const aiBtn = document.createElement("button");
      aiBtn.type = "button";
      aiBtn.className = "btn sm primary";
      aiBtn.textContent = "让 AI 复核并定制方案";
      aiHead.append(aiTitle, aiBtn);
      aiWrap.appendChild(aiHead);

      const aiBody = document.createElement("div");
      aiBody.className = "ai-holding-tip-body";
      if (h.ai_holding_diagnosis) {
      const d = h.ai_holding_diagnosis;
      const dBox = document.createElement("div");
      dBox.className = `ai-holding-tip${(d.guardrail_notes && d.guardrail_notes.length) ? " blocked" : ""}`;
      const dHead = document.createElement("div");
      dHead.className = "ai-holding-tip-head";
      const dTitle = document.createElement("span");
      dTitle.className = "ai-holding-tip-title";
      const dConf = d.confidence != null ? ` · 置信${Math.round(Number(d.confidence) * 100)}%` : "";
      const dTime = d.as_of ? ` · ${d.as_of}` : "";
      dTitle.textContent = `🤖 AI持仓研判：${d.action_label || d.action}${dConf}${dTime}`;
      const reBtn = document.createElement("button");
      reBtn.type = "button";
      reBtn.className = "ai-holding-tip-link";
      reBtn.textContent = "重新研判";
      reBtn.addEventListener("click", () => runSingleHoldingAiDiagnose(h, reBtn));
      dHead.append(dTitle, reBtn);
      dBox.appendChild(dHead);

      if (d.summary) {
        const sLine = document.createElement("div");
        sLine.className = "ai-holding-tip-body";
        sLine.textContent = d.summary;
        dBox.appendChild(sLine);
      }
      if (d.action_plan && d.action_plan.length) {
        const pLine = document.createElement("div");
        pLine.className = "ai-holding-tip-body";
        pLine.textContent = `执行建议：${d.action_plan.join("；")}`;
        dBox.appendChild(pLine);
      }
      if (d.risk_warning) {
        const wLine = document.createElement("div");
        wLine.className = "item-sub";
        wLine.textContent = `风险提示：${d.risk_warning}`;
        dBox.appendChild(wLine);
      }
      card.appendChild(dBox);
    }

    if (h.ai_decision) {
        const d = h.ai_decision;
        aiBody.textContent = `最新 AI 投委会参考：${d.action_label || d.action}${d.t_buy_ref || d.t_sell_ref || d.t_buyback_ref ? `（买入区间 ${d.t_buy_ref || "—"} / 卖出区间 ${d.t_sell_ref || "—"}${d.t_buyback_ref ? ` · 接回目标价 ${d.t_buyback_ref}` : ""}）` : ""} · ${d.reason || ""}`;
      } else {
        aiBody.textContent = "下方「当前最优回本策略」由确定性规则计算；点击右侧按钮可让大模型结合你的仓位集中度、走势与做T区间进行复核与定制。";
      }
      aiWrap.appendChild(aiBody);

      aiBtn.addEventListener("click", async () => {
        aiBtn.disabled = true;
        aiBtn.textContent = "AI 分析中…";
        try {
          const res = await api(`/api/brain/holdings/${h.id}/review-recovery`, { method: "POST" });
          aiBody.replaceChildren();

          const topLine = document.createElement("div");
          topLine.style.display = "flex";
          topLine.style.justifyContent = "space-between";
          topLine.style.alignItems = "center";
          topLine.style.gap = "8px";
          topLine.style.flexWrap = "wrap";
          topLine.style.margin = "4px 0";

          const verdictEl = document.createElement("strong");
          const confTxt = res.confidence != null ? ` · 置信 ${Math.round(res.confidence * 100)}%` : "";
          verdictEl.textContent = `${res.verdict_label} → 推荐：${res.recommended_plan_title || res.recommended_plan_key}${confTxt}`;
          topLine.appendChild(verdictEl);
          if (res.recommended_plan_key) {
            const adoptAiBtn = _makeAdoptBtn(res.recommended_plan_key);
            if (!adoptAiBtn.disabled) adoptAiBtn.textContent = "采纳 AI 推荐方案";
            topLine.appendChild(adoptAiBtn);
          }
          aiBody.appendChild(topLine);

          if (res.summary) {
            const sumEl = document.createElement("div");
            sumEl.textContent = res.summary;
            aiBody.appendChild(sumEl);
          }
          if (Array.isArray(res.action_steps) && res.action_steps.length) {
            const ol = document.createElement("ol");
            ol.style.margin = "6px 0 4px 18px";
            ol.style.padding = "0";
            for (const step of res.action_steps) {
              const li = document.createElement("li");
              li.textContent = step;
              ol.appendChild(li);
            }
            aiBody.appendChild(ol);
          }
          if (res.risk_warning) {
            const warnEl = document.createElement("div");
            warnEl.className = "item-err";
            warnEl.style.marginTop = "4px";
            warnEl.textContent = `⚠️ 风险底线：${res.risk_warning}`;
            aiBody.appendChild(warnEl);
          }
          const metaEl = document.createElement("div");
          metaEl.className = "item-sub";
          metaEl.style.marginTop = "4px";
          metaEl.textContent = `当前占总持仓 ${res.weight_pct}% · 模型 ${res.model} · ${(res.latency_ms / 1000).toFixed(1)}s · ${res.total_tokens} tokens`;
          aiBody.appendChild(metaEl);
          toast("AI 回本策略复核完成");
        } catch (err) {
          toast(err.message, true);
        } finally {
          aiBtn.disabled = false;
          aiBtn.textContent = "重新 AI 复核";
        }
      });
      presetsBox.appendChild(aiWrap);

      const bh = document.createElement("div");
      bh.className = "sub-head";
      bh.textContent = "🏆 当前最优回本策略（规则首选执行）";
      const bBox = document.createElement("div");
      bBox.className = "rec-box good";
      bBox.style.marginBottom = "10px";
      const bTop = document.createElement("div");
      bTop.style.display = "flex";
      bTop.style.justifyContent = "space-between";
      bTop.style.alignItems = "center";
      bTop.style.gap = "8px";
      const bt = document.createElement("div");
      bt.className = "rec-score";
      bt.textContent = `🏆 最优首选 · ${ld.best_plan.title}`;
      bTop.append(bt, _makeAdoptBtn(ld.best_plan.key));
      const bw = document.createElement("div");
      bw.className = "item-sub";
      bw.textContent = `为什么选它：${ld.best_plan.why_best}`;
      const bs = document.createElement("div");
      bs.className = "rec-summary";
      bs.textContent = ld.best_plan.steps;
      bBox.append(bTop, bw, bs);
      presetsBox.append(bh, bBox);
    }
    const otherPlans = (ld.recovery_plans || []).filter((p) => !p.is_best);
    if (otherPlans.length) {
      const rh = document.createElement("div");
      rh.className = "sub-head";
      rh.textContent = isFund
        ? "其他备选策略（公募基金规则）"
        : (ld.strategy_profile === "overseas"
          ? "其他备选策略（港美股 T+0 规则）"
          : "其他备选策略");
      presetsBox.appendChild(rh);
      for (const plan of otherPlans) {
        const pBox = document.createElement("div");
        pBox.className = "rec-box " + (plan.recommended ? "good" : "neutral");
        pBox.style.marginBottom = "8px";
        const pTop = document.createElement("div");
        pTop.style.display = "flex";
        pTop.style.justifyContent = "space-between";
        pTop.style.alignItems = "center";
        pTop.style.gap = "8px";
        const pt = document.createElement("div");
        pt.className = "rec-score";
        pt.textContent = (plan.recommended ? "⭐ 备选推荐 · " : "") + plan.title;
        pTop.append(pt, _makeAdoptBtn(plan.key));
        const pf = document.createElement("div");
        pf.className = "item-sub";
        pf.textContent = plan.fit;
        const ps = document.createElement("div");
        ps.className = "rec-summary";
        ps.textContent = plan.steps;
        pBox.append(pTop, pf, ps);
        presetsBox.appendChild(pBox);
      }
    }
    if (ld.presets && ld.presets.length) {
      const ph = document.createElement("div");
      ph.className = "sub-head";
      ph.textContent = "按现价补仓 3 档参考方案";
      presetsBox.append(
        ph,
        makeTable(
          ["方案", "补仓金额", "新增份额", "新成本价", "新浮亏", "新回本需涨"],
          ld.presets.map((p) => [
            p.label,
            `¥${p.add_amount}`,
            p.add_shares,
            `${p.old_avg_cost} → ${p.new_avg_cost}`,
            `${p.new_pnl_pct}%`,
            `+${p.new_breakeven_pct}%`,
          ]),
        ),
      );
    }
  }
  $("holding-calc-modal").showModal();
}

$("btn-close-hc")?.addEventListener("click", () => $("holding-calc-modal").close());

$("hc-mode")?.addEventListener("change", (e) => {
  const isRev = e.target.value === "reverse";
  $("hc-amount-wrap").hidden = isRev;
  $("hc-target-wrap").hidden = !isRev;
});

$("hc-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const hid = $("hc-id").value;
  const mode = $("hc-mode").value;
  const payload = { add_price: $("hc-price").value ? Number($("hc-price").value) : null };
  if ($("hc-id").dataset.market === "fund" && $("hc-fee-rate") && $("hc-fee-rate").value !== "") {
    payload.fee_rate_pct = Number($("hc-fee-rate").value);
  }
  if (mode === "reverse") {
    payload.target_loss_pct = Number($("hc-target-loss").value);
  } else {
    payload.add_amount = Number($("hc-amount").value);
  }
  try {
    const res = await api(`/api/holdings/${hid}/simulate-add`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const sim = res.simulation;
    lastHoldingSim = { holding_id: hid, sim };
    const box = $("hc-result");
    box.hidden = false;
    box.replaceChildren();
    const sum = document.createElement("div");
    sum.className = "bt-summary";
    const feeSub = sim.fee_amount > 0
      ? `${sim.add_shares} 份 @ ${sim.add_price}（含费 ¥${sim.fee_amount}）`
      : `${sim.add_shares} 份 @ ${sim.add_price}`;
    sum.append(
      statBox("需补仓金额 / 份额", `¥${sim.add_amount}`, feeSub),
      statBox("摊薄后新成本", String(sim.new_avg_cost), `原 ${sim.old_avg_cost}（降幅 ${sim.cost_drop_pct}%）`),
      statBox("补仓后浮亏", `${sim.new_pnl_pct}%`, `原 ${sim.old_pnl_pct}%`),
      statBox("新回本需涨幅", `+${sim.new_breakeven_pct}%`, `原 +${sim.old_breakeven_pct}%`),
    );
    box.appendChild(sum);
    if (sim.warnings && sim.warnings.length) {
      const w = document.createElement("div");
      w.className = "rec-box warn";
      w.style.marginTop = "8px";
      w.textContent = `风控提示：${sim.warnings.join("；")}`;
      box.appendChild(w);
    }
    $("btn-hc-apply").hidden = false;
  } catch (err) {
    toast(err.message, true);
  }
});

$("btn-hc-apply")?.addEventListener("click", async () => {
  if (!lastHoldingSim) return;
  const { holding_id, sim } = lastHoldingSim;
  try {
    await api(`/api/holdings/${holding_id}/trade`, {
      method: "POST",
      body: JSON.stringify({
        side: "buy",
        shares: sim.add_shares,
        price: sim.add_price,
        note: `补仓试算执行（摊薄成本至 ${sim.new_avg_cost}）`,
      }),
    });
    $("holding-calc-modal").close();
    toast("已按试算方案记录加仓");
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

let convertSourceHolding = null;

function _updateConvertPreview() {
  const sh = Number($("hconv-shares").value || 0);
  const fNav = Number($("hconv-from-nav").value || 0);
  const tNav = Number($("hconv-to-nav").value || 0);
  const fee = Math.max(0, Number($("hconv-fee").value || 0));
  const preview = $("hconv-preview");
  if (sh > 0 && fNav > 0) {
    const gross = sh * fNav;
    const net = Math.max(0, gross - fee);
    if (tNav > 0 && document.activeElement !== $("hconv-to-shares")) {
      $("hconv-to-shares").value = (net / tNav).toFixed(2);
    }
    const freeSh = Number(convertSourceHolding?.fund_lots?.free_shares ?? 0);
    const penSh = Math.max(0, sh - freeSh);
    const penWarn = penSh > 0.005 ? ` · ⚠️ 其中 ${penSh.toFixed(2)} 份未满7天（可能产生1.5%惩罚费）` : " · ✅ 全部在免惩罚费份额内";
    preview.textContent = `转出总额 ¥${gross.toFixed(2)} - 费用 ¥${fee.toFixed(2)} = 净转入 ¥${net.toFixed(2)}${penWarn}`;
  } else {
    preview.textContent = "";
  }
}

function openHoldingConvertModal(h) {
  convertSourceHolding = h;
  $("hconv-title").textContent = `${h.name || h.symbol}（${h.symbol}）· 基金转换`;
  $("hconv-id").value = h.id;
  const fl = h.fund_lots || {};
  const freeSh = Number(fl.free_shares || 0);
  const lockedSh = Number(fl.locked_shares || 0);
  const info = $("hconv-info");
  info.className = "rec-box " + (freeSh > 0 ? "good" : "warn");
  info.textContent = freeSh > 0
    ? `当前共持有 ${h.shares} 份：其中 ${freeSh} 份已满 7 天免惩罚费，${lockedSh} 份未满 7 天。转换将按 FIFO 优先转出最早买入批次，转入新基金后重新起算 7 天。`
    : `当前持有 ${h.shares} 份均未满 7 天（下批解锁日 ${fl.next_unlock_date || "—"}），现在转出将产生 1.5% 短期赎回惩罚费。`;

  $("btn-hconv-free").hidden = freeSh <= 0;
  $("hconv-shares").value = freeSh > 0 ? String(freeSh) : String(h.shares);
  $("hconv-from-nav").value = h.last_price ?? h.avg_cost ?? "";
  $("hconv-date").value = new Date().toISOString().slice(0, 10);
  $("hconv-to-symbol").value = "";
  $("hconv-to-name").value = "";
  $("hconv-to-nav").value = "";
  $("hconv-fee").value = "0";
  $("hconv-to-shares").value = "";
  $("hconv-note").value = "";
  _updateConvertPreview();
  $("holding-convert-modal").showModal();
}

$("btn-close-hconv")?.addEventListener("click", () => $("holding-convert-modal").close());
$("btn-hconv-free")?.addEventListener("click", () => {
  const freeSh = Number(convertSourceHolding?.fund_lots?.free_shares || 0);
  if (freeSh > 0) {
    $("hconv-shares").value = String(freeSh);
    _updateConvertPreview();
  }
});
$("btn-hconv-all")?.addEventListener("click", () => {
  if (convertSourceHolding) {
    $("hconv-shares").value = String(convertSourceHolding.shares);
    _updateConvertPreview();
  }
});
for (const id of ["hconv-shares", "hconv-from-nav", "hconv-to-nav", "hconv-fee"]) {
  $(id)?.addEventListener("input", _updateConvertPreview);
}

$("holding-convert-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const hid = $("hconv-id").value;
  try {
    const res = await api(`/api/holdings/${hid}/convert`, {
      method: "POST",
      body: JSON.stringify({
        to_symbol: $("hconv-to-symbol").value.trim(),
        to_name: $("hconv-to-name").value.trim(),
        convert_shares: Number($("hconv-shares").value),
        from_nav: Number($("hconv-from-nav").value),
        to_nav: Number($("hconv-to-nav").value),
        to_shares: $("hconv-to-shares").value ? Number($("hconv-to-shares").value) : null,
        fee: Number($("hconv-fee").value || 0),
        txn_date: $("hconv-date").value,
        note: $("hconv-note").value.trim(),
      }),
    });
    const c = res.conversion;
    $("holding-convert-modal").close();
    toast(`基金转换完成：转出 ${c.convert_shares} 份 → 转入 ${c.to_shares} 份 (${c.to_holding.symbol})`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  }
});

$("discover-only-new")?.addEventListener("change", (e) => {
  discoverOnlyNew = !!e.target.checked;
  renderDiscover();
});

// ==================== 实时行情看盘 + 自动刷新 ====================

function renderLiveBoard() {
  const wrap = $("live-board-wrap");
  if (!wrap || !state) return;
  const rowsMap = new Map();
  for (const h of (state.holdings || []).filter((x) => Number(x.shares || 0) > 0)) {
    const k = `${h.market}:${String(h.symbol).toUpperCase()}`;
    rowsMap.set(k, {
      symbol: h.symbol,
      market: h.market,
      name: h.name || h.symbol,
      source: "持仓",
      last_price: h.last_price,
      last_change_pct: h.last_change_pct,
      last_updated: h.last_updated,
      snap: parseJSON(h.last_indicators) || {},
      intraday_t: h.intraday_t,
    });
  }
  for (const it of state.items || []) {
    const k = `${it.market}:${String(it.symbol).toUpperCase()}`;
    if (rowsMap.has(k)) {
      rowsMap.get(k).source = "持仓+自选";
      continue;
    }
    rowsMap.set(k, {
      symbol: it.symbol,
      market: it.market,
      name: it.name || it.symbol,
      source: "自选",
      last_price: it.last_price,
      last_change_pct: it.last_change_pct,
      last_updated: it.last_updated,
      snap: parseJSON(it.last_indicators) || {},
      intraday_t: it.intraday_t,
    });
  }

  const list = Array.from(rowsMap.values());
  const meta = $("live-board-meta");
  if (meta) {
    const latestTs = list.reduce((m, x) => Math.max(m, Number(x.last_updated || 0)), 0);
    meta.textContent = latestTs
      ? `共 ${list.length} 个监控标的 · 最近更新时间 ${fmtTime(latestTs)}`
      : `共 ${list.length} 个监控标的 · 点击右侧按钮拉取最新实时价`;
  }
  wrap.replaceChildren();
  if (!list.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无持仓或自选标的，可先在上方输入任意代码即时查价。";
    wrap.appendChild(p);
    return;
  }

  const rows = list.map((r) => {
    const s = r.snap || {};
    const hi = s.intraday_high;
    const lo = s.intraday_low;
    const prev = s.intraday_prev_close;
    const amp = hi && lo && prev ? `${(((hi - lo) / prev) * 100).toFixed(2)}%` : "—";
    const it = r.intraday_t;
    const tTxt = it
      ? (it.signal === "unsuitable"
        ? it.label
        : `${it.label} (买 ${it.t_buy_range || it.t_buy_price} / 卖 ${it.t_sell_range || it.t_sell_price}${it.t_buyback_target != null ? ` · 接回 ${it.t_buyback_target}` : ""})`)
      : (r.market === "fund" ? "场外基金" : "—");
    const chartBtn = document.createElement("button");
    chartBtn.type = "button";
    chartBtn.className = "btn sm";
    chartBtn.textContent = "走势图";
    chartBtn.addEventListener("click", () =>
      openLiveChartModal({
        symbol: r.symbol,
        market: r.market,
        name: r.name,
        intradayT: r.intraday_t,
      }),
    );
    return [
      `${r.name} (${r.symbol})`,
      r.source,
      r.last_price != null ? String(r.last_price) : "—",
      r.last_change_pct != null ? fmtPct(r.last_change_pct) : "—",
      s.intraday_open != null ? String(s.intraday_open) : "—",
      hi != null && lo != null ? `${hi} / ${lo}` : "—",
      s.intraday_vwap != null ? String(s.intraday_vwap) : "—",
      amp,
      tTxt,
      r.last_updated ? fmtTime(r.last_updated) : "未更新",
      chartBtn,
    ];
  });
  wrap.appendChild(
    makeTable(
      ["标的", "来源", "最新价", "涨跌%", "今开", "最高 / 最低", "分时均价", "振幅", "做T信号 (买/卖区间 · 接回目标)", "更新时间", "图表"],
      rows,
    ),
  );
}

$("btn-live-refresh")?.addEventListener("click", async () => {
  const btn = $("btn-live-refresh");
  btn.disabled = true;
  btn.textContent = "刷新中…";
  try {
    const res = await api("/api/refresh", { method: "POST" });
    toast(`实时行情已刷新：检查 ${res.checked} 个，触发 ${res.triggered} 条提醒`);
    await loadState();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即刷新实时价";
  }
});

$("live-lookup-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const market = $("live-market").value;
  const symbol = $("live-symbol").value.trim();
  if (!symbol) return;
  const btn = $("btn-live-lookup");
  btn.disabled = true;
  btn.textContent = "查询中…";
  try {
    const res = await api(`/api/live-quote?symbol=${encodeURIComponent(symbol)}&market=${encodeURIComponent(market)}`);
    const q = res.quote;
    const it = res.intraday_t;
    const box = $("live-lookup-result");
    box.hidden = false;
    box.replaceChildren();

    const sum = document.createElement("div");
    sum.className = "bt-summary";
    sum.append(
      statBox(`${q.name} (${q.symbol})`, String(q.price), `${fmtPct(q.change_pct)} · ${q.date || ""}`, pctClass(q.change_pct)),
      statBox("今开 / 昨收", q.day_open != null ? String(q.day_open) : "—", `昨收 ${q.prev_close ?? "—"}`),
      statBox("最高 / 最低", q.day_high != null && q.day_low != null ? `${q.day_high} / ${q.day_low}` : "—", `日内振幅 ${q.amplitude_pct != null ? q.amplitude_pct + "%" : "—"}`),
      statBox("分时均价 (VWAP)", q.vwap != null ? String(q.vwap) : "—", `查询时间 ${fmtTime(res.fetched_at)}`),
    );
    box.appendChild(sum);
    const tStrip = renderIntradayTStrip(it);
    if (tStrip) {
      tStrip.style.marginTop = "8px";
      box.appendChild(tStrip);
    }
    try {
      const ch = await api(`/api/intraday-chart?symbol=${encodeURIComponent(symbol)}&market=${encodeURIComponent(market)}`);
      const svgEl = renderFullChartSvg(ch, {
        tBuy: it?.t_buy_price,
        tSell: it?.t_sell_price,
      });
      if (svgEl) {
        svgEl.style.marginTop = "10px";
        box.appendChild(svgEl);
      }
    } catch {}
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "查实时价";
  }
});

let autoRefreshTimer = null;
let autoRefreshBusy = false;

function _applyAutoRefresh(seconds) {
  if (autoRefreshTimer) {
    clearInterval(autoRefreshTimer);
    autoRefreshTimer = null;
  }
  const sec = Number(seconds || 0);
  try { localStorage.setItem("mr_auto_refresh_sec", String(sec)); } catch {}
  if (sec > 0) {
    autoRefreshTimer = setInterval(async () => {
      if (document.hidden || autoRefreshBusy || $("app-view")?.hidden) return;
      autoRefreshBusy = true;
      try {
        await api("/api/refresh", { method: "POST" });
        await loadState();
      } catch {
        // silent background retry
      } finally {
        autoRefreshBusy = false;
      }
    }, sec * 1000);
  }
}

$("auto-refresh-select")?.addEventListener("change", (e) => {
  const sec = Number(e.target.value || 0);
  _applyAutoRefresh(sec);
  toast(sec > 0 ? `已开启每 ${sec} 秒自动刷新实时行情` : "已关闭自动刷新");
});

// ==================== 实时分时 / 走势 SVG 图表 ====================

function renderSparklineSvg(points, avgCost, isUp) {
  const wrap = document.createElement("div");
  wrap.style.cursor = "pointer";
  wrap.style.margin = "4px 0 6px";
  const W = 260, H = 44, padX = 2, padY = 4;
  const nums = points.map(Number).filter((v) => Number.isFinite(v) && v > 0);
  if (nums.length < 2) return wrap;
  const refVals = [...nums];
  if (avgCost && Number(avgCost) > 0) refVals.push(Number(avgCost));
  let minV = Math.min(...refVals);
  let maxV = Math.max(...refVals);
  if (maxV - minV < 1e-6) { minV *= 0.99; maxV *= 1.01; }
  const xAt = (i) => padX + (i / (nums.length - 1)) * (W - padX * 2);
  const yAt = (v) => padY + (1 - (v - minV) / (maxV - minV)) * (H - padY * 2);

  const stroke = isUp ? "#dc2626" : "#16a34a";
  const fill = isUp ? "rgba(220,38,38,0.10)" : "rgba(22,163,74,0.10)";
  const linePts = nums.map((v, i) => `${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`).join(" ");
  const areaPts = `${xAt(0).toFixed(1)},${H} ${linePts} ${xAt(nums.length - 1).toFixed(1)},${H}`;
  let costLine = "";
  if (avgCost && Number(avgCost) > 0) {
    const cy = yAt(Number(avgCost)).toFixed(1);
    costLine = `<line x1="0" y1="${cy}" x2="${W}" y2="${cy}" stroke="#2563eb" stroke-width="1" stroke-dasharray="3,3" opacity="0.75"/>`;
  }
  const lastX = xAt(nums.length - 1).toFixed(1);
  const lastY = yAt(nums[nums.length - 1]).toFixed(1);
  wrap.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:44px;display:block;border-radius:6px;background:rgba(148,163,184,0.06);">
    <polygon points="${areaPts}" fill="${fill}"/>
    ${costLine}
    <polyline points="${linePts}" fill="none" stroke="${stroke}" stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/>
    <circle cx="${lastX}" cy="${lastY}" r="2.6" fill="${stroke}"/>
  </svg>`;
  return wrap;
}

function renderFullChartSvg(series, opts = {}) {
  const pts = (series && series.points) || [];
  const wrap = document.createElement("div");
  if (!pts.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无可绘制的分时或走势数据";
    wrap.appendChild(p);
    return wrap;
  }
  const W = 640, H = 230, padL = 10, padR = 58, padT = 16, padB = 24;
  const prices = pts.map((x) => Number(x.p));
  const vwaps = pts.map((x) => (x.v != null ? Number(x.v) : null));
  const allVals = [...prices];
  for (const v of vwaps) if (v != null) allVals.push(v);
  if (series.prev_close) allVals.push(Number(series.prev_close));
  if (opts.avgCost) allVals.push(Number(opts.avgCost));
  if (opts.tBuy) allVals.push(Number(opts.tBuy));
  if (opts.tSell) allVals.push(Number(opts.tSell));

  let minV = Math.min(...allVals);
  let maxV = Math.max(...allVals);
  if (maxV - minV < 1e-6) { minV *= 0.99; maxV *= 1.01; }
  const margin = (maxV - minV) * 0.08;
  minV -= margin;
  maxV += margin;

  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const xAt = (i) => padL + (pts.length > 1 ? (i / (pts.length - 1)) * plotW : plotW / 2);
  const yAt = (v) => padT + (1 - (v - minV) / (maxV - minV)) * plotH;

  const lastPx = prices[prices.length - 1];
  const basePx = series.prev_close ? Number(series.prev_close) : prices[0];
  const isUp = lastPx >= basePx;
  const stroke = isUp ? "#dc2626" : "#16a34a";
  const fill = isUp ? "rgba(220,38,38,0.10)" : "rgba(22,163,74,0.10)";

  const linePts = prices.map((v, i) => `${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`).join(" ");
  const areaPts = `${xAt(0).toFixed(1)},${padT + plotH} ${linePts} ${xAt(prices.length - 1).toFixed(1)},${padT + plotH}`;

  const vwapPts = vwaps
    .map((v, i) => (v != null ? `${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}` : null))
    .filter(Boolean)
    .join(" ");

  const refLine = (val, color, label) => {
    if (!val || Number(val) <= 0) return "";
    const y = yAt(Number(val)).toFixed(1);
    return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${color}" stroke-width="1" stroke-dasharray="4,3" opacity="0.85"/>
      <text x="${W - padR + 4}" y="${Number(y) + 3}" fill="${color}" font-size="10">${label} ${Number(val).toFixed(3).replace(/0+$/, "").replace(/\.$/, "")}</text>`;
  };

  const gridYs = [0, 0.5, 1].map((r) => {
    const val = maxV - r * (maxV - minV);
    const y = (padT + r * plotH).toFixed(1);
    return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#e5e7eb" stroke-width="1"/>
      <text x="${W - padR + 4}" y="${Number(y) + 3}" fill="#64748b" font-size="10">${val.toFixed(3).replace(/0+$/, "").replace(/\.$/, "")}</text>`;
  }).join("");

  const midIdx = Math.floor(pts.length / 2);
  const timeTicks = [
    [0, pts[0].t, "start"],
    [midIdx, pts[midIdx].t, "middle"],
    [pts.length - 1, pts[pts.length - 1].t, "end"],
  ].map(([i, txt, anchor]) =>
    `<text x="${xAt(i).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" fill="#64748b" font-size="10">${txt}</text>`,
  ).join("");

  const legend = document.createElement("div");
  legend.style.cssText = "display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:#475569;margin-bottom:6px;";
  const modeLbl = series.mode === "intraday" ? `今日分时 (${series.date || ""})` : `近 ${pts.length} 日走势`;
  legend.innerHTML = `<span><b>${modeLbl}</b></span>
    <span style="color:${stroke}">━ 价格 ${lastPx}</span>
    ${vwapPts ? '<span style="color:#f59e0b">━ 分时均价(VWAP)</span>' : ""}
    ${opts.avgCost ? `<span style="color:#2563eb">┄ 成本 ${opts.avgCost}</span>` : ""}
    ${opts.tBuy ? `<span style="color:#16a34a">┄ 低吸 ${opts.tBuy}</span>` : ""}
    ${opts.tSell ? `<span style="color:#ea580c">┄ 高抛 ${opts.tSell}</span>` : ""}`;

  const svgBox = document.createElement("div");
  svgBox.innerHTML = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:230px;display:block;border:1px solid var(--border);border-radius:10px;background:#fff;">
    ${gridYs}
    <polygon points="${areaPts}" fill="${fill}"/>
    ${refLine(series.prev_close, "#94a3b8", "昨收")}
    ${refLine(opts.avgCost, "#2563eb", "成本")}
    ${refLine(opts.tBuy, "#16a34a", "低吸")}
    ${refLine(opts.tSell, "#ea580c", "高抛")}
    ${vwapPts ? `<polyline points="${vwapPts}" fill="none" stroke="#f59e0b" stroke-width="1.4"/>` : ""}
    <polyline points="${linePts}" fill="none" stroke="${stroke}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
    ${timeTicks}
  </svg>`;
  wrap.append(legend, svgBox);
  return wrap;
}

let activeLiveChartParams = null;

async function openLiveChartModal(params) {
  activeLiveChartParams = params;
  $("lc-title").textContent = `${params.name || params.symbol} (${params.symbol}) · 实时走势图`;
  $("lc-meta").textContent = "正在加载实时分时 / 走势数据…";
  $("lc-chart-wrap").replaceChildren();
  $("live-chart-modal").showModal();
  try {
    const ch = await api(`/api/intraday-chart?symbol=${encodeURIComponent(params.symbol)}&market=${encodeURIComponent(params.market)}`);
    const last = (ch.points || [])[ch.points.length - 1];
    const modeDesc = ch.mode === "intraday" ? `今日分时 · 共 ${ch.points.length} 分钟点` : `近 ${ch.points.length} 个交易日收盘走势`;
    const tRangeMeta =
      params.intradayT && params.intradayT.signal !== "unsuitable" && (params.intradayT.t_buy_range || params.intradayT.t_sell_range)
        ? ` · 买入区间 ${params.intradayT.t_buy_range || "—"} / 卖出区间 ${params.intradayT.t_sell_range || "—"}${params.intradayT.t_buyback_target != null ? ` · 接回目标价 ${params.intradayT.t_buyback_target}` : ""}`
        : "";
    $("lc-meta").textContent = `${modeDesc}${last ? ` · 最新 ${last.p} (${last.t})` : ""}${ch.prev_close ? ` · 昨收 ${ch.prev_close}` : ""}${tRangeMeta}`;
    const svgEl = renderFullChartSvg(ch, {
      avgCost: params.avgCost,
      tBuy: params.intradayT?.t_buy_price,
      tSell: params.intradayT?.t_sell_price,
    });
    $("lc-chart-wrap").replaceChildren(svgEl);
  } catch (err) {
    $("lc-meta").textContent = `加载失败：${err.message}`;
  }
}

$("btn-close-lc")?.addEventListener("click", () => $("live-chart-modal").close());
$("btn-lc-refresh")?.addEventListener("click", () => {
  if (activeLiveChartParams) openLiveChartModal(activeLiveChartParams);
});

// ==================== 做 T 记录与自动降本 ====================

let activeTHolding = null;

function _isCnEtf(symbol) {
  const code = String(symbol || "").replace(/^(SH|SZ)/i, "").split(".")[0];
  return /^(51|56|58|15|16)/.test(code);
}

function estimateTTradeFee(holding, shares, buyPx, sellPx) {
  const qty = Number(shares || 0);
  const bPx = Number(buyPx || 0);
  const sPx = Number(sellPx || 0);
  if (qty <= 0 || bPx <= 0 || sPx <= 0) return { total: 0, detail: "" };
  const buyAmt = qty * bPx;
  const sellAmt = qty * sPx;
  const mkt = String(holding?.market || "cn").toLowerCase();

  if (mkt === "cn") {
    if (_isCnEtf(holding?.symbol)) {
      // 场内 ETF：免印花税与过户费，按双边佣金万1（单边最低5元）估算
      const commBuy = Math.max(5, buyAmt * 0.0001);
      const commSell = Math.max(5, sellAmt * 0.0001);
      const total = Number((commBuy + commSell).toFixed(2));
      return { total, detail: "ETF免印花税，按双边佣金估算" };
    }
    // A股：双边佣金万2.5(单边最低5元) + 卖出印花税0.05% + 双边过户费0.001%
    const commBuy = Math.max(5, buyAmt * 0.00025);
    const commSell = Math.max(5, sellAmt * 0.00025);
    const stamp = sellAmt * 0.0005;
    const transfer = (buyAmt + sellAmt) * 0.00001;
    const total = Number((commBuy + commSell + stamp + transfer).toFixed(2));
    return { total, detail: `佣金¥${(commBuy + commSell).toFixed(2)} + 印花税¥${stamp.toFixed(2)} + 过户¥${transfer.toFixed(2)}` };
  }
  if (mkt === "hk") {
    // 港股：双边印花税0.1% + 交易费/佣金约0.04%
    const total = Number(((buyAmt + sellAmt) * 0.0014).toFixed(2));
    return { total, detail: "港股双边印花税+佣金估算" };
  }
  if (mkt === "us") {
    const total = Number(Math.max(2, (buyAmt + sellAmt) * 0.0002).toFixed(2));
    return { total, detail: "美股双边平台/监管费估算" };
  }
  return { total: 0, detail: "" };
}

function _syncTModeUI() {
  const isOpen = $("htr-mode")?.value === "open";
  const isRev = $("htr-direction")?.value === "reverse";
  if ($("htr-open-fields")) $("htr-open-fields").hidden = !isOpen;
  if ($("htr-closed-fields")) $("htr-closed-fields").hidden = isOpen;
  if ($("htr-entry-label")) $("htr-entry-label").textContent = isRev ? "已卖出成交价" : "已买入成交价";
  if ($("htr-target-label")) $("htr-target-label").textContent = isRev ? "目标接回价（≤ 此价推 Bark 买入）" : "目标高抛价（≥ 此价推 Bark 卖出）";
  if ($("btn-htr-submit")) {
    $("btn-htr-submit").textContent = isOpen ? "保存半边做 T 并开启到点提醒" : "保存做 T 并自动降本";
  }
  _updateTPreview();
}

function _updateTPreview() {
  if (!activeTHolding) return;
  const isOpen = $("htr-mode")?.value === "open";
  const isRev = $("htr-direction")?.value === "reverse";
  const qty = Number($("htr-shares").value || 0);
  const pv = $("htr-preview");
  if (isOpen) {
    const ePx = Number($("htr-entry-price").value || 0);
    const tPx = Number($("htr-target-price").value || 0);
    if (qty > 0 && ePx > 0 && tPx > 0) {
      const est = isRev ? (ePx - tPx) * qty : (tPx - ePx) * qty;
      const totalSh = Number(activeTHolding.shares || 0);
      const drop = totalSh > 0 ? est / totalSh : 0;
      pv.textContent = `到达目标价 ${tPx} 时预计赚 ${est >= 0 ? "+" : ""}¥${est.toFixed(2)}（每股降本 ${drop.toFixed(4)}），触发后将发 Bark 提醒`;
    } else {
      pv.textContent = "";
    }
    return;
  }
  const bPx = Number($("htr-buy-price").value || 0);
  const sPx = Number($("htr-sell-price").value || 0);
  let feeDetail = "";
  if (qty > 0 && bPx > 0 && sPx > 0) {
    const estFee = estimateTTradeFee(activeTHolding, qty, bPx, sPx);
    feeDetail = estFee.detail;
    if ($("htr-fee") && $("htr-fee").dataset.manual !== "1") {
      $("htr-fee").value = String(estFee.total);
    }
    const fee = Math.max(0, Number($("htr-fee").value || 0));
    const net = (sPx - bPx) * qty - fee;
    const totalSh = Number(activeTHolding.shares || 0);
    const drop = totalSh > 0 ? net / totalSh : 0;
    const newAvg = Math.max(0.0001, Number(activeTHolding.avg_cost || 0) - drop);
    const fNote = feeDetail && $("htr-fee").dataset.manual !== "1" ? `（自动算费：${feeDetail}）` : "";
    pv.textContent = `预计净收益 ${net >= 0 ? "+" : ""}¥${net.toFixed(2)} · 每股降本 ${drop >= 0 ? "" : "+"}${drop.toFixed(4)} · 摊薄后新均价 ${newAvg.toFixed(4)}${fNote}`;
  } else {
    pv.textContent = "";
  }
}

async function openHoldingTModal(h) {
  activeTHolding = h;
  $("htr-title").textContent = `${h.name || h.symbol} · 日内做 T 盯盘与记录`;
  $("htr-id").value = h.id;
  $("htr-mode").value = "open";
  $("htr-direction").value = "reverse";
  const defShares = h.market === "cn" && h.shares >= 200 ? Math.max(100, Math.floor((h.shares * 0.4) / 100) * 100) : Math.max(1, Math.round(h.shares * 0.4));
  $("htr-shares").value = defShares;
  $("htr-shares").step = "any";
  $("htr-date").value = new Date().toISOString().slice(0, 10);
  const refPx = Number(h.last_price ?? h.avg_cost ?? 0);
  const bandPct = Number(h.intraday_t?.band_pct ?? 1.8) / 100;
  $("htr-entry-price").value = refPx || "";
  $("htr-target-price").value =
    h.intraday_t?.t_buyback_target != null
      ? h.intraday_t.t_buyback_target
      : refPx
      ? (refPx * (1 - bandPct)).toFixed(3)
      : "";
  $("htr-buy-price").value = h.intraday_t?.t_buy_price ?? (refPx || "");
  $("htr-sell-price").value = h.intraday_t?.t_sell_price ?? (refPx || "");
  $("htr-fee").dataset.manual = "0";
  $("htr-fee").value = "0";
  $("htr-note").value = "";

  const info = $("htr-info");
  info.replaceChildren();
  const tSum = h.t_summary
    ? `已闭环做 T ${h.t_summary.count} 次（胜 ${h.t_summary.win_count} 次），累计净收益 ${h.t_summary.total_profit >= 0 ? "+" : ""}¥${h.t_summary.total_profit}，累计每股降本 ${h.t_summary.total_cost_drop}`
    : "支持先记半边做 T 开启到点提醒（接回/高抛），也可直接记录已完成的来回做 T 自动降本";
  info.textContent = `当前底仓 ${h.shares} 股 · 成本均价 ${h.avg_cost} · ${tSum}`;

  // Render active open half-leg T trades with one-click close
  const openBox = $("htr-open-list");
  openBox.replaceChildren();
  const openItems = h.open_t_status || [];
  if (openItems.length) {
    const oh = document.createElement("div");
    oh.className = "sub-head";
    oh.textContent = `📌 进行中的半边做 T（${openItems.length} 笔 · 自动盯盘中）`;
    openBox.appendChild(oh);
    for (const ot of openItems) {
      const card = document.createElement("div");
      card.className = `rec-box ${ot.tone || "neutral"}`;
      card.style.marginBottom = "8px";
      const head = document.createElement("div");
      head.className = "rec-score";
      head.textContent = `${ot.label} · ${ot.summary}`;

      const row = document.createElement("div");
      row.style.display = "flex";
      row.style.flexWrap = "wrap";
      row.style.gap = "8px";
      row.style.alignItems = "center";
      row.style.marginTop = "6px";

      const pxInput = document.createElement("input");
      pxInput.type = "number";
      pxInput.step = "any";
      pxInput.min = "0.0001";
      pxInput.style.width = "120px";
      pxInput.placeholder = ot.direction === "reverse" ? "实际接回价" : "实际高抛价";
      pxInput.value = h.last_price ?? ot.target_price ?? "";

      const feeInput = document.createElement("input");
      feeInput.type = "number";
      feeInput.step = "0.01";
      feeInput.min = "0";
      feeInput.style.width = "95px";
      feeInput.placeholder = "自动算费";
      feeInput.title = "已按交易规则自动估算佣金+印花税，可手动修改";
      const _syncCloseFee = () => {
        if (feeInput.dataset.manual === "1") return;
        const cPx = Number(pxInput.value || 0);
        const bPx = ot.direction === "reverse" ? cPx : ot.entry_price;
        const sPx = ot.direction === "reverse" ? ot.entry_price : cPx;
        feeInput.value = String(estimateTTradeFee(h, ot.shares, bPx, sPx).total);
      };
      _syncCloseFee();
      pxInput.addEventListener("input", _syncCloseFee);
      feeInput.addEventListener("input", () => { feeInput.dataset.manual = "1"; });

      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "btn sm primary";
      closeBtn.textContent = ot.direction === "reverse" ? "确认已接回并闭环" : "确认已高抛并闭环";
      closeBtn.addEventListener("click", async () => {
        const cPx = Number(pxInput.value || 0);
        if (cPx <= 0) { toast("请输入有效的成交价", true); return; }
        try {
          const res = await api(`/api/holdings/${h.id}/t-trades/${ot.id}/close`, {
            method: "POST",
            body: JSON.stringify({ close_price: cPx, fee: Number(feeInput.value || 0) }),
          });
          const t = res.t_trade;
          toast(`做 T 已闭环：净收益 ${t.net_profit >= 0 ? "+" : ""}¥${t.net_profit}，均价 ${t.old_avg_cost} → ${t.new_avg_cost}`);
          await loadState();
          const updated = (res.holdings || []).find((x) => x.id === h.id) || res.holding;
          if (updated) openHoldingTModal(updated);
        } catch (err) {
          toast(err.message, true);
        }
      });

      const toTxnBtn = document.createElement("button");
      toTxnBtn.type = "button";
      toTxnBtn.className = "btn sm";
      toTxnBtn.textContent = ot.direction === "reverse" ? "不接回，转减仓" : "不卖了，转加仓";
      toTxnBtn.addEventListener("click", async () => {
        const msg = ot.direction === "reverse"
          ? `确认不再接回？将把 ${ot.shares} 股 @ ${ot.entry_price} 转为正式减仓卖出并扣减底仓股数。`
          : `确认不再高抛？将把 ${ot.shares} 股 @ ${ot.entry_price} 转为正式加仓买入并增加底仓股数。`;
        if (!confirm(msg)) return;
        try {
          const res = await api(`/api/holdings/${h.id}/t-trades/${ot.id}/to-txn`, { method: "POST" });
          toast(res.side === "sell" ? `已转为正式减仓 ${res.shares} 股` : `已转为正式加仓 ${res.shares} 股`);
          await loadState();
          const updated = (res.holdings || []).find((x) => x.id === h.id) || res.holding;
          if (updated && Number(updated.shares || 0) > 0) openHoldingTModal(updated);
          else $("holding-t-modal").close();
        } catch (err) {
          toast(err.message, true);
        }
      });

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn sm ghost";
      cancelBtn.textContent = "撤销";
      cancelBtn.addEventListener("click", async () => {
        if (!confirm("确定撤销这笔进行中的做 T 盯盘？")) return;
        try {
          const res = await api(`/api/holdings/${h.id}/t-trades/${ot.id}`, { method: "DELETE" });
          toast("已撤销该笔做 T 盯盘");
          await loadState();
          const updated = (res.holdings || []).find((x) => x.id === h.id) || res.holding;
          if (updated) openHoldingTModal(updated);
        } catch (err) {
          toast(err.message, true);
        }
      });

      row.append(pxInput, feeInput, closeBtn, toTxnBtn, cancelBtn);
      card.append(head, row);
      openBox.appendChild(card);
    }
  }

  _syncTModeUI();

  const histBox = $("htr-history");
  histBox.replaceChildren();
  try {
    const res = await api(`/api/holdings/${h.id}/t-trades`);
    const list = (res.t_trades || []).filter((x) => x.status !== "open");
    if (list.length) {
      const sh = document.createElement("div");
      sh.className = "sub-head";
      sh.textContent = `历史已闭环做 T 记录（${list.length} 笔）`;
      histBox.append(
        sh,
        makeTable(
          ["日期", "方向", "股数", "买 / 卖价", "净收益", "均价变化", "备注", "操作"],
          list.map((t) => {
            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "btn sm danger";
            delBtn.textContent = "删除";
            delBtn.addEventListener("click", async () => {
              if (!confirm(`确定删除 ${t.trade_date} 这笔做 T 记录？系统将自动还原持仓均价。`)) return;
              try {
                const delRes = await api(`/api/holdings/${h.id}/t-trades/${t.id}`, { method: "DELETE" });
                toast("已删除做 T 记录并还原均价");
                await loadState();
                const updated = (delRes.holdings || []).find((x) => x.id === h.id) || delRes.holding;
                if (updated) openHoldingTModal(updated);
                else $("holding-t-modal").close();
              } catch (err) {
                toast(err.message, true);
              }
            });
            return [
              t.trade_date,
              t.direction === "reverse" ? "反T" : "正T",
              t.shares,
              `${t.buy_price} / ${t.sell_price}`,
              `${t.net_profit >= 0 ? "+" : ""}¥${t.net_profit}`,
              `${t.old_avg_cost} → ${t.new_avg_cost}`,
              t.note || "—",
              delBtn,
            ];
          }),
        ),
      );
    }
  } catch {}
  $("holding-t-modal").showModal();
}

$("btn-close-htr")?.addEventListener("click", () => $("holding-t-modal").close());
$("htr-mode")?.addEventListener("change", _syncTModeUI);
$("htr-direction")?.addEventListener("change", () => {
  const ePx = Number($("htr-entry-price").value || 0);
  const bandPct = Number(activeTHolding?.intraday_t?.band_pct ?? 1.8) / 100;
  if (ePx > 0) {
    const isRev = $("htr-direction").value === "reverse";
    $("htr-target-price").value = (ePx * (isRev ? 1 - bandPct : 1 + bandPct)).toFixed(3);
  }
  _syncTModeUI();
});
for (const id of ["htr-shares", "htr-entry-price", "htr-target-price", "htr-buy-price", "htr-sell-price"]) {
  $(id)?.addEventListener("input", _updateTPreview);
}
$("htr-fee")?.addEventListener("input", () => {
  $("htr-fee").dataset.manual = "1";
  _updateTPreview();
});

$("holding-t-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const hid = $("htr-id").value;
  const isOpen = $("htr-mode").value === "open";
  try {
    if (isOpen) {
      const res = await api(`/api/holdings/${hid}/t-trade/open`, {
        method: "POST",
        body: JSON.stringify({
          direction: $("htr-direction").value,
          shares: Number($("htr-shares").value),
          entry_price: Number($("htr-entry-price").value),
          target_price: Number($("htr-target-price").value),
          trade_date: $("htr-date").value,
          note: $("htr-note").value.trim(),
        }),
      });
      toast("已开启半边做 T 盯盘，到达目标价将自动推送 Bark");
      await loadState();
      const updated = (res.holdings || []).find((x) => x.id === Number(hid)) || res.holding;
      if (updated) openHoldingTModal(updated);
    } else {
      const res = await api(`/api/holdings/${hid}/t-trade`, {
        method: "POST",
        body: JSON.stringify({
          direction: $("htr-direction").value,
          shares: Number($("htr-shares").value),
          buy_price: Number($("htr-buy-price").value),
          sell_price: Number($("htr-sell-price").value),
          fee: Number($("htr-fee").value || 0),
          trade_date: $("htr-date").value,
          note: $("htr-note").value.trim(),
        }),
      });
      const t = res.t_trade;
      $("holding-t-modal").close();
      toast(`做 T 记录已保存：净收益 ${t.net_profit >= 0 ? "+" : ""}¥${t.net_profit}，均价 ${t.old_avg_cost} → ${t.new_avg_cost}`);
      await loadState();
    }
  } catch (err) {
    toast(err.message, true);
  }
});

// ================= AI Decision Brain =================
let brainState = { presets: [], config: {}, performance: {}, runs: [], signals: [] };
let activeBrainRunId = null;

function _riskLabel(level) {
  if (level === "high") return "高风险警戒";
  if (level === "low") return "低风险";
  return "中性风险";
}

function _guardrailLabel(st) {
  if (st === "blocked") return "风控拦截";
  if (st === "adjusted") return "风控修正";
  return "风控放行";
}

function renderBrainPresets() {
  const wrap = $("brain-preset-chips");
  if (!wrap) return;
  wrap.replaceChildren();
  for (const p of brainState.presets || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chip";
    btn.textContent = `${p.name} (${p.model})`;
    btn.addEventListener("click", () => {
      $("brain-base-url").value = p.base_url;
      $("brain-model").value = p.model;
      toast(`已填入 ${p.name} 预设，请补充 API Key 后保存`);
    });
    wrap.appendChild(btn);
  }
}

function renderBrainConfig() {
  const c = brainState.config || {};
  $("brain-base-url").value = c.llm_base_url || "";
  $("brain-api-key").value = "";
  $("brain-key-hint").textContent = c.has_api_key ? `（已保存: ${c.llm_api_key_masked}）` : "（未配置）";
  $("brain-model").value = c.llm_model || "";
  $("brain-auto-enabled").checked = Boolean(c.auto_enabled);
  $("brain-interval").value = String(c.interval_minutes || 60);
  $("brain-push-bark").checked = c.push_bark !== false;
  $("brain-include-holdings").checked = c.include_holdings !== false;
  $("brain-include-watchlist").checked = c.include_watchlist !== false;
  $("brain-min-conf").value = c.min_confidence ?? 0.65;
  $("brain-max-wt").value = c.max_single_weight_pct ?? 30;
  $("brain-max-act").value = c.max_single_action_pct ?? 15;
  $("brain-min-cash").value = c.min_cash_pct ?? 10;
  $("brain-cooldown").value = c.cooldown_minutes ?? 120;
  $("brain-temp").value = c.llm_temperature ?? 0.2;
  $("brain-custom-prompt").value = c.custom_prompt || "";
  if ($("brain-min-chg")) $("brain-min-chg").value = c.min_price_change_pct ?? 1.5;
  if ($("brain-heartbeat")) $("brain-heartbeat").value = c.heartbeat_minutes ?? 240;

  const sub = $("brain-status-sub");
  if (sub) {
    if (c.last_skip_at && c.last_skip_reason) {
      sub.textContent = `省流门控已累计跳过 ${c.skipped_count || 0} 次无显著异动巡检 · 最近跳过(${fmtTime(c.last_skip_at)})：${c.last_skip_reason}`;
    } else {
      sub.textContent = "直连「我的持仓」与全市场「自选监控」：技术面 + 估值面 + 风控官并行研判 → 主席拍板 → 代码层硬风控护栏（盘中无大波动自动跳过省 Token）";
    }
  }

  const badge = $("brain-cfg-badge");
  if (c.llm_configured) {
    badge.textContent = `${c.llm_model}${c.auto_enabled ? ` · 每${c.interval_minutes}分自动巡检` : " · 手动模式"}`;
  } else {
    badge.textContent = "未配置大模型";
    const det = $("brain-config-details");
    if (det) det.open = true;
  }
}

function renderBrainPerformance() {
  const grid = $("brain-perf-grid");
  if (!grid) return;
  const p = brainState.performance || {};
  const stats = [
    ["累计研判", `${p.total_runs || 0} 次`],
    ["追踪信号", `${p.total_signals || 0} 条`],
    ["方向胜率", p.hit_rate_pct != null ? `${p.hit_rate_pct}% (${p.hit_count}/${p.evaluated_signals})` : "待积累"],
    ["买入均收益", p.avg_buy_return_pct != null ? `${p.avg_buy_return_pct >= 0 ? "+" : ""}${p.avg_buy_return_pct}%` : "—"],
    ["卖出均避险", p.avg_sell_avoided_pct != null ? `${p.avg_sell_avoided_pct >= 0 ? "+" : ""}${p.avg_sell_avoided_pct}%` : "—"],
    ["累计 Token", `${(p.total_tokens || 0).toLocaleString()}`],
  ];
  grid.replaceChildren();
  for (const [label, val] of stats) {
    const box = document.createElement("div");
    box.className = "bt-stat";
    const k = document.createElement("div");
    k.className = "muted";
    k.textContent = label;
    const v = document.createElement("div");
    v.className = "bt-val";
    v.textContent = val;
    box.append(k, v);
    grid.appendChild(box);
  }
}

function renderBrainRunDetail(run) {
  const card = $("brain-latest-card");
  if (!card) return;
  if (!run) {
    card.hidden = true;
    return;
  }
  activeBrainRunId = run.id;
  card.hidden = false;
  $("brain-latest-title").textContent = `投委会决议 #${run.id} · ${run.trigger === "scheduled" ? "盘中自动巡检" : "手动研判"}`;
  $("brain-latest-meta").textContent = `${fmtTime(run.created_at)} · 模型 ${run.model || "—"} · 耗时 ${((run.latency_ms || 0) / 1000).toFixed(1)}s · ${run.total_tokens || 0} tokens${run.bark_pushed ? " · 已推Bark" : ""}`;
  $("brain-latest-risk").textContent = `${_riskLabel(run.risk_level)}${run.suggested_max_position_pct != null ? ` · 建议最高仓位 ${run.suggested_max_position_pct}%` : ""}`;

  const mv = $("brain-market-view");
  mv.textContent = run.status === "failed"
    ? `本次研判失败：${run.error || "未知错误"}`
    : (run.market_view || "投委会暂未输出总体研判");

  const gn = $("brain-guardrail-notes");
  if (run.guardrail_notes && run.guardrail_notes.length) {
    gn.hidden = false;
    gn.textContent = `硬风控护栏记录：${run.guardrail_notes.join(" | ")}`;
  } else {
    gn.hidden = true;
  }

  const actionsWrap = $("brain-actions-list");
  actionsWrap.replaceChildren();
  const actions = run.final_actions || [];
  if (!actions.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "本次研判未产出具体调仓指令（整体观望）。";
    actionsWrap.appendChild(empty);
  } else {
    for (const a of actions) {
      const dir = ["buy", "add"].includes(a.action)
        ? "buy"
        : (["sell", "reduce", "take_profit", "stop_loss"].includes(a.action)
          ? "sell"
          : (a.action === "t_trade" ? "t_trade" : "hold"));
      const el = document.createElement("div");
      el.className = `brain-action-card ${dir}${a.guardrail_status === "blocked" ? " blocked" : ""}`;

      const top = document.createElement("div");
      top.className = "item-top";
      const title = document.createElement("div");
      title.className = "item-title";
      title.textContent = `${a.name || a.symbol} (${a.symbol})`;
      const tag = document.createElement("span");
      tag.className = "badge";
      tag.textContent = `${a.action_label || a.action} · ${_guardrailLabel(a.guardrail_status)}`;
      top.append(title, tag);

      const meta = document.createElement("div");
      meta.className = "item-sub";
      const parts = [
        `置信度 ${Math.round((a.confidence || 0) * 100)}%`,
        a.price_at_signal != null ? `参考价 ${a.price_at_signal}` : null,
        a.suggested_pct != null ? `建议幅度 ${a.suggested_pct}%` : null,
        a.target_weight_pct != null ? `目标仓位 ${a.target_weight_pct}%` : null,
      ].filter(Boolean);
      meta.textContent = parts.join(" · ");

      const reason = document.createElement("div");
      reason.style.fontSize = "13px";
      reason.textContent = a.reason || "—";

      el.append(top, meta, reason);
      if (a.t_buy_ref || a.t_sell_ref || a.t_buyback_ref) {
        const tref = document.createElement("div");
        tref.className = "item-sub";
        const bbPart = a.t_buyback_ref ? ` · 接回目标价 ${a.t_buyback_ref}` : "";
        tref.textContent = `⚡ 做T价格区间：买入 ${a.t_buy_ref || "—"} · 卖出 ${a.t_sell_ref || "—"}${bbPart}`;
        el.appendChild(tref);
      }
      if (a.stop_loss_ref || a.take_profit_ref) {
        const refs = document.createElement("div");
        refs.className = "item-sub";
        refs.textContent = `止损参考: ${a.stop_loss_ref || "—"} · 止盈参考: ${a.take_profit_ref || "—"}`;
        el.appendChild(refs);
      }
      if (a.guardrail_note) {
        const note = document.createElement("div");
        note.className = a.guardrail_status === "blocked" ? "item-err" : "item-sub";
        note.textContent = `风控说明：${a.guardrail_note}`;
        el.appendChild(note);
      }
      actionsWrap.appendChild(el);
    }
  }

  const debate = $("brain-debate-grid");
  debate.replaceChildren();
  const experts = [
    ["技术面分析师", run.technical || {}],
    ["估值与基本面分析师", run.valuation || {}],
    ["首席风控官 (CRO)", run.risk || {}],
  ];
  for (const [role, obj] of experts) {
    const box = document.createElement("div");
    box.className = "brain-expert-card";
    const h = document.createElement("h3");
    h.textContent = role;
    const sum = document.createElement("p");
    sum.style.margin = "0 0 6px";
    sum.textContent = obj.summary || "无摘要";
    box.append(h, sum);
    if (Array.isArray(obj.warnings) && obj.warnings.length) {
      const w = document.createElement("div");
      w.className = "item-err";
      w.textContent = `风险警示：${obj.warnings.join("；")}`;
      box.appendChild(w);
    }
    if (Array.isArray(obj.veto_symbols) && obj.veto_symbols.length) {
      const v = document.createElement("div");
      v.className = "item-err";
      v.textContent = `一票否决买入：${obj.veto_symbols.map((x) => `${x.symbol}(${x.reason || ""})`).join("；")}`;
      box.appendChild(v);
    }
    if (Array.isArray(obj.picks) && obj.picks.length) {
      for (const pk of obj.picks.slice(0, 6)) {
        const line = document.createElement("div");
        line.className = "item-sub";
        line.style.marginTop = "4px";
        line.textContent = `• ${pk.symbol} [${pk.stance || ""}${pk.score != null ? ` ${pk.score}分` : ""}] ${pk.comment || ""}`;
        box.appendChild(line);
      }
    }
    debate.appendChild(box);
  }
}

function renderBrainRunsList() {
  const wrap = $("brain-runs-list");
  if (!wrap) return;
  const runs = brainState.runs || [];
  $("brain-runs-count").textContent = `共 ${runs.length} 条`;
  wrap.replaceChildren();
  if (!runs.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "尚未运行过 AI 投委会研判。配置大模型后点击右上角「立即 AI 研判」即可开始。";
    wrap.appendChild(p);
    return;
  }
  for (const r of runs) {
    const row = document.createElement("div");
    row.className = "hist-row";
    row.style.cursor = "pointer";
    const head = document.createElement("div");
    head.className = "hist-head";
    const left = document.createElement("strong");
    left.textContent = `#${r.id} · ${r.trigger === "scheduled" ? "定时巡检" : "手动"} · ${r.actionable_count}条建议 · ${_riskLabel(r.risk_level)}`;
    const right = document.createElement("span");
    right.className = "muted";
    right.textContent = fmtTime(r.created_at);
    head.append(left, right);
    const body = document.createElement("div");
    body.className = "hist-body";
    body.textContent = r.status === "failed" ? `失败：${r.error}` : (r.market_view || "—");
    row.append(head, body);
    row.addEventListener("click", () => {
      renderBrainRunDetail(r);
      $("brain-latest-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
    wrap.appendChild(row);
  }
}

function renderBrainSignals() {
  const wrap = $("brain-signals-wrap");
  if (!wrap) return;
  const sigs = brainState.signals || [];
  $("brain-signals-count").textContent = `最近 ${sigs.length} 条`;
  wrap.replaceChildren();
  if (!sigs.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无可追踪的买卖信号。";
    wrap.appendChild(p);
    return;
  }
  const table = document.createElement("table");
  table.className = "brain-table";
  table.innerHTML = "<thead><tr><th>时间</th><th>标的</th><th>动作</th><th>置信度</th><th>风控</th><th>发出价</th><th>最新价</th><th>涨跌幅</th><th>方向复盘</th></tr></thead>";
  const tbody = document.createElement("tbody");
  for (const s of sigs) {
    const tr = document.createElement("tr");
    const retTxt = s.return_pct != null ? `${s.return_pct >= 0 ? "+" : ""}${s.return_pct}%` : "—";
    const hitTxt = s.is_hit === 1 ? "✅ 命中" : (s.is_hit === 0 ? "❌ 反向" : "—");
    const cells = [
      fmtTime(s.created_at),
      `${s.name || s.symbol} (${s.symbol})`,
      s.action,
      `${Math.round((s.confidence || 0) * 100)}%`,
      _guardrailLabel(s.guardrail_status),
      s.price_at_signal != null ? String(s.price_at_signal) : "—",
      s.latest_price != null ? String(s.latest_price) : "—",
      retTxt,
      hitTxt,
    ];
    for (const c of cells) {
      const td = document.createElement("td");
      td.textContent = c;
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
}

async function loadBrainOverview() {
  try {
    brainState = await api("/api/brain/overview");
    renderBrainPresets();
    renderBrainConfig();
    renderBrainPerformance();
    renderBrainRunsList();
    renderBrainSignals();
    const active = (brainState.runs || []).find((r) => r.id === activeBrainRunId) || (brainState.runs || [])[0] || null;
    renderBrainRunDetail(active);
  } catch (err) {
    toast(err.message, true);
  }
}

$("brain-config-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("btn-brain-save-cfg");
  btn.disabled = true;
  try {
    const payload = {
      llm_base_url: $("brain-base-url").value.trim(),
      llm_api_key: $("brain-api-key").value.trim(),
      llm_model: $("brain-model").value.trim(),
      auto_enabled: $("brain-auto-enabled").checked,
      interval_minutes: Number($("brain-interval").value),
      push_bark: $("brain-push-bark").checked,
      include_holdings: $("brain-include-holdings").checked,
      include_watchlist: $("brain-include-watchlist").checked,
      min_confidence: Number($("brain-min-conf").value),
      max_single_weight_pct: Number($("brain-max-wt").value),
      max_single_action_pct: Number($("brain-max-act").value),
      min_cash_pct: Number($("brain-min-cash").value),
      cooldown_minutes: Number($("brain-cooldown").value),
      llm_temperature: Number($("brain-temp").value),
      custom_prompt: $("brain-custom-prompt").value.trim(),
      min_price_change_pct: Number($("brain-min-chg")?.value ?? 1.5),
      heartbeat_minutes: Number($("brain-heartbeat")?.value ?? 240),
    };
    await api("/api/brain/config", { method: "POST", body: JSON.stringify(payload) });
    toast("AI 决策大脑配置已保存");
    await loadBrainOverview();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("btn-brain-test-llm")?.addEventListener("click", async () => {
  const btn = $("btn-brain-test-llm");
  btn.disabled = true;
  btn.textContent = "测试中…";
  try {
    const res = await api("/api/brain/test-llm", {
      method: "POST",
      body: JSON.stringify({
        llm_base_url: $("brain-base-url").value.trim(),
        llm_api_key: $("brain-api-key").value.trim(),
        llm_model: $("brain-model").value.trim(),
      }),
    });
    toast(`连接成功：${res.model} (${res.latency_ms}ms)`);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "测试大模型连通性";
  }
});

$("btn-brain-run")?.addEventListener("click", async () => {
  const btn = $("btn-brain-run");
  btn.disabled = true;
  btn.textContent = "投委会研判中…";
  try {
    const res = await api("/api/brain/run", {
      method: "POST",
      body: JSON.stringify({ refresh_quotes: true }),
    });
    activeBrainRunId = res.run?.id || null;
    toast(`投委会研判完成：产出 ${res.run?.actionable_count || 0} 条通过风控的建议`);
    await loadBrainOverview();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "立即 AI 研判";
  }
});

$("btn-brain-refresh-outcomes")?.addEventListener("click", async () => {
  const btn = $("btn-brain-refresh-outcomes");
  btn.disabled = true;
  btn.textContent = "刷新中…";
  try {
    const res = await api("/api/brain/refresh-outcomes", { method: "POST" });
    toast(`已刷新 ${res.updated || 0} 条信号的最新价格与胜率`);
    await loadBrainOverview();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新胜率追踪";
  }
});

(async function init() {
  try {
    const savedSec = Number(localStorage.getItem("mr_auto_refresh_sec") || 0);
    if ($("auto-refresh-select") && [0, 15, 30, 60].includes(savedSec)) {
      $("auto-refresh-select").value = String(savedSec);
      if (savedSec > 0) _applyAutoRefresh(savedSec);
    }
  } catch {}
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
