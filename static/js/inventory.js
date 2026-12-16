(() => {
const root = document.getElementById("service-console");
const apiBase = root.dataset.api;
const ASSET_PAGE_SIZE = 10;
const DETAIL_PAGE_SIZE = 10;
const BATCH_PAGE_SIZE = 10;

const state = {
  assets: [],
  total: 0,
  offset: 0,
  serviceOffset: 0,
  portOffset: 0,
  selectedAsset: null,
  inventory: null,
  activeTab: "services",
  assetLoading: false,
  scanLoading: false,
  connectionState: "idle",
  connectionInfo: null,
  scanError: "",
  view: "asset",
  batchJob: null,
  batchRows: [],
  batchTotal: 0,
  batchOffset: 0,
  batchLoading: false,
  batchExporting: false,
  batchLoaded: false,
  connectionJob: null,
  connectionJobLoading: false,
};

const elements = {};
let searchTimer = null;
let batchSearchTimer = null;
let batchPollTimer = null;
let connectionPollTimer = null;
let connectionRequestId = 0;
const inventoryRetryKeys = new Set();
let failureRetryPollTimer = null;
const failureDetails = { kind: "inventory", jobId: null, offset: 0, total: 0, requestId: 0 };

function bindElements() {
  [
    "healthState", "healthLabel", "totalAssets", "pageAssets", "serviceCount", "portCount",
    "metricContext", "refreshAssetsButton", "filterForm", "assetSearch",
    "osFilter", "statusFilter", "assetRows", "assetTableState", "assetCountLabel",
    "paginationLabel", "previousPage", "nextPage", "emptyDetail", "detailContent",
    "connectionBeacon", "detailIp", "detailOs", "detailSubtitle", "testConnectionButton",
    "scanButton", "assetFacts", "servicesTab", "portsTab", "servicesTabCount",
    "portsTabCount", "scanMeta", "serviceTools", "serviceSearch", "autoStartOnly",
    "servicesView", "portsView", "serviceRows", "unmatchedPortRows", "scanState",
    "detailPaginationLabel", "previousDetailPage", "nextDetailPage",
    "warningStrip", "warningText",
    "toastRegion",
    "assetViewButton", "batchViewButton", "batchWorkspace", "startBatchButton",
    "exportBatchButton",
    "batchSubtitle", "batchProgressLabel", "batchProgressDetail", "batchProgress",
    "batchSuccessCount", "batchFailureCount", "batchRiskCount", "batchRowCount",
    "batchFilterForm", "batchSearch", "batchRiskFilter", "batchStatusFilter",
    "batchAutoStartFilter", "batchRuntimeFilter", "serviceRuntimeFilter", "batchRows",
    "batchTableState", "batchPaginationLabel", "previousBatchPage", "nextBatchPage",
    "failedHostsButton", "failureDialog", "failureSummary", "failureList",
    "closeFailureButton", "failurePaginationLabel", "refreshFailuresButton",
    "previousFailurePage", "nextFailurePage",
    "failureTitle", "testAllConnectionsButton", "connectionSuccessCount",
    "connectionFailureCount", "connectionFailuresButton", "connectionProgressLabel",
    "connectionProgress",
  ].forEach((id) => {
    elements[id] = root.querySelector("#" + id);
  });
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function refreshIcons() {
  if (window.lucide) {
    window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
  }
}

function formatValue(value, suffix = "") {
  return value === null || value === undefined || value === "" ? "--" : `${value}${suffix}`;
}

function formatDate(value) {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function errorMessage(error) {
  if (typeof error === "string") return error;
  if (error?.detail?.message) return error.detail.message;
  if (error?.detail) return error.detail;
  if (error?.message) return error.message;
  return "请求失败，请稍后重试";
}

async function apiRequest(path, options = {}) {
  const headers = new Headers(options.headers || {});

  if (options.method === "POST") headers.set("X-CSRFToken", root.querySelector("[name=csrfmiddlewaretoken]").value);
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  let response;
  try {
    response = await fetch(apiBase + path, { ...options, headers });
  } catch {
    throw new Error("无法连接后端服务");
  }
  const body = response.status === 204 ? null : await response.json().catch(() => ({}));
  if (response.redirected || !response.ok) {
    const error = new Error(errorMessage(body));
    error.status = response.status;
    error.detail = body?.detail;
    throw error;
  }
  return body;
}

function buildAssetQuery() {
  const params = new URLSearchParams({
    linux_only: "true",
    limit: String(ASSET_PAGE_SIZE),
    offset: String(state.offset),
  });
  const search = elements.assetSearch.value.trim();
  if (search) params.set("search", search);
  if (elements.osFilter.value) params.set("operating_system", elements.osFilter.value);
  if (elements.statusFilter.value) params.set("usage_status", elements.statusFilter.value);
  return params;
}

async function loadAssets({ resetOffset = false, preserveSelection = true } = {}) {
  if (state.assetLoading) return;
  if (resetOffset) state.offset = 0;
  state.assetLoading = true;
  elements.assetTableState.classList.remove("hidden");
  elements.refreshAssetsButton.classList.add("spinning");
  try {
    const data = await apiRequest(`assets?${buildAssetQuery()}`);
    elements.healthState.className = "health-state ok";
    elements.healthLabel.textContent = "台账已连接";
    state.assets = data.items;
    state.total = data.total;
    if (!preserveSelection || !state.assets.some((asset) => asset.id === state.selectedAsset?.id)) {
      clearSelection();
    }
    renderAssets();
  } catch (error) {
    if (error.status !== 401) showToast(errorMessage(error), "error");
    elements.healthState.className = "health-state error";
    elements.healthLabel.textContent = "台账读取失败";
    state.assets = [];
    state.total = 0;
    renderAssets();
  } finally {
    state.assetLoading = false;
    elements.assetTableState.classList.add("hidden");
    elements.refreshAssetsButton.classList.remove("spinning");
  }
}

function renderAssets() {
  elements.totalAssets.textContent = state.total.toLocaleString("zh-CN");
  elements.pageAssets.textContent = state.assets.length.toLocaleString("zh-CN");
  elements.assetCountLabel.textContent = `共 ${state.total.toLocaleString("zh-CN")} 台 Linux 资产`;
  if (!state.assets.length) {
    elements.assetRows.innerHTML = `
      <tr><td colspan="4"><div class="table-state"><i data-lucide="inbox"></i><span>没有匹配的资产</span></div></td></tr>`;
  } else {
    elements.assetRows.innerHTML = state.assets.map((asset) => {
      const selected = asset.id === state.selectedAsset?.id ? " selected" : "";
      const statusClass = asset.usage_status === "在用" ? "success" : "warning";
      return `
        <tr class="${selected}" data-asset-id="${asset.id}" tabindex="0">
          <td><div class="ip-cell"><strong>${escapeHtml(asset.vm_ip || "--")}</strong><small>#${asset.id} · ${escapeHtml(asset.host_ip || "无主机 IP")}</small></div></td>
          <td><span class="badge">${escapeHtml(asset.operating_system || "--")} ${escapeHtml(asset.system_version || "")}</span></td>
          <td title="${escapeHtml(asset.department || "")}">${escapeHtml(asset.applicant || "--")}</td>
          <td><span class="badge ${statusClass}">${escapeHtml(asset.usage_status || "未知")}</span></td>
        </tr>`;
    }).join("");
  }
  const start = state.total ? state.offset + 1 : 0;
  const end = Math.min(state.offset + state.assets.length, state.total);
  elements.paginationLabel.textContent = `${start}-${end} / ${state.total}`;
  elements.previousPage.disabled = state.offset === 0;
  elements.nextPage.disabled = state.offset + ASSET_PAGE_SIZE >= state.total;
  refreshIcons();
}

function selectAsset(assetId) {
  const asset = state.assets.find((item) => item.id === Number(assetId));
  if (!asset) return;
  state.selectedAsset = asset;
  state.inventory = null;
  state.connectionState = "idle";
  state.connectionInfo = null;
  state.scanError = "";
  state.activeTab = "services";
  state.serviceOffset = 0;
  state.portOffset = 0;
  elements.serviceSearch.value = "";
  elements.serviceRuntimeFilter.value = "";
  elements.autoStartOnly.checked = false;
  renderAssets();
  renderDetail();
  if (window.matchMedia("(max-width: 760px)").matches) {
    elements.detailContent.scrollIntoView({block: "start"});
  }
}

function clearSelection() {
  state.selectedAsset = null;
  state.inventory = null;
  state.connectionState = "idle";
  state.connectionInfo = null;
  state.scanError = "";
  state.serviceOffset = 0;
  state.portOffset = 0;
  elements.emptyDetail.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.serviceCount.textContent = "--";
  elements.portCount.textContent = "--";
  elements.metricContext.textContent = "请选择一台资产查看实时状态";
}

function renderDetail() {
  const asset = state.selectedAsset;
  if (!asset) return clearSelection();
  elements.emptyDetail.classList.add("hidden");
  elements.detailContent.classList.remove("hidden");
  elements.detailIp.textContent = asset.vm_ip || "--";
  elements.detailOs.textContent = `${asset.operating_system || "--"} ${asset.system_version || ""}`.trim();
  elements.detailSubtitle.textContent = state.connectionInfo
    ? `${state.connectionInfo.hostname} · ${state.connectionInfo.operating_system}`
    : `资产 #${asset.id} · ${asset.environment || "未标记环境"} · ${asset.usage_status || "状态未知"}`;
  elements.connectionBeacon.className = `status-beacon ${state.connectionState === "success" ? "ok" : state.connectionState === "error" ? "error" : ""}`;
  elements.assetFacts.innerHTML = [
    ["主机 IP", asset.host_ip, "mono"],
    ["SSH", `${asset.username || "--"}@${asset.vm_ip || "--"}:${asset.ssh_port || "--"}`, "mono"],
    ["CPU", formatValue(asset.cpu, " 核")],
    ["内存", formatValue(asset.memory_gb, " GB")],
    ["硬盘", formatValue(asset.disk_gb, " GB")],
    ["申请人", asset.applicant],
  ].map(([label, value, className = ""]) => `
    <div class="fact"><dt>${escapeHtml(label)}</dt><dd class="${className}" title="${escapeHtml(value || "--")}">${escapeHtml(value || "--")}</dd></div>`).join("");
  elements.metricContext.textContent = `${asset.department || "未标记部门"} · ${asset.purpose || "未填写用途"}`;
  renderInventory();
  refreshIcons();
}

function renderInventory() {
  const inventory = state.inventory;
  if (!inventory) {
    elements.serviceCount.textContent = "--";
    elements.portCount.textContent = "--";
    elements.servicesTabCount.textContent = "0";
    elements.portsTabCount.textContent = "0";
    elements.scanMeta.textContent = "尚未扫描";
    elements.scanState.classList.remove("hidden");
    elements.scanState.innerHTML = state.scanError
      ? `<i data-lucide="server-off"></i><span>${escapeHtml(state.scanError)}</span>`
      : root.dataset.scan === "yes" ? '<i data-lucide="radar"></i><span>点击“扫描服务”读取实时状态</span>' : '<i data-lucide="radar"></i><span>单机实时采集需要服务扫描编辑权限，可在全量清单查看已有结果</span>';
    elements.warningStrip.classList.add("hidden");
    elements.serviceRows.innerHTML = "";
    elements.unmatchedPortRows.innerHTML = "";
    updateDetailPagination(0, 0);
    switchTab("services");
    refreshIcons();
    return;
  }
  const matchedPorts = inventory.services.reduce((count, service) => count + service.ports.length, 0);
  const totalPorts = matchedPorts + inventory.unmatched_listeners.length;
  elements.serviceCount.textContent = inventory.services.filter((service) => service.source !== "container").length.toLocaleString("zh-CN");
  elements.portCount.textContent = totalPorts.toLocaleString("zh-CN");
  elements.servicesTabCount.textContent = inventoryEntries().length;
  elements.portsTabCount.textContent = inventory.unmatched_listeners.length;
  elements.scanMeta.textContent = `${inventory.init_system} · ${formatDate(inventory.collected_at)}`;
  elements.scanState.classList.add("hidden");
  if (inventory.warnings.length) {
    elements.warningStrip.classList.remove("hidden");
    elements.warningText.textContent = inventory.warnings.join("；");
  } else {
    elements.warningStrip.classList.add("hidden");
  }
  renderServices();
  renderUnmatchedPorts();
  switchTab(state.activeTab);
}

function renderServices() {
  if (!state.inventory) return;
  const services = filteredServices();
  state.serviceOffset = clampOffset(services.length, state.serviceOffset);
  const visibleServices = services.slice(state.serviceOffset, state.serviceOffset + DETAIL_PAGE_SIZE);
  if (state.activeTab === "services") {
    updateDetailPagination(services.length, state.serviceOffset);
  }
  if (!visibleServices.length) {
    elements.serviceRows.innerHTML = '<tr><td colspan="5"><div class="table-state"><i data-lucide="search-x"></i><span>没有匹配的服务或监听进程</span></div></td></tr>';
    refreshIcons();
    return;
  }
  elements.serviceRows.innerHTML = visibleServices.map((service) => {
    const autoClass = service.auto_start === true ? "success" : service.auto_start === false ? "warning" : "";
    const autoLabel = service.auto_start === true ? "已启用" : service.auto_start === false ? "未启用" : service.startup_state === "unknown" ? "未知" : service.startup_state;
    const ports = formatListeningPorts(service);
    const status = runtimePresentation(service);
    const evidence = processEvidence(service);
    return `
      <tr>
        <td><div class="service-name"><strong title="${escapeHtml(service.name)}">${escapeHtml(service.name)}</strong><span title="${escapeHtml(service.description)}">${escapeHtml(service.description || "无描述")}</span><span class="process-evidence" title="${escapeHtml(evidence)}">${escapeHtml(evidence)}</span></div></td>
        <td><span class="badge ${status.style}" title="${escapeHtml(`${service.state} / ${service.sub_state}`)}">${status.label}</span></td>
        <td><span class="badge ${autoClass}" title="${escapeHtml(service.startup_state)}">${escapeHtml(autoLabel)}</span></td>
        <td class="mono">${escapeHtml(service.main_pid || "--")}</td>
        <td class="ports-cell ${service.row_type === "container" ? "container-ports" : ""}" title="${escapeHtml(ports)}">${escapeHtml(ports)}</td>
      </tr>`;
  }).join("");
  refreshIcons();
}

function inventoryEntries() {
  if (!state.inventory) return [];
  const listeners = new Map();
  for (const port of state.inventory.unmatched_listeners) {
    const key = JSON.stringify([port.process || null, port.pid ?? null]);
    if (!listeners.has(key)) {
      listeners.set(key, {
        name: port.process || "未知监听进程",
        description: "检测到监听端口，未关联到已注册服务；自启动状态未知",
        row_type: "listener",
        state: "active",
        sub_state: "listening",
        runtime_status: "listening",
        startup_state: "unknown",
        auto_start: null,
        main_pid: port.pid ?? null,
        ports: [],
      });
    }
    const entry = listeners.get(key);
    if (!entry.ports.some((existing) => existing.protocol === port.protocol
      && existing.address === port.address && existing.port === port.port)) {
      entry.ports.push(port);
    }
  }
  for (const entry of listeners.values()) {
    entry.ports.sort((left, right) => left.port - right.port
      || left.protocol.localeCompare(right.protocol) || left.address.localeCompare(right.address));
  }
  return [
    ...state.inventory.services.map((service) => ({ ...service, row_type: service.source || "service" })),
    ...listeners.values(),
  ].sort((left, right) => left.name.localeCompare(right.name)
    || (left.main_pid || 0) - (right.main_pid || 0));
}

function filteredServices() {
  if (!state.inventory) return [];
  const keyword = elements.serviceSearch.value.trim().toLowerCase();
  const autoOnly = elements.autoStartOnly.checked;
  return inventoryEntries().filter((service) => {
    if (autoOnly && service.auto_start !== true) return false;
    if (elements.serviceRuntimeFilter.value && service.runtime_status !== elements.serviceRuntimeFilter.value) return false;
    if (!keyword) return true;
    const ports = service.ports.map((port) => `${port.address}:${port.port} ${port.process || ""}`).join(" ");
    const mappings = (service.published_ports || []).map((port) => `${port.host_address}:${port.host_port}`).join(" ");
    return `${service.name} ${service.description} ${(service.process_names || []).join(" ")} ${ports} ${mappings}`.toLowerCase().includes(keyword);
  });
}

function renderUnmatchedPorts() {
  if (!state.inventory) return;
  const ports = state.inventory.unmatched_listeners;
  state.portOffset = clampOffset(ports.length, state.portOffset);
  const visiblePorts = ports.slice(state.portOffset, state.portOffset + DETAIL_PAGE_SIZE);
  if (state.activeTab === "ports") {
    updateDetailPagination(ports.length, state.portOffset);
  }
  elements.unmatchedPortRows.innerHTML = visiblePorts.length
    ? visiblePorts.map((port) => `
      <tr>
        <td><span class="badge">${escapeHtml(port.protocol.toUpperCase())}</span></td>
        <td class="mono">${escapeHtml(port.address)}</td>
        <td class="mono">${escapeHtml(port.port)}</td>
        <td>${escapeHtml(port.process || "--")}</td>
        <td class="mono">${escapeHtml(port.pid || "--")}</td>
      </tr>`).join("")
    : '<tr><td colspan="5"><div class="table-state"><i data-lucide="circle-check"></i><span>没有未归属端口</span></div></td></tr>';
  refreshIcons();
}

function clampOffset(total, offset) {
  if (!total) return 0;
  return Math.min(offset, Math.floor((total - 1) / DETAIL_PAGE_SIZE) * DETAIL_PAGE_SIZE);
}

function updateDetailPagination(total, offset) {
  const start = total ? offset + 1 : 0;
  const end = Math.min(offset + DETAIL_PAGE_SIZE, total);
  const currentPage = total ? Math.floor(offset / DETAIL_PAGE_SIZE) + 1 : 0;
  const totalPages = total ? Math.ceil(total / DETAIL_PAGE_SIZE) : 0;
  elements.detailPaginationLabel.textContent = total
    ? `第 ${currentPage} / ${totalPages} 页 · ${start}-${end} / ${total}`
    : "0-0 / 0";
  elements.previousDetailPage.disabled = !total || offset === 0;
  elements.nextDetailPage.disabled = !total || offset + DETAIL_PAGE_SIZE >= total;
}

function switchWorkspace(view) {
  state.view = view;
  const batchActive = view === "batch";
  root.querySelector(".inventory-shell").classList.toggle("batch-mode", batchActive);
  root.querySelector(".workspace").classList.toggle("hidden", batchActive);
  elements.batchWorkspace.classList.toggle("hidden", !batchActive);
  elements.assetViewButton.classList.toggle("active", !batchActive);
  elements.batchViewButton.classList.toggle("active", batchActive);
  elements.assetViewButton.setAttribute("aria-pressed", String(!batchActive));
  elements.batchViewButton.setAttribute("aria-pressed", String(batchActive));
  if (batchActive && !state.batchLoaded) loadLatestBatchJob();
}

async function loadLatestBatchJob() {
  state.batchLoaded = true;
  try {
    state.batchJob = await apiRequest("inventory-jobs/latest");
    if (!state.batchJob) return renderBatchSummary();
    await loadBatchRows();
    renderBatchSummary();
    scheduleBatchPoll();
  } catch (error) {
    if (error.status !== 404 && error.status !== 401) showToast(errorMessage(error), "error");
    renderBatchSummary();
    renderBatchRows();
  }
}

function confirmInventory(title, message, action, offerHistory = false) {
  const dialog = root.querySelector("#inventoryConfirm");
  if (dialog.open) return Promise.resolve(false);
  const historyOption = dialog.querySelector("#historyOption");
  if (historyOption) {
    historyOption.hidden = !offerHistory;
    historyOption.querySelector("input").checked = false;
  }
  dialog.querySelector("h2").textContent = title;
  dialog.querySelector("p").textContent = message;
  const approve = dialog.querySelector("[data-approve]");
  approve.textContent = action;
  approve.onclick = () => dialog.close("approve");
  dialog.querySelectorAll("[data-dismiss]").forEach(button => {
    button.onclick = () => dialog.close("cancel");
  });
  dialog.returnValue = "cancel";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "approve"), { once: true });
    dialog.showModal();
  });
}

