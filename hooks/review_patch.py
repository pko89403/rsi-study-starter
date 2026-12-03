"""patch를 guard·적용 전에 검토·수정·거부할지. 기본: 그대로 통과. None을 돌려주면 그 patch는 버린다 (rejected_by=review).
8주차 사다리 (methods/ladder.py). 두 장치는 대상 블록이 달라 충돌하지 않는다.
- L1 W6 reachability (code 블록): route가 늘 END인 채로 실행되지 않는 곳(fix, MAX_ATTEMPTS)만 바꾼 patch는 답을 하나도 바꾸지 못하므로 버린다.
- L4 W4 SKILLS (prompt 블록): SKILLS round에는 SKILLS 목록만 받고 나머지는 parent 그대로, 나머지 round에는 SKILLS 밖만 받고 parent의 SKILLS를 다시 넣는다.
  흔한 단어 trigger(validation 질문의 TRIGGER_MAX 넘게 걸리는 phrase)는 뺀다: 국소 규칙이 넓게 퍼지면 바뀐 답이 많아져 kernel 문턱이 올라간다."""
from __future__ import annotations
import ast
from loop.context import RoundContext
from loop.patch import Patch
from hooks.build_prompt import aspect, route_always_end, split_block
from methods import ladder
from methods.branch_memory import top_level_defs

TRIGGER_MAX = 0.2   # W4 Trigger precision: 이 비율 넘는 validation 질문에 걸리는 phrase는 흔한 단어로 본다

# prompt 블록의 build_messages 결과의 system message에 발동한 rule을 붙인다 (4주차 4b와 같음)
APPLY = '''
_base_build_messages = build_messages


def build_messages(question: str, schema: str, fewshot: list[dict]) -> list[dict]:
    msgs = _base_build_messages(question, schema, fewshot)
    rules = [k["rule"] for k in SKILLS if any(w in question.lower() for w in k["when"])]
    if rules:
        msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\\n" + "\\n".join(rules)}
    return msgs'''


def dead_code_patch(old: str, new: str) -> bool:
    """route가 늘 END인 채로 fix·MAX_ATTEMPTS만 바꾼 patch인지. 문법 오류는 guard가 이유를 남기도록 거르지 않는다 (False)."""
    try:
        a, b = top_level_defs(old), top_level_defs(new)
    except SyntaxError:
        return False
    changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    return route_always_end(new) and changed <= {"fix", "MAX_ATTEMPTS"}


def _last_skills(src: str) -> object:
    """src의 마지막 SKILLS 리터럴. 없으면 None. 읽을 수 없으면 ValueError·SyntaxError·TypeError."""
    found = None
    for n in ast.parse(src).body:
        target = n.targets[0] if isinstance(n, ast.Assign) else n.target if isinstance(n, ast.AnnAssign) else None
        if isinstance(target, ast.Name) and target.id == "SKILLS" and n.value is not None:
            found = ast.literal_eval(n.value)
    return found


def _valid(skills: object) -> bool:
    return isinstance(skills, list) and all(
        isinstance(k, dict) and isinstance(k.get("rule"), str) and k["rule"].strip()
        and isinstance(k.get("when"), list) and k["when"] and all(isinstance(w, str) and w.strip() for w in k["when"])
        for k in skills)


def narrow(skills: list[dict], questions: list[str]) -> list[dict]:
    """흔한 phrase를 뺀다. phrase가 하나도 남지 않은 skill은 버린다. 질문 목록이 비면 그대로 둔다."""
    if not questions:
        return skills
    rate = lambda w: sum(w in q for q in questions) / len(questions)
    out = []
    for k in skills:
        when = [w for w in k["when"] if rate(w) <= TRIGGER_MAX]
        if when:
            out.append({"when": when, "rule": k["rule"]})
    return out


def _join(core: str, skills_line: str | None) -> str:
    return core if not skills_line else f"{core}\n\n{skills_line}\n{APPLY}"


def review_patch(ctx: RoundContext, patch: Patch) -> Patch | None:
    if patch.block == "code":
        return None if ladder.on(1) and dead_code_patch(ctx.block, patch.content) else patch
    if patch.block != "prompt" or not ladder.on(4):
        return patch
    try:
        core_old, skills_old = split_block(ctx.block)
        if aspect(ctx) == "skills":
            skills = _last_skills(patch.content)
            if not _valid(skills):
                return None   # SKILLS가 없거나 형식이 틀린 patch는 평가하지 않는다
            # when은 question.lower()에서 찾으므로 소문자로 맞춘다
            skills = [{"when": [w.strip().lower() for w in k["when"]], "rule": k["rule"].strip()} for k in skills]
            skills = narrow(skills, [p["question"].lower() for p in (getattr(ctx, "problems", None) or {}).values()])
            if not skills:
                return None   # 남은 skill이 없음: 모두 흔한 단어 trigger였다
            body = _join(core_old, f"SKILLS = {skills!r}")
        else:
            core_new, _ = split_block(patch.content)
            body = _join(core_new, skills_old)
    except (SyntaxError, ValueError, TypeError):
        return None
    if body.strip() == ctx.block.strip():
        return None   # 이번 round가 고칠 부분이 parent와 같다
    return Patch(patch.block, body, patch.reason)


