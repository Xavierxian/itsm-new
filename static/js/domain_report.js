(() => {
    const report = document.querySelector(".dns-report");
    const dialog = document.querySelector(".report-dialog");
    const rows = report.querySelector("[data-domain-scan-rows]");
    rows.addEventListener("click", event => {
        const button = event.target.closest("[data-report-open]");
        if (!button) return;
        const content = button.nextElementSibling.content.cloneNode(true);
        dialog.querySelector("[data-report-detail]").replaceChildren(content);
        dialog.showModal();
        dialog.scrollTop = 0;
    });
    if (report.dataset.running !== "1" || !report.dataset.job) return;
    const url = new URL(report.dataset.progressUrl, location.href);
    url.search = location.search;
    url.searchParams.set("job", report.dataset.job);
    const set = (name, value) => {
        report.querySelector("[data-domain-scan-" + name + "]").textContent = value;
    };
    async function poll() {
        if (!report.isConnected) return;
        url.searchParams.set("completed", report.dataset.completed);
        try {
            const response = await fetch(url, {headers: {"X-Requested-With": "XMLHttpRequest"}});
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (!data.exists) {
                set("message", "任务记录已失效，请刷新页面。");
                return;
            }
            for (const key of ["ok", "warn", "error", "dns_error"]) {
                set(key.replace("_", "-"), data.summary[key] || 0);
            }
            set("total", data.total);
            set("percent", data.progress + "%");
            set("subtitle", data.completed + " / " + data.total + " 个域名");
            set("report-time", data.report_time || "暂无记录");
            set("message", data.message || "");
            report.querySelector("progress").value = data.progress;
            if (data.rows_html) rows.innerHTML = data.rows_html;
            report.dataset.completed = data.completed;
            if (!data.is_running) {
                const stage = report.querySelector(".report-stage");
                stage.className = "report-stage " + (data.status === "done" ? "is-success" : "is-danger");
                stage.textContent = data.status === "done" ? "已完成" : "任务异常";
                const button = report.querySelector("[data-domain-scan-button]");
                button.disabled = false;
                button.textContent = "扫描全部域名";
                return;
            }
        } catch {
            set("message", "进度更新失败，正在重试…");
        }
        window.setTimeout(poll, 2000);
    }
    poll();
})();
