// Apply the saved palette before the first paint, including on full-page filters.
(() => {
    const key = "baison.itsm.theme";
    const root = document.documentElement;
    function apply(value) {
        const dark = value === "dark";
        root.dataset.theme = dark ? "dark" : "light";
        const label = dark ? "切换到浅色模式" : "切换到深色模式";
        document.querySelectorAll(".theme-toggle").forEach(button => {
            button.title = label;
            button.setAttribute("aria-label", label);
        });
        window.dispatchEvent(new Event("itsm:themechange"));
    }
    function restore() {
        try { apply(localStorage.getItem(key)); }
        catch { apply(root.dataset.theme); }
    }
    restore();
    document.addEventListener("DOMContentLoaded", () => {
        apply(root.dataset.theme);
        document.querySelectorAll(".theme-toggle").forEach(button => {
            button.addEventListener("click", () => {
                apply(root.dataset.theme === "dark" ? "light" : "dark");
                try { localStorage.setItem(key, root.dataset.theme); }
                catch { /* Storage may be disabled. Keep the current page usable. */ }
            });
        });
    });
    window.addEventListener("storage", event => {
        if (event.key === key || event.key === null) restore();
    });
    window.addEventListener("pageshow", event => {
        if (event.persisted) restore();
    });
})();
