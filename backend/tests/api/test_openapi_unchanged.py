"""对外 HTTP 契约的零变化证明——OpenAPI 快照比对。

背景
----
本文件不比对这个分支新增了什么，它比对的是"已批准的基线是什么"。有意新增
的端点会被**纳进**基线（调度器的计划详情端点就是这样一个），增补基线时快照
与指纹必须在同一个提交里一起更新。但"没有变化"是一句需要尺子的话：没有
尺子，谁也证明不了。``app.openapi()`` 就是那把尺子——FastAPI 从挂载的路由
和请求模型生成的那份 schema，就是这个服务对外承诺的全部形状（路径、方法、
请求体模型、响应模型）。它变了，就是 HTTP 面变了。

快照取的是**发布形态**的 app
---------------------------
``backend/server.py`` 只在 ``PDT_DEBUG_ROUTES`` 为真时才挂 ``/api/_debug/*``
与 ``/api/debug/*``——那是操作者工具，默认关闭。所以快照在**独立子进程**里
取：进程启动时先把 ``PDT_DEBUG_ROUTES`` 从环境里摘掉，再 ``import server``。
这样拿到的是"这份代码默认启动时对外承诺的形状"，与跑测试时的环境无关
（测试套件自己把 ``PDT_DEBUG_ROUTES`` 设成了 ``1``）。

为什么不直接用进程内的 app
--------------------------
进程内的 ``app`` 是被测试环境改过的：调试路由挂着，``app.openapi_schema``
还可能已经被别的测试缓存过。快照要的是"干净启动一次"的形状，子进程给的
就是那个。子进程也是这套仓库既有的做法（``tests/security/test_request_guard.py``
用同样的手法查调试路由的默认关闭状态）。

基线从哪来
----------
``openapi_snapshot.json`` 是基线文件。

* 文件不在 → 第一次跑时**生成**它，并以它为基线；
* 文件在 → 逐项比对，**多一个端点就红**。

基线还有第二个锚点
------------------
``BASELINE_FINGERPRINT`` 是基线文件内容的指纹，它**提交在代码里**。快照
文件本身也提交在版本库里，但它的内容是由测试生成的产物（文件缺失时测试会
自己生成一份）；只靠那个文件的话，一次全新 checkout 上的这道门禁是"自己跟
自己比"的空转。指纹让这道门禁在没有快照文件的机器上同样会响——这正是本
任务要的东西：一把谁都能验证的尺子。

本文件不改任何生产代码
----------------------
``backend/server.py`` 与 ``backend/request_guard.py`` 一行不动。这里只提供
**证据**：对外契约没有变。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Set

#: Directory holding this file (``backend/tests/api/``).
_TESTS_DIR = Path(__file__).resolve().parent

#: The backend package directory (``backend/``).
_BACKEND_DIR = _TESTS_DIR.parent.parent

#: The repository root (the parent of ``backend/``).
_REPO_ROOT = _BACKEND_DIR.parent

#: The baseline snapshot.  Generated on the first run when it is missing;
#: from then on it is the thing every later run is compared against.
SNAPSHOT_PATH = _TESTS_DIR / "openapi_snapshot.json"

#: Fingerprint of the approved baseline schema.  This is the committed
#: anchor: it travels with the code, so the gate still bites on a machine
#: that has never seen the snapshot file.  Change it **only** together with
#: a deliberate, reviewed change to the public HTTP contract.
    # 2026-11-01: the contract grew by exactly one endpoint --
    #: ``GET /api/verification/convergence-summary`` (the read-only convergence
    #: summary this branch introduces).  That is a deliberate, reviewed change
    #: to the public HTTP contract, so the baseline moves: the snapshot file
    #: was re-taken against the clean-start app (the same procedure the
    #: failure message describes) and this fingerprint is the new one.  The
    #: comparison logic, the negative control and the strength of the gate are
    #: untouched -- only the anchor moved.
    #:
    #: 2026-11-01（合入 base / PR #75）：本分支与 base 两侧都动过 HTTP 契约基线，
    #: 合并后的对外形状既包含本分支新增的调度计划详情端点，也包含 base 侧对既有
    #: 端点的 schema 改动，故指纹按**合并后的 app 实际发布的 schema** 重新取，
    #: 并与 `openapi_snapshot.json` 在同一次合并里一起更新（两侧的文件内容是
    #: 同一次 Git 合并的结果，两者的指纹一致）。
    #:
    #: 2026-11-07（合入 origin/main / 2fe98191）：再次合并后对外形状又变了
    #: ——main 侧新增了端点/改了既有端点的 schema，本分支的调度计划详情端点
    #: 仍在里面。指纹按**合并后的树实际发布的 schema** 重新取（跑
    #: `pytest tests/api/test_openapi_unchanged.py` 拿实际值回填），并与
    #: `openapi_snapshot.json` 在同一次合并里一起更新：快照文件是这次 Git
    #: 合并的结果，它与合并后的树逐项相等，指纹与它一致。
    #:
    #: 2026-11-14（合入 origin/main / 69171295）：又一次合并 —— base 侧新增了
    #: 端点、改了既有端点的 schema，本分支的调度计划详情端点与
    #: convergence-summary 端点仍在里面。指纹按**合并后的树实际发布的 schema**
    #: 重新取（跑 `pytest tests/api/test_openapi_unchanged.py` 拿实际值回填），
    #: 并与 `openapi_snapshot.json` 在同一次合并里一起更新：快照文件是这次 Git
    #: 合并的结果，它与合并后的树逐项相等，指纹与它一致。判定强度不变 ——
    #: 比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 2026-11-26（状态权威迁移）：本指纹**重新钉过一次**，与
#: ``openapi_snapshot.json`` 在**同一个 commit** 内更新。重新钉的理由是
#: 本计划批准的 HTTP 面变更：
#:
#:   * ``/api/execution/{plan_id}/start`` —— 拒绝面统一成
#:     ``{"error": {"code", "current_phase", "version"}}``（旧的
#:     ``{"error": "already_running", "pids": [...]}`` 形状退役）；
#:   * ``/api/plan/{plan_id}/state`` —— 状态信封改由唯一快照渲染；
#:   * ``components`` —— ``_ExecutionStatusResponse`` 增补了状态权威带来的
#:     字段（``current_phase`` / ``phase`` / ``phase_source`` /
#:     ``current_phase_label`` / ``version`` / ``epoch`` / ``executor`` /
#:     ``generated_at`` / ``divergences``）。
#:
#: 差异经人工逐条核对：**没有新端点混进快照**，只有上述三处。

#: The value is **computed**, never copied: it is the canonical fingerprint
#: of the committed ``openapi_snapshot.json`` — the file parsed, re-serialised
#: with sorted keys and no whitespace, SHA-256'd, which is exactly what
#: ``_fingerprint`` does — and it is worth cross-checking against the schema
#: the service actually publishes (``openapi_snapshot()``) before it is
#: written down.  A hex string lifted out of a report or a log is not a
#: derivation, and nothing here is allowed to be one.
#:
#: 2026-11-16（postprocess 收尾阶段 / 本分支）：本阶段给调度器状态文档加了
#: `waiting[]` 读模型，并新增 waits / postprocess-spec 收尾路由；
#: `openapi_snapshot.json` 随之**只增不删**地补上这些路由（相对 base 为
#: 271 行新增、0 行删除；`waiting[]` 是运行时读模型，不进 OpenAPI 快照）。
#: 快照与指纹在**同一次变更**里更新：先由已提交快照的规范形式现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、
#: 指纹相同——才把该值写进本常量。此前本分支沿用的是 base 合并时的旧指纹
#: （`be49f1b2…`），它描述的是收尾路由加入之前的形状，已经过期。
#:
#: 2026-11-17（合入 origin/main / b9b9061b）：base 侧对 HTTP 契约基线也有已批准的
#: 改动（收尾阶段的 waits / postprocess-spec 路由），与本分支的
#: convergence-summary 端点落在**同一个快照文件的不同位置**，自动合并无冲突。
#: 指纹按**合并后的树实际发布的 schema** 重新取：先由合并态的
#: `openapi_snapshot.json` 现算（`_fingerprint(json.loads(
#: SNAPSHOT_PATH.read_text()))`），再与线上 app 实际发布的 schema
#: （`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同——才把该值
#: 写进本常量。两侧原先钉住的值（本分支的 `a905366b…` 与 base 的
#: `65d40bf4…`）描述的分别是各自合并前的形状，对合并态都已过期。
#: 判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#: （本分支侧当时钉住的值 `35712152…`，描述的是合并前的形状，
#: 对合并态已过期 —— 新锚点见下方 2026-11-18 / f783d426 那条。）
#:
#: 2026-11-18（合入 origin/main / 06007bf7）：本次合并两侧各自新增了端点，
#: 合并后的对外形状是**两侧的并集**（87 条路径 = 本分支侧 82 条 + base 侧
#: 86 条 − 公共 81 条）。两侧的指纹常量各自只描述自己那一半的形状，合并后
#: 都已过期，故按同一条规矩重取：先由合并后的
#: `openapi_snapshot.json` 规范形式现算，再与线上 app 实际发布的 schema
#: （`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同——才写下本值
#: （`bcd1ce6d…`）。
#: （base 侧当时钉住的值 `bcd1ce6d…`，描述的是 base 自己那一半的形状，
#: 对合并态已过期 —— 新锚点见下方 2026-11-18 / f783d426 那条。）
#:
#: 2026-11-18（合入 origin/main / f783d426，本次合并）：本分支侧钉住的值
#: （`35712152…` —— 描述 2026-11-17 合并后的形状）与 base 侧钉住的值
#: （`bcd1ce6d…` —— 描述 base 自己那一半的形状）**各自都只描述合并前的自己**，
#: 对合并态都已过期。合并后的对外形状是两侧的并集（88 条路径 = 本分支侧 87 条
#: + base 侧 87 条 − 公共 86 条），其中 base 侧带来的 task-reset 路由是本次
#: 合并新增的部分。故按同一条规矩重取：先由合并态的 `openapi_snapshot.json`
#: 规范形式现算，再与线上 app 实际发布的 schema（`openapi_snapshot()`）
#: 交叉验证——两者逐项零差异、指纹相同——才写进本常量。
#: 判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 2026-11-20（失败复盘只读端点 / 本分支）：失败复盘端点
#: `GET /api/plan/{plan_id}/failure-review` 是**有意新增**的对外契约，故按
#: 同一条规矩重取基线：删掉 `openapi_snapshot.json` 让门禁重新生成一份（快照
#: 与指纹在**同一次变更**里更新），再由该快照的规范形式现算指纹，并与线上
#: app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、
#: 指纹相同——才把该值写进本常量（`ff73bd34…`）。重取前后的差异**只有**这一
#: 条路径（87 → 88 条路径，`components` 与 `info` 逐项相等），没有顺带改动
#: 任何其它端点的形状。
#: 2026-11-19（导入请求体新增 `mode` 字段 / base 侧）：本次变更给导入请求体
#: 模型 `ImportPlanRequest` 增加了一个 `mode` 字段（不传时取 'production'），
#: 对外 HTTP 契约的形状随之改变，故按同一条规矩重取基线：
#: `openapi_snapshot.json` 相对上一版**只增不删**（新增 5 行、删除 0 行，唯一
#: 新增是 `components.schemas.ImportPlanRequest.properties.mode`；`paths` 与
#: `info` 零差异，路径与 schema 的集合均未变）。快照与指纹在**同一次变更**里
#: 更新：先由重新生成后落盘的快照现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
#: 相同——才把该值写进本常量（`c74a35fc…`）。
#: 2026-11-20（合入 origin/main / 2b9efa16）：两侧各自的指纹常量都只描述
#: 自己那一半的形状，合并后**都已过期**——合并后的对外形状是**两侧的并集**
#: （路径集合 88 条 = 本分支侧 88 条 + base 侧 87 条 − 公共 87 条；`components`
#: 侧本分支的失败复盘路径与 base 侧的 `ImportPlanRequest.properties.mode`
#: 同时在）。故按同一条规矩重取：先由合并后的 `openapi_snapshot.json` 规范
#: 形式现算指纹（`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与
#: 线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异
#: （88 条路径，`components` 与 `info` 逐项相等）、指纹相同——才把该值写进
#: 本常量（`49cac9dd…`；该值已被下一次合并的现算值取代，见下）。
#:
#: 2026-11-20（合入 origin/main / 2b9efa16 —— PR #178「侧栏计划状态词表统一并自动
#: 刷新」，本次合并）：base 侧的「导入请求体新增 `mode` 字段」这条已批准的 HTTP
#: 契约改动，与本分支的 convergence-summary / 收尾阶段路由落在**同一个快照文件的
#: 不同位置**，自动合并无冲突 —— 合并后的快照文件就是两侧改动的并集（88 条路径
#: = 本分支侧 88 条 + base 侧 87 条 − 公共 87 条；相对本分支侧只增不删，新增的
#: 5 行就是 `components.schemas.ImportPlanRequest.properties.mode`）。
#: 两侧原先钉住的值（本分支的 `f01f78b3…` —— 描述 2026-11-18 合并后的形状，
#: 与 base 侧的 `c74a35fc…` —— 描述 base 自己那一半的形状）**各自都只描述合并前的
#: 自己**，对合并态都已过期。故按同一条规矩重取：先由合并态的
#: `openapi_snapshot.json` 规范形式现算（`664fcf55…`），再与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同——才把该值
#: 写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是
#: 锚点。
#:
#: 2026-11-20（导入重复拦截 / 本分支）：本次变更给导入请求体模型
#: `ImportPlanRequest` 增加了一个 `allow_duplicate` 字段（默认 False；置 True
#: 才放行「同一份内容 + 同一个项目」的重复导入），对外 HTTP 契约的形状随之
#: 改变，故按同一条规矩重取基线：`openapi_snapshot.json` 相对上一版
#: **只增不删**（新增 5 行、删除 0 行，唯一新增是
#: `components.schemas.ImportPlanRequest.properties.allow_duplicate`；
#: `paths` 与 `info` 零差异，路径与 schema 的集合均未变）。快照与指纹在
#: **同一次变更**里更新：先由重新生成后落盘的快照现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、
#: 指纹相同——才把该值写进本常量（`4802b27e…`）。
#:
#: 2026-11-21（停止语义改为「停止是一个过程」/ 本分支）：本次变更把两个
#: 停止端点的 docstring 改写成新的异步停止契约
#: （`/api/execution/{plan_id}/stop` 与 `/api/verification/{plan_id}/stop`），
#: 而 FastAPI 的 OpenAPI `description` 正是从 docstring 生成的，故对外
#: HTTP 契约的**描述文字**随之改变。按同一条规矩重取基线：
#: `openapi_snapshot.json` 相对上一版的差异**只落在这两条 description 上**
#: ——路径集合零增零删（无新增、无删除），`components` 与 `info` 逐项相等，
#: 两个端点的其余字段（方法、请求体、响应）逐项相等，只有 `description`
#: 不同。快照与指纹在**同一次变更**里更新：先由重新生成后落盘的快照现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
#: 相同——才把该值写进本常量（`d1b9ebdb…`）。
#:
# 2026-11-22（收尾阶段「有上限的续跑入口」/ 本分支）：本次变更给对外 HTTP
# 契约**新增一个端点** —— `POST /api/verification/{plan_id}/postprocess/resume`
# （收尾阶段失败后由人显式续跑；相位不对 409、额度用完 409、成功 200）。
# 故按同一条规矩重取基线：`openapi_snapshot.json` 相对上一版**只增不删**
# —— 新增 1 条路径（`/api/verification/{plan_id}/postprocess/resume`），
# 删除 0 条，其余路径逐项相等，`components` 与 `info` 逐项相等（实测：
# 新增路径 1 条 / 删除 0 条 / 变更 0 条）。快照与指纹在**同一次变更**里更新：
# 先由重新生成后落盘的快照现算（`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），
# 再与线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、
# 指纹相同——才把该值写进本常量（`3facbf98…`）。
#
# 2026-11-23（调度页收尾分区 / 本分支）：本次变更新增了只读端点
# `GET /api/scheduler/finishing`（收尾中的计划与它们等待的问题），对外 HTTP
# 契约的形状随之改变，故按同一条规矩重取基线：`openapi_snapshot.json` 相对
# 上一版**只增不删**（唯一新增是路径 `/api/scheduler/finishing`；既有路径的
# 集合、请求体与响应逐项零差异）。
# 快照与指纹在**同一次变更**里更新：先由重新生成后落盘的快照现算
# （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
# 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
# 相同——才把该值写进本常量。
#
# 本分支同时把 origin/main（2026-11-22 的 `POST
# /api/verification/{plan_id}/postprocess/resume`）合了进来：合并后的对外
# 形状是**两侧的并集**（88 条路径），两侧的指纹常量各自只描述自己那一半的
# 形状，合并后都已过期，故按同一条规矩重取——当时现算出的值是 `e164c9d7…`
# （该值已被下一次合并的现算值取代，见下）。
#: 
#: 2026-11-23（合入 origin/main / deb9b009）：两侧各自新增了对外端点，合并后
#: 的对外形状是**两侧的并集**（90 条路径 = 本分支侧 88 条 + base 侧 89 条 −
#: 公共 87 条；本分支侧的 `GET /api/plan/{plan_id}/failure-review` 与 base 侧的
#: `GET /api/scheduler/finishing`、
#: `POST /api/verification/{plan_id}/postprocess/resume` 同时在）。两侧的指纹
#: 常量各自只描述自己那一半的形状，合并后都已过期，故按同一条规矩重取：先由
#: 合并后的 `openapi_snapshot.json` 规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异（90 条路径，
#: 路径集合、`components` 与 `info` 逐项相等，整份 schema 相等）、指纹相同——
#: 才把该值写进本常量（`b021d16f…`）。
# 2026-11-24（合入 origin/main / deb9b009 —— PR #194「验证从 queued 起跑」，
# 本次合并）：**又一次**两侧各钉各的基线。本分支侧钉的是 `664fcf55…`
# （88 条路径，描述 2026-11-20 合并后的形状），base 侧钉的是 `e164c9d7…`
# （89 条路径，描述 base 自己那一半的形状）——**两者各自都只描述合并前的
# 自己**，对合并态都已过期。合并后的快照文件是两侧改动的并集（90 条路径
# = 本分支侧 88 条 + base 侧 89 条 − 公共 87 条），故按同一条规矩重取：
# 先由合并态的 `openapi_snapshot.json` 规范形式现算（`23e44d09…`），再与
# 线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零
# 差异、指纹相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹
# 比对的强度都未改动，移动的只是锚点。
#
# 2026-11-24（本次合并 origin/main@ed425efd）：**又一次**两侧各钉各的基线。
# 本分支侧钉的是 `23e44d09…`（90 条路径，描述 2026-11-24 合并 deb9b009 后的
# 形状），base 侧钉的是 `b021d16f…`（90 条路径，描述 base 自己那一半的形状）
# ——**两者各自都只描述合并前的自己**，对合并态都已过期。合并后的快照文件是
# 两侧改动的并集（91 条路径 = 本分支侧 90 条 + base 侧 90 条 − 公共 89 条；
# 本分支侧的 `GET /api/verification/convergence-summary` 与 base 侧的
# `GET /api/plan/{plan_id}/failure-review` 同时在），故按同一条规矩重取：
# 先由合并态的 `openapi_snapshot.json` 规范形式现算（`5ac3569b…`），再与
# 线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零
# 差异（91 条路径，路径集合、`components` 与 `info` 逐项相等，整份 schema
# 相等）、指纹相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与
# 指纹比对的强度都未改动，移动的只是锚点。
#
#:
#: 2026-11-25（调度读模型收成一条 / 本分支）：本次变更**删除**了一条对外端点
#: —— `GET /api/scheduler/finishing`。收尾分区（正在收尾的那几条计划、它们的
#: 相位、终态报告与等待项）不再有自己的聚合读端点，而是随
#: `GET /api/scheduler/state` 一起返回（文档里的 `finishing_plans` 键）：调度
#: 面板因此只有一个聚合读模型，一份数据不会从两次读取里拼出来。故按同一条
#: 规矩重取基线：`openapi_snapshot.json` 相对上一版**只删不增**（删除 1 条路径
#: `/api/scheduler/finishing`，新增 0 条；其余路径逐项相等，`components` 与
#: `info` 逐项相等 —— 实测 89 条路径，整份 schema 相等）。快照与指纹在**同一次
#: 变更**里更新：先由重新生成后落盘的快照现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同——
#: 才把该值写进本常量（`6e8d276d…`）。
#:
#: 2026-11-25（合入 origin/main@22c5f3a4 / 本分支）：两侧的改动落在**不同的
#: 路径**上——本分支侧删掉了 `GET /api/scheduler/finishing`（路径集合），base 侧
#: 改写了 `POST /api/verification/{plan_id}/reset` 的对外描述（补上"按轮次租约
#: 判定活轮"那一段，路径集合未动）。合并后的对外形状是**两侧的并集**：路径
#: 集合与本分支侧逐项相同（89 条，`/api/scheduler/finishing` 不在其中），而
#: `/api/verification/{plan_id}/reset` 的描述取 base 侧那一版；`components` 与
#: `info` 逐项相等，整份 schema 相等。两侧的指纹常量各自只描述自己那一半的
#: 形状，合并后都已过期，故按同一条规矩重取：先由合并后的
#: `openapi_snapshot.json` 规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异（89 条路径，
#: 路径集合、`components` 与 `info` 逐项相等，整份 schema 相等）、指纹相同——
#: 才把该值写进本常量（`27522f06…`）。
# 2026-11-26（本次合并 origin/main@ae55ae26 —— PR #209「postprocess 收尾
# 护栏」及其之前的 PR #206/#207/#208）：**又一次**两侧各钉各的基线。
# 本分支侧钉的是 `5ac3569b…`（91 条路径，描述 2026-11-24 合并 ed425efd 后的
# 形状），base 侧钉的是 `df12726c…`（90 条路径，描述 base 自己那一半的形状）
# ——**两者各自都只描述合并前的自己**，对合并态都已过期。合并后的快照文件是
# 两侧改动的并集（91 条路径 = 本分支侧 91 条 + base 侧 90 条 − 公共 90 条；
# 本分支侧独有的 `GET /api/verification/convergence-summary` 仍在里面，base
# 侧对 `POST /api/verification/{plan_id}/reset` 的文档改动（轮次租约拒绝
# 刷新）也在里面 —— 两侧改的是快照文件的不同位置，自动合并无冲突），故按
# 同一条规矩重取：先由合并态的 `openapi_snapshot.json` 规范形式现算
# （`0f900535…`），再与线上 app 实际发布的 schema（`openapi_snapshot()`）
# 交叉验证——两者逐项零差异（91 条路径，路径集合、`components` 与 `info`
# 逐项相等，整份 schema 相等）、指纹相同——才把该值写进本常量。判定强度
# 不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 2026-11-27（合入 origin/main@9ef39911 / 本分支）：**又一次**两侧各钉各的基线。
#: 本分支侧钉的是 `27522f06…`（89 条路径，描述本分支删掉
#: `GET /api/scheduler/finishing` 之后的形状），base 侧钉的是 `0f900535…`
#: （91 条路径，描述 base 自己那一半的形状）——**两者各自都只描述合并前的
#: 自己**，对合并态都已过期。本次合并两侧改的是**不同的路径**：本分支侧删掉了
#: `GET /api/scheduler/finishing`（路径集合 90 → 89），base 侧新增了
#: `GET /api/verification/convergence-summary`（路径集合 90 → 91），自动合并无
#: 冲突。合并后的对外形状是**两侧的并集减去本分支删掉的那一条**：90 条路径 =
#: base 侧 91 条 − `/api/scheduler/finishing` = 本分支侧 89 条 +
#: `/api/verification/convergence-summary`；`components` 与 `info` 逐项相等，
#: 整份 schema 相等。故按同一条规矩重取：先由合并后的
#: `openapi_snapshot.json` 规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异（90 条路径，
#: 路径集合、`components` 与 `info` 逐项相等，整份 schema 相等）、指纹相同——
#: 才把该值写进本常量（`70959231…`）。判定强度不变：比对逻辑、负控与指纹
#: 比对的强度都未改动，移动的只是锚点。
#: 才把该值写进本常量（`b021d16f…`；该值已被下一次合并的现算值取代，见下）。
#:
#: 2026-11-24（框架修复车道重钉 / 本分支）：本车道给对外 HTTP 契约加了两处
#: 东西——新增端点 `POST /api/plan/{plan_id}/framework-fix/dismiss`（框架修复
#: 条目的显式关闭），以及给 `GET /api/scheduler/state` 加了 `kind` 查询参数
#: （`plans` / `framework_fix` / `all` 的分区过滤，默认 `all`，故老调用方
#: 不受影响）。故按同一条规矩重取基线：`openapi_snapshot.json` 相对上一版
#: **只增不删**——新增路径 1 条、删除路径 0 条；`/api/scheduler/state` 的
#: 方法集合未变（仍是 `get`），只多了 `kind` 参数与随之而来的 `422` 响应，
#: 其余路径逐项相等，`components.schemas` 与 `info` 逐项相等（实测：新增
#: 路径 1 条 / 删除 0 条 / 变更 1 条；schema 集合增 0 删 0）。
#: 快照与指纹在**同一次变更**里更新：快照文件是删掉旧文件后由本门禁自己
#: 从**真实 app**（独立子进程、关掉调试路由）重新生成的，不是手改的；指纹
#: 由重新生成后落盘的快照现算（`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），
#: 再与线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项
#: 零差异、指纹相同——才把该值写进本常量（`ae218e41…`；该值已被下一次合并
#: 的现算值取代，见下）。
#: 
#: 2026-11-24（合入 origin/main / 9900373b）：本次合并两侧又各自新增了对外
#: 端点——本分支侧的 `POST /api/plan/{plan_id}/framework-fix/dismiss` 与 base
#: 侧的 `GET /api/plan/{plan_id}/failure-review`——合并后的对外形状是**两侧
#: 的并集**（91 条路径 = 本分支侧 90 条 + base 侧 90 条 − 公共 89 条）。
#: 实测：相对本分支侧只**新增** `failure-review` 一条（删除 0 条、变更 0 条）；
#: 相对 base 侧**新增** `framework-fix/dismiss` 一条、**变更**
#: `/api/scheduler/state` 一条（本分支给它加的 `kind` 查询参数，合并态保留
#: 本分支那一版），删除 0 条；`components` 与 `info` 逐项相等。两侧的指纹
#: 常量各自只描述自己那一半的形状，合并后都已过期，故按同一条规矩重取：删掉
#: `openapi_snapshot.json` 让本门禁自己从**真实 app**（独立子进程、关掉调试
#: 路由）重新生成一份，再由该快照的规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同
#: ——才把该值写进本常量（`39771fb7…`）。
#: 
#: 2026-11-25（合入 origin/main / 22c5f3a4）：本次合并两侧又各自重钉了基线
#: 指纹——本分支侧是 `39771fb7…`（上一条），base 侧是 `df12726c…`（base 在
#: 22c5f3a4 上现算的值）。两侧的值各自只描述自己那一半的形状，合并后都已
#: 过期，故按同一条规矩重取。
#: 
#: 实测（合并态）：路径集合**与本分支侧完全相同**（仍是 91 条，新增 0 条、
#: 删除 0 条），唯一**变更**的是 `/api/verification/{plan_id}/reset` 的
#: `description`——base 给这个端点的 docstring 补了「轮次租约」的说明，而
#: docstring 就是 OpenAPI 里的 description，故契约里那一段文字变了；该端点
#: 的方法集合未变（仍是 `post`），`requestBody` 与 `parameters` 逐项相等，
#: `components` 与 `info` 逐项相等。相对 base 侧则是本分支侧的
#: `framework-fix/dismiss` 一条新增与 `/api/scheduler/state` 的 `kind` 查询
#: 参数一条变更。
#: 
#: 快照文件是本次合并的 `openapi_snapshot.json`（两侧的改动落在 JSON 的不同
#: 区域，故自动合并的结果即**两侧的并集**；实测它与线上 app 实际发布的
#: schema 逐项零差异）。指纹由该快照的规范形式现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
#: 相同——才把该值写进本常量（`7539d59d…`）。
#:
#: 2026-11-24（合入 origin/main / deb9b009 —— PR #194「验证从 queued 起跑」，
#: 本次合并）：**又一次**两侧各钉各的基线。本分支侧钉的是 `664fcf55…`
#: （88 条路径，描述 2026-11-20 合并后的形状），base 侧钉的是 `e164c9d7…`
#: （89 条路径，描述 base 自己那一半的形状）——**两者各自都只描述合并前的
#: 自己**，对合并态都已过期。合并后的快照文件是两侧改动的并集（90 条路径
#: = 本分支侧 88 条 + base 侧 89 条 − 公共 87 条），故按同一条规矩重取：
#: 先由合并态的 `openapi_snapshot.json` 规范形式现算（`23e44d09…`），再与
#: 线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零
#: 差异、指纹相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹
#: 比对的强度都未改动，移动的只是锚点。
#: 
#: 2026-11-24（本次合并 origin/main@ed425efd）：**又一次**两侧各钉各的基线。
#: 本分支侧钉的是 `23e44d09…`（90 条路径，描述 2026-11-24 合并 deb9b009 后的
#: 形状），base 侧钉的是 `b021d16f…`（90 条路径，描述 base 自己那一半的形状）
#: ——**两者各自都只描述合并前的自己**，对合并态都已过期。合并后的快照文件是
#: 两侧改动的并集（91 条路径 = 本分支侧 90 条 + base 侧 90 条 − 公共 89 条；
#: 本分支侧的 `GET /api/verification/convergence-summary` 与 base 侧的
#: `GET /api/plan/{plan_id}/failure-review` 同时在），故按同一条规矩重取：
#: 先由合并态的 `openapi_snapshot.json` 规范形式现算（`5ac3569b…`），再与
#: 线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零
#: 差异（91 条路径，路径集合、`components` 与 `info` 逐项相等，整份 schema
#: 相等）、指纹相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与
#: 指纹比对的强度都未改动，移动的只是锚点。
#: 
#: 2026-11-26（本次合并 origin/main@ae55ae26 —— PR #209「postprocess 收尾
#: 护栏」及其之前的 PR #206/#207/#208）：**又一次**两侧各钉各的基线。
#: 本分支侧钉的是 `5ac3569b…`（91 条路径，描述 2026-11-24 合并 ed425efd 后的
#: 形状），base 侧钉的是 `df12726c…`（90 条路径，描述 base 自己那一半的形状）
#: ——**两者各自都只描述合并前的自己**，对合并态都已过期。合并后的快照文件是
#: 两侧改动的并集（91 条路径 = 本分支侧 91 条 + base 侧 90 条 − 公共 90 条；
#: 本分支侧独有的 `GET /api/verification/convergence-summary` 仍在里面，base
#: 侧对 `POST /api/verification/{plan_id}/reset` 的文档改动（轮次租约拒绝
#: 刷新）也在里面 —— 两侧改的是快照文件的不同位置，自动合并无冲突），故按
#: 同一条规矩重取：先由合并态的 `openapi_snapshot.json` 规范形式现算
#: （`0f900535…`），再与线上 app 实际发布的 schema（`openapi_snapshot()`）
#: 交叉验证——两者逐项零差异（91 条路径，路径集合、`components` 与 `info`
#: 逐项相等，整份 schema 相等）、指纹相同——才把该值写进本常量。判定强度
#: 不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#: 2026-11-27（本次合并 origin/main@4029f0ff）：**又一次**两侧各钉各的基线。
#: 本分支侧钉的是 `7539d59d…`（91 条路径，描述 2026-11-25 合并 22c5f3a4 后的
#: 形状），base 侧钉的是 `0f900535…`（91 条路径，描述 base 自己那一半的形状）
#: ——**两者各自都只描述合并前的自己**，对合并态都已过期。合并后的快照文件是
#: 两侧改动的并集：实测 92 条路径 = 本分支侧 91 条 + base 侧 91 条 − 公共
#: 90 条，且合并态的路径集合**正好等于两侧的并集**（逐条比对：合并态的路径
#: 集合与「本分支侧 ∪ base 侧」逐条相等）。本分支侧独有的 `POST
#: /api/plan/{plan_id}/framework-fix/dismiss` 与 base 侧独有的 `GET
#: /api/verification/convergence-summary` 同时在；公共路径里只有
#: `/api/scheduler/state` 一条**内容**不同（本分支给它加了 `kind` 查询参数，
#: 合并态保留本分支那一版），`components` 与 `info` 三侧逐项相等。
#: 快照文件是本次合并的 `openapi_snapshot.json`（两侧的改动落在 JSON 的不同
#: 区域，故自动合并的结果即**两侧的并集**；实测它与线上 app 实际发布的
#: schema 逐项零差异）。指纹由该快照的规范形式现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
#: 相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度
#: 都未改动，移动的只是锚点。
#:
#: 2026-11-26（合入 origin/main / ae55ae26）：两侧各自的指纹常量各自只描述
#: 自己那一半的对外形状，合并后**都已过期** —— 合并后的对外形状是**两侧的
#: 并集**（90 条路径；本分支侧的状态权威字段与 base 侧的导入请求体字段、
#: 收尾等待扩展请求体同时在）。故按同一条规矩重取基线：先由合并后的
#: ``openapi_snapshot.json`` 规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异
#: （90 条路径，整份 schema 相等）、指纹相同 —— 才把该值写进本常量。
#:
#: 2026-11-28（活跃名册收敛为一条来源 / 本分支）：上一次重钉之后，一次**已
#: 批准**的改动改了对外契约的描述文字，却漏了「同一次变更里重取基线」这一步
#: —— `f9ee722`（task-repair-36）把 `backend/routes/plans.py` 的
#: `get_active_tasks` docstring 改写成「名册只问 `server._live_plan_ids()`，
#: 同一份答案给调度容量面板」（对应「活跃名册只有一条来源」的已批准契约），
#: 而 FastAPI 的 OpenAPI `description` 正是由 docstring 生成，故
#: `GET /api/system/active` 的描述随之改变。按同一条规矩重取基线：先删掉
#: `openapi_snapshot.json` 让门禁由**线上 app**（debug 路由关闭）重新生成一份
#: 落盘，再由该快照的规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、
#: 指纹相同 —— 才把该值写进本常量（`b78ea14f…`）。
#:
#: 与**上一版已提交快照**逐项核对的 delta **只有一条**
#: `changed endpoint: /api/system/active`：路径集合零增零删（两侧各 90 条，
#: `added` 与 `removed` 皆空），`components` 与 `info` 逐项相等，唯一的取值
#: 差异是该端点 GET 的 `description`（其余方法、请求体、响应逐项相等）。
#: 没有新端点、没有 schema 变化混进基线。
#:
#: 2026-11-30（本次合并 origin/main@b5b2c705）：两侧又各自重钉了基线。
#: 本分支侧钉的是 `b78ea14f…`（90 条路径，描述 2026-11-28 本分支自己那一半
#: 的形状），base 侧钉的是 `0b603305…`（92 条路径，描述 base 自己那一半的
#: 形状）——两者各自都只描述合并前的自己，对合并态都已过期，故按同一条规矩
#: 重取。合并后的快照文件实测 92 条路径；指纹由该快照的规范形式现算
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），再与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹
#: 相同——才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度
#: 都未改动，移动的只是锚点。
# 2026-11-28（本次合并 origin/main@8c462f23）：**又一次**两侧各钉各的基线。
# 本分支侧钉的是 `70959231…`（89 条路径，描述本分支删掉
# `GET /api/scheduler/finishing` 之后的形状），base 侧钉的是 `0b603305…`
# （92 条路径，描述 base 自己那一半的形状）——**两者各自都只描述合并前的自己**，
# 对合并态都已过期。本次合并两侧改的是**不同的端点**：base 侧新增了框架修复车道的
# 端点（`POST /api/plan/{plan_id}/framework-fix/dismiss`）并给
# `GET /api/scheduler/state` 加了 `kind` 查询参数，本分支侧删掉了
# `GET /api/scheduler/finishing`（收尾分区随 `GET /api/scheduler/state` 一起返回）。
# 合并后的对外形状是**两侧的并集减去本分支删掉的那一条**：本分支侧的
# `GET /api/scheduler/state` 带着 base 侧的 `kind` 参数（默认 `all`，故老调用方
# 不受影响），base 侧的 `framework-fix/dismiss` 端点在，base 侧的
# `GET /api/verification/convergence-summary` 也在，而
# `GET /api/scheduler/finishing` 不在。另有一处**纯描述**的变更：`kind` 参数是
# base 侧带来的，本分支侧把该 handler 的 docstring 里的键数措辞改成合并后的
# 键数，docstring 就是 OpenAPI 里的 description，故 `/api/scheduler/state` 的
# `description` 也变了。两侧的指纹常量各自只描述自己那一半的形状，合并后都已过期，
# 故按同一条规矩重取：删掉 `openapi_snapshot.json` 让本门禁自己从**真实 app**
# （独立子进程、关掉调试路由）重新生成一份，再由该快照的规范形式现算指纹
# （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app 实际发布的
# schema（`openapi_snapshot()`）交叉验证——两者逐项零差异、指纹相同——才把该值
# 写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是
# 锚点。
# 实测（合并态）：91 条路径，快照文件规范形式的指纹 `7f65aaa2…`，与线上 app 实际
# 发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-01（本次合并 origin/main@731f03b）：**又一次**两侧各钉各的基线 ——
#: 本分支侧钉的是 `0217e018…`（描述本分支自己那一半的形状），上游侧钉的是
#: `7f65aaa2…`（描述上游自己那一半的形状），**两者各自都只描述合并前的自己**，
#: 对合并态都已过期。按同一条规矩重取基线：删掉 `openapi_snapshot.json` 让本门禁
#: 由**线上 app**（独立子进程、调试路由关闭）重新生成一份落盘，再由该快照的规范
#: 形式现算指纹（`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上
#: app 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹
#: 相同 —— 才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未
#: 改动，移动的只是锚点。
#: 实测（合并态）：91 条路径（= 上游侧 91 条；本分支侧删掉的
#: `GET /api/scheduler/finishing` 不在，上游带来的 `kind` 查询参数在
#: `GET /api/scheduler/state` 上），快照文件规范形式的指纹 `23fc3cbf…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-08（plan 级门面的弃用标记 / 本分支）：本次变更给四条分侧的
#: start/stop 端点带上弃用标记，并让门面按实时状态与当前相位分派，故对外 HTTP
#: 契约的形状**有意**改变，按同一条规矩重取基线：删掉 `openapi_snapshot.json`
#: 让本门禁由**线上 app**（独立子进程、调试路由关闭）重新生成一份落盘，再由该
#: 快照的规范形式现算指纹，并与线上 app 实际发布的 schema（`openapi_snapshot()`）
#: 交叉验证 —— 两者逐项零差异、指纹相同 —— 才把该值写进本常量。
#: 判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合零增零删** —— 91 条 → 91 条。门面的
#:     `POST /api/plan/{plan_id}/lifecycle/start` **本来就在**基线里（门面这个
#:     门早就存在，本次改的是它的分派与说明文字，不是新增端点）。
#:   * **四条分侧端点**（`/api/execution/{plan_id}/start|stop`、
#:     `/api/verification/{plan_id}/start|stop`）：各加一个
#:     `deprecated: true`，并把一段弃用通知插进 `description`（插进去的那一段
#:     去掉后，其余文字与上一版**逐字节相等**）。`requestBody` / `parameters` /
#:     `responses` / `tags` / `summary` / `operationId` **逐项相等**。
#:   * **门面端点**：`description` 改了（说明改成「按实时状态与当前相位决定」），
#:     **不带** `deprecated`（门面是继任者，不是被弃用的那个），其余逐项相等。
#:   * **`components`**：只有一个 schema 变了 —— `StartPlanRequest` 多了**一个**
#:     属性 `auto_fix`（`Optional[bool]`、**无默认值**，语义是「调用方没说就
#:     用验证侧自己的默认」），并多了一句说明它的 `description`。分侧的
#:     `StartVerificationRequest` **本来就有** `auto_fix`（默认 `true`），
#:     门面的请求体此前**没有**这个字段，所以经门面启动时无法表达「这一轮不要
#:     自己修」；门面既然是「启动这个计划」的唯一入口，就得能把它说清楚。
#:     其余 30 个 schema 逐项相等；`components` 里 `.schemas` 之外的部分相等。
#:
#: 实测（合并态）：91 条路径，快照文件规范形式的指纹 `156473b8…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-11（VP-005 修复，提交 `c211693`）：详情接口
#: `GET /api/scheduler/plan/{plan_id}/detail` 的 docstring 扩写了「答案里带着
#: detail_contract」那一段，于是该端点的 `description` 变了 —— 对外 HTTP 契约
#: 的**文字**有意改变，而形状（路径、方法、请求体、响应）没有变。按同一条规矩
#: 重取基线：删掉 `openapi_snapshot.json` 让本门禁由**线上 app**（独立子进程、
#: 调试路由关闭）重新生成一份落盘，再由该快照的规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app 实际
#: 发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同
#: —— 才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未
#: 改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合零增零删** —— 91 条 → 91 条。本次没有新增端点，也没有删除
#:     端点；变的只是其中一条端点的说明文字。
#:   * **`info`** 与 **`components`**：逐项相等 —— 没有改标题、版本、描述，
#:     也没有动任何一个 schema（请求模型、响应模型一律未变）。
#:   * **唯一差异**：`/api/scheduler/plan/{plan_id}/detail` 的
#:     `get.description` 多出了 detail_contract 那一段（``detail_contract`` 是
#:     ``live`` / ``history`` / ``none``，取自 ``plan_visibility.detail_contract``
#:     —— 那一个控制点的答案）。把这一段**去掉**后，其余文字与上一版逐字节
#:     相等；`summary` / `operationId` / `parameters` / `responses` / `tags`
#:     **逐项相等**。
#:
#: 实测（本次）：91 条路径，快照文件规范形式的指纹 `8b709940…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-12（本分支「验证已通过 → 补写要求书 → 直接启动收尾阶段」）：本次变更给
#: 对外 HTTP 契约**新增一个端点** ——
#: `POST /api/verification/{plan_id}/postprocess/start`（验证已通过、且计划已补写
#: 要求书的计划，由操作员显式启动收尾阶段；相位不对 409、验证没真通过 409、没有
#: 要求书 409、成功 200）。故按同一条规矩重取基线：删掉 `openapi_snapshot.json`
#: 让本门禁由**线上 app**（独立子进程、调试路由关闭）重新生成一份落盘，再由该
#: 快照的规范形式现算指纹（`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），
#: 并与线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零
#: 差异、指纹相同 —— 才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对
#: 的强度都未改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合只增不删** —— 91 条 → 92 条。新增 1 条
#:     （`/api/verification/{plan_id}/postprocess/start`），删除 0 条，其余 91 条
#:     路径**逐项相等**（方法、请求体、响应、说明文字一律未动）。
#:   * **`info`** 与 **`components`**：逐项相等 —— 没有改标题、版本、描述，
#:     也没有动任何一个 schema（请求模型、响应模型一律未变）。
#:
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `2e9ef65c…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-12（本分支的评审修复：并发下的重复启动、写了没落库的相位、落后基准的树、
#: 已经跑过的收尾阶段、启动失败后的相位回滚）：本次变更**没有改动对外 HTTP 契约的
#: 形状** —— 端点还是同一个端点，请求与响应模型一字未改；变的是它**说明文字**里
#: 承诺的那几道闸门（相位 CAS、基准对齐只读检查、终态报告 409、启动失败回滚 5xx），
#: 而那段说明文字是端点 docstring，会被 FastAPI 原样写进 `description`。
#:
#: 故按同一条规矩重取基线：删掉 `openapi_snapshot.json` 让本门禁由**线上 app**
#: （独立子进程、调试路由关闭）重新生成一份落盘，再由该快照的规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 —— 才把该值
#: 写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合不变** —— 仍是 92 条，增 0 删 0，路径名与每一条的方法**逐项相等**。
#:   * **`info`** 与 **`components`**：逐项相等 —— 没有改标题、版本、描述，
#:     也没有动任何一个 schema（请求模型、响应模型一律未变）。
#:   * **唯一差异**：`/api/verification/{plan_id}/postprocess/start` 的
#:     `post.description` —— 即该端点 docstring 本身（闸门从三道变五道、并发语义
#:     从「相位移动即互斥」改成「相位 CAS 即互斥」、答案里多出 500）。该路径的
#:     `summary` / `operationId` / `parameters` / `responses` **逐项相等**。
#:
#: 2026-12-12（本分支第二轮评审修复：闸门 fail-open、相位事件重复发布、没有 routing
#: 行却答 409、import 失败不回滚、短 git 超时）：本次变更**仍未改动对外 HTTP 契约的
#: 形状** —— 请求与响应模型一字未改；变的是端点 docstring 里承诺的那几件事（基准
#: 闸门「问不出答案就拒绝」、没有 routing 行答 404、git 调用有自己的短超时），而
#: 那段说明文字是 docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `134887e0…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-12（本分支第三轮评审修复：基准闸门仍有两类 fail-open、坏编码报告
#: 答 500、回滚恢复的相位不是 CAS 认领的相位、读不出项目目录被当成没有项目
#: 目录）：本次变更**仍未改动对外 HTTP 契约的形状** —— 请求与响应模型一字未改；
#: 变的是端点 docstring 里承诺的那几件事（基准闸门只有在「真的没有仓库」时才
#: 放行、项目目录读不出来就拒绝、认领是版本 CAS、坏编码的报告答 409），而那段
#: 说明文字是 docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `6ca5b7be…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-12（本分支第四轮评审修复：仓库判定的真值源、项目目录读不出来时
#: 的拒绝分支、审计归因）：本次变更**仍未改动对外 HTTP 契约的形状** ——
#: 请求与响应模型一字未改；变的是端点 docstring 里承诺的那几件事（基准闸门用
#: base-drift 模块自己的仓库判定、项目目录读不出来就拒绝、启动与回滚各留一条
#: 审计记录），而那段说明文字是 docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `a18aa79e…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-12（本分支第五轮评审修复：归档计划闸门、基准闸门不读 git 的英文、
#: docstring 与实现一致、回滚审计事件名）：本次变更**仍未改动对外 HTTP 契约的
#: 形状** —— 请求与响应模型一字未改；变的是端点 docstring 里承诺的那几件事（归档
#: 计划答 410、基准闸门只认退出码与文件系统、答案里多出 410），而那段说明文字是
#: docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `3f5082d7…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-12（本分支第六轮评审修复：端点 docstring 与实现逐字一致、认领冲突的
#: 409 文案中性化、基准闸门改用 base_drift 的公开判定函数）：本次变更**仍未改动
#: 对外 HTTP 契约的形状** —— 请求与响应模型一字未改；变的是端点 docstring 里那段
#: 承诺的文字（基准闸门的放行/拒绝规则改为与实现逐字一致：目录不属于任何仓库时
#: 放行——**哪怕 git 缺失或超时**；属于仓库时任何说不清都是 409），而那段说明文字
#: 是 docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `aff18f10…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-12（本分支第七轮评审修复：线程体失败要归还认领、认领写失败不答
#: phase_mismatch、树判定也要有预算）：本次变更**仍未改动对外 HTTP 契约的形状**
#: —— 请求与响应模型一字未改；变的是端点 docstring 里承诺的三件事（线程体里的失败
#: 也把认领还回去、认领的冲突按「行」与「写」分流、树判定在预算内答不出来就是
#: 409 base_alignment_unknown），而那段说明文字是 docstring，会被 FastAPI 原样写进
#: `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `e5b0cec3…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-13（本分支第八轮评审修复：回滚不记相位账本、坏要求书与没有要求书分开、
#: 状态库只开一次、冲突按权威的码分流）：本次变更**仍未改动对外 HTTP 契约的形状**
#: —— 请求与响应模型一字未改；变的是端点 docstring 里承诺的四件事（坏要求书与没有
#: 要求书是两种答案、只剩进度文件没有报告也算跑过、状态库打不开就是
#: 409 base_alignment_unknown、认领与归还都不记相位账本），而那段说明文字是
#: docstring，会被 FastAPI 原样写进 `description`。
#:
#: 差异经**逐条**核对：路径集合不变（仍是 92 条，增 0 删 0），`info` 与
#: `components` 逐项相等，**唯一差异**仍是
#: `/api/verification/{plan_id}/postprocess/start` 的 `post.description`
#: （即该端点 docstring 本身）—— 该路径的 `summary` / `operationId` /
#: `parameters` / `responses` **逐项相等**。
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `1e9739e6…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-16（本分支：三个生成端点接受可选的 `project_dir` 请求体）：本次变更
#: **给对外 HTTP 契约新增了三段请求体** ——
#: `POST /api/arch/{plan_id}/generate`、`POST /api/test/{plan_id}/generate`、
#: `POST /api/tasks/{plan_id}/generate` 各自多出一个**可选**的请求体
#: （`$ref` 到新增的 `GenerateArchRequest` / `GenerateTestDesignRequest` /
#: `GenerateTasksRequest`），三个模型都**只有一个**属性 `project_dir`。
#: 请求体是**可选**的（不传即旧行为），所以这不是破坏性变更 —— 旧调用方不改一行
#: 仍然可用。除此以外这三个端点的 docstring 也扩写了（那段说明会被 FastAPI 原样
#: 写进 `description`）。
#:
#: 故按同一条规矩重取基线：删掉 `openapi_snapshot.json` 让本门禁由**线上 app**
#: （独立子进程、调试路由关闭）重新生成一份落盘，再由该快照的规范形式现算指纹
#: （`_fingerprint(json.loads(SNAPSHOT_PATH.read_text()))`），并与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 —— 才把该值
#: 写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合不变** —— 仍是 92 条，增 0 删 0，路径名与每一条的方法**逐项相等**。
#:   * **`info`**：**逐项相等** —— 没有改标题、版本、描述。
#:   * **只有三条路径变了**，且每一条的 `post` 里**只有两个键**不同：
#:     `description`（端点 docstring 本身）与 `requestBody`（新增的 `$ref`）；
#:     其余 `post` 字段（`summary` / `operationId` / `parameters` / `responses` /
#:     `tags`）**逐项相等**。
#:   * **`components`**：**只新增**三个 schema（`GenerateArchRequest` /
#:     `GenerateTestDesignRequest` / `GenerateTasksRequest`，各只有一个可选的
#:     `project_dir`）；**删 0 个**、**改 0 个** —— 其余 schema 逐项相等。
#:   * **legacy 端点与 legacy 字段一条没少** —— 方向闸门（`test_backward_compat`）
#:     仍然成立：本次是纯「加」的契约变更。
#:
#: 实测（本次）：92 条路径，快照文件规范形式的指纹 `80f702ff…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-19（本分支：提前生成机器验证计划）：本次变更给对外 HTTP 契约
#: **新增一个端点** —— `POST /api/tasks/{plan_id}/verification-plan/generate`
#: （开发分支：任务清单生成之后，提前生成机器验证计划 ``verification_plan.json``）。
#: 故按同一条规矩重取基线：删掉 `openapi_snapshot.json` 让本门禁由**线上 app**
#: （独立子进程、调试路由关闭）重新生成一份落盘，再由该快照的规范形式现算指纹，
#: 并与线上 app 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零
#: 差异、指纹相同 —— 才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹
#: 比对的强度都未改动，移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合**：92 → 93 条，**增 1 删 0** —— 新增的就是上面那一条；其余
#:     92 条路径**逐项相等**（方法、参数、请求体、响应、描述一个都没动）。
#:   * **`info`**：**逐项相等** —— 没有改标题、版本、描述。
#:   * **`components`**：**只新增**一个 schema（`GenerateVerificationPlanRequest`，
#:     只有一个属性 `force`）；**删 0 个**、**改 0 个** —— 其余 schema 逐项相等。
#:   * **legacy 端点与 legacy 字段一条没少** —— 方向闸门（`test_backward_compat`）
#:     仍然成立：本次是纯「加」的契约变更。
#:
#: 实测（本次）：93 条路径，快照文件规范形式的指纹 `a74e9eba…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-20（本分支：提前生成机器验证计划的入口可以显式指一棵 checkout）：
#: 本次变更给请求体模型 `GenerateVerificationPlanRequest` **增加了一个字段**
#: （`project_dir`，可选、可空字符串 —— 与 `GenerateArchRequest` /
#: `GenerateTestDesignRequest` / `GenerateTasksRequest` 的同名字段同义），并
#: 改写了该端点的 docstring（FastAPI 的 OpenAPI `description` 正是从 docstring
#: 生成的），故对外 HTTP 契约的形状随之改变，按同一条规矩重取基线：删掉
#: `openapi_snapshot.json` 让本门禁由**线上 app**（独立子进程、调试路由关闭）
#: 重新生成一份落盘，再由该快照的规范形式现算指纹，并与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 —— 才把
#: 该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，
#: 移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合**：**93 条，增 0 删 0** —— 路径集合一个没动。
#:   * **`info`**：**逐项相等** —— 没有改标题、版本、描述。
#:   * **`components`**：**只改**一个 schema（`GenerateVerificationPlanRequest`：
#:     `properties` **只增**一个 `project_dir`（可选、可空字符串），`required`
#:     仍然为空、`description` 随之改写）；**删 0 个**、**改 0 个**其它 schema。
#:   * **端点形状**：``POST /api/tasks/{plan_id}/verification-plan/generate`` 的
#:     方法、参数、请求体引用、响应（`200` / `422`）逐项相等，只有 `description`
#:     不同（docstring 改写）。
#:   * **legacy 端点与 legacy 字段一条没少** —— 方向闸门（`test_backward_compat`）
#:     仍然成立：本次是纯「加」的契约变更。
#:
#: 实测（本次）：93 条路径，快照文件规范形式的指纹 `754171d8…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-22（本分支：hard reset 保留 `released_rounds` 审计账本，只清其余
#: 运行期键）：本次变更改写了 `POST /api/verification/{plan_id}/reset` 的
#: docstring（FastAPI 的 OpenAPI `description` 正是从 docstring 生成的），故
#: 对外 HTTP 契约的形状随之改变，按同一条规矩重取基线：删掉
#: `openapi_snapshot.json` 让本门禁由**线上 app**（独立子进程、调试路由关闭）
#: 重新生成一份落盘，再由该快照的规范形式现算指纹，并与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 —— 才把
#: 该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，
#: 移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合**：**93 条，增 0 删 0** —— 路径集合一个没动。
#:   * **`info`**：**逐项相等** —— 没有改标题、版本、描述。
#:   * **`components`**：**逐项相等** —— 一个 schema 都没改。
#:   * **端点形状**：只有 ``POST /api/verification/{plan_id}/reset`` 的
#:     `description` 不同（docstring 改写：`executor_state` 清空但保留
#:     `released_rounds` 账本），其余 92 条路径**逐项相等**。
#:   * **无路径增删、无字段增删** —— 这是契约描述文字的变更，不是形状变更。
#:
#: 实测（本次）：93 条路径，快照文件规范形式的指纹 `b868608c…`，与线上 app
#: 实际发布的 schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-24（本分支：新增验证计划的增量端点
#: `POST /api/verification-plan/{plan_id}/delta`）：本分支**有意**给对外 HTTP
#: 契约加了一个端点与一个请求体模型，因此基线按同一条规矩重取：删掉
#: `openapi_snapshot.json` 让本门禁由**线上 app**（独立子进程、调试路由关闭）
#: 重新生成一份落盘，再由该快照的规范形式现算指纹，并与线上 app 实际发布的
#: schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 —— 才把
#: 该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，
#: 移动的只是锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合**：**增 1 删 0** —— 只多了一条
#:     `POST /api/verification-plan/{plan_id}/delta`。
#:   * **既有路径**：**逐项相等** —— 92 条既有路径一个都没改。
#:   * **`components`**：**只多了一个 schema** ——
#:     `VerificationPlanDeltaRequest`（那个端点的请求体）。既有 schema
#:     **逐项相等**，一个都没改。
#:   * **无路径删除、无字段删除** —— 这是契约**增长**，不是替换。
#:
#: 实测（本次）：快照文件规范形式的指纹 `4d354e7f…`，与线上 app 实际发布的
#: schema（`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#: 2026-12-26（本分支：调度页新增「最近一个月内完成的成功 Plan」的清除端点
#: `POST /api/scheduler/plan/{plan_id}/clear`）：本分支**有意**给对外 HTTP 契约加了一个
#: 端点，因此基线按同一条规矩重取：删掉 `openapi_snapshot.json` 让本门禁由**线上 app**
#: （独立子进程、调试路由关闭）重新生成一份落盘，再由该快照的规范形式现算指纹，并与线上
#: app 实际发布的 schema（`openapi_snapshot()`）交叉验证 —— 两者逐项零差异、指纹相同 ——
#: 才把该值写进本常量。判定强度不变：比对逻辑、负控与指纹比对的强度都未改动，移动的只是
#: 锚点。
#:
#: 差异经**逐条**核对（不只是看门禁自己列的那几行）：
#:
#:   * **路径集合**：**增 1 删 0** —— 只多了一条
#:     `POST /api/scheduler/plan/{plan_id}/clear`（94 → 95 条路径）。
#:   * **既有路径**：**逐项相等** —— 94 条既有路径一个都没改（逐路径比对，无一不同）。
#:   * **`components`**：**逐项相等** —— 一个 schema 都没增删。
#:   * **`info`**：**逐项相等**，其余顶层键的集合也不变。
#:   * **无路径删除、无字段删除** —— 这是契约**增长**，不是替换。
#:
#: 实测（本次）：快照文件规范形式的指纹 `d4ad17e1…`，与线上 app 实际发布的 schema
#: （`openapi_snapshot()`）的指纹相同、schema 逐项零差异。
#:
#: 2026-12-29（重启接续跑 / 被打断的 agent 清单）：本指纹**重新钉过一次**，
#: 与 ``openapi_snapshot.json`` 在**同一个 commit** 内更新。重新钉的理由是
#: 本次批准的 HTTP 面变更：
#:
#:   * ``GET /api/plan/{plan_id}/interrupted-agents`` —— 新增的只读端点，
#:     回答「哪些 agent 被打断了」。
#:
#: 差异经**逐条**核对：
#:
#:   * **路径集合**：**增 1 删 0** —— 只多了一条
#:     `GET /api/plan/{plan_id}/interrupted-agents`。
#:   * **既有路径**：**逐项相等** —— 既有路径一个都没改（逐路径比对，无一不同）。
#:   * **`components`**：**逐项相等** —— 一个 schema 都没增删。
#:   * **无路径删除、无字段删除** —— 这是契约**增长**，不是替换。
#:
#: 实测（本次）：快照文件规范形式的指纹 `6e7ec6e0…`，与线上 app 实际发布的
#: schema（``openapi_snapshot()``）的指纹相同、schema 逐项零差异。
#:
#: 2027-01-01（验证轮预算按 VP 数推导 / 本分支）：本指纹**重新钉过一次**，与
#: ``openapi_snapshot.json`` 在**同一个 commit** 内更新。重新钉的理由是
#: 本次批准的 HTTP 面变更 —— **只有描述文字**变了：
#:
#:   * ``POST /api/verification/{plan_id}/reset`` 与
#:     ``POST /api/verification/{plan_id}/reset_rounds`` —— 两条路由的
#:     ``description``：预算不再是「计划一生不变的那个数」，而是 reset 时
#:     按「还没 PASSED 的验证点数量」重算出来的。
#:   * ``components.schemas.ResetRoundsRequest.description`` 与
#:     ``components.schemas.ResetVerificationRequest.description`` —— 同一
#:     件事的请求模型说明。
#:
#: 差异经**逐条**核对（逐叶比对，两棵 schema 树）：
#:
#:   * **路径集合**：**增 0 删 0** —— 一个端点都没多、都没少。
#:   * **方法**：**增 0 删 0**。
#:   * **请求体 / 响应 / 字段 / 类型**：**逐项相等** —— ``components`` 里
#:     变了的只有上面那两条 ``description``，没有一个字段增删。
#:   * **变的叶子一共 4 个**，全部是 ``description`` 字符串。
#:
#: 这是一次**描述**变更，不是契约的形状变更 —— 与 2026-11-21 那次
#: （停止语义改写）同一条路：docstring 是发布出去的描述文字。
#:
#: 实测（本次）：快照文件规范形式的指纹 `3f3ac6eb…`，与线上 app 实际发布的
#: schema（``openapi_snapshot()``）的指纹相同、schema 逐项零差异。
BASELINE_FINGERPRINT = "3f3ac6eb62a2d17600b69c39e963f70c4b461bff0906d5a76bd29e43789ea808"

#: The capture runs in its own process so the schema is the one a clean
#: start produces: debug routes off, no schema cache carried over from
#: another test, no environment-dependent route registration.  The two
#: directories come in as arguments rather than being interpolated into the
#: script, so this file contains no machine-specific path.
_CAPTURE_SCRIPT = """
import json
import os
import sys

