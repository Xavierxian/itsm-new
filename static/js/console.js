(() => {
    const page = document.body;
    const finder = document.querySelector(".ops-finder");
    if (finder) {
        const input = finder.querySelector("input");
        const results = finder.querySelector("nav");
        const links = Array.from(document.querySelectorAll(".sidebar-nav-v2 a"), link => {
            const parent = link.closest("[data-nav-group]")?.querySelector("button");
            const label = (parent ? parent.textContent.trim() + " / " : "") + link.textContent.trim();
            return {link, label};
        });
        function filter() {
            const term = input.value.trim().toLowerCase();
            results.replaceChildren();
            for (const {link, label} of links) {
                if (!label.toLowerCase().includes(term)) continue;
                const item = document.createElement("a");
                item.href = link.href;
                item.textContent = label;
                item.target = link.target;
                item.rel = link.rel;
                results.append(item);
            }
            if (!results.childElementCount) results.textContent = "未找到匹配的菜单";
            results.scrollTop = 0;
        }
        function openFinder() {
            input.value = "";
            filter();
            finder.showModal();
            input.focus();
        }
        document.querySelector(".ops-search").addEventListener("click", openFinder);
        finder.querySelector("button").addEventListener("click", () => finder.close());
        input.addEventListener("input", filter);
        input.addEventListener("keydown", event => {
            if (event.isComposing) return;
            if (event.key === "Enter") results.firstElementChild?.click();
            if (event.key === "ArrowDown") {
                event.preventDefault();
                results.firstElementChild?.focus();
            }
        });
        document.addEventListener("keydown", event => {
            if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
                event.preventDefault();
                openFinder();
            }
            if (event.key === "Escape") {
                if (finder.open) {
                    event.preventDefault();
                    finder.close();
                    return;
                }
                document.querySelector(".sidebar-open [data-sidebar-dismiss]")?.click();
                document.querySelector("[data-user-menu-trigger][aria-expanded=true]")?.click();
            }
        });
        document.addEventListener("click", event => {
            for (const detail of document.querySelectorAll(".ops-health details[open]")) {
                if (!detail.contains(event.target)) detail.open = false;
            }
        });
    }

    // Preserve native navigation, form validation, downloads and history.
    const progress = document.createElement("div");
    progress.className = "ops-progress";
    progress.setAttribute("role", "status");
    page.append(progress);
    let timer, recovery;
    function reset() {
        clearTimeout(timer);
        clearTimeout(recovery);
        page.classList.remove("ops-loading", "ops-filtering");
        progress.textContent = "";
        document.querySelectorAll("[data-ops-pending]").forEach(el => {
            el.removeAttribute("data-ops-pending");
            el.removeAttribute("aria-busy");
        });
    }
    function pending(event, filter, element) {
        reset();
        timer = setTimeout(() => {
            if (event.defaultPrevented) return;
            progress.textContent = filter ? "正在筛选" : "正在加载";
            page.classList.add(filter ? "ops-filtering" : "ops-loading");
            element.setAttribute("aria-busy", "true");
            element.setAttribute("data-ops-pending", "");
            recovery = setTimeout(reset, 15000);
        }, 140);
    }
    window.addEventListener("pageshow", reset);
    window.addEventListener("pagehide", reset);
    document.addEventListener("submit", event => {
        const form = event.target;
        if (form.target || event.submitter?.formTarget) return;
        pending(event, form.method === "get", form);
    });
    document.addEventListener("click", event => {
        const link = event.target.closest("a[href]");
        if (!link || event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey ||
            link.target || link.hasAttribute("download") || link.origin !== location.origin ||
            link.hash || link.href === location.href) return;
        if (link.closest(".sidebar-nav-v2,.ops-finder,.brand-link-v2,.list-pagination-v4,.summary-tile-v4,.qual-filter,.list-toolbar-v4")) {
            pending(event, link.pathname === location.pathname, link);
        }
    });
})();
// Keep field names aligned with the actual columns, including refreshed data.
(() => {
    const mobile = matchMedia("(max-width: 760px)");
    const observer = new MutationObserver(changes => {
        for (const change of changes) {
            for (const row of change.addedNodes) {
                if (row.nodeName === "TR" && row.isConnected) labelRow(row);
            }
        }
    });
    function labelRow(row) {
        const headers = row.closest("table").tHead.rows[0].cells;
        for (const cell of row.cells) {
            const header = headers[cell.cellIndex];
            if (header && cell.colSpan === 1) {
                cell.dataset.phoneLabel = header.textContent.replace(/[↑↓↕▲▼]/g, "").trim();
            }
        }
    }
    function prepare() {
        observer.disconnect();
        if (!mobile.matches) return;
        for (const table of document.querySelectorAll("main :is(.data-table-v4list,.report-grid,.inv-data-table,.data-table-v3,.grant-scroll table)")) {
            if (!table.tHead?.rows.length) continue;
            for (const body of table.tBodies) {
                for (const row of body.rows) labelRow(row);
                observer.observe(body, {childList:true});
            }
            table.classList.add("phone-records");
        }
    }
    mobile.addEventListener("change", prepare);
    prepare();
})();