async function startBatchScan() {
  if (state.batchLoading || (state.batchJob && state.batchJob.status !== "completed")) return;
  if (!await confirmInventory("扫描全部主机", "将只读采集台账中所有 Linux 主机的服务信息，当前列表的筛选条件不会限制扫描范围。", "开始扫描")) return;
  state.batchLoading = true;
  state.batchOffset = 0;
  state.batchRows = [];
  state.batchTotal = 0;
  setButtonBusy(elements.startBatchButton, true, "正在创建任务");
  renderBatchRows();
  try {
    state.batchJob = await apiRequest("inventory-jobs", { method: "POST" });
    renderBatchSummary();
    await refreshBatchJob();
  } catch (error) {
    const activeJobId = error?.detail?.job_id;
    if (error.status === 409 && activeJobId) {
      state.batchJob = { job_id: activeJobId, status: "running" };
      await refreshBatchJob();
    } else if (error.status !== 401) {
      showToast(errorMessage(error), "error");
    }
  } finally {
    state.batchLoading = false;
    renderBatchSummary();
  }
}

async function refreshBatchJob() {
  if (!state.batchJob?.job_id) return;
  window.clearTimeout(batchPollTimer);
  try {
    state.batchJob = await apiRequest(`inventory-jobs/${state.batchJob.job_id}`);
    renderBatchSummary();
    await loadBatchRows();
    scheduleBatchPoll();
  } catch (error) {
    if (error.status !== 401) showToast(errorMessage(error), "error");
  }
}