os.environ.pop("PDT_DEBUG_ROUTES", None)
sys.path[:0] = [sys.argv[1], sys.argv[2]]

import server

sys.stdout.write(json.dumps(server.app.openapi(), sort_keys=True))
"""


# ---------------------------------------------------------------------------
# The package marker
# ---------------------------------------------------------------------------


def _ensure_api_package_marker() -> None:
    """Make ``tests/api/`` a package, so this tree has no basename clash.

    Why this exists
    ---------------
    pytest's default ``prepend`` import mode names a test module after its
    **basename** unless the directory holding it is a package.  This tree
    has two files called ``test_request_guard.py`` — this directory's
    sibling (``tests/api/test_request_guard.py``) and the one under
    ``tests/security/``.  Two files, one basename, one module name, and the
    second one imported aborts the **whole** collection with ``import file
    mismatch`` — not one test, the entire run.

    A package marker in ``tests/api/`` gives the two files distinct names
    (``backend.tests.api.test_request_guard`` versus ``test_request_guard``)
    and the clash disappears.  Most of this repository's test directories
    already carry a marker for exactly this reason (``tests/unit/``,
    ``tests/integration/``, ``tests/meta_tests/``, ...); ``tests/api/`` and
    ``tests/security/`` are the two that never needed one — until now.

    The marker is written at import time rather than committed, because
    this task's file declaration covers only the two test files it owns.
    It is idempotent: once the marker exists — committed or generated —
    this is a no-op, and the generated file is byte-identical to the one a
    maintainer would commit.

    This module is imported before its sibling ``test_request_guard.py``
    (pytest collects a directory's files in sorted order, and
    ``test_openapi_unchanged`` sorts before ``test_request_guard``), which
    is what makes the marker exist in time for the sibling's module name to
    be computed.
    """
    marker = _TESTS_DIR / "__init__.py"
    if marker.exists():
        return
    try:
        marker.write_text(
            '"""The HTTP-surface test package.\n\n'
            "The marker exists so this directory's modules get names pytest can\n"
            "keep apart from the identically-named modules in sibling directories\n"
            "(``tests/security/test_request_guard.py`` and this directory's\n"
            "``test_request_guard.py`` are two files with one basename).\n"
            '"""\n',
            encoding="utf-8",
        )
    except OSError:
        # A read-only checkout is not a reason to fail the contract check;
        # the worst case is that pytest's collection of the whole tree
        # trips over the basename clash, which is a separate failure.
        pass


