"use strict";

const byId = (id) => document.getElementById(id);
const formatTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const formatDateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hourCycle: "h23", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit",
});
const statusLabels = { online: "在线", degraded: "部分数据缺失", offline: "离线", pending: "等待采样" };
const jobLabels = { PENDING: "正在排队", RUNNING: "运行中", CONFIGURING: "启动中", COMPLETING: "结束中", SUSPENDED: "已挂起", STOPPED: "已停下", RESIZING: "调整中", STAGE_OUT: "数据回传" };
const reasonLabels = { Priority: "等待更高优先级任务", Resources: "等待空闲资源",
  Dependency: "等待依赖任务", BeginTime: "等待开始时间",
  ReqNodeNotAvail: "所需节点暂不可用", QOSMaxJobsPerUserLimit: "达到该账户排队上限" };
const series = [
  { name: "GPU", key: "gpuPct", colorVariable: "--gpu", fallback: "#14836b" },
  { name: "内存", key: "memoryPct", colorVariable: "--memory", fallback: "#526fb5" },
  { name: "CPU", key: "cpuPct", colorVariable: "--cpu", fallback: "#a6611c" },
];
const chart = byId("trend-chart");
const tooltip = byId("chart-tooltip");
const refreshButton = byId("refresh");
const logoutButton = byId("logout");
let snapshot;
let trendNode = "";
let taskView = "queue";
let initialTaskView = true;
let refreshTimer;
let refreshRequest;
let needsLogin = false;
let plot;
let activityLastSent = 0;
let activityPending = false;
const historyByNode = new Map();
const historyCursors = new Map();
let historyQuery = "";
let lastHistoryFetch = 0;
let retryDelay = 0;
let historyBucketMs = 5000;
let longHistoryRequest;
const scopeKey = "gpu-ledger-admin-scope";
let adminScope = localStorage.getItem(scopeKey) === "personal" ? "personal" : "admin";

