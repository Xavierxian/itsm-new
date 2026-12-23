(() => {
    const refreshAll = document.querySelector("#refresh-all-hosts-form");
    function displayCapacity(row, capacity) {
        for (const [field, threshold] of [["memory", 20], ["disk", 200]]) {
            const cell = row.querySelector(`[data-capacity="${field}"]`);
            if (!cell) continue;
            const remaining = capacity[field + "_remaining"];
            const label = document.createElement("span");
            label.textContent = remaining ?? "-";
            label.classList.toggle("resource-low", remaining != null && Number(remaining) < threshold);
            cell.replaceChildren(`${capacity[field] ?? "-"} / ${capacity[field + "_used"] ?? "-"} / `, label);
            const gauge = row.querySelector(`[data-usage="${field}"]`);
            if (!gauge) continue;
            const usage = capacity[field + "_usage"];
            gauge.hidden = !usage;
            if (usage) {
                gauge.dataset.level = usage.level;
                gauge.querySelector("progress").value = usage.percent;
                gauge.querySelector("span").textContent = `${usage.percent}%`;
            }
        }
    }
    for (const button of document.querySelectorAll(".refresh-failed")) {
        const details = document.getElementById(button.getAttribute("aria-controls"));
        button.addEventListener("click", () => {
            details.hidden = !details.hidden;
            button.setAttribute("aria-expanded", String(!details.hidden));
        });
    }
    async function refreshOne(button) {
        const original = button.textContent;
        button.disabled = true;
        button.textContent = "已加入队列";
        try {
            const token = document.querySelector("#host-guest-token input").value;
            const response = await fetch(button.dataset.refreshUrl, {method: "POST", headers: {"X-CSRFToken": token}});
            const data = await response.json();
            button.textContent = response.ok ? data.message : (data.error || "刷新失败");
            if (response.ok && refreshAll) setTimeout(() => window.location.reload(), 2500);
        } catch { button.textContent = "刷新失败"; }
        finally { setTimeout(() => { button.disabled = false; button.textContent = original; }, 4000); }
    }
    if (refreshAll) {
        let pollTimer;
        let pollVersion = 0;
        async function pollResourceStatus(showResult = false) {
            clearTimeout(pollTimer);
            const version = ++pollVersion;
            let pending = false;
            try {
                if (document.hidden && !showResult) return;
                const response = await fetch(refreshAll.action, {cache: "no-store"});
                const data = await response.json();
                if (version !== pollVersion) return;
                let failed = 0;
                for (const [pk, status] of Object.entries(data.statuses || {})) {
                    const retryLeft = status.retry_at ? Math.max(0, Math.ceil(status.retry_at - Date.now() / 1000)) : 0;
                    pending ||= status.state === "queued" || status.state === "running";
                    pending ||= status.state === "failed" && retryLeft > 0;
                    if (status.state === "failed") failed++;
                    const element = document.querySelector(`#resource-status-${pk}`);
                    if (!element) continue;
                    element.dataset.state = status.state || "";
                    if (status.capacity) displayCapacity(element.closest("tr"), status.capacity);
                    const button = element.querySelector(".refresh-failed");
                    const details = document.getElementById(button.getAttribute("aria-controls"));
                    element.querySelector(".refresh-countdown").textContent = retryLeft ? `${retryLeft} 秒后重试` : "";
                    if (status.state === "failed") {
                        button.title = status.error || "未知错误";
                        details.querySelector("span").textContent = button.title;
                    } else {
                        details.hidden = true;
                        button.setAttribute("aria-expanded", "false");
                    }
                }
                if (!pending && showResult) document.querySelector("#refresh-all-hosts-status").textContent = failed ? `刷新完成，${failed} 台失败` : "刷新成功";
            } catch {
                pending = showResult;
            } finally {
                // Only read saved results here. The scheduler owns the three-hour SSH cycle.
                if (version === pollVersion) {
                    pollTimer = setTimeout(() => pollResourceStatus(showResult && pending), pending ? 3000 : 60000);
                }
            }
        }
        refreshAll.addEventListener("submit", async event => {
            event.preventDefault();
            const button = refreshAll.querySelector("button");
            button.disabled = true;
            button.textContent = "已加入刷新队列";
            try {
                const response = await fetch(refreshAll.action, {method: "POST", body: new FormData(refreshAll)});
                const data = await response.json();
                button.textContent = response.ok ? data.message : "刷新失败，请重试";
                if (response.ok) pollResourceStatus(true);
            } catch {
                button.textContent = "刷新失败，请重试";
            } finally {
                setTimeout(() => { button.disabled = false; button.textContent = "刷新物理机资源"; }, 4000);
            }
        });
        pollResourceStatus();
    }
    for (const button of document.querySelectorAll(".xen-resource-refresh")) {
        button.addEventListener("click", () => refreshOne(button));
    }
    const token = document.querySelector("#host-guest-token input").value;
    const dialog = document.getElementById("vm-power-dialog");
    let resolvePowerDialog;
    function finishPowerDialog(confirmed) {
        if (!dialog.open) return;
        // The native close event may arrive after another VM has opened this dialog.
        const resolve = resolvePowerDialog;
        resolvePowerDialog = null;
        dialog.close();
        resolve(confirmed);
    }
    dialog.querySelectorAll("[data-dismiss]").forEach(button => {
        button.addEventListener("click", () => finishPowerDialog(false));
    });
    dialog.addEventListener("cancel", event => {
        event.preventDefault();
        finishPowerDialog(false);
    });
    dialog.querySelector("[data-confirm]").addEventListener("click", () => finishPowerDialog(true));
    dialog.addEventListener("click", event => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right ||
            event.clientY < rect.top || event.clientY > rect.bottom) finishPowerDialog(false);
    });
    function confirmPower(vm, hostIp, action, label) {
        if (dialog.open) return false;
        dialog.dataset.action = action;
        dialog.querySelector("h2").textContent = "确认" + label;
        dialog.querySelector("[data-name]").textContent = vm.name || vm.uuid;
        dialog.querySelector("[data-ip]").textContent = vm.ips.join("、") || "未匹配";
        dialog.querySelector("[data-host-ip]").textContent = hostIp;
        dialog.querySelector("#vm-power-note").textContent = action === "shutdown"
            ? "关机会中断这台虚拟机上的服务，请确认业务已停止。"
            : action === "force_reboot" ? "强制重启不会等待系统正常关机。服务将立即中断，未保存的数据可能丢失。"
            : "请核对以上信息，确认后将启动这台虚拟机。";
        dialog.querySelector("[data-confirm]").textContent = "确认" + label;
        return new Promise(resolve => {
            resolvePowerDialog = resolve;
            dialog.showModal();
        });
    }
    const powerIcons = {
        shutdown: "M12 2v10 M6.5 5.5a9 9 0 1 0 11 0",
        force_reboot: "M21 3v6h-6 M21 9a9 9 0 1 0 0 6",
        start: "M6 4.5v15L19 12Z",
    };
    function powerIcon(action) {
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("aria-hidden", "true");
        const path = document.createElementNS(svg.namespaceURI, "path");
        path.setAttribute("d", powerIcons[action]);
        svg.append(path);
        return svg;
    }
    for (const host of document.querySelectorAll(".xen-host")) {
        const toggle = host.querySelector(".xen-toggle");
        const detail = document.getElementById(toggle.getAttribute("aria-controls"));
        const refresh = detail.querySelector(".xen-refresh");
        const status = detail.querySelector("[role=status]");
        const grid = detail.querySelector(".xen-grid");
        const body = grid.querySelector("[role=rowgroup]");
        const matchedIps = new Set(host.dataset.matchedIps?.split(","));
        let locateMatch = matchedIps.size > 0;
        let deadline = null;
        let retry = false;
        let nextCheck = 0;
        let checking = false;
        let version = 0;
        const pending = new Set();
        function renderGuest(vm) {
            const row = document.createElement("div");
            row.setAttribute("role", "row");
            if (vm.ips.some(ip => matchedIps.has(ip))) row.classList.add("vm-search-match");
            const displayName = vm.name;
            const running = vm.power_state === "running";
            const halted = vm.power_state === "halted";
            for (const value of [displayName, vm.ips.length ? vm.ips.join("\n") : "未匹配", vm.macs.join("\n"), vm.cpu + " 核", vm.memory, vm.disk, running ? "开机" : halted ? "关机" : "其他"]) {
                const cell = document.createElement("span");
                cell.setAttribute("role", "cell");
                cell.textContent = value;
                if (value === "开机") cell.classList.add("vm-power-on");
                if (value === "关机") cell.classList.add("vm-power-off");
                row.append(cell);
            }
            if (row.classList.contains("vm-search-match")) {
                const ipCell = row.children[1];
                ipCell.replaceChildren();
                vm.ips.forEach((ip, index) => {
                    if (index) ipCell.append("\n");
                    const address = document.createElement(matchedIps.has(ip) ? "mark" : "span");
                    address.textContent = ip;
                    ipCell.append(address);
                });
            }
            const actions = document.createElement("span");
            actions.setAttribute("role", "cell");
            if (!vm.uuid || !(running || halted)) {
                actions.textContent = !vm.uuid ? "待采集" : "—";
            } else for (const [action, label, style] of running
                ? [["shutdown", "关机", "vm-power-off"], ["force_reboot", "强制重启", "vm-reboot"]]
                : [["start", "开机", "vm-power-on"]]) {
                const button = document.createElement("button");
                button.type = "button";
                button.className = "vm-power-action " + style;
                button.append(powerIcon(action), label);
                button.setAttribute("aria-haspopup", "dialog");
                button.disabled = !grid.dataset.powerUrl;
                button.title = button.disabled ? "需要虚拟机开关机权限" : label + " · " + vm.name;
                button.addEventListener("click", () => changePower(vm, button, action, label));
                actions.append(button);
            }
            row.append(actions);
            return row;
        }
        async function changePower(vm, button, action, label) {
            if (pending.has(vm.uuid) || button.disabled) return;
            if (!await confirmPower(vm, grid.dataset.host, action, label)) return;
            if (!button.isConnected || pending.has(vm.uuid) || button.disabled) return;
            version++;
            refresh.disabled = true;
            pending.add(vm.uuid);
            const row = button.closest('[role="row"]');
            for (const item of row.querySelectorAll("button")) item.disabled = true;
            button.setAttribute("aria-busy", "true");
            button.textContent = label + "中";
            let message;
            try {
                const response = await fetch(grid.dataset.powerUrl, {
                    method: "POST", redirect: "error", headers: {"X-CSRFToken": token},
                    body: new URLSearchParams({action, uuid: vm.uuid, host: grid.dataset.host, name: vm.name})
                });
                const data = await response.json();
                if (data.power_state) vm.power_state = data.power_state;
                message = response.ok ? "已" + label : (data.error || "操作失败，请刷新核实。");
            } catch {
                message = "未确认操作结果，请刷新核实，勿重复提交。";
            } finally {
                pending.delete(vm.uuid);
                refresh.disabled = pending.size > 0;
            }
            const updated = renderGuest(vm);
            const feedback = document.createElement("small");
            feedback.setAttribute("role", "status");
            feedback.textContent = message;
            updated.lastElementChild.append(feedback);
            row.replaceWith(updated);
        }
        async function load(challenge, manual = false, background = false) {
            if (refresh.disabled || (background && (checking || dialog.open))) return;
            const requestVersion = ++version;
            if (background) {
                checking = true;
            } else {
                refresh.disabled = true;
                status.textContent = "正在读取主机…";
            }
            try {
                const response = await fetch(host.dataset.guestsUrl, {
                    method: manual || challenge ? "POST" : "GET", headers: {"X-CSRFToken": token}, redirect: "error",
                    body: challenge ? new URLSearchParams({challenge}) : null,
                    signal: background ? AbortSignal.timeout(10000) : undefined,
                });
                if (requestVersion !== version) return;
                if (response.status === 403 || response.status === 404) {
                    deadline = null;
                    grid.hidden = true;
                    status.textContent = "请核对主机用途和查看权限。";
                    return;
                }
                const data = await response.json();
                if (requestVersion !== version || (background && dialog.open)) return;
                if (!response.ok) {
                    if (background) return;
                    status.textContent = data.error || "读取失败，请重试。";
                    if (data.challenge) {
                        const approve = document.createElement("button");
                        approve.type = "button";
                        approve.className = "xen-refresh";
                        approve.textContent = "核验指纹";
                        approve.onclick = () => {
                            if (window.confirm(data.error + "\n\n已从可信渠道核对一致，确认在平台登记此公钥并连接？")) {
                                load(data.challenge);
                            }
                        };
                        status.append(" ", approve);
                    }
                    return;
                }
                deadline = Date.now() + data.remaining_ms;
                retry = data.retry;
                if (background && !data.remaining_ms) return;
                const rows = data.guests.map(renderGuest);
                body.replaceChildren(...rows);
                grid.hidden = !rows.length;
                if (locateMatch && !detail.hidden) {
                    const match = body.querySelector(".vm-search-match");
                    if (match) {
                        locateMatch = false;
                        const scroll = detail.querySelector(".xen-scroll");
                        scroll.scrollTop += match.getBoundingClientRect().top - scroll.getBoundingClientRect().top
                            - (scroll.clientHeight - match.offsetHeight) / 2;
                        if (host === document.querySelector(".xen-host[data-matched-ips]")) {
                            match.scrollIntoView({block: "nearest", inline: "nearest"});
                        }
                    }
                }
                status.textContent = rows.length ? rows.length + " 台" : data.remaining_ms && !retry ? "暂无虚拟机" : "";
            } catch {
                if (!background) status.textContent = "查询失败，请检查登录状态或重试。";
            } finally {
                if (background) checking = false;
                else refresh.disabled = false;
                if (requestVersion === version) nextCheck = Date.now() + 10000;
            }
        }
        host.addEventListener("click", event => {
            if (event.target.closest(".asset-action, .resource-refresh-status, .resource-refresh-error")) return;
            if (event.target.closest("a,button,input,select") && !toggle.contains(event.target)) return;
            if (!toggle.contains(event.target) && window.getSelection().toString()) return;
            detail.hidden = !detail.hidden;
            toggle.setAttribute("aria-expanded", String(!detail.hidden));
            if (!detail.hidden) load();
        });
        refresh.addEventListener("click", () => load(null, true));
        if (matchedIps.size) {
            detail.hidden = false;
            toggle.setAttribute("aria-expanded", "true");
            load();
        }
        setInterval(() => {
            const timer = detail.querySelector("[data-xen-timer]");
            if (!timer || deadline === null || detail.hidden || document.hidden) return;
            const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
            const remaining = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
            timer.textContent = left ? (retry ? "采集失败，重试倒计时 " : "") + remaining : "等待采集";
            if (!left && Date.now() >= nextCheck) load(null, false, true);
        }, 1000);
    }
})();
