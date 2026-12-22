(() => {
    document.querySelectorAll('[data-inline-delete]').forEach((form) => {
        form.addEventListener('submit', (event) => {
            const name = form.dataset.deleteName || '这条资产记录';
            if (!window.confirm(`确认删除 ${name} 吗？此操作不可恢复。`)) {
                event.preventDefault();
            }
        });
    });
    document.addEventListener('click', (event) => {
        const menu = event.target.closest('.asset-more-menu');
        document.querySelectorAll('.asset-more-menu[open]').forEach((item) => {
            if (item !== menu) item.removeAttribute('open');
        });
    });
})();