function scheduleBatchPoll() {
  window.clearTimeout(batchPollTimer);
  if (state.batchJob?.status !== "completed" || state.batchJob?.retrying_hosts?.length) {
    batchPollTimer = window.setTimeout(refreshBatchJob, 1500);
  }
}

function buildBatchFilterQuery() {
  const params = new URLSearchParams();
  const search = elements.batchSearch.value.trim();
  if (search) params.set("search", search);
  if (elements.batchRuntimeFilter.value) {
    params.set("runtime_status", elements.batchRuntimeFilter.value);
  }
  if (elements.batchStatusFilter.value) {
    params.set("scan_status", elements.batchStatusFilter.value);
  }
  if (elements.batchAutoStartFilter.value) {
    params.set("auto_start", elements.batchAutoStartFilter.value);
  }
  if (elements.batchRiskFilter.value) {
    params.set("risk_level", elements.batchRiskFilter.value);
  }
  return params;
}

function buildBatchRowsQuery() {
  const params = buildBatchFilterQuery();
  params.set("limit", String(BATCH_PAGE_SIZE));
  params.set("offset", String(state.batchOffset));
  return params;
}

async function exportBatchExcel() {
  const job = state.batchJob;
  if (!job?.job_id || job.status !== "completed" || state.batchExporting) return;

  state.batchExporting = true;
  renderBatchSummary();
  try {
    const headers = new Headers();

    const query = buildBatchFilterQuery();
    const response = await fetch(
      apiBase + `inventory-jobs/${job.job_id}/export.xlsx?${query}`,
      { headers },
    );
    if (response.redirected || !response.ok) {
      const body = await response.json().catch(() => ({}));
      const error = new Error(errorMessage(body));
      error.status = response.status;
      throw error;
    }

    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const filenameMatch = disposition.match(/filename="?([^";]+)"?/i);
    const filename = filenameMatch?.[1] || "linux-service-inventory.xlsx";
    const downloadUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = downloadUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(downloadUrl), 1000);
    showToast(`已导出 ${state.batchTotal.toLocaleString("zh-CN")} 条清单记录`, "success");
  } catch (error) {
    if (error.status !== 401) showToast(errorMessage(error), "error");
  } finally {
    state.batchExporting = false;
    renderBatchSummary();
  }
}

