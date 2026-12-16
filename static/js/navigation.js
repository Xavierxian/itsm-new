(function bindNavigation() {
    const nav = document.querySelector(".sidebar-nav-v2");
    if (!nav) return;
    const toggle = nav.querySelector("[data-nav-expand]");
    const groups = Array.from(nav.querySelectorAll("[data-nav-group]"));
    const mobile = window.innerWidth <= 980;
    const key = "itsm.nav." + nav.dataset.navUser + ".mobile";
    const positionKey = "itsm.nav." + nav.dataset.navUser + ".position";
    const shell = nav.closest(".app-shell-v2");
    const foldKey = "itsm.nav." + nav.dataset.navUser + ".folded";
    let folded = false;
    try { folded = localStorage.getItem(foldKey) === "1"; } catch { /* Use the default layout. */ }
    shell.classList.toggle("sidebar-folded", folded);

    const desktop = matchMedia("(min-width:981px)");
    const compact = () => folded && desktop.matches && !document.fullscreenElement;
    let popup = null;
    let closeTimer;
    let expandedTop = 0;
    function closePopup() {
        clearTimeout(closeTimer);
        if (!popup) return;
        const body = popup.querySelector(".nav-group-body");
        body.hidePopover();
        body.removeAttribute("popover");
        body.style.removeProperty("top");
        body.hidden = !popup.classList.contains("is-open");
        popup.querySelector("button").setAttribute("aria-expanded", "false");
        popup = null;
    }
    function openPopup(group) {
        clearTimeout(closeTimer);
        if (popup === group) return;
        closePopup();
        popup = group;
        const body = group.querySelector(".nav-group-body");
        const trigger = group.querySelector("button");
        trigger.setAttribute("aria-expanded", "true");
        body.hidden = false;
        body.setAttribute("popover", "manual");
        body.showPopover();
        body.style.top = Math.max(8, Math.min(trigger.getBoundingClientRect().top,
            window.innerHeight - body.offsetHeight - 8)) + "px";
    }
    function syncRail() {
        closePopup();
        for (const group of groups) {
            group.querySelector("button").setAttribute("aria-expanded",
                String(!compact() && group.classList.contains("is-open")));
        }
    }
    desktop.addEventListener("change", syncRail);
    window.addEventListener("resize", closePopup);
    nav.addEventListener("scroll", closePopup);
    document.addEventListener("pointerdown", event => {
        if (popup && !popup.contains(event.target)) closePopup();
    });
    document.addEventListener("keydown", event => {
        if (popup && event.key === "Escape") {
            popup.querySelector("button").focus();
            closePopup();
        }
    });
    // The header follows this script. Restore the layout before it is painted.
    document.addEventListener("DOMContentLoaded", () => {
        const fold = shell.querySelector(".sidebar-fold");
        const screen = shell.querySelector(".screen-toggle");
        let beforeFullscreen;
        function renderFold() {
            if (folded && !shell.classList.contains("sidebar-folded")) expandedTop = nav.scrollTop;
            const label = folded ? "展开侧边栏" : "收起侧边栏";
            shell.classList.toggle("sidebar-folded", folded);
            syncRail();
            if (!folded && desktop.matches) {
                nav.scrollTop = expandedTop;
                revealCurrent();
            }
            fold.title = label;
            fold.setAttribute("aria-label", label);
            fold.setAttribute("aria-expanded", String(!folded));
        }
        renderFold();
        const sidebar = shell.querySelector(".app-sidebar-v2");
        const motion = matchMedia("(prefers-reduced-motion: no-preference)");
        let pendingFade;
        let endMotion;
        function stopMotion() {
            pendingFade?.forEach(animation => animation.cancel());
            pendingFade = null;
            clearTimeout(endMotion);
            shell.classList.remove("rail-moving");
        }
        desktop.addEventListener("change", stopMotion);
        fold.addEventListener("click", () => {
            if (pendingFade) {
                stopMotion();
                return;
            }
            function switchLayout() {
                folded = !folded;
                renderFold();
                if (beforeFullscreen === undefined) {
                    try { localStorage.setItem(foldKey, folded ? "1" : "0"); } catch { /* Session only. */ }
                }
            }
            if (!motion.matches || !desktop.matches || document.fullscreenElement) {
                switchLayout();
                return;
            }
            // Fade the old menu before switching between two different vertical layouts.
            clearTimeout(endMotion);
            const items = Array.from(sidebar.children);
            pendingFade = items.map(item => item.animate(
                [{opacity:getComputedStyle(item).opacity}, {opacity:0}], {duration:65, fill:"forwards"}
            ));
            pendingFade[0].onfinish = () => {
                pendingFade?.forEach(animation => animation.cancel());
                pendingFade = null;
                shell.classList.add("rail-moving");
                switchLayout();
                for (const item of items) {
                    item.animate([
                        {opacity:0, transform:"translateX(-6px)"},
                        {opacity:1, transform:"none"}
                    ], {duration:210, delay:35, easing:"ease-out", fill:"backwards"});
                }
                endMotion = setTimeout(stopMotion, 300);
            };
        });
        if (!document.fullscreenEnabled) return;
        screen.hidden = false;
        document.addEventListener("fullscreenchange", () => {
            stopMotion();
            const full = document.fullscreenElement === document.documentElement;
            if (full && beforeFullscreen === undefined) {
                beforeFullscreen = folded;
                folded = true;
            } else if (!full && beforeFullscreen !== undefined) {
                folded = beforeFullscreen;
                beforeFullscreen = undefined;
            }
            renderFold();
            screen.title = full ? "退出全屏" : "进入全屏";
            screen.setAttribute("aria-label", screen.title);
            screen.setAttribute("aria-pressed", String(full));
        });
        screen.addEventListener("click", async () => {
            try {
                if (document.fullscreenElement) await document.exitFullscreen();
                else await document.documentElement.requestFullscreen();
            } catch {
                screen.title = "浏览器未允许全屏，可按 F11";
                screen.setAttribute("aria-label", screen.title);
            }
        });
    });
    let previous = null;
    let saved = {};
    try {
        // A reload starts fully expanded. Only carry state across same-tab navigation.
        const navigation = performance.getEntriesByType("navigation")[0];
        const snapshot = sessionStorage.getItem(positionKey);
        sessionStorage.removeItem(positionKey);
        if (!mobile && navigation?.type !== "reload" && snapshot) previous = JSON.parse(snapshot);
        const value = mobile && JSON.parse(localStorage.getItem(key));
        if (value && typeof value === "object") saved = value;
    } catch { /* Storage is optional. */ }

    function setOpen(group, open) {
        group.classList.toggle("nav-opening", open && nav.classList.contains("nav-ready") && !group.classList.contains("is-open"));
        group.classList.toggle("is-open", open);
        group.querySelector(".nav-group-body").hidden = !open;
        group.querySelector("[data-nav-trigger]").setAttribute("aria-expanded", String(open));
    }
    function updateToggle() {
        if (!toggle) return;
        const allOpen = groups.every(group => group.classList.contains("is-open"));
        toggle.textContent = allOpen ? "全部收起" : "全部展开";
    }
    function remember() {
        try { if (mobile) localStorage.setItem(key, JSON.stringify(saved)); } catch { /* Private mode. */ }
        updateToggle();
    }
    groups.forEach(group => {
        const name = group.dataset.navKey;
        const active = group.querySelector('[aria-current="page"]');
        const expanded = mobile ? saved[name] === true : !previous?.closed?.includes(name);
        setOpen(group, Boolean(active) || expanded);
        const trigger = group.querySelector("[data-nav-trigger]");
        trigger.setAttribute("aria-label", name);
        group.addEventListener("pointerenter", event => {
            if (compact() && event.pointerType === "mouse" && HTMLElement.prototype.showPopover) openPopup(group);
        });
        group.addEventListener("pointerleave", () => {
            if (popup === group && !group.contains(document.activeElement)) {
                closeTimer = setTimeout(closePopup, 180);
            }
        });
        group.addEventListener("focusout", event => {
            if (popup === group && !group.contains(event.relatedTarget)) closePopup();
        });
        trigger.addEventListener("click", () => {
            if (compact()) {
                if (typeof HTMLElement.prototype.showPopover !== "function") {
                    shell.querySelector(".sidebar-fold").click();
                    setOpen(group, true);
                    updateToggle();
                } else {
                    openPopup(group);
                }
                return;
            }
            saved[name] = !group.classList.contains("is-open");
            setOpen(group, saved[name]);
            remember();
        });
    });
    if (toggle) toggle.addEventListener("click", () => {
        const open = groups.some(group => !group.classList.contains("is-open"));
        groups.forEach(group => {
            saved[group.dataset.navKey] = open;
            setOpen(group, open);
        });
        remember();
    });
    updateToggle();
    const current = nav.querySelector('[aria-current="page"]');
    expandedTop = previous?.top || 0;
    if (previous) nav.scrollTop = previous.top;
    function revealCurrent() {
        if (!current || !current.getClientRects().length) return;
        const item = current.getBoundingClientRect();
        const bounds = nav.getBoundingClientRect();
        if (item.bottom > bounds.bottom) nav.scrollTop += item.bottom - bounds.bottom + 6;
        if (item.top < bounds.top) nav.scrollTop -= bounds.top - item.top + 6;
    }
    if (!mobile && !folded) revealCurrent();
    window.addEventListener("pagehide", () => {
        if (mobile) return;
        const closed = groups.filter(group => !group.classList.contains("is-open"))
            .map(group => group.dataset.navKey);
        try {
            sessionStorage.setItem(positionKey, JSON.stringify({ top: folded ? expandedTop : nav.scrollTop, closed }));
        } catch { /* Storage is optional. */ }
    });
    nav.classList.add("nav-ready");
})();