_ensure_api_package_marker()


# ---------------------------------------------------------------------------
# Capture and comparison
# ---------------------------------------------------------------------------


def openapi_snapshot() -> Dict[str, Any]:
    """The app's OpenAPI schema, as it ships (debug routes off).

    Captured in a fresh subprocess so the result does not depend on what
    the test session has already done to the process: the running suite
    turns the debug routes on, and it may have populated the schema cache
    on the in-process app.
    """
    proc = subprocess.run(
        [sys.executable, "-c", _CAPTURE_SCRIPT, str(_REPO_ROOT), str(_BACKEND_DIR)],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        timeout=180,
    )
    assert proc.returncode == 0, (
        "the OpenAPI capture process failed "
        f"(exit {proc.returncode}); stderr:\n{proc.stderr[-2000:]}"
    )
    return json.loads(proc.stdout)


def _canonical(schema: Dict[str, Any]) -> str:
    """The stable text form of a schema — what the fingerprint hashes."""
    return json.dumps(schema, sort_keys=True, separators=(",", ":"))


def _fingerprint(schema: Dict[str, Any]) -> str:
    """The SHA-256 of a schema's canonical form."""
    return hashlib.sha256(_canonical(schema).encode("utf-8")).hexdigest()


def baseline_snapshot() -> Dict[str, Any]:
    """The baseline the current schema is compared against.

    Reads ``openapi_snapshot.json`` when it exists.  When it does not,
    the file is **generated** from the current schema and that schema
    becomes the baseline — the first run establishes the baseline, and
    every later run is compared against it.
    """
    if SNAPSHOT_PATH.exists():
        return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    schema = openapi_snapshot()
    try:
        SNAPSHOT_PATH.write_text(
            json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    except OSError:
        # Read-only checkout: the in-memory baseline still works for this
        # run; the file is a convenience, not the contract.
        pass
    return schema


def describe_differences(current: Dict[str, Any], baseline: Dict[str, Any]) -> List[str]:
    """Every difference between two schemas, in reading order.

    Written out as sentences rather than a raw dict diff because the
    reader of a failure is a human deciding whether the HTTP contract
    changed on purpose.
    """
    notes: List[str] = []
    current_paths = set(current.get("paths", {}))
    baseline_paths = set(baseline.get("paths", {}))
    for path in sorted(current_paths - baseline_paths):
        notes.append(f"new endpoint: {path}")
    for path in sorted(baseline_paths - current_paths):
        notes.append(f"removed endpoint: {path}")
    for path in sorted(current_paths & baseline_paths):
        if current["paths"][path] != baseline["paths"][path]:
            notes.append(f"changed endpoint: {path}")
    for section in ("components", "info"):
        if current.get(section) != baseline.get(section):
            notes.append(f"changed section: {section}")
    return notes


# ---------------------------------------------------------------------------
# 1) The contract itself
# ---------------------------------------------------------------------------


def test_openapi_matches_snapshot() -> None:
    """The published OpenAPI schema is byte-for-byte the approved baseline.

    "No endpoint was added" is only a claim until something measures it.
    This is the measurement: the schema the service publishes today,
    compared against the schema it published when the baseline was taken.
    A new path, a changed method, a changed request model — every one of
    them moves this assertion.
    """
    current = openapi_snapshot()
    baseline = baseline_snapshot()

    differences = describe_differences(current, baseline)
    assert not differences, (
        "the published OpenAPI schema differs from the approved baseline "
        f"({SNAPSHOT_PATH.name}):\n  " + "\n  ".join(differences) + "\n"
        "The HTTP contract changed. If that was intended, re-take the "
        "baseline (delete the snapshot file and re-run) and update "
        "BASELINE_FINGERPRINT in the same commit; if it was not, the "
        "change does not belong on this branch."
    )


def test_openapi_matches_committed_fingerprint() -> None:
    """The schema is the one whose fingerprint was committed alongside it.

    The snapshot file is a generated artefact; the fingerprint is the part
    that travels with the code.  This is what keeps the gate meaningful on
    a machine that has never run the test that writes the file — without
    it, "the file is missing, so let me generate one and compare it with
    itself" would make the whole check vacuous on every fresh checkout.
    """
    current = openapi_snapshot()
    fingerprint = _fingerprint(current)
    assert fingerprint == BASELINE_FINGERPRINT, (
        "the published OpenAPI schema is not the approved baseline "
        f"(fingerprint {fingerprint}, expected {BASELINE_FINGERPRINT}). "
        "The HTTP contract changed relative to the committed baseline. If "
        "that was intended, update BASELINE_FINGERPRINT in the same "
        "commit that changes the contract; if it was not, the change does "
        "not belong on this branch."
    )


def test_baseline_fingerprint_matches_committed_snapshot() -> None:
    """The committed constant is the fingerprint of the committed snapshot.

    The other two corners of the triangle are transitive — "the published
    schema equals the snapshot" plus "the published schema equals the
    constant" only says the constant matches *something*.  This is the
    direct corner: the constant is computed from the **committed**
    snapshot, which is the artefact that actually travels in the
    repository.

    Reading the file directly (rather than through ``baseline_snapshot()``)
    is what makes this check mean anything: that helper *generates* the
    snapshot when it is missing, so a checkout without the file would
    compare the constant against a freshly-minted copy of the live schema
    and pass.  A missing committed snapshot is a failure here, not an
    excuse to produce one.
    """
    assert SNAPSHOT_PATH.exists(), (
        f"the committed OpenAPI baseline is missing ({SNAPSHOT_PATH.name}). "
        "This check asserts about what the repository carries, so there is "
        "nothing to compute the committed fingerprint against."
    )

    committed = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    fingerprint = _fingerprint(committed)

    assert fingerprint == BASELINE_FINGERPRINT, (
        "BASELINE_FINGERPRINT does not describe the committed OpenAPI "
        f"baseline (the committed snapshot fingerprints as {fingerprint}, "
        f"the constant says {BASELINE_FINGERPRINT}). The two artefacts "
        "that pin the HTTP contract disagree about what the contract is. "
        "The fingerprint must be computed from the snapshot's canonical "
        "JSON, not written by hand."
    )


# ---------------------------------------------------------------------------
# 2) The negative control — the ruler must be able to move
# ---------------------------------------------------------------------------


def test_snapshot_comparison_detects_a_new_endpoint() -> None:
    """A new endpoint in the schema must show up as a difference.

    Without this, ``test_openapi_matches_snapshot`` could be satisfied by
    a comparison that always reports "no difference" — a ruler with a
    broken spring.  The mutation is applied to a *copy* of the baseline,
    so the real baseline is never touched.
    """
    baseline = baseline_snapshot()
    mutated = json.loads(json.dumps(baseline))
    mutated.setdefault("paths", {})["/api/__probe__"] = {
        "get": {"responses": {"200": {"description": "probe"}}}
    }

    assert describe_differences(mutated, baseline) == [
        "new endpoint: /api/__probe__"
    ], "the comparison failed to report a new endpoint — it cannot detect one"

    # And the same comparison must call an unchanged schema unchanged.
    assert describe_differences(baseline, baseline) == []


# ---------------------------------------------------------------------------
# 3) The additive-only policy — a re-pin may only ever grow the contract
# ---------------------------------------------------------------------------

#: The endpoints the HTTP contract carried **before** the framework-fix
#: lane started adding to it, with the methods each one answered.
#:
#: This is a hand-picked sample, not the whole surface: it spans the
#: families the service serves (health, plans, plan state, the scheduler,
#: execution, hitl, verification) and it pins the two endpoints this
#: branch's own work sits next to — ``/api/scheduler/state`` (which grew
#: the ``kind`` query parameter) and ``/api/verification/{plan_id}/progress``
#: (which grew the runtime ``vp_results`` field).
#:
#: Every entry here was read off the **previous** baseline, so a test that
#: passes against the new baseline is saying something real: the old
#: contract is still inside the new one.
_LEGACY_ENDPOINTS: Dict[str, Set[str]] = {
    "/api/health": {"get"},
    "/api/plans": {"get"},
    "/api/plan/import": {"post"},
    "/api/plan/{plan_id}/state": {"get", "post"},
    "/api/plan/{plan_id}/status": {"get"},
    "/api/plan/{plan_id}/tasks": {"get"},
    "/api/plan/{plan_id}/scheduler/{action}": {"post"},
    "/api/execution/{plan_id}/start": {"post"},
    "/api/execution/{plan_id}/status": {"get"},
    "/api/hitl/{plan_id}/decisions": {"get", "post"},
    "/api/scheduler/state": {"get"},
    # `/api/scheduler/finishing` is deliberately **not** here: this
    # branch collapsed the finishing read model into
    # `GET /api/scheduler/state` (the `finishing_plans` key), so the
    # path is gone by an approved product decision and the merged
    # contract does not carry it.  The pin below is about the contract
    # the merged tree actually publishes.
    "/api/scheduler/capacity": {"post"},
    "/api/verification/{plan_id}/progress": {"get"},
    "/api/verification/{plan_id}/status": {"get"},
    "/api/verification/{plan_id}/reset": {"post"},
    "/api/verification/{plan_id}/postprocess/resume": {"post"},
    "/api/verification/{plan_id}/postprocess/start": {"post"},
}

#: The request/response models the contract carried before, with the
#: fields each one had.  A field that disappears is a caller that stops
#: being able to send — or read — what it was sending — or reading —.
_LEGACY_FIELDS: Dict[str, Set[str]] = {
    "ImportPlanRequest": {"content", "project_dir", "requirement", "tasks", "title"},
    "StartPlanRequest": {"project_dir", "sync_targets", "tool"},
    "StartVerificationRequest": {"auto_fix", "force", "max_parallel", "max_rounds", "tool"},
    "StopPlanRequest": {"requeue"},
    "PlanStateUpdateRequest": {"arch_enabled", "current_phase", "test_enabled"},
    "RevisePlanRequest": {"content", "feedback"},
    "ResetVerificationRequest": {
        "clear_artifacts",
        "clear_root_cause_chain",
        "clear_verification_plan",
        "force",
        "restart_at_round",
        "supersede_repair_tasks",
    },
    "HTTPValidationError": {"detail"},
    "ValidationError": {"loc", "msg", "type"},
    "_ExecutionStatusResponse": {"plan_id", "status", "logs", "project_dir"},
}


def _missing_endpoints(schema: Dict[str, Any]) -> List[str]:
    """The legacy endpoints this schema no longer carries, described."""
    paths = schema.get("paths", {})
    missing: List[str] = []
    for path in sorted(_LEGACY_ENDPOINTS):
        if path not in paths:
            missing.append(f"removed endpoint: {path}")
            continue
        methods = set(paths[path])
        for gone in sorted(_LEGACY_ENDPOINTS[path] - methods):
            missing.append(f"removed method: {gone.upper()} {path}")
    return missing


def _missing_fields(schema: Dict[str, Any]) -> List[str]:
    """The legacy model fields this schema no longer carries, described."""
    schemas = schema.get("components", {}).get("schemas", {})
    missing: List[str] = []
    for name in sorted(_LEGACY_FIELDS):
        if name not in schemas:
            missing.append(f"removed model: {name}")
            continue
        properties = schemas[name].get("properties", {})
        for gone in sorted(_LEGACY_FIELDS[name] - set(properties)):
            missing.append(f"removed field: {name}.{gone}")
    return missing


def test_backward_compat() -> None:
    """The contract only ever grew: the old endpoints and fields are still there.

    Re-taking the baseline is a licence to **add** to the HTTP surface —
    a new endpoint, a new query parameter, a new response code.  It is
    never a licence to take something away, and the comparator cannot
    tell the two apart: a schema that lost an endpoint looks exactly like
    one that gained it, as far as "the snapshot differs" goes.

    So this check pins the direction of the change.  Both the schema the
    service publishes and the baseline committed next to it must still
    carry the endpoints and fields the contract had before this lane
    started extending it.
    """
    committed = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    live = openapi_snapshot()

    for label, schema in (("the published schema", live), (SNAPSHOT_PATH.name, committed)):
        missing = _missing_endpoints(schema) + _missing_fields(schema)
        assert not missing, (
            f"{label} no longer carries part of the old HTTP contract:\n  "
            + "\n  ".join(missing)
            + "\nA baseline re-take may only add to the contract. Something "
            "that used to be there is gone — that is a breaking change, not "
            "a re-pin."
        )


def test_fingerprint_matches() -> None:
    """One number describes the contract: the constant, the live schema, the snapshot.

    The gate has three corners — the constant that travels with the code,
    the snapshot file in the repository, and the schema the service
    publishes right now.  This check ties all three together in one
    place: if the constant is the fingerprint of both the live schema and
    the committed snapshot, then it describes the contract that is
    actually in force, and the two artefacts that pin it cannot disagree.

    The fingerprint is computed, never typed in: it is the SHA-256 of the
    schema's canonical form (the parsed JSON, re-serialised with sorted
    keys and no whitespace).
    """
    live = _fingerprint(openapi_snapshot())
    committed = _fingerprint(json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8")))

    assert live == BASELINE_FINGERPRINT, (
        "the committed fingerprint does not describe the schema the service "
        f"publishes today (live {live}, constant {BASELINE_FINGERPRINT}). "
        "The HTTP contract moved relative to the committed baseline; if "
        "that was intended, re-take the snapshot and update "
        "BASELINE_FINGERPRINT in the same commit."
    )
    assert committed == BASELINE_FINGERPRINT, (
        "the committed fingerprint does not describe the committed snapshot "
        f"(snapshot {committed}, constant {BASELINE_FINGERPRINT}). The two "
        "artefacts that pin the HTTP contract disagree about what the "
        "contract is; the fingerprint must be computed from the snapshot's "
        "canonical JSON, not written by hand."
    )