async function loadBatchRows() {
  if (!state.batchJob?.job_id) return;
  try {
    let data = await apiRequest(
      `inventory-jobs/${state.batchJob.job_id}/rows?${buildBatchRowsQuery()}`,
    );
    const maxOffset = data.total
      ? Math.floor((data.total - 1) / BATCH_PAGE_SIZE) * BATCH_PAGE_SIZE
      : 0;
    if (state.batchOffset > maxOffset) {
      state.batchOffset = maxOffset;
      data = await apiRequest(
        `inventory-jobs/${state.batchJob.job_id}/rows?${buildBatchRowsQuery()}`,
      );
    }
    state.batchRows = data.items;
    state.batchTotal = data.total;
    renderBatchRows();
  } catch (error) {
    if (error.status !== 401) showToast(errorMessage(error), "error");
  }
}

function renderBatchSummary() {
  const job = state.batchJob;
  elements.failedHostsButton.disabled = !job;
  if (!job) {
    elements.batchSubtitle.textContent = "尚未执行全量扫描";
    elements.batchProgressLabel.textContent = "等待扫描";
    elements.batchProgressDetail.textContent = "0 / 0 台";
    elements.batchProgress.max = 1;
    elements.batchProgress.value = 0;
    elements.batchSuccessCount.textContent = "0";
    elements.batchFailureCount.textContent = "0";
    elements.batchRiskCount.textContent = "0";
    elements.batchRowCount.textContent = "0";
    setButtonBusy(elements.startBatchButton, false, "扫描全部 Linux 主机");
    setButtonBusy(elements.exportBatchButton, false, "导出 Excel");
    elements.exportBatchButton.disabled = true;
    return;
  }
  const running = job.status !== "completed" || !!job.retrying_hosts?.length;
  const statusLabel = job.interrupted ? "任务中断" : job.retrying_hosts?.length ? `正在重试 ${job.retrying_hosts.length} 台` : job.status === "queued" ? "等待执行" : running ? "正在扫描" : "扫描完成";
  elements.batchSubtitle.textContent = running
    ? `任务 ${job.job_id.slice(0, 8)} 正在执行`
    : `完成于 ${formatDate(job.completed_at)}`;
  elements.batchProgressLabel.textContent = statusLabel;
  elements.batchProgressDetail.textContent = `${job.completed_hosts || 0} / ${job.total_hosts || 0} 台`;
  elements.batchProgress.max = Math.max(job.total_hosts || 0, 1);
  elements.batchProgress.value = job.completed_hosts || 0;
  elements.batchSuccessCount.textContent = (job.successful_hosts || 0).toLocaleString("zh-CN");
  elements.batchFailureCount.textContent = (job.failed_hosts || 0).toLocaleString("zh-CN");
  elements.batchRiskCount.textContent = (job.risk_row_count || 0).toLocaleString("zh-CN");
  elements.batchRowCount.textContent = (job.row_count || 0).toLocaleString("zh-CN");
  setButtonBusy(
    elements.startBatchButton,
    running || state.batchLoading,
    running ? "正在扫描" : "重新扫描全部主机",
  );
  setButtonBusy(
    elements.exportBatchButton,
    state.batchExporting,
    state.batchExporting ? "正在导出" : "导出 Excel",
  );
  if (!state.batchExporting) elements.exportBatchButton.disabled = running || job.interrupted;
}

