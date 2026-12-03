"""8주차 사다리: 1~7주차 컨셉을 칸마다 하나씩 켠다. LADDER 환경 변수(0~4, 기본 4)로 칸을 고른다.
- L0 빈 starter (config.yaml editable_blocks: [prompt])
- L1 + W4 code 블록 열기 (config.yaml editable_blocks: [prompt, code]) + W6 reachability (build_prompt·diagnose·review_patch)
- L2 + W3 DGM(초반) → W7 elite selection(후반) 탐색 일정 (select_parent)
- L3 + W7 intra-branch evolution: 조상 궤적·같은 parent 시도 표·원인·정체 안내 (build_prompt·after_eval)
- L4 + W4 SKILLS 국소 규칙 + trigger 범위 검사 (build_prompt·review_patch)
사전에 뺀 것(구조상 kernel 조건을 바꾸지 못하거나 다른 장치와 충돌): W4 진단, W5 R-Zero, W6 질문 진단, accept 강화,
W7 UCT·cross-branch reference·aggregation·같은 부분 반복 거부·Planner–Coder·knowledge base."""
from __future__ import annotations
import os

LEVEL = int(os.environ.get("LADDER", "4"))


def on(n: int) -> bool:
    """사다리 n칸 이상이면 참. 칸마다 켜는 장치는 위 docstring."""
    return LEVEL >= n
