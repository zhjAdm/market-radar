const trackingTime = (ts) => ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "暂无";
const trackingMoney = (v) => Number(v).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
const trackingSide = (s) => ({ buy: "买入", sell: "卖出", reduce: "减仓", add: "加仓", hold: "持有",
  stop_loss: "止损", take_profit: "止盈", t_trade: "做 T" })[s] || s || "—";

function trackText(text, cls = "muted") {
  const p = document.createElement("p");
  p.className = cls;
  p.textContent = text;
  return p;
}

function trackStats(...cards) {
  const grid = document.createElement("div");
  grid.className = "bt-summary";
  grid.append(...cards);
  return grid;
}

function trackChart(rows, keys, legend) {
  if (rows.length < 2) return trackText("记录满两天后显示趋势图");
  const box = document.createElement("figure");
  box.style.margin = "16px 0";
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 800 112");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.style.cssText = "width:100%;height:112px;background:var(--surface);border-radius:8px";
  const values = rows.flatMap((r) => keys.map((k) => r[k]));
  const low = Math.min(...values), high = Math.max(...values);
  keys.forEach((key, index) => {
    const line = document.createElementNS(svg.namespaceURI, "polyline");
    const points = rows.map((row, i) => {
      const y = high === low ? 56 : 102 - 92 * (row[key] - low) / (high - low);
      return [6 + 788 * i / (rows.length - 1), y].join(",");
    });
    line.setAttribute("points", points.join(" "));
    line.setAttribute("fill", "none");
    line.setAttribute("stroke", index ? "#9c773b" : "#0d6960");
    line.setAttribute("stroke-width", "2");
    line.setAttribute("vector-effect", "non-scaling-stroke");
    svg.append(line);
  });
  box.append(svg, trackText(`${rows[0].day} — ${rows.at(-1).day} · ${legend} · 范围 ${fmtNum(low)} 至 ${fmtNum(high)}`));
  return box;
}

function renderTrackingAssets(groups) {
  const el = $("track-assets");
  el.replaceChildren();
  if (!groups.length) el.append(trackText("在「我的持仓」录入第一笔持仓后开始统计。"));
  for (const g of groups) {
    el.append(trackStats(
      statBox(`${g.currency} 市值`, trackingMoney(g.value), `有报价 ${g.positions.length} 项 · 缺失 ${g.missing} 项`),
      statBox("累计盈亏估算", trackingMoney(g.profit), `保留流水 · 持仓成本 ${trackingMoney(g.cost)}`),
      statBox("已实现 / 浮动", `${trackingMoney(g.realized)} / ${trackingMoney(g.unrealized)}`),
      statBox("持仓净值变化", g.series.length > 1 ? fmtPct(g.change) : "待积累", `最大回撤 ${fmtPct(g.drawdown)}`)),
      trackChart(g.series, ["nav"], "持仓模拟净值"));
    if (g.positions.length) el.append(makeTable(["名称", "代码", "市值", "权重", "浮动盈亏"],
      g.positions.map((p) => [p.name, p.symbol, trackingMoney(p.value), fmtPct(p.weight, false), trackingMoney(p.pnl)])));
  }
}

