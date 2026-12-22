(() => {
    let panel = document.querySelector("#arp-panel");
    document.addEventListener("submit", event => {
        if (event.target.id !== "arp-query") return;
        const button = event.target.querySelector("button");
        button.disabled = true;
        button.textContent = "正在读取…";
    });
    window.addEventListener("pageshow", () => {
        const button = panel.querySelector("button");
        button.disabled = false;
        button.textContent = "手动刷新";
    });
    const normalize = value => value.toLowerCase().replace(/[-:]/g, "");
    function filter(search) {
        const term = normalize(search.value.trim());
        let count = 0;
        panel.querySelectorAll("tbody tr").forEach(row => {
            row.hidden = !Array.from(row.cells).some(cell => normalize(cell.textContent).includes(term));
            if (!row.hidden) count++;
        });
        document.querySelector("#arp-count").textContent = count + " 条";
        document.querySelector("#arp-empty").hidden = count > 0;
    }
    document.addEventListener("input", event => {
        if (event.target.id === "arp-search") filter(event.target);
    });
    // GET only reads Redis. Leaving a tab open never contacts the device.
    let deadline, retryAt = 0, loading = false;
    function syncClock() {
        const value = panel.dataset.remainingMs;
        deadline = value ? Date.now() + Number(value) : null;
        retryAt = Date.now() + 5000;
    }
    function tick() {
        const now = Date.now();
        const left = deadline === null ? null : Math.ceil((deadline - now) / 1000);
        const timer = panel.querySelector("#arp-timer");
        const caption = panel.querySelector("#arp-caption");
        if (left > 0) {
            const pad = n => String(n).padStart(2, "0");
            timer.textContent = pad(Math.floor(left / 60)) + ":" + pad(left % 60);
            return;
        }
        caption.textContent = left === null ? "等待调度" : left < -90 ? "采集延迟" : "等待更新";
        timer.textContent = left === null ? "--:--" : "00:00";
        if (!document.hidden && !loading && now >= retryAt) updatePanel();
    }
    async function updatePanel() {
        loading = true;
        try {
            const response = await fetch(location.pathname, {cache: "no-store"});
            if (!response.ok || response.redirected) throw new Error();
            const doc = new DOMParser().parseFromString(await response.text(), "text/html");
            const next = doc.querySelector("#arp-panel");
            if (!next) throw new Error();
            if (panel.querySelector("button").disabled) return;
            const oldSearch = panel.querySelector("#arp-search");
            const focused = oldSearch && document.activeElement === oldSearch;
            panel.replaceWith(next);
            panel = next;
            syncClock();
            const search = panel.querySelector("#arp-search");
            if (search && oldSearch) {
                search.value = oldSearch.value;
                filter(search);
                if (focused) search.focus({preventScroll: true});
            }
        } catch {
            panel.querySelector("#arp-update-error").hidden = false;
        } finally {
            retryAt = Date.now() + (!deadline || Date.now() - deadline > 90000 ? 30000 : 5000);
            loading = false;
            tick();
        }
    }
    syncClock();
    tick();
    setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
})();
