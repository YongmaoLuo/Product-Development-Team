# 框架地图

计划生命周期的可交互地图：七个分组、每组里的相位，以及相位之间合法的转移。

<div style="margin: -0.5rem -0.75rem -1rem; padding: 0;">
<iframe src="../../framework-map/index.html" title="框架地图" loading="lazy" style="display: block; width: 100%; height: 78vh; min-height: 520px; border: 1px solid rgba(148,163,184,0.25); border-radius: 10px; background: #05070f;"></iframe>
</div>

地图里的数据由仓库自己的源码生成 —— `backend/plan_state.py` 等 —— 生成器是
`scripts/generate_framework_map.py`。点一个分组把它展开，点一个相位看它的语义，
按 <kbd>/</kbd> 搜索。

??? tip "数字从哪来"

    `docs/framework-map/graph.json` 由
    `python3 scripts/generate_framework_map.py` 重新生成；它一旦和源码对不上，
    CI 的门禁就会拦下这次提交。
