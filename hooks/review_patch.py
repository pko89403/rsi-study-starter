"""patch를 guard·적용 전에 검토·수정·거부할지. 기본: 그대로 통과. None을 돌려주면 그 patch는 버린다 (rejected_by=review).
7주차(6주차 reachability): route가 늘 END인 채로 실행되지 않는 곳(fix, MAX_ATTEMPTS)만 바꾼 code patch는 답을 하나도 바꾸지 못하므로 평가 전에 버린다."""
from __future__ import annotations
from loop.context import RoundContext
from loop.patch import Patch
from hooks.build_prompt import route_always_end
from methods.branch_memory import top_level_defs


def dead_code_patch(old: str, new: str) -> bool:
    """route가 늘 END인 채로 fix·MAX_ATTEMPTS만 바꾼 patch인지. 문법 오류는 guard가 이유를 남기도록 거르지 않는다 (False)."""
    try:
        a, b = top_level_defs(old), top_level_defs(new)
    except SyntaxError:
        return False
    changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    return route_always_end(new) and changed <= {"fix", "MAX_ATTEMPTS"}


def review_patch(ctx: RoundContext, patch: Patch) -> Patch | None:
    if patch.block == "code" and dead_code_patch(ctx.block, patch.content):
        return None
    return patch


if __name__ == "__main__":   # python -m hooks.review_patch : 가짜 ctx로 확인 (LLM 없음)
    from types import SimpleNamespace
    code = 'MAX_ATTEMPTS = 1\n\n\ndef generate(s):\n    return {}\n\n\ndef fix(s):\n    return {"sql": "a"}\n\n\ndef route(s):\n    return END'
    ctx = SimpleNamespace(block=code, block_name="code")
    dead = code.replace('"a"', '"b"').replace("MAX_ATTEMPTS = 1", "MAX_ATTEMPTS = 3")
    assert review_patch(ctx, Patch("code", dead, "r")) is None                                  # fix·MAX_ATTEMPTS만
    assert review_patch(ctx, Patch("code", code + "\n# c", "r")) is None                       # 주석만
    live = dead.replace("return END", 'return "fix" if not s["result"]["ok"] else END')
    assert review_patch(ctx, Patch("code", live, "r")).content == live                          # route를 바꿈
    gen = code.replace("return {}\n", 'return {"sql": "c"}\n', 1)
    assert review_patch(ctx, Patch("code", gen, "r")).content == gen                            # generate를 바꿈
    assert review_patch(ctx, Patch("code", "def route(s", "r")).content == "def route(s"        # 문법 오류는 guard에
    assert review_patch(ctx, Patch("prompt", "x = 1", "r")).content == "x = 1"                  # 다른 블록은 통과
    print("review_patch ok")
