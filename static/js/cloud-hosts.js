document.querySelector(".cloud-table")?.addEventListener("click", event => {
    const button = event.target.closest(".cloud-toggle");
    if (!button) return;
    const details = document.getElementById(button.getAttribute("aria-controls"));
    details.hidden = !details.hidden;
    button.setAttribute("aria-expanded", String(!details.hidden));
});

(() => {
    const dialog = document.getElementById("ecs-quote");
    if (!dialog) return;
    const find = selector => dialog.querySelector(selector);
    const progress = find(".quote-progress");
    const result = find(".quote-summary");
    const fees = find(".quote-fees");
    const retry = find("[data-retry]");
    const periods = dialog.querySelectorAll("[data-period]");
    let url, selected, pending, timer;

    function cancel() {
        clearTimeout(timer);
        pending?.abort();
        pending = null;
    }

    function showFees(components, format) {
        const body = fees.tBodies[0];
        body.replaceChildren();
        fees.hidden = !components?.length;
        find(".quote-unavailable").hidden = !fees.hidden;
        if (fees.hidden) return;

        function addRow(item) {
            const row = body.insertRow();
            const label = document.createElement("th");
            label.scope = "row";
            label.textContent = item.name;
            row.append(label);
            for (const key of ["official", "saving", "amount"]) {
                row.insertCell().textContent = format.format(item[key]);
            }
            return row;
        }

        for (const group of components) {
            const row = addRow(group);
            if (group.items.length < 2) continue;
            const toggle = document.createElement("button");
            toggle.type = "button";
            toggle.textContent = group.name;
            toggle.setAttribute("aria-expanded", "false");
            row.cells[0].replaceChildren(toggle);
            const children = group.items.map(item => {
                const child = addRow(item);
                child.className = "quote-item";
                child.hidden = true;
                return child;
            });
            toggle.addEventListener("click", () => {
                const expand = toggle.getAttribute("aria-expanded") !== "true";
                toggle.setAttribute("aria-expanded", String(expand));
                for (const child of children) child.hidden = !expand;
            });
        }
    }

    async function query() {
        const request = new AbortController();
        pending = request;
        try {
            const response = await fetch(url + "?period=" + selected, {
                signal: request.signal, cache: "no-store", headers: {Accept: "application/json"},
            });
            const data = response.headers.get("Content-Type")?.includes("application/json")
                ? await response.json() : null;
            if (request !== pending) return;
            if (!response.ok || !data || data.amount == null) {
                const fallback = response.redirected ? "登录已过期，请重新登录。" :
                    response.status === 403 ? "当前账号无询价权限。" : "暂时无法获取报价，请稍后重试。";
                progress.querySelector("span").textContent = data?.error || fallback;
                retry.hidden = response.status === 403 || response.redirected;
                return;
            }
            const format = new Intl.NumberFormat("zh-CN", {
                style: "currency", currency: data.currency, minimumFractionDigits: 2, maximumFractionDigits: 2,
            });
            showFees(data.components, format);
            for (const key of ["official", "saving"]) {
                const row = find("[data-" + key + "]");
                row.hidden = data[key] == null;
                row.querySelector("dd").textContent = row.hidden ? "" : format.format(data[key]);
            }
            find(".quote-total dd").textContent = format.format(data.amount);
            progress.hidden = true;
            result.hidden = false;
        } catch {
            if (request !== pending) return;
            progress.querySelector("span").textContent = "询价失败，请检查网络后重试。";
            retry.hidden = false;
        }
    }

    function select(period) {
        cancel();
        selected = period;
        const unit = period.slice(-1);
        for (const button of dialog.querySelectorAll("[data-unit]")) {
            button.setAttribute("aria-pressed", String(button.dataset.unit === unit));
        }
        for (const group of dialog.querySelectorAll("[data-periods]")) {
            group.hidden = group.dataset.periods !== unit;
        }
        for (const button of periods) {
            const active = button.dataset.period === period;
            button.setAttribute("aria-pressed", String(active));
            if (active) find("[data-duration]").textContent = button.textContent + " ";
        }
        result.hidden = retry.hidden = true;
        progress.hidden = false;
        progress.querySelector("span").textContent = "正在查询华为云报价…";
        timer = setTimeout(query, 180);
    }

    document.querySelectorAll(".cloud-quote").forEach(button => {
        button.addEventListener("click", () => {
            url = button.dataset.url;
            for (const key of ["name", "spec", "expires"]) {
                find("[data-" + key + "]").textContent = button.dataset[key];
            }
            select("1y");
            dialog.showModal();
        });
    });
    dialog.addEventListener("click", event => {
        const button = event.target.closest("button");
        if (!button) return;
        if (button.matches(".quote-close")) dialog.close();
        else if (button === retry) select(selected);
        else if (button.matches("[data-period],[data-unit]") && button.getAttribute("aria-pressed") !== "true") {
            select(button.dataset.period || "1" + button.dataset.unit);
        }
    });
    dialog.addEventListener("close", cancel);
})();
