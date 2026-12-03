"""평가 뒤 무엇을 기록·축적할지. 7주차: patch가 바꾼 부분(최상위 정의 이름)과 깨뜨린 문제의 오류 유형을 logs/memory.jsonl에 남긴다.
build_prompt가 이 기록과 rounds.jsonl을 합쳐 같은 parent의 최근 시도 표를 만든다 (methods/branch_memory.py)."""
from loop.context import RoundContext
from methods import branch_memory


def after_eval(ctx: RoundContext) -> None:
    branch_memory.record(ctx)