function safe(value) {
  return String(value ?? "—").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

function bytes(value) {
  if (!Number.isFinite(value)) return "—";
  if (value < 1024) return `${value} B`;
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  const order = Math.min(units.length - 1, Math.floor(Math.log(value) / Math.log(1024)));
  const scaled = value / 1024 ** order;
  return `${scaled.toLocaleString("zh-CN", { maximumFractionDigits: scaled >= 100 ? 0 : 1 })} ${units[order]}`;
}

function percentage(value) {
  return Number.isFinite(value) ? `${Math.round(value * 10) / 10}%` : "—";
}

function shortTime(value) {
  return value ? formatTime.format(new Date(value)) : "—";
}

function utilization(part, total) {
  return Number.isFinite(part) && Number.isFinite(total) && total > 0 ? 100 * part / total : null;
}

function average(values) {
  const finite = values.filter(Number.isFinite);
  return finite.length ? finite.reduce((total, value) => total + value, 0) / finite.length : null;
}

function statusPill(status, label) {
  return `<span class="pill ${statusLabels[status] ? status : "pending"}">${safe(label ?? statusLabels[status])}</span>`;
}

function bar(value, label, className = "") {
  const available = Number.isFinite(value);
  return `<progress class="${className}${available ? "" : " missing"}" aria-label="${safe(label)}" max="100" value="${available ? Math.min(100, Math.max(0, value)) : 0}"></progress>`;
}

function cancelRefresh() {
  clearTimeout(refreshTimer);
  refreshRequest?.abort();
  refreshRequest = undefined;
}

function clearLedger() {
  cancelRefresh();
  byId("dashboard").hidden = true;
  byId("section-nav").hidden = true;
  logoutButton.hidden = true;
  if (!snapshot) return;

  snapshot = undefined;
  plot = undefined;
  historyByNode.clear();
  historyCursors.clear();
  historyQuery = "";
  lastHistoryFetch = 0;
  retryDelay = 0;
  tooltip.hidden = true;
  chart.width = 0;
  chart.setAttribute("aria-label", "CPU、内存和 GPU 负载趋势");
  for (const id of ["summary", "node-cards", "gpu-cards", "gpu-count", "live-status", "sample-time",
    "chart-nodes", "chart-tooltip", "trend-subtitle", "account-count", "account-table", "account-note",
    "health-notice",
    "queue-status", "task-caption", "task-table"]) {
    byId(id).replaceChildren();
  }
  for (const id of ["account-node", "account-name", "task-node", "task-account"]) {
    const select = byId(id);
    select.replaceChildren();
    delete select.dataset.values;
    delete select.dataset.ready;
  }
}

function showLogin(message = "") {
  needsLogin = true;
  clearLedger();
  byId("admin-view-switch").hidden = true;
  byId("loading").hidden = true;
  byId("login").hidden = false;
  byId("login-error").textContent = message;
}

function showLoading() {
  byId("login").hidden = true;
  const loading = byId("loading");
  loading.textContent = "正在连接台账…";
  loading.hidden = false;
}

function summaryCard(name, value, detail) {
  return `<article><span class="summary-name">${safe(name)}</span><strong class="summary-value">${safe(value)}</strong><span class="summary-detail">${safe(detail)}</span></article>`;
}

function renderOverview() {
  const admin = snapshot.viewer?.admin === true;
  const canAdmin = snapshot.viewer?.canAdmin === true;
  const username = snapshot.viewer?.username || "";
  const living = snapshot.nodes.filter((node) => node.status === "online" || node.status === "degraded");
  const devices = living.flatMap((node) => node.gpus);
  const ownDevices = admin ? devices : devices.filter((gpu) => gpu.allocated);
  const count = new Set(living.flatMap((node) => node.accounts.map((account) => account.name))).size;
  const nodeTimes = living.map((node) => node.observedAt).filter(Boolean);
  const vramUsed = devices.reduce((n, device) => n + (device.memoryUsedBytes ?? 0), 0);
  const vramTotal = devices.reduce((n, device) => n + (device.memoryTotalBytes ?? 0), 0);
  const latestAt = nodeTimes.sort().at(-1);
  const ownAccount = snapshot.nodes[0]?.accounts?.[0];
  const pendingJobs = snapshot.queue.jobs.filter((job) => job.state === "PENDING").length;
  const health = snapshot.health;
  const healthIssues = [];
  if (health && !health.ready) healthIssues.push("实时采样暂不可用，页面显示最近一次收到的数据");
  if (health?.queue?.status && (health.queue.status !== "online" || health.queue.dataAgeSeconds > 15)) {
    healthIssues.push("Slurm 队列暂不可用");
  }
  if (health?.slurm?.status && health.slurm.status !== "matched") healthIssues.push("两台节点的 Slurm 配置不一致");
  if (health?.storagePressure?.length) healthIssues.push("存储空间达到预警阈值");
  if (health?.warningCount) healthIssues.push(`${health.warningCount} 项采集警告`);
  if (Number.isFinite(health?.tls?.daysRemaining) && health.tls.daysRemaining < 30) {
    healthIssues.push(`HTTPS 证书将在 ${health.tls.daysRemaining} 天后到期`);
  }
  const healthNotice = byId("health-notice");
  healthNotice.hidden = healthIssues.length === 0;
  healthNotice.textContent = healthIssues.join(" · ");
  byId("identity-label").textContent = admin
    ? `${snapshot.nodes.map((node) => node.id).join(" · ")} · 管理员`
    : username + (canAdmin ? " · 个人视图" : " · 成员");
  const scopePicker = byId("admin-view-switch");
  scopePicker.hidden = !canAdmin;
  if (canAdmin) byId("ledger-scope").value = snapshot.viewer.scope;
  byId("overview-title").textContent = admin ? "集群资源概览" : "我的资源概览";
  byId("overview-copy").textContent = admin
    ? "查看两台服务器的资源占用、账户用量和任务。"
    : "查看自己的任务、Slurm 队列、GPU 和账户用量。";
  byId("nodes-title").textContent = admin ? "节点资源" : "我的资源";
  byId("nodes-subtitle").textContent = admin ? "CPU、系统内存与磁盘" : "仅显示你的账户用量";
  byId("gpu-title").textContent = admin ? "GPU 设备" : "可调度 GPU";
  byId("gpu-subtitle").textContent = admin
    ? "负载、显存、温度与功耗"
    : devices.length ? "显示权限内机器的全部 GPU，并标出你当前作业的分配状态" : "当前没有可调度的 GPU 节点";
  byId("account-subtitle").textContent = admin ? "按节点查看" : "仅显示你的账户";
  const live = byId("live-status");
  live.className = `pill ${living.length === snapshot.nodes.length ? "online" : living.length ? "degraded" : "pending"}`;
  live.textContent = living.length === snapshot.nodes.length ? "实时采样" : living.length ? "部分节点在线" : "等待节点";
  byId("sample-time").textContent = latestAt ? `更新于 ${shortTime(latestAt)}` : "";
  byId("summary").innerHTML = admin ? [
    summaryCard("在线节点", `${living.length} / ${snapshot.nodes.length}`,
      snapshot.nodes.map((node) => node.id).join("  ·  ")),
    summaryCard("GPU 平均负载", percentage(average(devices.map((gpu) => gpu.utilization))),
      `${devices.length} 张在线设备`),
    summaryCard("显存使用", vramTotal ? bytes(vramUsed) : "—", vramTotal ? `总计 ${bytes(vramTotal)}` : "等待设备数据"),
    summaryCard("已发现账户", living.length ? String(count) : "—", "由系统自动同步"),
  ].join("") : [
    summaryCard("我的作业 GPU", String(ownDevices.length), ownDevices.length ? "仅统计已分配给你的卡" : "当前无已分配 GPU"),
    summaryCard("GPU 平均负载", percentage(average(devices.map((gpu) => gpu.utilization))),
      devices.length ? "统计可见机器全部 GPU" : "暂无可见 GPU"),
    summaryCard("排队任务", living.length ? String(pendingJobs) : "—", "资源由 Slurm 调度"),
    summaryCard("我的内存", ownAccount ? bytes(ownAccount.rssBytes) : "—",
      ownAccount ? `${ownAccount.processCount ?? 0} 个进程` : "暂无账户数据"),
  ].join("");

  byId("node-cards").innerHTML = snapshot.nodes.map((node) => {
    if (!admin) {
      const account = node.accounts?.[0];
      const diskSource = account?.diskScope === "filesystem" ? "共享整卷配额"
        : account?.diskScope === "home" ? "本机家目录" : "等待磁盘采样";
      const diskLimit = Number(account?.diskLimitBytes) > 0 ? bytes(account.diskLimitBytes) : null;
      const diskCapacity = Number(account?.diskCapacityBytes) > 0 ? bytes(account.diskCapacityBytes) : null;
      const diskTotalBytes = Number(account?.diskLimitBytes) > 0
        ? account.diskLimitBytes : Number(account?.diskCapacityBytes) > 0 ? account.diskCapacityBytes : null;
      const diskValue = diskTotalBytes ? `${bytes(account?.diskBytes)} / ${bytes(diskTotalBytes)}` : bytes(account?.diskBytes);
      const diskRatio = diskTotalBytes && Number.isFinite(account?.diskBytes)
        ? 100 * account.diskBytes / diskTotalBytes : null;
      return `<article class="node"><div class="node-head"><strong>当前账户资源用量</strong>${statusPill(node.status)}</div>
        <div class="member-stats">
          <div><span>进程数</span><strong>${safe(account?.processCount)}</strong></div>
          <div><span>CPU 使用率</span><strong>${safe(percentage(account?.cpuPercent))}</strong></div>
          <div><span>内存 RSS</span><strong>${safe(bytes(account?.rssBytes))}</strong></div>
          <div><span>显存占用</span><strong>${safe(bytes(account?.gpuMemoryBytes))}</strong></div>
          <div><span>磁盘占用</span><strong>${safe(diskValue)}</strong><small>${safe(diskLimit ? `已用 / 配额 · ${percentage(diskRatio)}` : diskCapacity ? `已用 / 整卷容量 · ${percentage(diskRatio)}` : diskSource)}</small></div>
        </div></article>`;
    }
    const metric = (name, value, description, kind) => `<div class="metric-row"><span>${safe(name)}</span>${bar(value, `${node.id} ${name}`, kind)}<b>${safe(description)}</b></div>`;
    const cpu = node.cpu?.utilization;
    const ram = node.memory;
    const fs = node.filesystems.map((disk) => {
      const label = disk.sharedFrom ? `${disk.mount} 共享` : disk.mount === "/" ? "系统盘" : disk.mount;
      const warning = Number.isFinite(disk.usedPct) && disk.usedPct >= 80 ? " · 空间紧张" : "";
      const value = Number.isFinite(disk.usedPct) ? `${percentage(disk.usedPct)} · 余 ${bytes(disk.availableBytes)}${warning}` : "—";
      return `<div title="${safe(disk.sharedFrom ? `${disk.sharedFrom} 提供的共享盘` : disk.source)}">${metric(label, disk.usedPct, value, disk.usedPct >= 90 ? "disk-bar hot" : disk.usedPct >= 80 ? "disk-bar warn" : "disk-bar")}</div>`;
    }).join("");
    const warning = node.warnings.length ? `<p class="node-note">${safe(node.warnings.join(" · "))}</p>` : "";
    return `<article class="node"><div class="node-head"><strong>${safe(node.id)}</strong>${statusPill(node.status)}</div>
      ${metric("CPU", cpu, node.cpu ? `${percentage(cpu)} · ${node.cpu.cores} 核` : "—", "")}
      ${metric("内存", ram ? utilization(ram.usedBytes, ram.totalBytes) : null, ram ? `${bytes(ram.usedBytes)} / ${bytes(ram.totalBytes)}` : "—", "mem-bar")}
      ${fs}${warning}</article>`;
  }).join("");

  const cards = snapshot.nodes.flatMap((node) => node.gpus.map((gpu) => {
    const memory = utilization(gpu.memoryUsedBytes, gpu.memoryTotalBytes);
    const percent = Number.isFinite(gpu.utilization) ? Math.round(gpu.utilization) + "%" : "—";
    const gpuState = !admin ? (gpu.allocated ? "本作业已分配" : gpu.occupied ? "其他作业占用"
      : gpu.active ? "无 Slurm 分配 · 有本地进程" : "空闲") : null;
    const gpuLabel = admin ? `${node.id} / GPU ${gpu.index}` : `${gpu.node} / GPU ${gpu.index}`;
    return `<article class="gpu-card${node.status === "offline" ? " stale" : ""}">
      <div class="ring" data-util="${Number.isFinite(gpu.utilization) ? gpu.utilization : 0}" aria-label="GPU 负载 ${percent}"><strong>${percent}</strong></div>
      <div><span class="gpu-id">${safe(gpuLabel)}${gpuState ? ` · ${safe(gpuState)}` : ""}</span><strong class="gpu-name">${safe(gpu.name)}</strong>
      <div class="gpu-note"><span>${safe(bytes(gpu.memoryUsedBytes))} / ${safe(bytes(gpu.memoryTotalBytes))}</span>
      <span>${Number.isFinite(gpu.temperatureC) ? `${Math.round(gpu.temperatureC)} °C` : "—"}</span>
      <span>${Number.isFinite(gpu.powerWatts) ? `${Math.round(gpu.powerWatts)} W` : "—"}</span></div>
      ${bar(memory, "显存使用率", "mem-bar")}</div></article>`;
  }));
  const emptyGpus = admin
    ? "等待 GPU 指标。"
    : "当前账户没有可调度的 GPU 节点。";
  byId("gpu-cards").innerHTML = cards.join("") || `<p class="empty">${emptyGpus}</p>`;
  for (const ring of byId("gpu-cards").querySelectorAll(".ring")) {
    ring.style.setProperty("--value", `${ring.dataset.util}%`);
  }
  const allocatedCount = devices.filter((gpu) => gpu.allocated).length;
  byId("gpu-count").textContent = devices.length
    ? admin ? `${devices.length} 张在线` : `${devices.length} 张可见 · ${allocatedCount} 张本作业分配`
    : "";

  if (!snapshot.nodes.some((node) => node.id === trendNode)) trendNode = snapshot.nodes[0]?.id;
  const chartNodes = byId("chart-nodes");
  chartNodes.hidden = !admin;
  byId("legend-gpu").textContent = admin ? "GPU 负载" : "可见 GPU 平均负载";
  byId("legend-memory").textContent = admin ? "内存" : "我的内存";
  byId("legend-cpu").textContent = admin ? "CPU" : "我的 CPU";
  if (chartNodes.children.length !== snapshot.nodes.length) {
    chartNodes.replaceChildren(...snapshot.nodes.map((node) => {
      const button = document.createElement("button");
      button.textContent = node.id;
      button.type = "button";
      button.dataset.node = node.id;
      button.addEventListener("click", () => {
        trendNode = node.id;
        updateTrendButtons();
        updateTrendForSelection();
      });
      return button;
    }));
  }
  updateTrendButtons();
  renderChart();
}

function updateTrendButtons() {
  for (const button of byId("chart-nodes").children) {
    const selected = button.dataset.node === trendNode;
    button.classList.toggle("is-selected", selected);
    button.setAttribute("aria-pressed", selected);
  }
}

function renderChart() {
  const width = chart.clientWidth;
  const height = chart.clientHeight;
  if (!snapshot || !width || !height) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  chart.width = width * dpr;
  chart.height = height * dpr;
  const context = chart.getContext("2d");
  context.scale(dpr, dpr);
  const styles = getComputedStyle(document.documentElement);
  const chartGrid = styles.getPropertyValue("--chart-grid").trim() || "#e0ebe3";
  const chartText = styles.getPropertyValue("--chart-text").trim() || "#546963";
  const colors = new Map(series.map((metric) => [
    metric.key,
    styles.getPropertyValue(metric.colorVariable).trim() || metric.fallback,
  ]));
  const left = 34;
  const right = width - 12;
  const top = 13;
  const bottom = height - 29;
  const minutes = Number(byId("trend-range").value);
  const end = Date.parse(snapshot.now);
  const start = end - minutes * 60000;
  const history = historyByNode.get(trendNode) ?? [];
  const points = history.map((sample) => ({ ...sample, time: Date.parse(sample.at) }))
    .filter((sample) => sample.time >= start && sample.time <= end);
  const x = (time) => left + (right - left) * (time - start) / (end - start);
  const y = (pct) => bottom - (bottom - top) * pct / 100;
  context.font = "11px system-ui, sans-serif";
  context.lineWidth = 1;
  context.fillStyle = chartText;
  context.strokeStyle = chartGrid;
  context.textAlign = "right";
  for (const level of [0, 25, 50, 75, 100]) {
    context.beginPath();
    context.moveTo(left, y(level) + .5);
    context.lineTo(right, y(level) + .5);
    context.stroke();
    context.fillText(level + "%", left - 6, y(level) + 4);
  }
  context.textAlign = "center";
  for (const step of [0, 1, 2, 3]) {
    const time = start + (end - start) * step / 3;
    const labelX = step === 3 ? right - 10 : x(time);
    context.fillText(minutes > 120 ? formatDateTime.format(new Date(time)).replace("/", "-") : shortTime(time).slice(0, 5),
      labelX, height - 7);
  }

  let hasData = false;
  const gapLimit = Math.max(3 * historyBucketMs, 65000);
  for (const metric of series) {
    context.strokeStyle = colors.get(metric.key);
    context.fillStyle = colors.get(metric.key);
    context.lineWidth = 2;
    context.beginPath();
    let lastTime = null;
    const finite = [];
    for (const point of points) {
      const value = point[metric.key];
      if (!Number.isFinite(value)) {
        lastTime = null;
        continue;
      }
      if (lastTime === null || point.time - lastTime > gapLimit) {
        context.moveTo(x(point.time), y(value));
      } else {
        context.lineTo(x(point.time), y(value));
      }
      lastTime = point.time;
      finite.push(point);
    }
    context.stroke();
    if (finite.length) {
      hasData = true;
      const last = finite.at(-1);
      context.beginPath();
      context.arc(x(last.time), y(last[metric.key]), 3.2, 0, 2 * Math.PI);
      context.fill();
    }
  }
  if (!hasData) {
    context.fillStyle = chartText;
    context.font = "13px system-ui, sans-serif";
    context.fillText("等待历史采样", (left + right) / 2, (top + bottom) / 2);
  }
  plot = { points, start, end, left, right, x, rangeMinutes: minutes };
  tooltip.hidden = true;
  const admin = snapshot.viewer?.admin === true;
  const longRange = minutes > 120;
  const trendLabel = admin ? trendNode : "我的资源";
  const visibleGpuNodes = Array.from(new Set(
    snapshot.nodes.flatMap((node) => node.gpus.map((gpu) => gpu.node).filter(Boolean)))).join(" · ");
  const latest = points.at(-1);
  const latestDescription = latest
    ? `。最新 GPU ${percentage(latest.gpuPct)}，内存 ${percentage(latest.memoryPct)}，CPU ${percentage(latest.cpuPct)}`
    : "";
  chart.setAttribute("aria-label", `${trendLabel} 近 ${minutes} 分钟负载趋势，${points.length} 个采样点${latestDescription}`);
  byId("trend-subtitle").textContent = longRange
    ? `${admin ? trendNode : visibleGpuNodes || "可调度节点"} · 历史硬件趋势，按 ${Math.round(historyBucketMs / 1000)} 秒聚合`
    : admin
      ? `${trendNode} · 实时采样 1 秒，趋势每 5 秒聚合`
      : `${visibleGpuNodes || "可调度 GPU"} · GPU 取全机平均，CPU/内存仅统计本人`;
  byId("legend-gpu").textContent = longRange ? "节点 GPU 平均负载" : admin ? "GPU 负载" : "可见 GPU 平均负载";
  byId("legend-memory").textContent = longRange ? "节点内存" : admin ? "内存" : "我的内存";
  byId("legend-cpu").textContent = longRange ? "节点 CPU" : admin ? "CPU" : "我的 CPU";
}

function mergeHistory(nodeId, points) {
  if (!Array.isArray(points)) return;
  const merged = new Map((historyByNode.get(nodeId) ?? []).map((point) => [point.at, point]));
  for (const point of points) {
    if (typeof point?.at === "string") merged.set(point.at, point);
  }
  const series = Array.from(merged.values()).sort((a, b) => a.at.localeCompare(b.at)).slice(-1440);
  historyByNode.set(nodeId, series);
  if (series.length) historyCursors.set(nodeId, series.at(-1).at);
}

async function loadLongHistory(minutes) {
  longHistoryRequest?.abort();
  const request = new AbortController();
  longHistoryRequest = request;
  const node = trendNode;
  byId("trend-subtitle").textContent = "正在读取历史趋势…";
  try {
    const response = await fetch(
      `/api/v1/history?hours=${encodeURIComponent(minutes / 60)}&node=${encodeURIComponent(node)}&scope=${encodeURIComponent(adminScope)}`,
      { cache: "no-store", signal: request.signal },
    );
    if (response.status === 401) {
      showLogin("登录已失效，请重新登录。");
      return;
    }
    if (!response.ok) throw new Error(`读取历史失败（HTTP ${response.status}）`);
    const data = await response.json();
    if (request !== longHistoryRequest) return;
    if (!Array.isArray(data.points)) throw new Error("历史数据格式无效");
    historyBucketMs = Math.max(1, Number(data.bucketSeconds) || 5) * 1000;
    historyByNode.set(node, []);
    historyCursors.delete(node);
    mergeHistory(node, data.points);
    renderChart();
  } catch (error) {
    if (error.name === "AbortError") return;
    const notice = byId("connection-notice");
    notice.textContent = "历史数据暂时无法读取，正在显示已加载的数据。";
    notice.hidden = false;
    console.warn(error);
    renderChart();
  } finally {
    if (request === longHistoryRequest) {
      longHistoryRequest = undefined;
    }
  }
}

function updateTrendForSelection() {
  const minutes = Number(byId("trend-range").value);
  if (minutes > 120) {
    loadLongHistory(minutes);
  } else {
    longHistoryRequest?.abort();
    longHistoryRequest = undefined;
    byId("trend-range").disabled = false;
    const nextBucketMs = Math.max(1, Number(snapshot?.historyIntervalSeconds) || 5) * 1000;
    const wasCoarse = historyBucketMs > nextBucketMs * 1.5;
    historyBucketMs = nextBucketMs;
    if (wasCoarse) {
      historyByNode.clear();
      historyCursors.clear();
      historyQuery = "";
      lastHistoryFetch = 0;
      renderChart();
      cancelRefresh();
      refresh(true);
    } else {
      renderChart();
    }
  }
}

function exportHistory() {
  const minutes = Number(byId("trend-range").value);
  const end = Date.parse(snapshot.now);
  const start = end - minutes * 60000;
  const points = (historyByNode.get(trendNode) ?? [])
    .filter((point) => Date.parse(point.at) >= start && Date.parse(point.at) <= end);
  const csvCell = (value) => `"${String(value ?? "").replace(/"/g, '""')}"`;
  const lines = [["时间", "CPU百分比", "内存百分比", "GPU百分比"],
    ...points.map((point) => [point.at, point.cpuPct, point.memoryPct, point.gpuPct])]
    .map((row) => row.map(csvCell).join(","));
  const blob = new Blob([`\ufeff${lines.join("\r\n")}`], { type: "text/csv;charset=utf-8" });
  const link = document.createElement("a");
  const stamp = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai" }).format(new Date());
  link.href = URL.createObjectURL(blob);
  link.download = `gpu-ledger-history-${trendNode}-${minutes}m-${stamp}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function indicatePoint(event) {
  if (!plot?.points.length) return;
  const offset = event.clientX - chart.getBoundingClientRect().left;
  const targetTime = plot.start + (plot.end - plot.start) * (offset - plot.left) / (plot.right - plot.left);
  const sample = plot.points.reduce((nearest, point) =>
    Math.abs(point.time - targetTime) < Math.abs(nearest.time - targetTime) ? point : nearest);
  if (Math.abs(plot.x(sample.time) - offset) > 24) {
    tooltip.hidden = true;
    return;
  }
  const timeLabel = plot.rangeMinutes > 120
    ? formatDateTime.format(new Date(sample.time)) : shortTime(sample.time);
  tooltip.innerHTML = `<strong>${safe(timeLabel)}</strong>` +
    series.map((metric) => `${safe(metric.name)} ${safe(percentage(sample[metric.key]))}`).join("<br>");
  tooltip.hidden = false;
  tooltip.style.left = `${Math.max(3, Math.min(chart.clientWidth - tooltip.offsetWidth - 3, offset + 10))}px`;
}

function options(select, values, defaultValue = "") {
  const selected = select.value;
  const signature = JSON.stringify(values);
  if (select.dataset.values === signature) return;
  select.dataset.values = signature;
  select.replaceChildren(...values.map(([value, label]) => new Option(label, value)));
  if (values.some(([value]) => value === selected) && select.dataset.ready) {
    select.value = selected;
  } else if (values.some(([value]) => value === defaultValue)) {
    select.value = defaultValue;
  }
  select.dataset.ready = "true";
}

function table(headers, rows, empty) {
  if (!rows.length) return `<p class="empty">${safe(empty)}</p>`;
  return `<table class="mobile-table"><thead><tr>${headers.map((header) => `<th scope="col">${safe(header)}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((row) => `<tr>${row.map((cell, i) =>
      `<td data-label="${safe(headers[i])}"${i === 0 ? ' class="mono"' : ""}><span>${cell}</span></td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

function renderAccounts() {
  const admin = snapshot.viewer?.admin === true;
  const nodeSelect = byId("account-node");
  const accountSelect = byId("account-name");
  byId("account-filters").hidden = !admin;
  byId("account-tools").hidden = !admin;
  options(nodeSelect, snapshot.nodes.map((node) => [node.id, node.id]), snapshot.nodes[0]?.id);
  const node = snapshot.nodes.find((item) => item.id === nodeSelect.value) ?? snapshot.nodes[0];
  const accounts = node?.accounts ?? [];
  if (admin) {
    options(accountSelect, [["", "全部账户"], ...accounts.map((account) => [account.name, account.name])],
      snapshot.viewer?.username);
  } else {
    options(accountSelect, accounts.map((account) => [account.name, account.name]));
  }
  const selected = admin
    ? accounts.filter((account) => !accountSelect.value || account.name === accountSelect.value)
    : accounts.slice(0, 1);
  const term = byId("account-search").value.trim().toLocaleLowerCase();
  const activeOnly = byId("account-active").checked;
  const filtered = selected.filter((account) =>
    (!term || account.name.toLocaleLowerCase().includes(term))
    && (!activeOnly || (account.processCount || 0) > 0 || (account.gpuMemoryBytes || 0) > 0));
  const sort = byId("account-sort").value;
  const sorters = {
    name: (a, b) => a.name.localeCompare(b.name),
    cpu: (a, b) => (b.cpuPercent || 0) - (a.cpuPercent || 0),
    rss: (a, b) => (b.rssBytes || 0) - (a.rssBytes || 0),
    gpu: (a, b) => (b.gpuMemoryBytes || 0) - (a.gpuMemoryBytes || 0),
    disk: (a, b) => (b.diskBytes || 0) - (a.diskBytes || 0),
  };
  const sorted = [...filtered].sort(sorters[sort] ?? sorters.name);
  byId("account-count").textContent = accounts.length
    ? `${sorted.length === accounts.length ? accounts.length : `${sorted.length} / ${accounts.length}`} 个${admin ? "账户" : "个人账户"}`
    : "";
  const rows = sorted.map((account) => {
    const source = account.diskScope === "filesystem" ? "共享整卷" : account.diskScope === "home" ? "本机家目录" : null;
    const diskLimit = Number(account.diskLimitBytes) > 0 ? bytes(account.diskLimitBytes) : null;
    const diskCapacity = Number(account.diskCapacityBytes) > 0 ? bytes(account.diskCapacityBytes) : null;
    const diskTotalBytes = Number(account.diskLimitBytes) > 0
      ? account.diskLimitBytes : Number(account.diskCapacityBytes) > 0 ? account.diskCapacityBytes : null;
    const diskValue = diskLimit ? `已用 ${bytes(account.diskBytes)} / 配额 ${diskLimit}`
      : diskCapacity ? `已用 ${bytes(account.diskBytes)} / 整卷容量 ${diskCapacity}` : bytes(account.diskBytes);
    const detail = source && account.diskObservedAt ? `<small>${safe(source)} · ${safe(shortTime(account.diskObservedAt))}</small>` : "";
    const diskRatio = diskTotalBytes && Number.isFinite(account.diskBytes)
      ? 100 * account.diskBytes / diskTotalBytes : null;
    const quotaWarning = Number.isFinite(diskRatio) && diskRatio >= 80
      ? `<small class="quota-warning">已使用 ${safe(percentage(diskRatio))}</small>` : "";
    return [safe(account.name), safe(account.processCount), safe(percentage(account.cpuPercent)),
      safe(bytes(account.rssBytes)), safe(bytes(account.gpuMemoryBytes)), safe(diskValue) + detail + quotaWarning];
  });
  byId("account-table").innerHTML = table(["账户", "进程", "CPU", "内存 RSS", "显存", "磁盘"], rows,
    accounts.length ? "当前筛选条件下没有匹配账户。" : "等待账户采样。");
  const scope = node?.status === "offline" ? `显示 ${shortTime(node.observedAt)} 的最后一次采样。 ` : "";
  byId("account-note").textContent = scope + (admin
    ? "RSS 为账户进程常驻内存之和，共享页可能重复计入。进程 CPU 以单核为 100%。磁盘显示为已用/配额；未启用配额的节点显示已用/整卷容量。"
    : "仅显示你自己的账户用量。RSS 为常驻内存之和，进程 CPU 以单核为 100%。磁盘有用户配额时显示配额，否则显示整卷容量。");
}

function exportAccounts() {
  const admin = snapshot.viewer?.admin === true;
  const nodeId = byId("account-node").value || snapshot.nodes[0]?.id;
  const node = snapshot.nodes.find((item) => item.id === nodeId) ?? snapshot.nodes[0];
  const accounts = node?.accounts ?? [];
  const selectedName = byId("account-name").value;
  const selected = admin
    ? accounts.filter((account) => !selectedName || account.name === selectedName)
    : accounts.slice(0, 1);
  const term = byId("account-search").value.trim().toLocaleLowerCase();
  const activeOnly = byId("account-active").checked;
  const filtered = selected.filter((account) =>
    (!term || account.name.toLocaleLowerCase().includes(term))
    && (!activeOnly || (account.processCount || 0) > 0 || (account.gpuMemoryBytes || 0) > 0));
  const csvCell = (value) => `"${String(value ?? "").replace(/"/g, '""')}"`;
  const header = ["节点", "账户", "进程数", "CPU百分比", "内存RSS字节", "显存字节",
    "磁盘已用字节", "磁盘配额字节", "整卷容量字节", "磁盘采集时间"];
  const lines = [header, ...filtered.map((account) => [
    admin ? node?.id || "" : "个人", account.name, account.processCount, account.cpuPercent,
    account.rssBytes, account.gpuMemoryBytes, account.diskBytes, account.diskLimitBytes,
    account.diskCapacityBytes,
    account.diskObservedAt,
  ])].map((row) => row.map(csvCell).join(","));
  const blob = new Blob([`\ufeff${lines.join("\r\n")}`], { type: "text/csv;charset=utf-8" });
  const link = document.createElement("a");
  const stamp = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai" }).format(new Date());
  link.href = URL.createObjectURL(blob);
  link.download = `gpu-ledger-accounts-${stamp}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

function queueNodeMatches(job, node) {
  if (!node || !job.nodeList) return true;
  if (job.nodeList.split(",").includes(node)) return true;
  const match = node.match(/^(\D+)(\d+)$/);
  if (!match) return false;
  const parts = [...job.nodeList.matchAll(/([^,\[\]]+)\[([^\]]+)\]/g)];
  return parts.some(([, prefix, values]) => prefix === match[1] && values.split(",").some((range) => {
    const [lo, hi = lo] = range.split("-");
    return Number(match[2]) >= Number(lo) && Number(match[2]) <= Number(hi);
  }));
}

function renderTasks() {
  const admin = snapshot.viewer?.admin === true;
  if (initialTaskView && snapshot.queue.status !== "pending") {
    initialTaskView = false;
    if (!snapshot.queue.jobs.length && snapshot.nodes.some((node) => node.tasks.some((task) => task.type === "gpu"))) {
      taskView = "gpu";
    }
  }
  const nodeSelect = byId("task-node");
  const accountSelect = byId("task-account");
  byId("task-filters").hidden = !admin;
  const nodeId = nodeSelect.value;
  options(nodeSelect, [["", "全部节点"], ...snapshot.nodes.map((node) => [node.id, node.id])]);
  const nodes = snapshot.nodes.filter((node) => !nodeId || node.id === nodeId);
  const names = new Set(nodes.flatMap((node) => node.accounts.map((account) => account.name)));
  for (const job of snapshot.queue.jobs) if (queueNodeMatches(job, nodeId)) names.add(job.account);
  options(accountSelect, [["", "全部账户"], ...Array.from(names).sort().map((name) => [name, name])]);
  const account = accountSelect.value;
  const matches = (row) => !account || row.account === account;
  for (const button of document.querySelectorAll(".task-tab")) {
    const selected = button.dataset.view === taskView;
    button.classList.toggle("is-selected", selected);
    button.setAttribute("aria-pressed", selected);
  }
  const queue = snapshot.queue;
  const badge = byId("queue-status");
  badge.hidden = taskView !== "queue";
  badge.className = `pill ${queue.status}`;
  badge.textContent = queue.status === "online" ? "Slurm 已连接" : queue.status === "offline" ? "Slurm 暂不可用" : "等待队列";
  if (taskView === "queue") {
    const visibleJobs = queue.jobs.filter((job) => matches(job) && queueNodeMatches(job, nodeId));
    const rows = visibleJobs.map((job) => {
      const pending = job.state === "PENDING";
      const reason = pending && job.stateReason && job.stateReason !== "None"
        ? `<small>${safe(reasonLabels[job.stateReason] ?? job.stateReason)}</small>` : "";
      const status = pending
        ? safe(jobLabels.PENDING) + reason + `<small>估算前方 ${safe(job.queuePosition ?? "—")} 个任务</small>`
        : safe(jobLabels[job.state] ?? job.state)
          + (job.gpuCount ? `<small>已分配 ${safe(job.gpuCount)} 张 GPU</small>` : "");
      return admin
        ? [safe(job.name) + `<small>#${safe(job.id)}</small>`, safe(job.account), status,
          safe(job.nodeList || "待分配"), safe(job.partition), safe(job.elapsed)]
        : [safe(job.name) + `<small>#${safe(job.id)}</small>`, status, safe(job.partition), safe(job.elapsed)];
    });
    byId("task-caption").textContent = queue.status === "offline" && queue.observedAt
      ? `最后更新 ${shortTime(queue.observedAt)}`
      : "排队和运行中的 Slurm 作业 · 排队位次为调度前估算 · 资源由 Slurm 分配";
    byId("task-table").innerHTML = admin
      ? table(["作业", "账户", "状态", "节点", "分区", "运行时长"], rows,
        queue.status === "online" ? "当前筛选范围内没有排队或运行中的作业。" : "等待 Slurm 队列数据。")
      : table(["作业", "状态", "分区", "运行时长"], rows,
        queue.status === "online" ? "当前没有排队或运行中的作业。" : "等待 Slurm 队列数据。")
        + '<p class="footnote">资源与 GPU 由 Slurm 根据分区资源、优先级和队列状态自动分配。</p>';
    return;
  }
  const gpu = taskView === "gpu";
  const list = nodes.flatMap((node) => node.tasks.filter((task) => task.type === taskView && matches(task))
    .map((task) => ({ ...task, node: node.id, offline: node.status === "offline" })));
  const rows = list.map((task) => [
    safe(task.name) + `<small>PID ${safe(task.pid)}</small>`,
    ...(admin ? [safe(task.account)] : []),
    safe(gpu ? `${task.node} / GPU ${task.gpuIndex}` : "本机进程")
      + (task.offline ? "<small>最后一次采样</small>" : ""),
    safe(gpu ? bytes(task.gpuMemoryBytes) : percentage(task.cpuPercent)),
    safe(bytes(task.rssBytes)),
  ]);
  byId("task-caption").textContent = gpu ? "GPU 进程与各自显存" : "每个账户最多显示 5 个主要进程";
  byId("task-table").innerHTML = table(["任务", ...(admin ? ["账户"] : []), admin ? (gpu ? "GPU" : "节点") : "资源",
      gpu ? "显存" : "CPU", "内存 RSS"],
    rows, gpu ? "当前筛选范围内没有检测到 GPU 进程。" : "当前筛选范围内没有检测到进程。");
}