function renderPaper(data) {
  const select = $("paper-rule"), prev = select.value;
  select.replaceChildren();
  for (const r of data.choices) select.add(new Option(`${r.market} · ${r.symbol} / ${r.name} #${r.rule_id}`, r.rule_id));
  if (!data.choices.length) select.add(new Option("请先在自选监控添加含买卖信号的策略", ""));
  if (data.choices.some((r) => String(r.rule_id) === prev)) select.value = prev;
  $("paper-start").disabled = !data.choices.length;
  const el = $("track-paper");
  el.replaceChildren();
  for (const a of data.accounts) {
    const last = a.days.at(-1);
    const head = trackText(`#${a.id} · ${a.symbol} / ${a.name} · ${a.active ? "跟踪中" : "已停止"}`, "sub-head");
    if (a.active) {
      const stop = document.createElement("button");
      stop.className = "btn sm";
      stop.textContent = "停止跟踪";
      stop.onclick = () => {
        if (confirm("停止后保留历史，账户不再更新。确认停止？")) trackingPost(stop, `/paper/${a.id}/stop`);
      };
      head.append(" ", stop);
    }
    const tpl = (state.templates || []).find((t) => t.key === a.template);
    const params = JSON.parse(a.params);
    const description = (tpl?.params || []).map((p) => `${p.label} ${params[p.key]}`).join(" · ");
    el.append(head, trackText(`${a.started} 创建 · 本金 ${trackingMoney(a.initial)} · 费率 ${a.fee}% · 滑点 ${a.slip} bp · ${description}`));
    if (!last) {
      el.append(trackText("尚无创建日之后的完整日线。"));
      continue;
    }
    el.append(trackStats(
      statBox("模拟权益", trackingMoney(last.equity), `现金 ${trackingMoney(last.cash)} · 持仓 ${fmtNum(last.units)}`),
      statBox("策略收益", fmtPct((last.equity / a.initial - 1) * 100), `回撤 ${fmtPct(a.drawdown)}`),
      statBox("持有基准", fmtPct((last.benchmark / a.initial - 1) * 100), `下一开盘指令 ${trackingSide(last.pending)}`)),
      trackChart(a.days, ["equity", "benchmark"], "绿线为模拟权益，棕线为买入持有基准"));
    const trades = a.days.filter((d) => d.side).reverse();
    if (trades.length) el.append(makeTable(["成交日", "方向", "成交价", "剩余份额", "现金"],
      trades.map((t) => [t.day, trackingSide(t.side), fmtNum(t.price), fmtNum(t.units), trackingMoney(t.cash)])));
  }
}

function renderTrackingReviews(r) {
  $("track-usage").textContent = `累计 ${r.calls} 次运行 · ${r.tokens.toLocaleString()} tokens`;
  const el = $("track-reviews");
  const ratio = (n, total) => total ? `${n}/${total} (${Math.round(n * 100 / total)}%)` : "样本不足";
  el.replaceChildren(trackStats(...["5", "20"].map((h) => {
    const s = r.summary[h];
    return statBox(`${h} 日方向命中`, ratio(s.hits, s.count),
      `同样本对比 · AI ${ratio(s.paired_hits, s.paired)} / 均线 ${ratio(s.rule_hits, s.paired)}`);
  })));
  const outcome = (v) => v ? `${fmtPct(v.change)} ${v.hit == null ? "" : v.hit ? "命中" : "未中"}` : "待数据";
  if (r.rows.length) el.append(makeTable(["信号日", "标的", "建议", "信号价", "均线对照", "5 日", "20 日"],
    r.rows.map((s) => [s.day, s.symbol, trackingSide(s.action), fmtNum(s.price), trackingSide(s.rule), outcome(s[5]), outcome(s[20])])));
}

async function loadTracking() {
  for (const id of ["track-assets", "track-journal", "track-paper", "track-reviews", "track-health", "paper-rule", "track-ops", "track-usage"]) {
    $(id).replaceChildren();
  }
  $("paper-start").disabled = true;
  try {
    const data = await api("/api/tracking");
    renderTrackingAssets(data.portfolio);
    renderJournal(data.journal || []);
    renderPaper(data);
    renderTrackingReviews(data.reviews);
    const m = data.maintenance;
    $("track-ops").textContent = `最近轮询 ${trackingTime(data.last_cycle)}` + (m ?
      ` · 后台复盘 ${trackingTime(m.last_tracking)} · 失败用户 ${m.failed_users || 0} · 备份 ${m.backup_error || m.backup || "等待首次运行"}` : "");
    if (m?.poll?.completed) $("track-ops").textContent += ` · 上轮后台检查 ${m.poll.checked} 项，异常 ${m.poll.errors} 项`;
    if (m?.poll?.error) $("track-ops").textContent += ` · 轮询错误 ${m.poll.error}（${trackingTime(m.poll.failed_at)}）`;
    const labels = {ok: "正常", stale: "过期", error: "失败", unknown: "日期未知", future: "日期超前"};
    $("track-health").replaceChildren(data.quality.length ? makeTable(
      ["标的", "来源", "行情时间", "最近采集", "采集时状态", "失败 / 观测", "最近有效"],
      data.quality.map((q) => [q.symbol, (q.source || "—") + (q.estimated ? " · 估算" : ""),
        q.quote_time || q.trade_date || "—", trackingTime(q.fetched), labels[q.status],
        `${q.failures} / ${q.attempts}`, trackingTime(q.last_ok)])) : trackText("刷新行情后显示监控记录。"));
  } catch (err) {
    toast(err.message, true);
  }
}