if __name__ == "__main__":   # python -m hooks.review_patch : 가짜 ctx로 확인 (LLM 없음)
    from types import SimpleNamespace
    # L1: route가 늘 END면 fix·MAX_ATTEMPTS만 바꾼 code patch는 거부
    code = 'MAX_ATTEMPTS = 1\n\n\ndef generate(s):\n    return {}\n\n\ndef fix(s):\n    return {"sql": "a"}\n\n\ndef route(s):\n    return END'
    cctx = SimpleNamespace(block=code, block_name="code", round=2, config={"editable_blocks": ["prompt", "code"]}, problems={})
    dead = code.replace('"a"', '"b"').replace("MAX_ATTEMPTS = 1", "MAX_ATTEMPTS = 3")
    live = dead.replace("return END", 'return "fix" if not s["result"]["ok"] else END')
    ladder.LEVEL = 0
    assert review_patch(cctx, Patch("code", dead, "r")).content == dead                        # L0: 그대로 통과
    ladder.LEVEL = 1
    assert review_patch(cctx, Patch("code", dead, "r")) is None                                # fix·MAX_ATTEMPTS만
    assert review_patch(cctx, Patch("code", code + "\n# c", "r")) is None                      # 주석만
    assert review_patch(cctx, Patch("code", live, "r")).content == live                        # route를 바꿈
    assert review_patch(cctx, Patch("code", "def route(s", "r")).content == "def route(s"      # 문법 오류는 guard에
    # L4: SKILLS round / 나머지 round (블록 2개면 round 1·2 = SKILLS 순번, 3·4 = 나머지 순번)
    base = 'SYSTEM_PROMPT = "S"\nFEWSHOT_IDS: list[str] = []\n\n\ndef build_messages(question: str, schema: str, fewshot: list[dict]) -> list[dict]:\n    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": question}]'
    qs = {str(i): {"question": q} for i, q in enumerate(["how many cars", "list the names", "show the names", "what is the average age", "list all ids"])}
    import json, tempfile
    from pathlib import Path
    log = Path(tempfile.mkdtemp()) / "rounds.jsonl"   # r1은 첫 prompt round(SKILLS), r3은 두 번째 prompt round(나머지)
    log.write_text(json.dumps({"round": 1, "block": "prompt"}) + "\n" + json.dumps({"round": 2, "block": "code"}) + "\n")
    pctx = lambda block, rnd: SimpleNamespace(block=block, block_name="prompt", round=rnd, config={"editable_blocks": ["prompt", "code"], "log": str(log)}, problems=qs)
    run = lambda src: (exec(src, g := {}), g)[1]
    assert review_patch(pctx(base, 1), Patch("prompt", 'SYSTEM_PROMPT = "x"', "r")).content == 'SYSTEM_PROMPT = "x"'   # L1: prompt는 그대로
    ladder.LEVEL = 4
    sk = 'SKILLS = [{"when": ["How many", "the names"], "rule": "Use COUNT(*)."}, {"when": ["list"], "rule": "Q"}]'
    out = review_patch(pctx(base, 1), Patch("prompt", 'SYSTEM_PROMPT = "changed"\n' + sk, "r"))
    g = run(out.content)
    assert g["SYSTEM_PROMPT"] == "S"                                                           # SKILLS 밖 변경은 버림
    assert g["SKILLS"] == [{"when": ["how many"], "rule": "Use COUNT(*)."}], g["SKILLS"]      # 'the names'(2/5)·'list'(2/5) > 0.2 → 뺌
    assert g["build_messages"]("how many cars?", "", [])[0]["content"] == "S\nUse COUNT(*)."
    assert g["build_messages"]("list cars", "", [])[0]["content"] == "S"
    assert review_patch(pctx(base, 1), Patch("prompt", 'SKILLS = [{"when": ["list"], "rule": "Q"}]', "r")) is None   # 흔한 trigger뿐
    assert review_patch(pctx(base, 1), Patch("prompt", 'SYSTEM_PROMPT = "x"', "r")) is None                         # SKILLS 없음
    p = review_patch(pctx(out.content, 3), Patch("prompt", 'SYSTEM_PROMPT = "T"\n' + base.split("\n", 1)[1] + '\nSKILLS = []', "r"))
    g = run(p.content)
    assert g["SYSTEM_PROMPT"] == "T" and g["SKILLS"] == [{"when": ["how many"], "rule": "Use COUNT(*)."}]   # parent SKILLS 유지
    assert p.content.count("_base_build_messages =") == 1
    assert review_patch(pctx(out.content, 3), Patch("prompt", out.content, "r")) is None       # 나머지 부분이 같음
    assert review_patch(pctx(base, 3), Patch("prompt", "SYSTEM_PROMPT = (", "r")) is None      # 문법 오류
    assert narrow([{"when": ["a"], "rule": "r"}], []) == [{"when": ["a"], "rule": "r"}]
    # 교대: prompt round가 몰려도 번갈아 온다 (round 번호와 무관)
    log.write_text("".join(json.dumps({"round": r, "block": b}) + "\n" for r, b in [(1, "prompt"), (2, "prompt"), (3, "prompt"), (4, "code")]))
    seq = [aspect(pctx(base, r)) for r in (1, 2, 3, 4, 5)]   # r5 앞에는 prompt round 3개
    assert seq[:3] == ["skills", "prompt", "skills"] and seq[4] == "prompt", seq
    assert aspect(SimpleNamespace(block="", block_name="code", round=5, config=pctx(base, 5).config)) == "prompt"
    print("review_patch ok")
