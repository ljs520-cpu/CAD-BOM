/* ================================================================
   ★ 2026-11-05 列宽拖拽 —— 原生 JS，~60 行
   
   用法：<th data-col="name" style="width:140px"> 自动可拖拽
   原理：mousedown 在 th 上 → 进入拖拽态 → mousemove 时更新 colgroup 的 col 宽度
   
   踩过的坑：
   · table-layout 必须是 fixed + 每列有 width/min-width —— 不然浏览器自己重算
   · 要同时改 colgroup col 的 width 和 th 的 style.width —— 双重保险
   · 拖拽结束要清 .cr-dragging class —— 不然 hover 态残留
   ================================================================ */
(function(){
  const MIN_COL = 60;        // 最小列宽 px
  
  function enableColResize(table){
    const ths = table.querySelectorAll('thead th[data-col]');
    const colgroup = table.querySelector('colgroup');
    const cols = colgroup ? Array.from(colgroup.querySelectorAll('col')) : [];
    
    ths.forEach((th, idx) => {
      if(th.dataset.resizedBound) return;
      th.dataset.resizedBound = '1';
      
      th.addEventListener('mousedown', e => {
        const thIndex = idx;
        const col = cols[thIndex];
        if(!col) return;
        
        e.preventDefault();
        e.stopPropagation();
        
        const startX = e.clientX;
        const startW = parseInt(col.style.width) || th.offsetWidth;
        
        th.classList.add('cr-dragging');
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';
        
        function onMove(ev){
          const delta = ev.clientX - startX;
          const newW = Math.max(MIN_COL, startW + delta);
          col.style.width = newW + 'px';
          th.style.width = newW + 'px';
        }
        
        function onUp(){
          th.classList.remove('cr-dragging');
          document.body.style.cursor = '';
          document.body.style.userSelect = '';
          document.removeEventListener('mousemove', onMove);
          document.removeEventListener('mouseup', onUp);
        }
        
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
      });
    });
  }
  
  // 初始化：等待 DOM + HTMX swap 都触发
  function init(){
    document.querySelectorAll('.ntbl, #bom-grid, .basic-grid, .gs-tt, .pt-tt').forEach(enableColResize);
  }
  
  if(document.readyState === 'loading'){
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
  
  // HTMX swap 后重新启用
  if(typeof htmx !== 'undefined'){
    document.body.addEventListener('htmx:afterSwap', () => {
      setTimeout(init, 50);
    });
  }
  
  // Alpine.js init 后
  document.addEventListener('alpine:init', () => {
    setTimeout(init, 100);
  });
})();
