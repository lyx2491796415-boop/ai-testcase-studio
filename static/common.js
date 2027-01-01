// 表格实际横向溢出时才显示滑动提示；宽屏或内容不超宽时不打扰。
(function () {
    function refreshTableHints() {
        document.querySelectorAll('.table-wrap').forEach(function (wrap) {
            if (!wrap.querySelector('table')) return;
            wrap.classList.toggle('is-scrollable', wrap.scrollWidth > wrap.clientWidth + 1);
        });
    }
    refreshTableHints();
    window.addEventListener('resize', refreshTableHints);
})();