function openFailureDetails(kind = "inventory") {
  const job = kind === "connection" ? state.connectionJob : state.batchJob;
  if (!job?.job_id) return;
  failureDetails.kind = kind;
  failureDetails.jobId = job.job_id;
  failureDetails.offset = 0;
  failureDetails.total = 0;
  elements.failureTitle.textContent = kind === "connection" ? "连接测试 · 待处理主机" : "失败主机明细";
  elements.failureDialog.showModal();
  return loadFailureDetails();
}

async function loadFailureDetails({ quiet = false } = {}) {
  if (!failureDetails.jobId || !elements.failureDialog.open) return;
  window.clearTimeout(failureRetryPollTimer);
  const requestId = ++failureDetails.requestId;
  elements.failureList.setAttribute("aria-busy", "true");
  if (!quiet) elements.failureList.innerHTML = '<div class="table-state"><span class="spinner"></span><span>正在读取失败主机</span></div>';
  elements.failureSummary.textContent = "显示本次扫描的失败主机，不受清单搜索和筛选条件影响";
  elements.failurePaginationLabel.textContent = "加载中…";
  elements.previousFailurePage.disabled = true;
  elements.nextFailurePage.disabled = true;
  elements.refreshFailuresButton.disabled = true;
  try {
    const isConnection = failureDetails.kind === "connection";
    const params = new URLSearchParams({ [isConnection ? "status" : "scan_status"]: "failed", limit: "10", offset: String(failureDetails.offset) });
    const endpoint = isConnection ? "connection-jobs" : "inventory-jobs";
    const data = await apiRequest(`${endpoint}/${failureDetails.jobId}/rows?${params}`);
    if (requestId !== failureDetails.requestId || !elements.failureDialog.open) return;
    const maxOffset = data.total ? Math.floor((data.total - 1) / 10) * 10 : 0;
    if (failureDetails.offset > maxOffset) {
      failureDetails.offset = maxOffset;
      return loadFailureDetails({ quiet });
    }
    failureDetails.total = data.total;
    elements.failureSummary.textContent = isConnection
      ? '待核验 ' + data.pending_hosts + ' 台 · 连接失败 ' + (data.total - data.pending_hosts) + ' 台 · 核验前请通过可信渠道核对指纹'
      : '共 ' + data.total + ' 台失败主机';
    elements.failureList.innerHTML = data.items.map(row => {
      const pending = row.needs_verification || row.error?.includes("主机指纹") && row.error?.includes("单机");
      const label = pending ? "待核验" : isConnection ? "连接失败" : "扫描失败";
      const card = document.createElement("article");
      card.className = "failure-card";
      const head = document.createElement("div");
      head.className = "failure-host";
      const ip = document.createElement("strong");
      ip.className = "mono";
      ip.textContent = row.vm_ip;
      const info = document.createElement("span");
      info.textContent = "资产 #" + row.asset_id + " · " + row.operating_system + " " + row.system_version;
      const badge = document.createElement("span");
      badge.className = "badge " + (pending ? "warning" : "danger");
      badge.textContent = label;
      head.append(ip, info, badge);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "inv-secondary-button retry-host-button";
      button.dataset.retryAsset = row.asset_id;
      button.disabled = inventoryRetryKeys.has(failureDetails.jobId + ":" + row.asset_id) ||
        (isConnection ? state.connectionJob : state.batchJob)?.status !== "completed";
      button.textContent = pending ? "核验并重试" : "重试";
      head.append(button);
      card.append(head);
      if (isConnection) {
        const meta = document.createElement("p");
        meta.className = "secondary-text";
        meta.textContent = "SSH 端口：" + (row.ssh_port ?? "未填写") + " · 用户：" + (row.username || "未填写")
          + " · 耗时：" + row.elapsed_ms + " ms · 测试于 " + formatDate(row.checked_at);
        card.append(meta);
      }
      const reason = document.createElement("pre");
      reason.className = "failure-error";
      if (pending) reason.style.color = "var(--warning)";
      reason.textContent = pending ? (row.verification_reason || (row.error.includes("变化") ? row.error : "尚未确认主机身份。")) + " 未发送登录密码。" : row.error;
      card.append(reason);
      return card.outerHTML;
    }).join("") || '<div class="table-state">暂无待处理主机</div>';
    const start = data.total ? failureDetails.offset + 1 : 0;
    elements.failurePaginationLabel.textContent = `${start}-${Math.min(failureDetails.offset + data.items.length, data.total)} / ${data.total} 台`;
    elements.previousFailurePage.disabled = failureDetails.offset === 0;
    elements.nextFailurePage.disabled = failureDetails.offset + 10 >= data.total;
    if (!quiet) elements.failureList.scrollTop = 0;
    if (!isConnection && data.items.some((row) => row.retrying)) {
      failureRetryPollTimer = window.setTimeout(() => loadFailureDetails({ quiet: true }), 2000);
    }
  } catch (error) {
    if (requestId !== failureDetails.requestId || !elements.failureDialog.open) return;
    elements.failureSummary.textContent = "明细加载失败";
    elements.failurePaginationLabel.textContent = "--";
    elements.failureList.innerHTML = `<div class="failure-card"><p>无法读取失败主机，请点击“刷新明细”重试。</p><pre class="failure-error">${escapeHtml(errorMessage(error))}</pre></div>`;
  } finally {
    if (requestId === failureDetails.requestId) {
      elements.failureList.setAttribute("aria-busy", "false");
      elements.refreshFailuresButton.disabled = false;
    }
  }
}