function render() {
  needsLogin = false;
  activityLastSent = Date.now();
  byId("loading").hidden = true;
  byId("login").hidden = true;
  byId("dashboard").hidden = false;
  byId("section-nav").hidden = false;
  logoutButton.hidden = false;
  byId("connection-notice").hidden = true;
  renderOverview();
  renderAccounts();
  renderTasks();
}

async function refresh(force = false) {
  if (refreshRequest || needsLogin || logoutButton.disabled || (!force && document.hidden)) return;
  clearTimeout(refreshTimer);
  const request = new AbortController();
  refreshRequest = request;
  refreshButton.disabled = true;
  const wantsHistory = !snapshot || Date.now() - lastHistoryFetch >= 5000;
  if (wantsHistory) lastHistoryFetch = Date.now();
  const scope = `scope=${encodeURIComponent(adminScope)}`;
  const endpoint = wantsHistory
    ? `/api/v1/ledger?${historyQuery || "history=all"}&${scope}`
    : `/api/v1/ledger?${scope}`;
  try {
    const response = await fetch(endpoint, { cache: "no-store", signal: request.signal });
    if (request !== refreshRequest) return;
    if (response.status === 401) {
      showLogin(snapshot ? "登录已失效，可能是会话到期或台账服务重启，请重新登录。" : "");
      return;
    }
    if (!response.ok) throw new Error("读取台账失败");
    const data = await response.json();
    if (request !== refreshRequest) return;
    snapshot = data;
    retryDelay = 0;
    if (data.viewer?.canAdmin) adminScope = data.viewer.scope;
    if (wantsHistory) {
      for (const node of data.nodes) mergeHistory(node.id, node.history);
      historyQuery = data.nodes.map((node) => {
        const cursor = historyCursors.get(node.id) || "all";
        return `history_${encodeURIComponent(node.id)}=${encodeURIComponent(cursor)}`;
      }).join("&");
    }
    render();
  } catch (error) {
    if (request !== refreshRequest) return;
    retryDelay = Math.min(60000, retryDelay ? retryDelay * 2 : 5000);
    if (snapshot) {
      const notice = byId("connection-notice");
      notice.textContent = "连接暂时中断，正在重试。如果刚更新过台账证书，请在这台设备安装新的根证书后重新打开页面。";
      notice.hidden = false;
    } else {
      byId("loading").textContent = "暂时无法读取台账，正在重试…";
    }
    console.warn(error);
  } finally {
    if (request === refreshRequest) {
      refreshRequest = undefined;
      refreshButton.disabled = false;
      if (!document.hidden && !needsLogin) {
        refreshTimer = setTimeout(refresh, retryDelay || (snapshot?.intervalSeconds ?? 5) * 1000);
      }
    }
  }
}

