(() => {
    const dialog = document.getElementById("ecs-batch");
    const find = selector => dialog.querySelector(selector);
    const body = find("tbody");
    const rows = new Map([...body.rows].map(row => [row.dataset.host, row]));
    const all = find("#batch-all");
    const related = find("#batch-related");
    const period = find("#batch-period");
    const count = find("[data-count]");
    const subtotals = find("[data-subtotals]");
    const total = find("[data-total]");
    const error = find("[data-error]");
    const retry = find("[data-retry]");
    let pending, timer;

    function cancel() {
        clearTimeout(timer);
        pending?.abort();
        pending = null;
    }

    function showPrice(row, item, format) {
        const cell = row.lastElementChild;
        cell.classList.toggle("failed", item.amount == null);
        cell.textContent = item.amount == null ? item.error || "询价失败" : format.format(item.amount);
    }

    function addRelated(item, format) {
        const row = body.insertRow();
        row.className = "batch-linked";
        row.insertCell().textContent = "↳";
        const title = row.insertCell();
        title.textContent = item.name;
        const label = document.createElement("small");
        label.textContent = item.type;
        title.append(label);
        row.insertCell().textContent = "关联资源";
        row.insertCell().textContent = item.expires || "—";
        row.insertCell().className = "batch-price";
        showPrice(row, item, format);
        rows.get(item.host)?.after(row);
    }

    async function query(ids) {
        const request = new AbortController();
        pending = request;
        const params = new URLSearchParams({
            ids: ids.join(","), period: period.value, related: related.checked ? "1" : "0",
        });
        try {
            const response = await fetch(dialog.dataset.url + "?" + params, {
                signal: request.signal, cache: "no-store", headers: {Accept: "application/json"},
            });
            const data = response.headers.get("Content-Type")?.includes("application/json")
                ? await response.json() : null;
            if (pending !== request) return;
            if (!response.ok || !data?.hosts) {
                const fallback = response.redirected ? "登录已过期，请重新登录。" :
                    response.status === 403 ? "当前账号无询价权限。" : "暂时无法获取续费报价，请稍后重试。";
                error.textContent = data?.error || fallback;
                retry.hidden = response.redirected || response.status === 403;
                error.hidden = false;
                subtotals.textContent = "";
                for (const id of ids) rows.get(id).lastElementChild.textContent = "—";
                return;
            }
            const format = new Intl.NumberFormat("zh-CN", {
                style: "currency", currency: data.currency, minimumFractionDigits: 2, maximumFractionDigits: 2,
            });
            for (const id of ids) showPrice(rows.get(id), data.hosts[id], format);
            for (const item of data.related) addRelated(item, format);
            if (data.related.length) count.textContent += " · 关联资源 " + data.related.length + " 项";
            retry.hidden = false;
            if (data.total == null) {
                subtotals.textContent = "";
                error.textContent = "部分资源询价失败，暂不显示总价。请重试或调整选择。";
                error.hidden = false;
                return;
            }
            subtotals.textContent = "云主机 " + format.format(data.host_total) +
                (related.checked ? " · 关联资源 " + format.format(data.related_total) : " · 未含关联资源");
            total.textContent = format.format(data.total);
        } catch {
            if (pending !== request) return;
            for (const id of ids) rows.get(id).lastElementChild.textContent = "—";
            subtotals.textContent = "";
            error.textContent = "询价失败，请检查网络后重试。";
            retry.hidden = error.hidden = false;
        }
    }

    function refresh() {
        cancel();
        const ids = [];
        body.querySelectorAll(".batch-linked").forEach(row => row.remove());
        for (const [id, row] of rows) {
            const selected = row.querySelector("input").checked;
            if (selected) ids.push(id);
            row.lastElementChild.classList.remove("failed");
            row.lastElementChild.textContent = selected ? "查询中…" : "—";
        }
        all.checked = ids.length === rows.size;
        all.indeterminate = ids.length > 0 && !all.checked;
        retry.hidden = error.hidden = true;
        total.textContent = "—";
        count.textContent = "已选 " + ids.length + " 台云主机";
        subtotals.textContent = ids.length ? "正在查询华为云报价…" : "勾选实例后自动询价，全选包含所有分页。";
        if (ids.length) timer = setTimeout(() => query(ids), 300);
    }

    document.getElementById("open-batch-quote").addEventListener("click", () => {
        for (const row of rows.values()) row.querySelector("input").checked = false;
        period.value = "1y";
        related.checked = true;
        refresh();
        dialog.showModal();
        find(".batch-scroll").scrollTop = 0;
    });
    dialog.addEventListener("change", event => {
        if (event.target === all) {
            for (const row of rows.values()) row.querySelector("input").checked = all.checked;
        }
        refresh();
    });
    body.addEventListener("click", event => {
        const row = event.target.closest("tr[data-host]");
        if (row && !event.target.matches("input") && !window.getSelection()?.toString()) {
            row.querySelector("input").click();
        }
    });
    retry.addEventListener("click", refresh);
    find(".batch-close").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", cancel);
})();