async function retryFailedHost(assetId) {
  if (!Number.isInteger(assetId)) return;
  const kind = failureDetails.kind;
  const jobId = failureDetails.jobId;
  const key = `${jobId}:${assetId}`;
  if (!jobId || inventoryRetryKeys.has(key)) return;
  inventoryRetryKeys.add(key);
  if (state.batchJob?.job_id === jobId) {
    state.batchJob.retrying_hosts = [...new Set([...(state.batchJob.retrying_hosts || []), assetId])];
    renderBatchSummary();
  }
  const button = elements.failureList.querySelector(`[data-retry-asset="${assetId}"]`);
  if (button) { button.disabled = true; button.textContent = "正在重试…"; }
  try {
    const run = () => apiRequest(kind + "-jobs/" + jobId + "/retry/" + assetId, {method: "POST"});
    const result = await verifiedRequest(assetId, run, () => elements.failureDialog.open && failureDetails.jobId === jobId);
    if (kind === "connection" && state.connectionJob?.job_id === jobId) {
      state.connectionJob = result.job;
      renderConnectionSummary();
    }
    if (state.batchJob?.job_id === jobId) {
      state.batchJob = result.job;
      renderBatchSummary();
    }
    showToast(result.successful ? "重试成功，已更新结果" : "重试仍未成功，已更新失败信息", result.successful ? "success" : "error");
  } catch (error) {
    if (error.status !== 401) showToast(errorMessage(error), "error");
  } finally {
    inventoryRetryKeys.delete(key);
    if (state.batchJob?.job_id === jobId) await refreshBatchJob();
    if (failureDetails.kind === kind && failureDetails.jobId === jobId && elements.failureDialog.open) {
      await loadFailureDetails({ quiet: true });
    }
  }
}

function renderConnectionSummary() {
  const job = state.connectionJob;
  const running = job && job.status !== "completed";
  elements.testAllConnectionsButton.disabled = state.connectionJobLoading || !!running;
  elements.testAllConnectionsButton.querySelector("span").textContent = state.connectionJobLoading
    ? "正在创建测试" : running ? "正在测试连接" : job ? "重新测试全部主机" : "测试全部主机";
  elements.connectionSuccessCount.textContent = job ? job.successful_hosts : "--";
  elements.connectionFailureCount.textContent = job ? job.failed_hosts : "--";
  elements.connectionFailuresButton.disabled = !job;
  elements.connectionProgressLabel.title = job ? "Xshell 自动登记 " + (job.history_verified || 0) + " 台" : "";
  elements.connectionProgress.max = Math.max(job?.total_hosts || 0, 1);
  elements.connectionProgress.value = job?.completed_hosts || 0;
  elements.connectionProgressLabel.textContent = job
    ? `${job.interrupted ? "测试中断" : running ? "正在测试" : "测试完成"} ${job.completed_hosts} / ${job.total_hosts} 台 · ${running ? "核验并连接" : job.history_verified ? "自动登记 " + job.history_verified + " 台" : formatDate(job.completed_at)}`
    : "尚未测试 · 全部 Linux 资产 · 验证 SSH 登录";
}

function scheduleConnectionPoll() {
  window.clearTimeout(connectionPollTimer);
  if (state.connectionJob && state.connectionJob.status !== "completed") {
    connectionPollTimer = window.setTimeout(() => loadConnectionJob(false), 1500);
  }
}

async function loadConnectionJob(latest = true) {

  const requestId = ++connectionRequestId;
  try {
    const id = latest ? "latest" : state.connectionJob?.job_id;
    if (!id) return;
    const job = await apiRequest(`connection-jobs/${id}`);
    if (requestId !== connectionRequestId) return;
    state.connectionJob = job;
    renderConnectionSummary();
    scheduleConnectionPoll();
  } catch (error) {
    if (requestId !== connectionRequestId) return;
    if (error.status === 404) {
      state.connectionJob = null;
      renderConnectionSummary();
    } else if (error.status !== 401) {
      elements.connectionProgressLabel.textContent = "连接测试进度暂时无法读取，正在重试";
      window.clearTimeout(connectionPollTimer);
      connectionPollTimer = window.setTimeout(() => loadConnectionJob(latest), 5000);
    }
  }
}

async function startConnectionChecks() {

  if (state.connectionJobLoading || (state.connectionJob && state.connectionJob.status !== "completed")) return;
  if (!await confirmInventory("测试全部主机连接", "将测试全部 Linux 主机，自动比对已登记的指纹。未知或变化的指纹会暂停登录，列入待处理。", "开始测试", true)) return;
  state.connectionJobLoading = true;
  connectionRequestId += 1;
  window.clearTimeout(connectionPollTimer);
  renderConnectionSummary();
  try {
    const useHistory = root.querySelector("#useHostHistory")?.checked;
    state.connectionJob = await apiRequest("connection-jobs", { method: "POST",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams({use_history: useHistory ? "1" : "0"}) });
    scheduleConnectionPoll();
  } catch (error) {
    if (error.status === 409 && error.detail?.job_id) await loadConnectionJob();
    else if (error.status !== 401) showToast(errorMessage(error), "error");
  } finally {
    state.connectionJobLoading = false;
    renderConnectionSummary();
  }
}

function runtimePresentation(row) {
  const presentations = {
    running: { label: "运行中", style: "success" },
    listening: { label: "运行中（监听）", style: "success" },
    stopped: { label: "已停止", style: "stopped" },
    failed: { label: "启动失败", style: "danger" },
    exited: { label: "已执行退出", style: "" },
    starting: { label: "启动中", style: "warning" },
    stopping: { label: "停止中", style: "warning" },
    template: { label: "服务模板", style: "" },
    unknown: { label: "状态未知", style: "warning" },
  };
  if (row.row_type === "host") return { label: "--", style: "" };
  return presentations[row.runtime_status] || presentations.unknown;
}

function processEvidence(row) {
  const names = [...new Set([...(row.process_names || []), ...row.ports.map((port) => port.process)].filter(Boolean))];
  const pids = [...new Set([row.main_pid, ...(row.process_ids || []), ...row.ports.map((port) => port.pid)].filter(Boolean))];
  const source = row.row_type === "container" ? "Docker 容器" : row.row_type === "listener" ? "监听进程 · 未关联服务" : "已注册服务";
  return [source, names.length ? `进程：${names.join(", ")}` : "", pids.length ? `PID：${pids.join(", ")}` : ""].filter(Boolean).join(" · ");
}

function formatListeningPorts(row) {
  const ports = row.ports.map((port) => `${port.address}:${port.port}/${port.protocol}`).join(", ");
  if (row.row_type !== "container" && row.source !== "container") return ports || "--";
  const mappings = (row.published_ports || []).map((port) => `${port.host_address}:${port.host_port} → ${port.container_port}/${port.protocol}`).join(", ");
  return `容器内监听：${ports || "未采集到"}；宿主机映射：${mappings || "无"}`;
}