logoutButton.addEventListener("click", async () => {
  const message = byId("logout-error");
  message.textContent = "";
  logoutButton.disabled = true;
  refreshButton.disabled = true;
  cancelRefresh();
  try {
    const response = await fetch("/api/v1/logout", { method: "POST", cache: "no-store" });
    if (response.status !== 204) throw new Error(`退出登录失败（HTTP ${response.status}）`);
    showLogin();
    byId("login-title").focus();
  } catch (error) {
    message.textContent = "暂时无法退出登录。如果浏览器提示连接不安全，请先安装新的台账根证书。";
    console.warn(error);
  } finally {
    logoutButton.disabled = false;
    refreshButton.disabled = false;
    if (!needsLogin) refresh();
  }
});
refreshButton.addEventListener("click", () => refresh(true));
byId("ledger-scope").addEventListener("change", (event) => {
  if (!snapshot?.viewer?.canAdmin) return;
  adminScope = event.currentTarget.value === "personal" ? "personal" : "admin";
  localStorage.setItem(scopeKey, adminScope);
  byId("account-search").value = "";
  byId("account-active").checked = false;
  byId("account-sort").value = "name";
  cancelRefresh();
  snapshot = undefined;
  plot = undefined;
  historyByNode.clear();
  historyCursors.clear();
  historyQuery = "";
  lastHistoryFetch = 0;
  historyBucketMs = 5000;
  byId("dashboard").hidden = true;
  const loading = byId("loading");
  loading.textContent = "正在切换台账视图…";
  loading.hidden = false;
  refresh(true).then(() => updateTrendForSelection());
});
async function reportActivity() {
  if (needsLogin || activityPending || document.hidden || byId("dashboard").hidden) return;
  const now = Date.now();
  if (now - activityLastSent < 60000) return;
  activityLastSent = now;
  activityPending = true;
  try {
    const response = await fetch("/api/v1/activity", { method: "POST", cache: "no-store" });
    if (response.status === 401) showLogin("登录已失效，可能是会话到期或台账服务重启，请重新登录。");
  } catch (error) {
    console.warn(error);
  } finally {
    activityPending = false;
  }
}
for (const eventName of ["pointerdown", "keydown", "wheel", "touchstart"]) {
  window.addEventListener(eventName, reportActivity, { passive: true, capture: true });
}
window.addEventListener("ledger-theme-change", renderChart);
byId("trend-range").addEventListener("change", updateTrendForSelection);
byId("export-history").addEventListener("click", exportHistory);
byId("account-node").addEventListener("change", renderAccounts);
byId("account-name").addEventListener("change", renderAccounts);
byId("account-search").addEventListener("input", renderAccounts);
byId("account-sort").addEventListener("change", renderAccounts);
byId("account-active").addEventListener("change", renderAccounts);
byId("export-accounts").addEventListener("click", exportAccounts);
byId("task-node").addEventListener("change", renderTasks);
byId("task-account").addEventListener("change", renderTasks);
for (const button of document.querySelectorAll(".task-tab")) {
  button.addEventListener("click", () => {
    initialTaskView = false;
    taskView = button.dataset.view;
    renderTasks();
  });
}
chart.addEventListener("pointermove", indicatePoint);
chart.addEventListener("pointerdown", indicatePoint);
chart.addEventListener("pointerleave", () => { tooltip.hidden = true; });
new ResizeObserver(renderChart).observe(chart);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(refreshTimer);
  else refresh();
});
window.addEventListener("pagehide", (event) => {
  if (event.persisted && !needsLogin) {
    clearLedger();
    showLoading();
  }
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  if (needsLogin) showLoading();
  needsLogin = false;
  refresh(true);
});
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch((error) => console.warn(error));
  });
}

const url = new URL(window.location.href);
const loginStatus = url.searchParams.get("login");
if (loginStatus !== null) {
  url.searchParams.delete("login");
  window.history.replaceState(window.history.state, "", url);
}
const loginMessage = new Map([
  ["invalid", "用户名或密码有误，请重试。"],
  ["limited", "登录尝试过于频繁，请稍后再试。"],
  ["unavailable", "登录服务暂不可用，请稍后再试。"],
]).get(loginStatus);
if (loginMessage) showLogin(loginMessage);
else refresh(true);
