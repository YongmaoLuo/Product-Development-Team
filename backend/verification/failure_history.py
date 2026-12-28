"""跨轮失败历史 —— 修复 prompt 的"上次方案无效"反馈来源。

2026-09-14：执行任务失败后，把上一次失败的原因放回 prompt 再重试，这条
链路原本是不通的。

确实是断的。原有机制（``orchestrator._failure_history`` →
``previous_failure_feedback`` → ``repair_generator`` 的
"⚠️ 上次修复尝试未生效" 区块）只活在 **orchestrator 实例的内存**里，
而自动循环的修复→执行→再验证这条链每轮都会
``VerificationOrchestrator(...)`` 新建实例（``server.py`` 的
``_on_repair_complete`` 回调），所以那份内存历史每次都是空的 ——
那段"不要重复老方案"的提示在生产路径上从未真正出现。

本模块把这份历史落到磁盘，让谁新建 orchestrator 都能读回来:

  ``plans/{plan_id}/verification_failure_history.json``::

      {
        "version": 1,
        "plan_id": "...",
        "vp_history": {
          "VP-023": [
            {"round": 2, "actual_result": "...", "evidence": "...",
             "failure_class": "deliverable_defect",
             "failure_class_source": "defaulted"},
            {"round": 3, "actual_result": "...", "evidence": "...",
             "repair_task_id": "repair-r3-01",
             "repair_test_command": "pytest tests/ -v",
             "repair_status": "failed",
             "repair_failure_reason": "..."}
          ]
        }
      }

除了逐轮回写，``seed_from_verdicts`` 可以从 state.db 的
``plan_verification.verdicts``（跨轮累积的追加列表）为**既有计划**
一次性播种，这样长跑中的计划不用等一轮才有反馈。种子条目的
``round`` 为 ``None``、改带 ``label``（"既往失败 #3"）—— verdicts
没有轮次字段，用序号表达才诚实。

写入是"合并 + 幂等"的: 同一 ``(vp_id, round)`` 只保留一条；已通过的
VP 的历史在 ``prune`` 时丢弃，避免 prompt 被陈旧失败污染。

失败"性质"也在历史里
======================

历史原本只记录"又失败了"，不记录"怎么失败的"。分诊要的恰恰是后者：
同一个 VP 连着三轮失败，可能是第三轮才第一次变成 ``criterion_defect``
（判据本身有问题，repair 再修也没用），也可能一直是
``deliverable_defect``（产物确实错了，repair 值得再试）。这两种情况在
旧记录里长得一模一样，分诊因此读不出性质漂移。

所以每条记录带上 ``failure_class`` 与 ``failure_class_source`` 两个键，
取值来自 ``verification.failure_triage`` 的四类词汇表
（``infra`` / ``deliverable_defect`` / ``criterion_defect`` /
``out_of_scope``）。缺字段的历史文件读回来不崩，按
``deliverable_defect`` 解读 —— 那是计数的那一档，保守。

attempt 级错误字段
==================

分类（``failure_class``）回答的是"这次失败算谁的"；attempt 级字段回答
的是"这次尝试撞上了什么"。两者正交：同一次失败可以既是
``deliverable_defect``（产物坏了），撞上的又是一次 HTTP 500
（``failure_error_class = "api_error"``）。

每条记录因此多带三个键：``failure_error_class``（受控词汇表
:data:`KNOWN_FAILURE_ERROR_CLASSES`）、``failure_error_excerpt``（错误
原文，**先脱敏再截断**）、``failure_error_source``（采集来源，标明它
来自执行器的实际观测）。旧记录没有这三个键，读回来照旧，不推定、不改写。

只有 ``transport`` 参与规则判定（见 :func:`rule_failure_class`）：请求
根本没送到服务面前，那就不是关于产品的判决 —— 和"分派在飞行中被取消"
一样，是 ``infra``。规则**只读** ``failure_error_class``，绝不拿
excerpt 的散文去做匹配：散文是上游写的，上游改一次措辞规则就翻一次。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from verification.failure_triage import (
    ALL_FAILURE_CLASSES,
    CRITERION_DEFECT,
    DELIVERABLE_DEFECT,
    INFRA,
    SOURCE_DEFAULTED,
    SOURCE_DETERMINISTIC,
)

#: 与 ``verification_plan.json`` 同目录的特性产物（不是状态镜像 ——
#: 它记录的是历史事实，不参与状态机判定）。
HISTORY_FILENAME = "verification_failure_history.json"

#: 计划文件的名字 —— 它是"这个计划定义了哪些验证点"的唯一权威。
PLAN_FILENAME = "verification_plan.json"

#: 分派在飞行中被取消时，记录里留下的两句话。两句都要：单说
#: "verification cancelled" 可能是在评述产物，单说
#: "dispatch was in flight" 可能只是转述。两句同时在，才是"这次尝试
#: 被取消了，交付物从未被判过"。
DISPATCH_CANCELLED_MARKERS = (
    "verification cancelled",
    "dispatch was in flight",
)

#: 这两类失败会被**对账**掉：记录保留（审计不丢），但不再进入失败
#: 集合。``criterion_defect`` 是判据本身坏了（要人重新表达判据），
#: ``infra`` 是这次尝试压根没跑成（该重试的是验证本身）。
SUPERSEDED_FAILURE_CLASSES = frozenset({CRITERION_DEFECT, INFRA})

#: 被对账掉的记录上写着的话 —— 说的是**人要做的动作**，不是"再修一次"。
_SUPERSEDED_REASONS = {
    CRITERION_DEFECT: (
        "判据本身有缺陷（criterion_defect）：该验证点没有可核的判据，"
        "请作废它或由计划属主重新表达判据；执行器不得自行发明判据，"
        "因此不生成修复任务"
    ),
    INFRA: (
        "环境失败（infra）：这次尝试没跑成（分派在飞行中被取消），"
        "该重试的是验证本身而不是重做产物，因此不生成修复任务"
    ),
}

_SCHEMA_VERSION = 1

#: 失败记录缺分类时写下的那一档 —— 计数的那一档，也就是人该看到的那
#: 一档。取自 ``verification.failure_triage.DELIVERABLE_DEFECT``，不是
#: 另抄一份字面量：分诊读历史时用的就是那一张表，两边各写一份迟早
#: 漂移。``tests/unit/test_failure_history_class.py`` 把这个字面量钉住。
DEFAULT_FAILURE_CLASS = DELIVERABLE_DEFECT

#: 失败记录缺来源时写下的那一档 —— 分类是**假定**的，不是挣来的。
#: 取自 ``verification.failure_triage.SOURCE_DEFAULTED``。
DEFAULT_FAILURE_CLASS_SOURCE = SOURCE_DEFAULTED

#: 历史记录允许携带的分类。表外的东西按
#: :data:`DEFAULT_FAILURE_CLASS` 解读：分诊只认那四类，别的名字到了
#: 它那里没有处置动作。
KNOWN_FAILURE_CLASSES = frozenset(ALL_FAILURE_CLASSES)


# ---------------------------------------------------------------------------
# attempt 级错误字段（2026-12-29）
# ---------------------------------------------------------------------------
#
# ``failure_class`` 回答"这次失败算谁的"；attempt 级字段回答"这次尝试
# 撞上了什么"。两者正交 —— 同一次失败可以既是 ``deliverable_defect``
# （产物坏了），撞上的又是一次 HTTP 500（``api_error``）。

#: attempt 级错误类别的受控词汇表。
#:
#: 表外的值按**缺字段**处理，不落到任何默认类别上。这与
#: :data:`KNOWN_FAILURE_CLASSES` 的处理不同，理由也不同：缺
#: ``failure_class`` 的记录要按 ``deliverable_defect`` 解读，因为那
#: 一档会计数、不计数就等于把失败藏起来；而缺 ``failure_error_class``
#: 的记录只是**没说明**这次尝试撞上了什么 —— 那里没有类别要计数，
#: 臆造一个比缺一个更坏。
#:
#: 词汇表由下面四个常量**导出**，而不是另抄一遍字面量：写这份表的人
#: （``verification_agent``）从**这里**取同样的四个常量，两边各写一份
#: 迟早漂 —— 而漂了不会报错，只会让新类别被静默丢弃。
#:
#: :data:`FAILURE_ERROR_CLASS_TRANSPORT` 是其中**唯一**参与规则判定的那
#: 一个：请求根本没送到服务面前，这次尝试压根没问过产品。
FAILURE_ERROR_CLASS_TRANSPORT = "transport"
FAILURE_ERROR_CLASS_TIMEOUT = "timeout"
FAILURE_ERROR_CLASS_API_ERROR = "api_error"
FAILURE_ERROR_CLASS_EMPTY_RESPONSE = "empty_response"

KNOWN_FAILURE_ERROR_CLASSES = frozenset({
    FAILURE_ERROR_CLASS_TRANSPORT,
    FAILURE_ERROR_CLASS_TIMEOUT,
    FAILURE_ERROR_CLASS_API_ERROR,
    FAILURE_ERROR_CLASS_EMPTY_RESPONSE,
})

#: ``failure_error_excerpt`` 的字符上限（**含**截断标记）。
#:
#: 错误原文是上游返回的，可能是整个响应体。不设上限，历史文件会跟着
#: 上游的脾气长；截断了又要说截断了（见
#: :data:`FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER`），所以标记是**算在**
#: 这条上限里面的，不是加在它外面的。
FAILURE_ERROR_EXCERPT_MAX_CHARS = 2000

#: 截断标记。静默切片和"原文就这么多"在读者眼里没有区别：修复 agent
#: 会把一段残缺当成完整来推理，然后照着残缺去修。
FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER = "…[truncated]"

#: ``failure_error_source`` 的取值：这三个字段是**执行器实际观测**到的，
#: 不是谁事后推断的。
FAILURE_ERROR_SOURCE_EXECUTOR_ATTEMPT = "executor_attempt"


#: 每个 VP 最多保留多少条历史。修复 prompt 会把它们全部渲染出来，
#: 无上限会让长跑计划的 prompt 线性膨胀。
MAX_ENTRIES_PER_VP = 5

#: 单条历史里 ``actual_result`` / ``evidence`` 的字符上限。
#: 2026-10-11: 原为 600 / 400。``actual_result`` 现在会带上子 agent
#: 的全部 verdict 判据（失败的那条排在最后），600 的切片恰好切掉
#: "哪条判据没达标"这一段，修复 agent 读到的是一份"全部判据都通过"
#: 的历史。8000 与 ``verification_agent`` / ``repair_generator`` 对齐。
MAX_HISTORY_TEXT_CHARS = 8000


def _clamp_history_text(text: str, label: str) -> str:
    """截断时**声明**截断，而不是静默丢弃。

    静默切片和"原文就这么多"在读者眼里没有区别：修复 agent 会把一段
    残缺当成完整来推理，然后照着残缺去修。丢掉尾巴可以接受，丢掉
    "尾巴被丢了"这个事实不行，所以声明里带上原长。
    """
    rendered = str(text or "")
    if len(rendered) <= MAX_HISTORY_TEXT_CHARS:
        return rendered
    notice = (
        f"…[{label} 已截断，原长 {len(rendered)} 字符，"
        f"此处保留前 {MAX_HISTORY_TEXT_CHARS}]"
    )
    return rendered[:MAX_HISTORY_TEXT_CHARS] + notice


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
#
# 错误原文是上游的原文，而上游的原子里经常带着凭据（API key、Bearer
# token、带 userinfo 的 URL）。历史文件是给人和给模型读的，不是给凭据
# 保管的 —— 所以落盘之前先脱敏。
#
# 脱敏规则**建在本模块里**，不另起一个共享工具模块：它服务的是这一条
# 落盘路径（excerpt），别的模块各有自己的边界（``context_pack`` 的
# 那一套服务于它的扫描面，规则并不相同）。共用一份"看起来一样"的
# 正则，最后是两边各自漂移。

#: 凭据被替换成什么。它本身不含任何被扫的形状，所以脱敏后的文本再脱
#: 一次还是它（脱敏是幂等的 —— 落盘路径会脱敏不止一次）。
_REDACTED = "[redacted]"

#: ``-----BEGIN ... PRIVATE KEY-----`` 到 ``-----END ...``。
_CREDENTIAL_PEM_RE = re.compile(
    r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)

#: ``Authorization: Bearer <token>`` —— **整段**是凭据，不管值多短。
#:
#: 散文里的 "bearer token" 不带冒号、不带等号，所以这一支只在
#: ``Authorization`` 这个头名后面才认。值再短也是凭据：这一段是
#: 请求头，出现在这里的 ``Bearer`` 后面跟着的就是 token，没有第二种
#: 读法。（``_CREDENTIAL_BEARER_RE`` 那一支要 8 个字符以上，是为了
#: 不把散文吃掉；这里不一样，语境本身已经说明了它是凭据。）
_CREDENTIAL_AUTH_BEARER_RE = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*bearer\s+\S+"
)

#: ``Bearer <token>``。
#:
#: 值要够长（8 个字符以上）才当凭据：短的那个形状和普通散文里的
#: "bearer token" 长得一样，而把散文吃掉就是另一种失败 —— 错误原文
#: 读不出来，就没人能判断这次失败是什么了。
_CREDENTIAL_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")

#: ``<name><separator><value>``，name 里有凭据字样。
#:
#: 整个匹配被替换，不只是它的值：留下的名字就是留下的形状。
#:
#: 值的三种写法里，``[...]`` / ``{...}`` 那一支是为了让**已经脱敏过**
#: 的占位符被当成一个整体：值如果按"非空白字符"来读，``[redacted]``
#: 会在 ``]`` 前面停下，把那个 ``]`` 留在替换之外 —— 脱敏跑第二遍
#: （落盘路径会跑不止一遍）时读到的就是 ``[redacted]]``。
#:
#: 2026-12-29：这一支**不再是**一条正则。正则的写法是
#: ``[A-Za-z0-9_.\-]*`` 开头 —— 无界，于是每一个起始位置都要把整段
#: 名字回溯一遍才能排除掉"关键字不在这里"：O(n²)。而契约是**先脱敏
#: 再截断**，所以跑正则的是**没截断的原文**，上游给一段 20KB 的错误
#: 文本就够让验证 worker 同步停顿十几秒（200KB 量级是几十分钟）。
#: 名字于是被拆成三样：名字的**形状**（:data:`_CREDENTIAL_NAME_RUN_RE`）、
#: 名字里的**关键字**（:data:`_CREDENTIAL_NAME_KEYWORD_RE`）、以及
#: 名字后面跟着的**分隔符与值**（:data:`_CREDENTIAL_ASSIGNMENT_TAIL_RE`），
#: 由 :func:`_redact_credential_assignments` 线性地扫一遍。

#: 一个"名字"由哪些字符组成 —— 凭据的名字是标识符形状的
#: （``api_key`` / ``X-Api-Key`` / ``access_token``）。
_CREDENTIAL_NAME_RUN_RE = re.compile(r"[A-Za-z0-9_.\-]+")

#: 名字里出现这些字样，它才是一个凭据的名字。
_CREDENTIAL_NAME_KEYWORD_RE = re.compile(
    r"(?i)(?:token|authorization|cookie|password|passwd|secret|apikey|api_key|"
    r"access_key|private_key|bearer)"
)

#: 名字后面的分隔符与值。
_CREDENTIAL_ASSIGNMENT_TAIL_RE = re.compile(
    r"\s*[=:]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|\[[^\]]*\]|\{[^\}]*\}|[^\s,;)\]}]+)"
)

#: ``sk-`` 开头的 API key。
_CREDENTIAL_API_KEY_RE = re.compile(r"(?i)\bsk-[A-Za-z0-9_\-]{6,}")

#: ``scheme://user:password@host`` —— URL 的 userinfo 部分。
_CREDENTIAL_URL_USERINFO_RE = re.compile(r"(?i)(://)[^\s/:@]+:[^\s/@]+@")


def _redact_credential_assignments(text: str) -> str:
    """Redact ``<name><separator><value>`` where the name says credential.

    **Linear** in the length of the text — that is the whole reason this
    is not one regex (see :data:`_CREDENTIAL_NAME_RUN_RE`).

    The rule is the one the old regex expressed, written out:

      * a **name** is a maximal run of ``[A-Za-z0-9_.-]``;
      * it is a credential's name when one of the credential words
        appears inside it;
      * the credential is the whole name, the separator (``=`` / ``:``)
        and the value that follows it — the **whole** span is replaced,
        because a name that is left behind is the shape of a credential
        that is left behind.

    The old regex matched the same spans: its leading ``[A-Za-z0-9_.-]*``
    could only reach a keyword inside the same run, and its trailing
    ``[A-Za-z0-9_.-]*`` always ran to the end of that run, so the
    separator had to follow the run — which is exactly what is checked
    here.  ``tests/unit/test_failure_history_class.py`` pins the two
    against each other on a corpus.

    Never raises.
    """
    if not text:
        return text
    out: List[str] = []
    pos = 0
    for run in _CREDENTIAL_NAME_RUN_RE.finditer(text):
        if run.start() < pos:
            # Already inside a span that was replaced.
            continue
        if not _CREDENTIAL_NAME_KEYWORD_RE.search(run.group(0)):
            continue
        tail = _CREDENTIAL_ASSIGNMENT_TAIL_RE.match(text, run.end())
        if tail is None:
            # A credential-looking name with no value behind it is
            # prose ("the token was missing"), not a credential.
            continue
        out.append(text[pos:run.start()])
        out.append(_REDACTED)
        pos = tail.end()
    out.append(text[pos:])
    return "".join(out)


def _redact_failure_error_text(text: str) -> str:
    """Strip credential-shaped content out of one error excerpt.

    Never raises, and an empty/blank text comes back empty.
    """
    if not isinstance(text, str) or not text:
        return ""
    out = _CREDENTIAL_PEM_RE.sub(_REDACTED, text)
    # The ``Authorization: Bearer <token>`` shape runs **before** the
    # bearer shape and before the assignment shape: in
    # ``Authorization: Bearer <token>`` the assignment rule would stop
    # at the space and leave the token itself behind — and the bearer
    # rule needs 8 characters to recognise a value as a credential, so
    # a short one would survive it as well.
    out = _CREDENTIAL_AUTH_BEARER_RE.sub(_REDACTED, out)
    out = _CREDENTIAL_BEARER_RE.sub(_REDACTED, out)
    out = _redact_credential_assignments(out)
    out = _CREDENTIAL_API_KEY_RE.sub(_REDACTED, out)
    out = _CREDENTIAL_URL_USERINFO_RE.sub(r"\1" + _REDACTED + "@", out)
    return out


def clamp_failure_error_excerpt(text: Any) -> str:
    """The excerpt that may land on disk: **redacted first, then cut**.

    Public because the **producers** of the excerpt need it too: the
    attempt-level facts are written onto a report entry before the
    history ever sees them, and an excerpt that sits on a report entry
    with a credential in it is a credential on disk whether or not the
    history redacts it later. One implementation, two call sites, no
    drift.

    The order is not a preference. Cutting first and redacting after
    would leave a credential that straddles the cut — the head of the
    key on one side of the boundary, its tail on the other, neither
    side recognisable as a credential and neither side harmless.

    The marker is counted **inside** the cap, so the stored string is
    never longer than :data:`FAILURE_ERROR_EXCERPT_MAX_CHARS`.
    """
    redacted = _redact_failure_error_text(str(text or "")).strip()
    if len(redacted) <= FAILURE_ERROR_EXCERPT_MAX_CHARS:
        return redacted
    keep = max(
        0,
        FAILURE_ERROR_EXCERPT_MAX_CHARS - len(
            FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER
        ),
    )
    kept = redacted[:keep]
    # The cut may land **inside** a redaction placeholder ("[reda|cted]").
    # A half placeholder is worse than none: it reads like ordinary text,
    # and a reader cannot tell it was a redaction.  The cut is pulled back
    # to the placeholder's opening bracket instead.
    open_bracket = kept.rfind("[")
    if open_bracket != -1 and "]" not in kept[open_bracket:]:
        kept = kept[:open_bracket]
    return kept + FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER


def history_path(plan_dir: Path) -> Path:
    return Path(plan_dir) / HISTORY_FILENAME


def _normalize_failure_class(value) -> str:
    """The canonical class for ``value``.

    A missing or unrecognised class reads as
    :data:`DEFAULT_FAILURE_CLASS` — the class that counts. That is the
    only class whose verdict is safe to act on when nobody has said
    otherwise: the other three either do not count or demand a human,
    and reaching one of those by accident is the expensive mistake this
    default exists to prevent.
    """
    if value is None:
        return DEFAULT_FAILURE_CLASS
    key = re.sub(r"[\s\-]+", "_", str(value).strip().lower()).strip("_")
    if key in KNOWN_FAILURE_CLASSES:
        return key
    return DEFAULT_FAILURE_CLASS


def _normalize_failure_class_source(value) -> str:
    """The canonical source for ``value``.

    A missing or blank source reads as
    :data:`DEFAULT_FAILURE_CLASS_SOURCE` — the class was assumed rather
    than earned. A source that IS stated is kept (lower-cased): it says
    where the class came from, and a provenance tag the caller knows and
    this module has never heard of is still information. Discarding it
    would turn "we do not know" into "nobody looked", which is a
    different claim.
    """
    text = str(value or "").strip().lower()
    return text or DEFAULT_FAILURE_CLASS_SOURCE


def _normalize_failure_error_class(value: Any) -> Optional[str]:
    """The canonical attempt-level error class for ``value``.

    ``None`` when the value names no class this module knows — a
    missing key and a spelling outside the vocabulary are the same fact
    here: nobody said which kind of failure this was.

    Deliberately **not** folded into a default (see
    :data:`KNOWN_FAILURE_ERROR_CLASSES`): unlike ``failure_class``,
    this field does not count anything, so a wrong guess costs a
    classification the reader cannot undo.
    """
    if value is None:
        return None
    key = re.sub(r"[\s\-]+", "_", str(value).strip().lower()).strip("_")
    return key if key in KNOWN_FAILURE_ERROR_CLASSES else None


def _normalize_failure_error_source(value: Any) -> str:
    """The canonical source tag for ``value``; ``""`` when it names none.

    Lower-cased like every other source tag in this module. It is not a
    controlled vocabulary: it says **where** the attempt-level facts
    were observed, and a caller that knows a provenance this module has
    never heard of is still telling the truth.
    """
    return str(value or "").strip().lower()


def _failure_error_class_of(entry: Any) -> Optional[str]:
    """The attempt-level error class the record names, or ``None``.

    **Only** ``failure_error_class`` is read — never the excerpt. The
    excerpt is prose the upstream wrote, and a rule that matched on
    prose would re-decide itself every time the upstream reworded its
    error message. The class is the machine-written half; the excerpt
    is the evidence for it.
    """
    if not isinstance(entry, Mapping):
        return None
    return _normalize_failure_error_class(entry.get("failure_error_class"))


def failure_class_of(
    entry: Any,
    *,
    defined_vp_ids: Optional[Iterable[str]] = None,
    vp_id: Optional[str] = None,
) -> str:
    """The class a history record carries.

    A record that **names** a class keeps it — the caller earned it. A
    record that names none is judged by the rules in
    :func:`rule_failure_class`, and only then falls back to
    :data:`DEFAULT_FAILURE_CLASS` (``deliverable_defect``).

    The rules are what stop a failure that was never judged from
    becoming a repair task (2026-10-25, VP-031):

    * the point has **no definition** in the plan → ``criterion_defect``:
      there is no criterion to check, so reworking the deliverable
      solves nothing;
    * the attempt was **cancelled in flight** → ``infra``: nothing was
      judged, so the remedy is another attempt.

    The default is still ``deliverable_defect`` — the class that counts,
    and the conservative reading of "nobody said otherwise". It is the
    *last* branch, not the first.

    Never raises — a corrupt record reads as the default.
    """
    return classify_failure(
        entry, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
    )[0]


def failure_class_source_of(
    entry: Any,
    *,
    defined_vp_ids: Optional[Iterable[str]] = None,
    vp_id: Optional[str] = None,
) -> str:
    """The source a history record carries.

    ``defaulted`` when the record names none — see
    :func:`_normalize_failure_class_source`. A class the **rules**
    produced carries :data:`SOURCE_DETERMINISTIC` instead: it was
    earned by a rule, not assumed.

    Never raises.
    """
    return classify_failure(
        entry, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
    )[1]


def _stated_failure_class(entry: Any) -> Optional[str]:
    """The class the record names, or ``None`` when it names none we know.

    "None we know" covers both a missing key and a spelling outside the
    vocabulary: a class nobody can act on is not a class. An unknown
    spelling is deliberately *not* folded into the default here — the
    rules get to look at the record first (see
    :func:`classify_failure`).
    """
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("failure_class")
    if raw is None:
        return None
    key = re.sub(r"[\s\-]+", "_", str(raw).strip().lower()).strip("_")
    return key if key in KNOWN_FAILURE_CLASSES else None


def _entry_vp_id(entry: Any, vp_id: Optional[str] = None) -> str:
    """The verification point a record is about.

    The id may be given by the caller (the history keys its records by
    id) or carried by the record itself (the report's verdict rows name
    their own ``id``).
    """
    if vp_id:
        return str(vp_id).strip()
    if not isinstance(entry, Mapping):
        return ""
    return str(entry.get("id") or entry.get("vp_id") or "").strip()


def _entry_text(entry: Any) -> str:
    """Everything a record says, joined into one searchable blob.

    The fields are the ones a failure writes its story into. A record
    that says nothing carries no text — and therefore matches no rule.
    """
    if not isinstance(entry, Mapping):
        return ""
    parts: List[str] = []
    for key in (
        "actual_result",
        "actual_result_summary",
        "evidence",
        "evidence_summary",
        "reason",
        "reasons",
        "message",
        "output",
    ):
        value = entry.get(key)
        if isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value)
        elif value:
            parts.append(str(value))
    return "\n".join(parts)


def is_dispatch_cancelled(entry: Any) -> bool:
    """Whether the record says the attempt was cancelled while in flight.

    The wording is literal: the two phrases the cancellation path
    writes (:data:`DISPATCH_CANCELLED_MARKERS`), case-insensitively.
    Such an attempt never reached a verdict — nothing about the
    deliverable is known — so it is not a deliverable defect.
    """
    text = _entry_text(entry).lower()
    if not text:
        return False
    return all(marker in text for marker in DISPATCH_CANCELLED_MARKERS)


def rule_failure_class(
    entry: Any,
    *,
    defined_vp_ids: Optional[Iterable[str]] = None,
    vp_id: Optional[str] = None,
) -> Optional[str]:
    """The class the **rules** give a record, or ``None``.

    ``None`` means the rules have no opinion — the caller then keeps the
    default. The rules are, in order:

    1. the point has **no definition** in the plan → ``criterion_defect``;
    2. the attempt was **cancelled in flight** → ``infra``;
    3. the attempt **never reached the service** (its recorded
       ``failure_error_class`` is ``transport``) → ``infra``.

    Rule 1 comes first because it is the durable fact: a point with no
    definition stays undefined until the plan's owner writes one, while
    a cancellation is a property of one attempt. A record that is both
    undefined and cancelled is undefined — retrying it would run the
    same missing criterion again.

    Rule 3 (2026-12-29) comes last because it is the **weakest** claim:
    it is about one attempt, and it is read off a machine-written field
    rather than off the plan. It says the request never arrived, so
    nothing about the deliverable was judged — the same reasoning that
    puts a cancelled attempt in ``infra``. It reads
    ``failure_error_class`` and **nothing else**: the excerpt is
    upstream prose, and a rule that matched on prose would flip every
    time the upstream reworded its error message.

    ``defined_vp_ids`` is ``None`` when the plan could not be read: an
    unknown plan is not an empty plan, so rule 1 stays silent then.
    """
    point = _entry_vp_id(entry, vp_id)
    if point and defined_vp_ids is not None:
        # A set is used as-is (membership only) — copying it per call
        # would be O(plan size) for every record. Anything else is
        # materialised once, so a generator is not consumed by the
        # membership test.
        known = (
            defined_vp_ids
            if isinstance(defined_vp_ids, (set, frozenset))
            else set(defined_vp_ids)
        )
        if point not in known:
            return CRITERION_DEFECT
    if is_dispatch_cancelled(entry):
        return INFRA
    if _failure_error_class_of(entry) == FAILURE_ERROR_CLASS_TRANSPORT:
        return INFRA
    return None


def classify_failure(
    entry: Any,
    *,
    defined_vp_ids: Optional[Iterable[str]] = None,
    vp_id: Optional[str] = None,
) -> Tuple[str, str]:
    """``(failure_class, failure_class_source)`` for one record.

    A record that names a class keeps it — the caller earned that class,
    and this function does not second-guess it. A record that names none
    is judged by :func:`rule_failure_class`; only a record the rules
    have no opinion about reads as the default
    (``deliverable_defect`` / ``defaulted``).
    """
    stated = _stated_failure_class(entry)
    if stated is not None:
        return stated, _stated_class_source(entry)
    ruled = rule_failure_class(
        entry, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
    )
    if ruled is not None:
        return ruled, SOURCE_DETERMINISTIC
    return DEFAULT_FAILURE_CLASS, DEFAULT_FAILURE_CLASS_SOURCE


def _stated_class_source(entry: Any) -> str:
    """The source a record that **names** its class carries.

    ``defaulted`` when the record names none — see
    :func:`_normalize_failure_class_source`. Never raises.
    """
    if not isinstance(entry, Mapping):
        return DEFAULT_FAILURE_CLASS_SOURCE
    return _normalize_failure_class_source(entry.get("failure_class_source"))


def _read_file(plan_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Every record in the history file, reconciled-away ones included.

    The raw view — the audit view. :func:`load` filters it.
    """
    path = history_path(plan_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    vp_history = data.get("vp_history") if isinstance(data, dict) else None
    if not isinstance(vp_history, dict):
        return {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for vp_id, entries in vp_history.items():
        if not isinstance(entries, list):
            continue
        cleaned = [e for e in entries if isinstance(e, dict)]
        if cleaned:
            out[str(vp_id)] = cleaned
    return out


def load(
    plan_dir: Path,
    *,
    include_superseded: bool = False,
) -> Dict[str, List[Dict[str, Any]]]:
    """Read ``{vp_id: [entry, ...]}``; ``{}`` when absent/corrupt.

    The default view is the **live** one: the records that were
    reconciled away (see :func:`reconcile_history`) are left out, so a
    failure nobody may repair stops counting as a failure. They are
    still in the file — ``include_superseded=True`` reads them back for
    the audit.
    """
    raw = _read_file(plan_dir)
    if include_superseded:
        return raw
    live: Dict[str, List[Dict[str, Any]]] = {}
    for vp_id, entries in raw.items():
        kept = [e for e in entries if not is_superseded(e)]
        if kept:
            live[vp_id] = kept
    return live


def is_superseded(entry: Any) -> bool:
    """Whether the record was reconciled away.

    A reconciled record is kept in the file — it happened, and it is
    what an operator asks for — but it is not a live failure any more.
    """
    if not isinstance(entry, Mapping):
        return False
    return bool(entry.get("superseded_by"))


def mark_superseded(entry: Dict[str, Any], failure_class: str) -> None:
    """Mark the record as reconciled away, in place.

    ``superseded_by`` says **what** superseded it (the class that was
    judged); ``superseded_reason`` says what a human has to do about
    it. Both are written on the record itself, so the file explains
    itself without anybody having to remember the rules.
    """
    entry["superseded_by"] = str(failure_class or "")
    if not entry.get("superseded_reason"):
        entry["superseded_reason"] = _SUPERSEDED_REASONS.get(
            str(failure_class or ""),
            "该失败不需要重做产物；由操作者处置",
        )


def _entry_round(entry: Any) -> Optional[int]:
    """The round the record belongs to, or ``None``."""
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("round")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _same_round(left: Any, right: Any) -> bool:
    """Whether two records describe the same round of the same point."""
    left_round = _entry_round(left)
    right_round = _entry_round(right)
    if left_round is None or right_round is None:
        return False
    return left_round == right_round


def _sorted_by_round(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rows in round order; the round-less ones (seeded) come first.

    A stable sort, so two records of the same round keep their order.
    """
    return sorted(
        rows,
        key=lambda row: (
            _entry_round(row) if _entry_round(row) is not None else -1
        ),
    )


def _settle_record(
    row: Dict[str, Any],
    vp_id: str,
    defined_vp_ids: Optional[Iterable[str]],
) -> None:
    """Settle the class of one record, in place.

    Only an **assumed** class is re-judged: a record whose class was
    *earned* (the triage looked at this failure and said what it was)
    keeps it, and is never marked — a real finding is something the
    operator has to see, not something to reconcile away.

    A record whose class is the default — or missing, or spelled in a
    way the vocabulary does not carry — is judged by the rules. When
    the rules come out ``criterion_defect`` / ``infra`` the record is
    marked ``superseded_by``: it happened, it stays in the file for the
    audit, and it stops counting as a live failure.

    A record that names no class at all and that the rules have no
    opinion about is left exactly as it is — this function never adds a
    key to a record that does not have one.
    """
    stated = _stated_failure_class(row)
    source = _normalize_failure_class_source(row.get("failure_class_source"))
    assumed = stated is None or (
        stated == DEFAULT_FAILURE_CLASS and source == DEFAULT_FAILURE_CLASS_SOURCE
    )
    if not assumed:
        return
    ruled = rule_failure_class(
        row, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
    )
    if ruled is None:
        # The rules have no opinion: the class stays the assumed default.
        if "failure_class" in row:
            row["failure_class"] = DEFAULT_FAILURE_CLASS
            row["failure_class_source"] = DEFAULT_FAILURE_CLASS_SOURCE
        return
    row["failure_class"] = ruled
    row["failure_class_source"] = SOURCE_DETERMINISTIC
    mark_superseded(row, ruled)


def save(plan_dir: Path, history: Mapping[str, Sequence[Dict[str, Any]]]) -> None:
    """Atomically persist the history (tmp + rename).

    Best-effort: a failed write must never break the repair chain — the
    prompt simply falls back to the in-memory round data, exactly as
    before this module existed.

    Two things happen here that did not happen before (2026-10-25):

    * the **class of a record is settled** — this is the one place that
      knows which points the plan defines, so a record whose class was
      merely *defaulted* is judged by the rules before it is written,
      and a record that comes out ``criterion_defect`` / ``infra`` is
      marked ``superseded_by``;
    * the records that were **already reconciled away are preserved** —
      they are the audit trail of a failure nobody may repair, and the
      caller (which reads the live view) never saw them.
    """
    plan_dir = Path(plan_dir)
    defined_vp_ids = plan_defined_vp_ids(plan_dir)

    rows_by_vp: Dict[str, List[Dict[str, Any]]] = {}
    for vp_id, entries in history.items():
        if not entries:
            continue
        rows: List[Dict[str, Any]] = []
        for entry in list(entries)[-MAX_ENTRIES_PER_VP:]:
            if not isinstance(entry, Mapping):
                continue
            if isinstance(entry, dict):
                # Settled in place, so the caller's view and the file
                # never disagree about what a record is.
                row = entry
            else:
                row = dict(entry)
            _settle_record(row, str(vp_id), defined_vp_ids)
            rows.append(row)
        if rows:
            rows_by_vp[str(vp_id)] = rows

    # The reconciled-away records stay in the file.
    for vp_id, entries in _read_file(plan_dir).items():
        rows = rows_by_vp.setdefault(str(vp_id), [])
        for entry in entries:
            if not is_superseded(entry):
                continue
            if any(_same_round(row, entry) for row in rows):
                # The caller's record for that round is the newer one and
                # replaces it; the round stays reconciled either way.
                continue
            rows.append(dict(entry))
        rows_by_vp[str(vp_id)] = _sorted_by_round(rows)[-MAX_ENTRIES_PER_VP:]

    # 2026-12-29: the write throat. Every excerpt that reaches the file
    # is redacted and truncated here, whatever route it took into the
    # record — the merge, an older file read back, a hand-written file.
    for rows in rows_by_vp.values():
        for row in rows:
            _clamp_row_failure_error_excerpt(row)

    payload = {
        "version": _SCHEMA_VERSION,
        "plan_id": plan_dir.name,
        "vp_history": {
            vp_id: rows for vp_id, rows in rows_by_vp.items() if rows
        },
    }
    try:
        plan_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(plan_dir), prefix=".failure_history.", suffix=".tmp"
        )
        os.close(fd)
        try:
            Path(tmp).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            Path(tmp).replace(history_path(plan_dir))
        except Exception:
            try:
                Path(tmp).unlink()
            except OSError:
                pass
            raise
    except Exception as exc:  # noqa: BLE001 — best-effort persistence
        print(f"[FailureHistory] save failed for {plan_dir.name}: {exc}")


def _split_failure_item(item: Any) -> Tuple[str, Dict[str, Any]]:
    """``(vp_id, fields)`` from one record of the list form.

    The list form is the shape the verdict records arrive in: a flat
    record whose ``id`` names the verification point and whose other
    keys are the record's fields. ``vp_id`` is accepted as a synonym of
    ``id`` because the two spellings both occur in the backend, and
    guessing wrong would file the failure under a VP that does not
    exist.
    """
    if not isinstance(item, Mapping):
        return ("", {})
    vp_id = str(item.get("id") or item.get("vp_id") or "").strip()
    fields = {
        str(key): value
        for key, value in item.items()
        if key not in ("id", "vp_id")
    }
    return (vp_id, fields)


def _collect_round_failures(
    round_failed_vps: Any,
    failures: Optional[Sequence[Any]],
) -> Dict[str, Dict[str, Any]]:
    """The round's failure records, keyed by VP id.

    Two shapes arrive here. The dict form (``{vp_id: {...}}``) is what
    the orchestrator has always passed. The list form
    (``[{"id": "VP-007", ...}]``) is the shape the verdict records
    arrive in, and it is the shape that carries the class. Both are
    accepted; where both carry the same VP, the list form wins — it is
    the one that came from the verdict.
    """
    records: Dict[str, Dict[str, Any]] = {}
    if isinstance(round_failed_vps, Mapping):
        for vp_id, vp_data in round_failed_vps.items():
            records[str(vp_id)] = (
                dict(vp_data) if isinstance(vp_data, Mapping) else {}
            )
    for item in failures or []:
        vp_id, fields = _split_failure_item(item)
        if vp_id:
            records[vp_id] = fields
    return records


def _carry_failure_error_fields(
    entry: Dict[str, Any], source: Any,
) -> None:
    """Copy the attempt-level error facts from ``source`` into ``entry``.

    A field the source does not carry is **not** written. A record that
    says nothing about the attempt must not grow a key that says
    "nothing happened": the absence is the fact, and a key carrying an
    empty string is a claim the module cannot back up.

    The class is normalised on the way in (an out-of-vocabulary spelling
    is dropped rather than stored — it reads as missing either way, and
    storing it would put a name in the file that no reader recognises),
    and the excerpt is redacted and truncated here so that the value the
    caller holds is already the value that may be persisted.
    """
    if not isinstance(source, Mapping):
        return
    error_class = _normalize_failure_error_class(
        source.get("failure_error_class")
    )
    if error_class:
        entry["failure_error_class"] = error_class
    excerpt = clamp_failure_error_excerpt(source.get("failure_error_excerpt"))
    if excerpt:
        entry["failure_error_excerpt"] = excerpt
    error_source = _normalize_failure_error_source(
        source.get("failure_error_source")
    )
    if error_source:
        entry["failure_error_source"] = error_source


def _clamp_row_failure_error_excerpt(
    row: Dict[str, Any],
    _seen: Optional[Set[int]] = None,
) -> None:
    """Redact and truncate the excerpt of one record, in place.

    :func:`save` is the **write throat** of the history file: every
    excerpt that lands on disk passes through here, whichever route it
    took into the record — the merge, a record read back from an older
    file, a hand-written file. Nothing reaches the file without being
    redacted first.

    The **nested** verdict travels too.  A record that is replaced keeps
    the verdict it replaced under ``superseded_verdict`` (see
    :func:`merge_round`), and that nested dict carries its own
    ``failure_error_excerpt`` — so a credential that came in with an
    older file would sit in the file, unredacted, one level down.  The
    throat therefore recurses; the depth is bounded by the records
    themselves, and a cycle cannot make it loop forever.
    """
    if not isinstance(row, dict):
        return
    if _seen is None:
        _seen = set()
    marker = id(row)
    if marker in _seen:
        # A record that contains itself — only possible in memory, but
        # the throat must not hang on it.
        return
    _seen.add(marker)
    if "failure_error_excerpt" in row:
        row["failure_error_excerpt"] = clamp_failure_error_excerpt(
            row.get("failure_error_excerpt")
        )
    nested = row.get("superseded_verdict")
    if isinstance(nested, dict):
        _clamp_row_failure_error_excerpt(nested, _seen)
    elif isinstance(nested, Mapping):
        # A mapping that is not a dict cannot be updated in place.
        copied = dict(nested)
        row["superseded_verdict"] = copied
        _clamp_row_failure_error_excerpt(copied, _seen)


def merge_round(
    history: Dict[str, List[Dict[str, Any]]],
    round_failed_vps: Optional[Union[Mapping[str, Mapping[str, Any]], int]] = None,
    round_number: Optional[int] = None,
    *,
    failures: Optional[Sequence[Any]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Record this round's failures into ``history`` (in place).

    Idempotent on ``(vp_id, round)`` — one entry per pair, never two.
    Re-running the same round's ``check_cycle_conditions`` (retry,
    resume, duplicate callback) therefore does not duplicate anything.

    **Last write for a round wins.** Before 2026-09-19 a second write for
    the same ``(vp_id, round)`` was *skipped*, which turned "re-run round
    N" into "keep round N's oldest verdict forever". That is what a
    counter reset produces: the reset hands the plan a fresh batch
    starting at round 1, so the new round 1 collides with the previous
    batch's round 1 and its failure reason was silently discarded while
    the stale one stayed in the repair prompt. Overwriting keeps the
    idempotency guarantee the docstring always claimed and makes the
    freshest verdict the one that survives.

    2026-10-29 (VP-030, R7): the verdict that is overwritten is not
    **erased** — it travels with the entry that replaced it, under
    ``superseded_verdict``.  The round counter went 3 → 1 once, the
    round-1 write overwrote round 1's original record, and the history
    held three records for four failed rounds: "连续第几次失败" and
    "上一轮到底说了什么" both became unanswerable.  One record per round
    is kept (the count and the history have to agree), and nothing that
    happened is thrown away.

    Entries keep only the fields the repair prompt renders, plus any
    extra keys the caller supplies — and the two keys the triage reads:
    ``failure_class`` and ``failure_class_source``. A caller that names
    neither gets :data:`DEFAULT_FAILURE_CLASS` /
    :data:`DEFAULT_FAILURE_CLASS_SOURCE`: the class that counts, and a
    class nobody earned. That is the conservative pair, and it is the
    pair a legacy record (one written before the class existed) reads
    as.

    The attempt-level error fields (``failure_error_class`` /
    ``failure_error_excerpt`` / ``failure_error_source``) travel the same
    way: they are copied when the caller has them and **left out** when
    it does not, so a record written before them existed keeps exactly
    the keys it had.

    Args:
        history: The history to record into, mutated in place.
        round_failed_vps: The round's failures, keyed by VP id. This is
            the shape the orchestrator passes.
        round_number: The round the failures belong to.
        failures: The same failures in the flat list form the verdict
            records arrive in — each item names its VP under ``id`` (or
            ``vp_id``) and carries the record's fields. Accepted
            alongside ``round_failed_vps``; where both carry the same
            VP, the list form wins.

    Returns:
        ``history``, mutated in place.
    """
    if isinstance(round_failed_vps, int) and round_number is None:
        # ``merge_round(history, 4, failures=[...])`` — the round number
        # in the second position.
        round_failed_vps, round_number = None, int(round_failed_vps)

    if round_number is None:
        raise ValueError(
            "merge_round() needs the round number: "
            "merge_round(history, round_number=N, failures=[...])"
        )
    round_number = int(round_number)

    for vp_id, vp_data in _collect_round_failures(round_failed_vps, failures).items():
        entries = history.setdefault(str(vp_id), [])
        entry: Dict[str, Any] = {
            "id": str(vp_id),
            "round": round_number,
            "actual_result": str(vp_data.get("actual_result", "") or ""),
            "evidence": str(vp_data.get("evidence", "") or ""),
            "failure_class": failure_class_of(vp_data),
            "failure_class_source": failure_class_source_of(vp_data),
        }
        for key in ("repair_task_id", "repair_test_command",
                    "repair_status", "repair_failure_reason"):
            if key in vp_data and vp_data[key]:
                entry[key] = vp_data[key]
        # 2026-12-29: the attempt-level error facts, when the caller
        # observed them. Absent → absent (see
        # :func:`_carry_failure_error_fields`).
        _carry_failure_error_fields(entry, vp_data)
        for index, existing in enumerate(entries):
            if existing.get("round") == round_number:
                # 2026-10-29 (VP-030, R7): the freshest verdict wins (the
                # 2026-09-19 rule), but the one it replaces is not
                # **erased**.  It used to be: the round-1 write of a
                # re-run overwrote round 1's original record, so the
                # earliest round's evidence was gone and the history held
                # three records for four failed rounds.  The earlier
                # verdict travels with the entry that replaced it.
                earlier = _verdict_of(existing)
                if earlier and earlier != _verdict_of(entry):
                    entry["superseded_verdict"] = earlier
                entries[index] = entry
                break
        else:
            entries.append(entry)
    return history


#: The fields of a record that carry the verdict itself.
_VERDICT_FIELDS = (
    "round",
    "actual_result",
    "evidence",
    "failure_class",
    "failure_class_source",
    # 2026-12-29: the attempt-level error facts describe **this**
    # failure — what the attempt hit, not what happened to the record
    # afterwards. A superseded verdict that lost them would describe a
    # failure nobody could diagnose.
    "failure_error_class",
    "failure_error_excerpt",
    "failure_error_source",
)


def _verdict_of(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """The verdict half of a record — what it said, not what happened to it.

    Only the fields that make the record a *verdict* are carried over:
    the bookkeeping keys (``repair_task_id`` and friends) describe the
    repair, not the failure, and a stale repair id on a superseded
    verdict would be a lie about what was tried.
    """
    if not isinstance(entry, Mapping):
        return {}
    out: Dict[str, Any] = {}
    for key in _VERDICT_FIELDS:
        if key in entry:
            out[key] = entry[key]
    return out


def highest_recorded_round(
    history: Mapping[str, Sequence[Dict[str, Any]]],
) -> int:
    """The highest round any record in the history carries.

    ``0`` when the history is empty — "no round has been recorded yet",
    which is a different thing from "round 0 ran".

    This is the plan's **high-water mark**: a round number below it is a
    round that has already run, and running it again would write over
    the plan's own evidence (VP-030, R7).
    """
    highest = 0
    for entries in (history or {}).values():
        for entry in entries or []:
            round_number = _entry_round(entry)
            if round_number is not None and round_number > highest:
                highest = round_number
    return highest


def prune(
    history: Dict[str, List[Dict[str, Any]]], current_failed_ids: Iterable[str],
) -> Dict[str, List[Dict[str, Any]]]:
    """Drop VPs that are no longer failing (in place)."""
    keep = {str(v) for v in current_failed_ids}
    for vp_id in list(history.keys()):
        if vp_id not in keep:
            history.pop(vp_id, None)
    return history


def plan_defined_vp_ids(plan_dir: Path) -> Optional[Set[str]]:
    """The verification points the plan defines, or ``None``.

    ``None`` means **unknown** — the plan file is missing or unreadable,
    or it does not define a single verification point. That is not the
    same as "this plan defines no point": an unknown plan cannot say
    that a point is undefined, so the rule that judges an undefined
    point stays silent until the plan can be read.

    A plan that parses but carries no ``verification_points`` (the key is
    absent, or the list is empty) is **unknown**, not "it defines none"
    (2026-10-25, VP-031 second pass). Reading it as "it defines none"
    would classify **every** failure in the plan as
    ``criterion_defect`` — a conclusion about the criterion that nothing
    in the plan supports, and one that turns a half-written plan into a
    batch of fake verdicts.

    The plan file is the only authority on what a point *is*: a point
    that is not in it was never written down, so there is no criterion
    to check and nothing a rework of the deliverable could satisfy.
    """
    path = Path(plan_dir) / PLAN_FILENAME
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    points = data.get("verification_points")
    if not isinstance(points, list):
        return None
    defined = {
        str(vp.get("id")).strip()
        for vp in points
        if isinstance(vp, Mapping) and str(vp.get("id") or "").strip()
    }
    if not defined:
        # A plan that names no point cannot say that a point is missing.
        return None
    return defined


def reconcile_history(
    plan_dir: Path,
    *,
    defined_vp_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Reconcile the plan's failure records against the plan itself.

    Every record the rules judge ``criterion_defect`` / ``infra`` is
    marked ``superseded_by`` and **kept** — the audit trail of a failure
    nobody may repair is exactly what an operator asks for — but it
    stops counting as a live failure: :func:`load` leaves it out of the
    active view, so the same id's old record does not come back every
    round.

    Idempotent: a record that is already marked is left alone, and
    running this twice reports the same thing.

    Args:
        plan_dir: the plan's directory — where the history and the plan
            file live.
        defined_vp_ids: the ids the plan defines. Read from the plan
            file when not given.

    Returns:
        A summary: the records it marked (``superseded``), how many
        stayed live (``live``), and whether the plan could be read
        (``plan_known``).
    """
    plan_dir = Path(plan_dir)
    history = load(plan_dir, include_superseded=True)
    if defined_vp_ids is None:
        defined_vp_ids = plan_defined_vp_ids(plan_dir)

    superseded: List[Dict[str, Any]] = []
    live = 0
    for vp_id, entries in history.items():
        for entry in entries:
            if is_superseded(entry):
                continue
            # Only the **rules** may reconcile a record away: a record
            # the triage judged (an earned class) is a real finding the
            # operator has to see, and it stays in the failed set. What
            # the rules judge is a record that was **never judged** — no
            # definition to check, or an attempt that was cancelled.
            ruled = rule_failure_class(
                entry, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
            )
            if ruled is not None:
                entry["failure_class"] = ruled
                entry["failure_class_source"] = SOURCE_DETERMINISTIC
                mark_superseded(entry, ruled)
                superseded.append({
                    "id": str(vp_id),
                    "round": entry.get("round"),
                    "failure_class": ruled,
                })
            else:
                live += 1
    if superseded:
        save(plan_dir, history)
    return {
        "superseded": superseded,
        "live": live,
        "plan_known": defined_vp_ids is not None,
    }


def failure_class_stats(
    plan_dir: Path,
    *,
    include_superseded: bool = False,
) -> Dict[str, Any]:
    """What the history's records are, counted by class — **read-only**.

    The attempt-level fields can only be judged against a count of what
    the classes are *now*, and that count must never be a side effect
    of looking: this function reads the file and nothing else. It does
    not settle a record, does not mark one, does not write.

    **A defaulted record is not a repair task.** The two numbers answer
    different questions. This one counts what the history *says*; the
    repair gate
    (:func:`repair_generator.select_repairable_failed_vps`) decides
    what may be repaired, and it refuses records whose point the plan
    does not define as well — so ``defaulted`` is not "these will be
    repaired", and neither is ``deliverable_defect`` a count of repair
    tasks. Reading the first as the second is exactly the mistake this
    function exists not to invite.

    **This is a diagnostic entry point, and it says what it is not.**
    It has no production caller: it is the counter a human (or a test)
    reads.  Three limits follow from that, and they are the reason the
    numbers here may not be quoted as anything else:

      * **it counts the history's own verdict, not the repair gate's.**
        There is **no repair count** in what this returns, and there
        cannot be one without the gate's own inputs (the plan's
        definitions, the repair records).  ``by_class`` /
        ``defaulted`` answer "what does the history say", never "how
        many repairs will run";
      * **the classes are judged with the plan in hand.** The plan's
        defined points are read (the same way :func:`save` and
        :func:`reconcile_history` read them), so a record about a point
        the plan does not define reads as ``criterion_defect`` — the
        same口径 the write throat uses.  Without the plan the rule
        stays silent and the record reads as the default;
      * **it is a snapshot of the live view** (or of the whole file
        with ``include_superseded``), taken without settling or
        marking anything — so a record the rules *would* reconcile away
        is counted here before it is reconciled.

    Args:
        plan_dir: the plan's directory — where the history file lives.
        include_superseded: count the reconciled-away records too. The
            default is the **live** view, the one the repair chain
            reads.

    Returns:
        ``{"records": int, "by_class": {...}, "by_source": {...},
        "defaulted": int, "attempt_error_records": int}``.
    """
    plan_dir = Path(plan_dir)
    history = load(plan_dir, include_superseded=include_superseded)
    # The same authority the write throat uses: a record about a point
    # the plan does not define is a criterion defect, not a defect of
    # the deliverable.
    defined_vp_ids = plan_defined_vp_ids(plan_dir)
    by_class: Dict[str, int] = {}
    by_source: Dict[str, int] = {}
    records = 0
    defaulted = 0
    attempt_error_records = 0
    for vp_id, entries in history.items():
        for entry in entries or []:
            records += 1
            failure_class, failure_class_source = classify_failure(
                entry, defined_vp_ids=defined_vp_ids, vp_id=str(vp_id),
            )
            by_class[failure_class] = by_class.get(failure_class, 0) + 1
            by_source[failure_class_source] = (
                by_source.get(failure_class_source, 0) + 1
            )
            if (
                failure_class == DEFAULT_FAILURE_CLASS
                and failure_class_source == DEFAULT_FAILURE_CLASS_SOURCE
            ):
                defaulted += 1
            if _failure_error_class_of(entry):
                attempt_error_records += 1
    return {
        "records": records,
        "by_class": by_class,
        "by_source": by_source,
        "defaulted": defaulted,
        "attempt_error_records": attempt_error_records,
    }


def _load_plan_tasks(db_path: Path, plan_id: str) -> Dict[str, Dict[str, Any]]:
    """``task_id -> row dict`` from ``plan_tasks``; ``{}`` on any failure."""
    try:
        from state_machine.db.connection import open as open_db
        from state_machine.repositories.plan_task_repository import (
            PlanTaskRepository,
        )
    except Exception:
        return {}
    try:
        conn = open_db(Path(db_path))
    except Exception as exc:  # noqa: BLE001
        print(f"[FailureHistory] cannot open state.db for outcomes: {exc}")
        return {}
    try:
        # ``load_all`` decodes the JSON-encoded columns for us (``_decode_field``);
        # raw SQL on this connection returns plain tuples.
        tasks = PlanTaskRepository(conn).load_all(plan_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[FailureHistory] load_all failed for {plan_id}: {exc}")
        return {}
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not isinstance(tasks, dict):
        return {}
    return {
        str(task_id): task
        for task_id, task in tasks.items()
        if isinstance(task, dict)
    }


def load_task_titles(db_path: Path, plan_id: str) -> Dict[str, str]:
    """``task_id -> title`` for every ``plan_tasks`` row of ``plan_id``.

    2026-09-20. Two callers, one read:

    * ``repair_generator.next_repair_seq_base`` needs the ids already
      allocated for the round it is about to emit, so a second batch
      cannot overwrite the first batch's rows.
    * ``repair_generator.cross_store_task_conflicts`` needs the titles
      to notice when ``tasks.json`` and ``plan_tasks`` disagree about
      what an id means.

    Empty dict on any failure — callers degrade to the pre-existing
    behaviour rather than stranding the repair round.
    """
    return {
        task_id: str(task.get("title") or "")
        for task_id, task in _load_plan_tasks(db_path, plan_id).items()
    }


def load_repair_outcomes(
    db_path: Path, plan_id: str,
) -> Dict[str, Dict[str, Any]]:
    """``vp_id -> repair-task execution outcome`` from state.db.

    2026-09-14:
    the second half of the feedback loop is what happened to the repair
    task the previous round GENERATED. Repair tasks live in
    ``plan_tasks`` (the executor reconciles them into the DAG from there —
    they are not in ``tasks.json``), so this reads that table: for every
    row carrying a ``failed_vp_id``, the newest round wins.

    Returns ``{}`` on any failure — the prompt simply omits the block.
    """
    outcomes: Dict[str, Dict[str, Any]] = {}
    for task_id, task in _load_plan_tasks(db_path, plan_id).items():
        vp_id = str(task.get("failed_vp_id") or "")
        if not vp_id:
            continue
        try:
            row_round = int(task.get("round") or 0)
        except (TypeError, ValueError):
            row_round = 0
        previous = outcomes.get(vp_id)
        if previous is not None and previous.get("_round", 0) >= row_round:
            continue
        outcomes[vp_id] = {
            "_round": row_round,
            "repair_task_id": task_id,
            "repair_task_title": str(task.get("title") or "")[:200],
            "repair_test_command": str(task.get("test_command") or "")[:300],
            "repair_status": str(task.get("status") or ""),
            "repair_failure_reason": _clamp_history_text(
                str(task.get("failure_reason") or ""), "repair_failure_reason"
            ),
            "repair_attempt": task.get("attempt"),
        }
    for outcome in outcomes.values():
        outcome.pop("_round", None)
    return outcomes


def seed_from_verdicts(
    verdicts: Sequence[Mapping[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Build a history from state.db's accumulated verdict list.

    ``plan_verification.verdicts`` is append-only across rounds, so its
    order is the attempt order. Verdicts carry no round number, so each
    entry is labelled by its ordinal per VP ("既往失败 #2") rather than
    fabricating a round. Only non-success verdicts become history —
    PASSED entries are noise for a "don't repeat the failed approach"
    prompt.

    Keeps the last :data:`MAX_ENTRIES_PER_VP` failures per VP.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    if not isinstance(verdicts, (list, tuple)):
        return grouped
    for verdict in verdicts:
        if not isinstance(verdict, Mapping):
            continue
        status = str(verdict.get("status", "") or "").upper()
        if status not in ("FAILED", "BLOCKED", "SKIPPED"):
            continue
        vp_id = str(verdict.get("vp_id", "") or "")
        if not vp_id:
            continue
        grouped.setdefault(vp_id, []).append({
            "reason": str(verdict.get("reasons") or ""),
            "evidence": str(verdict.get("evidence") or ""),
        })
    history: Dict[str, List[Dict[str, Any]]] = {}
    for vp_id, failures in grouped.items():
        entries: List[Dict[str, Any]] = []
        for index, failure in enumerate(failures[-MAX_ENTRIES_PER_VP:], start=1):
            entries.append({
                "round": None,
                "label": f"既往失败 #{index}",
                "actual_result": _clamp_history_text(
                    failure["reason"], "actual_result"
                ),
                "evidence": _clamp_history_text(
                    failure["evidence"], "evidence"
                ),
            })
        history[vp_id] = entries
    return history