function renderBatchRows() {
  const job = state.batchJob;
  const isRunning = job && job.status !== "completed";
  if (!state.batchRows.length) {
    elements.batchRows.innerHTML = "";
    elements.batchTableState.classList.remove("hidden");
    elements.batchTableState.innerHTML = isRunning
      ? '<span class="spinner"></span><span>正在等待首批主机返回结果</span>'
      : job
        ? '<i data-lucide="search-x"></i><span>没有匹配的清单记录</span>'
        : '<i data-lucide="table-properties"></i><span>点击“扫描全部 Linux 主机”生成清单</span>';
  } else {
    elements.batchTableState.classList.add("hidden");
    elements.batchRows.innerHTML = state.batchRows.map((row) => {
      const system = `${row.operating_system || "--"} ${row.system_version || ""}`.trim();
      const serviceName = row.service_name
        || (row.scan_status === "failed" ? "扫描失败" : "未发现已注册服务或监听端口");
      const status = runtimePresentation(row);
      const evidence = row.row_type === "host" ? "" : processEvidence(row);
      const autoClass = row.auto_start === true ? "success" : row.auto_start === false ? "warning" : "";
      const autoLabel = row.auto_start === true
        ? "已启用"
        : row.auto_start === false ? "未启用" : row.startup_state || "未知";
      const ports = formatListeningPorts(row);
      const portNumbers = row.ports.length
        ? [...new Set(row.ports.map((port) => port.port))].sort((left, right) => left - right).join(", ")
        : "--";
      const resultClass = row.scan_status === "success" ? "success" : "danger";
      const resultLabel = row.scan_status === "success" ? "成功" : "失败";
      const riskLabel = {
        high: "高风险",
        medium: "中风险",
        low: "低风险",
        none: "未发现",
        unknown: "未判断",
      }[row.risk_level] || "未判断";
      const riskClass = {
        high: "risk-high",
        medium: "risk-medium",
        low: "risk-low",
        none: "success",
        unknown: "",
      }[row.risk_level] || "";
      const riskReason = row.risk_reason || "尚未进行风险判定";
      return `
        <tr>
          <td><div class="ip-cell"><strong>${escapeHtml(row.vm_ip)}</strong><small>#${row.asset_id}</small></div></td>
          <td><span class="badge">${escapeHtml(system)}</span></td>
          <td><div class="service-name"><strong title="${escapeHtml(serviceName)}">${escapeHtml(serviceName)}</strong><span title="${escapeHtml(row.description)}">${escapeHtml(row.description || "--")}</span><span class="process-evidence" title="${escapeHtml(evidence)}">${escapeHtml(evidence)}</span></div></td>
          <td><span class="badge ${status.style}" title="${escapeHtml(`${row.state || "--"} / ${row.sub_state || "--"}`)}">${status.label}</span></td>
          <td><span class="badge ${autoClass}">${escapeHtml(autoLabel)}</span></td>
          <td class="ports-cell ${row.row_type === "container" ? "container-ports" : ""}" title="${escapeHtml(ports)}">${escapeHtml(ports)}</td>
          <td class="port-numbers-cell" title="${escapeHtml(portNumbers)}">${escapeHtml(portNumbers)}</td>
          <td><div class="risk-result"><span class="badge ${riskClass}">${riskLabel}</span><small title="${escapeHtml(riskReason)}">${escapeHtml(riskReason)}</small></div></td>
          <td><div class="scan-result"><span class="badge ${resultClass}">${resultLabel}</span>${row.error ? `<small title="${escapeHtml(row.error)}">${escapeHtml(row.error)}</small>` : ""}</div></td>
        </tr>`;
    }).join("");
  }
  const start = state.batchTotal ? state.batchOffset + 1 : 0;
  const end = Math.min(state.batchOffset + state.batchRows.length, state.batchTotal);
  elements.batchPaginationLabel.textContent = `${start}-${end} / ${state.batchTotal}`;
  elements.previousBatchPage.disabled = state.batchOffset === 0;
  elements.nextBatchPage.disabled = state.batchOffset + BATCH_PAGE_SIZE >= state.batchTotal;
  refreshIcons();
}

function switchTab(tab) {
  state.activeTab = tab;
  const servicesActive = tab === "services";
  elements.servicesTab.classList.toggle("active", servicesActive);
  elements.portsTab.classList.toggle("active", !servicesActive);
  elements.servicesTab.setAttribute("aria-selected", String(servicesActive));
  elements.portsTab.setAttribute("aria-selected", String(!servicesActive));
  elements.servicesView.classList.toggle("hidden", !servicesActive);
  elements.portsView.classList.toggle("hidden", servicesActive);
  elements.serviceTools.classList.toggle("hidden", !servicesActive);
  if (state.inventory) {
    if (servicesActive) renderServices();
    else renderUnmatchedPorts();
  } else {
    updateDetailPagination(0, 0);
  }
}

async function hostRequest(asset, action) {
  const path = 'assets/' + asset.id + '/';
  return verifiedRequest(asset.id, () => apiRequest(path + action, {method: "POST"}), () => state.selectedAsset === asset);
}

async function verifiedRequest(assetId, run, current) {
  const path = "assets/" + assetId + "/";
  try {
    return await run();
  } catch (error) {
    const info = error.detail;
    if (!info?.challenge || !current()) throw error;
    const title = info.previous ? "警告：主机指纹已变化。请先确认主机重装或密钥轮换原因。"
      : "首次连接，请通过服务器控制台或管理员核对 SSH 指纹。";
    const old = info.previous ? "\n原指纹：" + info.previous : "";
    if (!await confirmInventory("核验 SSH 主机指纹", title + "\n主机：" + info.endpoint + old + "\n当前指纹：" +
        info.fingerprint + "\n\n核对一致后再保存指纹。无法确认请取消。", "保存并连接")) {
      throw new Error("已取消核验，未发送登录密码");
    }
    await apiRequest(path + "approve-host", { method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({challenge: info.challenge}) });
    if (!current()) throw new Error("已切换资产");
    return run();
  }
}

async function testConnection() {
  if (!state.selectedAsset) return;
  const selected = state.selectedAsset;
  setButtonBusy(elements.testConnectionButton, true, "正在连接");
  try {
    const result = await hostRequest(selected, "test-connection");
    if (selected !== state.selectedAsset) return;
    state.connectionState = "success";
    state.connectionInfo = result;
    showToast(`已连接 ${result.hostname}`, "success");
  } catch (error) {
    if (selected !== state.selectedAsset) return;
    state.connectionState = "error";
    if (error.status !== 401) showToast(errorMessage(error), "error");
  } finally {
    setButtonBusy(elements.testConnectionButton, false, "测试连接");
    renderDetail();
  }
}