async function trackingPost(btn, path, body = {}) {
  btn.disabled = true;
  try {
    await api("/api/tracking" + path, { method: "POST", body: JSON.stringify(body) });
    await loadTracking();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = btn.id === "paper-start" && !$("paper-rule").value;
  }
}

$("track-refresh").onclick = (e) => trackingPost(e.currentTarget, "/refresh");
$("paper-form").onsubmit = (e) => {
  e.preventDefault();
  trackingPost($("paper-start"), "/paper", { rule_id: Number($("paper-rule").value),
    initial: Number($("paper-initial").value), fee: Number($("paper-fee").value), slip: Number($("paper-slip").value) });
};

function renderJournal(items) {
  const root = $("track-journal");
  root.replaceChildren();
  if (!items.length) root.append(trackText("添加并启用持仓或自选后自动开始，无需配置策略。"));
  const labels = { buy: "偏强", sell: "偏弱", none: "无新信号", mixed: "信号分歧" };
  for (const item of items) {
    const row = document.createElement("details");
    const head = document.createElement("summary");
    const latest = item.history[0];
    const progress = item.available < item.minimum ? `日线 ${item.available}/${item.minimum}` : "等待有效日线或下次更新";
    const verdict = latest ? `${item.day} · ${labels[item.direction]} ${latest.reasons.join("、")}` : progress;
    head.textContent = `${item.market.toUpperCase()} · ${item.symbol}　${verdict}`;
    row.append(head);
    root.append(row);
    if (latest) {
      row.append(trackText(`${item.first_day} 至 ${item.day} · ${item.bars} 根日线 · 持有基准 ${fmtPct(item.studies[0].benchmark)}`),
        makeTable(["策略", "最新信号", "已平仓", "收益", "最大回撤", "末段 20% 超额", "末段平仓"],
          item.studies.map((s) => [s.name, s.signals.join("、") || "—", s.closed, fmtPct(s.change),
            fmtPct(s.drawdown), fmtPct(s.tail_excess), s.tail_closed])));
    } else {
      row.append(trackText(`最新完整日线 ${item.last_bar || "暂无"}。少于 120 根或距今超过 7 天时不生成新判断。`));
    }
    if (item.lessons.length) {
      row.append(trackText("同标的历史经验", "sub-head"));
      for (const l of item.lessons) {
        const source = l.source === "ai" ? "AI" : "规则";
        const scope = l.samples < 10 ? "样本不足，仅展示" : "可供 AI 参考";
        row.append(trackText(`${source} 判断${labels[l.direction]}后 ${l.bars} 日，方向命中 ${l.hits}/${l.samples}，标的平均涨跌 ${fmtPct(l.mean_change_pct)}。 ${scope}`));
      }
    } else row.append(trackText("尚无到期的方向判断，继续积累样本。"));
    if (latest) row.append(makeTable(["判断日", "方向", "依据", "收盘价", "5 日涨跌", "20 日涨跌"],
      item.history.map((r) => [r.day, labels[r.direction], r.reasons.join("、") || "—", fmtNum(r.price),
        fmtPct(r.change5), fmtPct(r.change20)])));
  }
}
