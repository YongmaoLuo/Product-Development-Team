"""
PRD Refiner — Review-Correction Loop
=====================================

Revises PRD based on rejected review items. Preserves accepted and skipped
decision points, only modifies rejected ones according to review feedback.
Operates on prd.json structured decision points.
"""

import json
from pathlib import Path
from typing import Optional

from coding_tool import CodingTool, query_json_in_session
from plan_sessions import KEY_PRD, persist_session, persisted_session


REFINER_SYSTEM_PROMPT = """你是一位资深产品经理。你的任务是修订 PRD 文档中**被拒绝的决策点**，保留其他所有决策点不变。

规则：
1. **保留**所有已接受（accepted）和已跳过（skipped）的决策点，原文不动
2. **只修改**被拒绝（rejected）的决策点，根据用户的拒绝原因进行调整
3. 如果用户的拒绝原因涉及方案本身，提供新的 CPEA 分析
4. 如果用户的拒绝原因涉及范围或影响，调整对应内容
5. 保持 CPEA 逻辑链完整：context → problem → evidence → action
6. **保留并更新 `impact` 里的同类扫描结果**：被拒绝的决策点重写时，`impact` 里那一类问题的
   全部出现点（`文件:行号`）必须保留。方案变了、出现点也跟着变了，就按新方案重扫一遍再写回去；
   **不许因为重写这个决策点就把同类扫描结果丢掉** —— 丢掉就等于把「修了一处、其余同类没动」
   这件事重新引入进来。
7. 输出完整的决策点 JSON 对象

输出格式：
{
  "title": "...",
  "context": "...",
  "problem": "...",
  "evidence": "...",
  "action": "...",
  "impact": "...（含同类扫描结果：这一类问题的全部出现点，逐条给出 `文件:行号`）",
  "alternatives": ["..."]
}"""


class PRDRefiner:
    """Revises PRD based on rejected review items."""

    def __init__(self, coding_tool: CodingTool, plan_dir: Path):
        self.coding_tool = coding_tool
        self.plan_dir = Path(plan_dir)
        self.prd_file = self.plan_dir / "prd.json"
        self.review_file = self.plan_dir / "review.json"

    def refine(self) -> dict:
        """Revise PRD based on rejected items. Returns updated PRD dict."""
        prd_data = self._load_prd()
        rejected_items = self._load_rejected_items()

        if not rejected_items:
            return prd_data

        dps = prd_data.get("decision_points", [])
        for item in rejected_items:
            index = item.get("index", 0)
            if index >= len(dps):
                continue

            current_dp = dps[index]
            feedback = item.get("note", "无原因")
            refined_dp = self._refine_single_decision_point(current_dp, feedback)
            if refined_dp:
                refined_dp["index"] = index
                dps[index] = refined_dp

        self._save_prd(prd_data)
        return prd_data

    def _refine_single_decision_point(self, current_dp: dict, feedback: str) -> Optional[dict]:
        """Call AI to refine a single decision point based on feedback."""
        current_text = json.dumps(current_dp, ensure_ascii=False, indent=2)

        prompt = f"""请根据以下用户的反馈，修订 PRD 决策点。

当前决策点：
{current_text}

用户反馈（拒绝原因）：{feedback}

请输出修订后的决策点 JSON 对象，保持 CPEA 格式。"""

        # Re-open the session that generated this PRD. The generation
        # and this refine are two different HTTP requests (and two
        # different processes, across a restart), so the handle the
        # generator held is gone — ``plan_sessions`` carried its id
        # across instead. A plan generated before that file existed, a
        # corrupt sidecar and an id the CLI no longer recognises all
        # arrive here as an *empty* handle, which dispatches the fresh
        # session this method has always dispatched. The prompt is
        # unchanged either way: reuse decides which conversation opens,
        # not what is asked.
        session = persisted_session(self.plan_dir, KEY_PRD)
        try:
            refined_dp = query_json_in_session(
                self.coding_tool, session,
                prompt=prompt,
                system_instruction=REFINER_SYSTEM_PROMPT,
            )
            return refined_dp
        except Exception:
            return None
        finally:
            # Recorded on the failure path too: the tool hands the live
            # id back into the handle at every dispatch, so a round that
            # failed to parse still leaves a session worth re-asking in.
            persist_session(self.plan_dir, KEY_PRD, session)

    def _load_prd(self) -> dict:
        with open(self.prd_file, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save_prd(self, prd_data: dict) -> None:
        with open(self.prd_file, "w", encoding="utf-8") as f:
            json.dump(prd_data, f, ensure_ascii=False, indent=2)

    def _load_rejected_items(self) -> list:
        if not self.review_file.exists():
            return []

        with open(self.review_file, "r", encoding="utf-8") as f:
            review = json.load(f)

        return [
            item for item in review.get("items", [])
            if item.get("status") == "rejected"
        ]
