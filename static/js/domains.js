(() => {
    const table = document.querySelector(".dns-table");
    table.addEventListener("click", event => {
        const button = event.target.closest(".dns-action button");
        if (!button) return;
        const row = button.closest("tr");
        const open = row.classList.toggle("dns-expanded");
        const action = open ? "收起" : "展开";
        button.setAttribute("aria-expanded", String(open));
        button.setAttribute("aria-label", action + row.querySelector(".dns-name span").textContent + "的完整记录");
        button.title = action + "完整记录";
    });
})();
