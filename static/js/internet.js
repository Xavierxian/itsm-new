(() => {
    const page = document.querySelector(".ac-page");
    const refreshMinutes = Number(page.dataset.acRefreshMinutes);
    if (refreshMinutes) {
        const url = new URL(location.href);
        url.searchParams.delete("refresh");
        // Wait for a complete snapshot without repeatedly queuing another sync.
        const form = page.querySelector(".ac-filters");
        const initial = new URLSearchParams(new FormData(form)).toString();
        const changed = () => new URLSearchParams(new FormData(form)).toString() !== initial;
        const interval = refreshMinutes * 60000;
        const due = Date.now() + interval;
        const reloadIfDue = () => {
            if (!document.hidden && Date.now() >= due && !changed()) location.replace(url);
        };
        setInterval(reloadIfDue, interval);
        document.addEventListener("visibilitychange", reloadIfDue);
        const check = async (remaining) => {
            if (changed()) return;
            try {
                const response = await fetch(url, {cache: "no-store"});
                if (!response.ok || response.redirected) return;
                const html = await response.text();
                if (changed()) return;
                if (!html.includes("data-ac-pending")) {
                    location.replace(url);
                    return;
                }
                if (!remaining) {
                    page.querySelector("[data-ac-pending]").textContent = "同步尚未完成，请稍后刷新";
                    return;
                }
                setTimeout(() => check(remaining - 1), 2000);
            } catch {
                page.querySelector("[data-ac-pending]").textContent = "请稍后刷新";
            }
        };
        if (page.querySelector("[data-ac-pending]")) setTimeout(() => check(12), 2000);
    }
    page.addEventListener("click", event => {
        const button = event.target.closest(".ac-expand");
        if (!button) return;
        const detail = document.getElementById(button.getAttribute("aria-controls"));
        detail.hidden = !detail.hidden;
        button.setAttribute("aria-expanded", String(!detail.hidden));
    });
    const advanced = page.querySelector(".ac-advanced");
    const kind = page.querySelector("#id_kind");
    if (kind) {
        const query = page.querySelector("#id_q");
        const hints = {
            user: advanced ? "输入用户名，支持模糊搜索" : "多个用户名用逗号分隔",
            account: "输入完整用户名", group: "输入组路径，如 /研发部",
            ip: "如 192.0.2.1 或 192.0.2.1-192.0.2.50", mac: "如 02-00-00-00-00-01",
            groups: "组路径以 / 开头，多个组用逗号分隔", users: "多个用户名用逗号分隔",
            ips: "多个 IP 地址用逗号分隔",
        };
        const update = () => {
            query.placeholder = hints[kind.value] || "";
            if (!advanced) return;
            query.required = true;
            advanced.hidden = ["account", "group"].includes(kind.value);
            for (const field of advanced.querySelectorAll("select,input")) field.disabled = advanced.hidden;
        };
        kind.addEventListener("change", update);
        update();
    }
    const active = page.querySelector("nav [aria-current]");
    if (active.parentElement.clientWidth && active.offsetLeft + active.offsetWidth > active.parentElement.clientWidth) {
        active.parentElement.scrollLeft = active.offsetLeft - 16;
    }
})();