async function scanServices() {
  if (!state.selectedAsset || state.scanLoading) return;
  const selected = state.selectedAsset;
  state.scanLoading = true;
  state.scanError = "";
  setButtonBusy(elements.scanButton, true, "正在扫描");
  elements.scanState.classList.remove("hidden");
  elements.scanState.innerHTML = '<span class="spinner"></span><span>正在读取远程服务</span>';
  try {
    const result = await hostRequest(selected, "services");
    if (selected !== state.selectedAsset) return;
    state.inventory = result;
    state.serviceOffset = 0;
    state.portOffset = 0;
    state.connectionState = "success";
    showToast(`已读取 ${inventoryEntries().length} 条服务与进程记录（含未运行服务）`, "success");
  } catch (error) {
    if (selected !== state.selectedAsset) return;
    state.connectionState = "error";
    state.inventory = null;
    state.scanError = errorMessage(error);
    if (error.status !== 401) showToast(errorMessage(error), "error");
  } finally {
    state.scanLoading = false;
    setButtonBusy(elements.scanButton, false, "扫描服务");
    renderDetail();
  }
}

function setButtonBusy(button, busy, label) {
  button.disabled = busy;
  button.querySelector("span").textContent = label;
  button.classList.toggle("spinning", busy);
}

function showToast(message, type = "") {
  const toast = document.createElement("div");
  toast.className = `toast ${type}`;
  const icon = type === "error" ? "circle-alert" : type === "success" ? "circle-check" : "info";
  toast.innerHTML = `<i data-lucide="${icon}"></i><span>${escapeHtml(message)}</span>`;
  elements.toastRegion.appendChild(toast);
  refreshIcons();
  window.setTimeout(() => toast.remove(), 4200);
}

function bindEvents() {

  elements.assetViewButton.addEventListener("click", () => switchWorkspace("asset"));
  elements.batchViewButton.addEventListener("click", () => switchWorkspace("batch"));
  elements.refreshAssetsButton.addEventListener("click", () => loadAssets());
  elements.filterForm.addEventListener("submit", (event) => event.preventDefault());
  elements.assetSearch.addEventListener("input", () => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => loadAssets({ resetOffset: true, preserveSelection: false }), 320);
  });
  [elements.osFilter, elements.statusFilter].forEach((control) => {
    control.addEventListener("change", () => loadAssets({ resetOffset: true, preserveSelection: false }));
  });
  elements.assetRows.addEventListener("click", (event) => {
    const row = event.target.closest("tr[data-asset-id]");
    if (row) selectAsset(row.dataset.assetId);
  });
  elements.assetRows.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const row = event.target.closest("tr[data-asset-id]");
    if (row) {
      event.preventDefault();
      selectAsset(row.dataset.assetId);
    }
  });
  elements.previousPage.addEventListener("click", () => {
    state.offset = Math.max(0, state.offset - ASSET_PAGE_SIZE);
    loadAssets({ preserveSelection: false });
  });
  elements.nextPage.addEventListener("click", () => {
    state.offset += ASSET_PAGE_SIZE;
    loadAssets({ preserveSelection: false });
  });
  elements.testConnectionButton.addEventListener("click", testConnection);
  elements.scanButton.addEventListener("click", scanServices);
  elements.servicesTab.addEventListener("click", () => switchTab("services"));
  elements.portsTab.addEventListener("click", () => switchTab("ports"));
  elements.serviceSearch.addEventListener("input", () => {
    state.serviceOffset = 0;
    renderServices();
  });
  elements.autoStartOnly.addEventListener("change", () => {
    state.serviceOffset = 0;
    renderServices();
  });
  elements.serviceRuntimeFilter.addEventListener("change", () => {
    state.serviceOffset = 0;
    renderServices();
  });
  elements.previousDetailPage.addEventListener("click", () => {
    if (state.activeTab === "services") {
      state.serviceOffset = Math.max(0, state.serviceOffset - DETAIL_PAGE_SIZE);
      renderServices();
    } else {
      state.portOffset = Math.max(0, state.portOffset - DETAIL_PAGE_SIZE);
      renderUnmatchedPorts();
    }
  });
  elements.nextDetailPage.addEventListener("click", () => {
    if (state.activeTab === "services") {
      state.serviceOffset += DETAIL_PAGE_SIZE;
      renderServices();
    } else {
      state.portOffset += DETAIL_PAGE_SIZE;
      renderUnmatchedPorts();
    }
  });
  elements.startBatchButton.addEventListener("click", startBatchScan);
  elements.exportBatchButton.addEventListener("click", exportBatchExcel);
  elements.failedHostsButton.addEventListener("click", () => openFailureDetails());
  elements.testAllConnectionsButton.addEventListener("click", startConnectionChecks);
  elements.connectionFailuresButton.addEventListener("click", () => openFailureDetails("connection"));
  elements.closeFailureButton.addEventListener("click", () => elements.failureDialog.close());
  elements.failureDialog.addEventListener("close", () => {
    failureDetails.requestId += 1;
    window.clearTimeout(failureRetryPollTimer);
  });
  elements.failureList.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-retry-asset]");
    if (button && !button.disabled) retryFailedHost(Number(button.dataset.retryAsset));
  });
  elements.refreshFailuresButton.addEventListener("click", loadFailureDetails);
  elements.previousFailurePage.addEventListener("click", () => {
    failureDetails.offset = Math.max(0, failureDetails.offset - 10);
    loadFailureDetails();
  });
  elements.nextFailurePage.addEventListener("click", () => {
    failureDetails.offset += 10;
    loadFailureDetails();
  });
  elements.batchFilterForm.addEventListener("submit", (event) => event.preventDefault());
  elements.batchSearch.addEventListener("input", () => {
    window.clearTimeout(batchSearchTimer);
    batchSearchTimer = window.setTimeout(() => {
      state.batchOffset = 0;
      loadBatchRows();
    }, 320);
  });
  [
    elements.batchRiskFilter,
    elements.batchRuntimeFilter,
    elements.batchStatusFilter,
    elements.batchAutoStartFilter,
  ].forEach((control) => {
    control.addEventListener("change", () => {
      state.batchOffset = 0;
      loadBatchRows();
    });
  });
  elements.previousBatchPage.addEventListener("click", () => {
    state.batchOffset = Math.max(0, state.batchOffset - BATCH_PAGE_SIZE);
    loadBatchRows();
  });
  elements.nextBatchPage.addEventListener("click", () => {
    state.batchOffset += BATCH_PAGE_SIZE;
    loadBatchRows();
  });
}

async function init() {
  bindElements();
  bindEvents();
  refreshIcons();
  renderBatchSummary();
  renderBatchRows();
  renderConnectionSummary();
  await loadAssets({ preserveSelection: false });
  loadConnectionJob();
}

init();
})();
