"""7주차: MLEvolve의 intra-branch evolution + branch stagnation detection (arXiv 2606.06473 §3.2.2, 식 6, 부록 B, Table 4).
MLEvolve에서 코드로 동작이 확인된 두 장치만 옮긴다.
- 같은 parent(branch)에서 나온 최근 시도를 표로 보여 준다: 바꾼 부분(최상위 정의 이름), 바뀐 답 수, 고친/깨뜨린 문제 수, 판정.
  질문 원문과 patch reason은 넣지 않는다 (validation 과적합 위험, 6주차에 관측한 reason 따라 쓰기).
- 최근 STAGNANT번이 모두 거부되면 다른 부분이나 다른 방식을 요구한다 (MLEvolve evolution_agent.py:69-109의 큰 변경 강제).
- 지금 버전이 어떤 채택 patch들을 거쳐 왔는지(조상 궤적, 최대 ANCESTORS개)도 보여 준다 (search_node.py:412-427).
- 결과만 남기면 틀린 교훈이 굳을 수 있어 원인도 남긴다 (발제 제안 '실서비스' 칸): 깨진 문제의 오류 유형, screen 점수, guard 거부 사유, 바뀐 답 0개.
after_eval이 record()로 바꾼 부분과 오류 유형을 logs/memory.jsonl에 남기고, build_prompt가 render()로 rounds.jsonl의 결과와 round 번호로 합친다."""
from __future__ import annotations
import ast, json
from collections import Counter
from pathlib import Path

STAGNANT = 3          # 같은 parent·블록에서 이만큼 연속 거부되면 정체로 본다
ANCESTORS = 10        # 조상 궤적을 몇 개까지 보여 줄지 (MLEvolve evolution: 조상 최대 10개)
_START: int | None = None   # 이 프로세스(make round 한 번)의 첫 round. 이전 실행의 시도는 표에 넣지 않는다 (짝 비교끼리 섞이지 않게)


def top_level_defs(src: str) -> dict[str, str]:
    """최상위 정의 이름 -> AST 덤프. 줄 번호·주석은 덤프에 들어가지 않으므로 주석만 바꾼 patch는 같게 나온다. SyntaxError는 호출한 쪽이 처리한다."""
    out = {}
    for n in ast.parse(src).body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            key = n.name
        elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            key = n.targets[0].id
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            key = n.target.id
        else:
            key = ast.dump(n)
        out[key] = ast.dump(n)
    return out


def changed_parts(old: str, new: str) -> list[str]:
    """두 블록에서 달라진 최상위 정의 이름. 이름이 없는 문장(식, import 등)은 'other statement'로 묶는다."""
    try:
        a, b = top_level_defs(old), top_level_defs(new)
    except SyntaxError:
        return ["(syntax error)"]
    names = {k if k.isidentifier() else "other statement" for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    return sorted(names)


def _log(ctx) -> Path:
    return Path(ctx.config.get("log", "logs/rounds.jsonl"))


def _memory(ctx) -> Path:
    return _log(ctx).parent / "memory.jsonl"


def record(ctx) -> None:
    """full 평가까지 간 patch가 바꾼 부분을 남긴다 (after_eval에서 부른다).
    shortcut: screen·guard·review에서 끝난 patch는 ctx에 patch가 없어 바꾼 부분이 표에 '?'로 나온다. loop가 ctx에 patch를 넘기면 그때 채운다."""
    if getattr(ctx, "patch", None) is None:
        return
    entry = {"round": ctx.round, "parent": ctx.parent, "block": ctx.block_name, "parts": changed_parts(ctx.block, ctx.patch.content)}
    if getattr(ctx, "after", None):   # 원인: 이 patch가 깨뜨린 문제의 오류 유형 (질문 원문은 남기지 않는다)
        was = {p["id"]: p["correct"] for p in ctx.before["per_problem"]}
        entry["broken_errors"] = dict(Counter(_kind(p["error"]) for p in ctx.after["per_problem"] if not p["correct"] and was.get(p["id"])))
    path = _memory(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def _kind(err: object) -> str:
    """오류를 유형으로 줄인다. 이름이 다른 같은 오류를 묶으려고 두 번째 ':' 뒤(컬럼 이름 등)는 버린다 (diagnose.exec_errors와 같은 규칙)."""
    return ":".join(str(err).split(":")[:2]).strip()


def _kernel_why(e: dict, db_of: dict) -> str | None:
    """kernel_accept가 거부한 이유를 rounds.jsonl 값으로 다시 적는다. 문턱은 고정 파일 loop/kernel.py의 kernel_accept를 읽고 옮긴 것이다
    (그 파일은 ruler로 고정이라 바뀌면 make round가 멈춘다)."""
    from loop.kernel import WIDE_MARGIN
    chg, net, fixed, broken = e.get("changed"), e.get("net"), e.get("fixed_ids") or [], e.get("broken_ids") or []
    if chg is None or net is None or net <= 0:
        return None
    need = (1, 0) if chg <= 3 else (2, 1) if chg <= 12 else (WIDE_MARGIN, None)
    if net < need[0]:
        return f"kernel: {chg} answers changed needs net >= {need[0]}"
    if need[1] is not None and len(broken) > need[1]:
        return f"kernel: {chg} answers changed allows at most {need[1]} broken"
    dbs = {db_of.get(i) for i in fixed}
    if net >= 2 and len(dbs) < 2:
        return f"kernel: fixes must span 2+ databases (all in {next(iter(dbs)) or '?'})"
    return None


def _cause(e: dict, m: dict | None, db_of: dict) -> str:
    """시도 하나가 왜 그런 결과였는지. 정답 SQL·질문 원문은 쓰지 않는다."""
    rb = e.get("rejected_by")
    if rb == "screen" and e.get("screen"):
        s = e["screen"]
        return f"screen {s.get('before')} -> {'run failed' if s.get('after') is None else s.get('after')} of {s.get('n')}"
    reason = e.get("reason") or ""
    if rb in ("guard", "review") and reason.startswith("rejected before evaluation:"):   # loop가 남긴 거부 사유 (Improver의 reason 문장이 아님)
        return reason[len("rejected before evaluation:"):].split(" / ")[0].strip()[:80]
    if e.get("changed") == 0:
        return "no answer changed: the changed code may not run"   # 맞는 수정이 실행되지 않아 효과 0으로 남는 경우가 있다
    errs = (m or {}).get("broken_errors")
    parts = ["broke: " + "; ".join(f"{k} x{n}" for k, n in sorted(errs.items(), key=lambda kv: -kv[1]))] if errs else []
    if rb == "accept" and (why := _kernel_why(e, db_of)):
        parts.append(why)
    return " / ".join(parts) or "-"


def _read(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def attempts(ctx, k: int) -> list[dict]:
    """이 실행에서 같은 parent·같은 블록으로 나온 최근 k개 시도 (오래된 것부터)."""
    global _START
    if _START is None:
        _START = ctx.round
    rows = [e for e in _read(_log(ctx))
            if e.get("round", 0) >= _START and e.get("parent") == ctx.parent and e.get("block") == ctx.block_name]
    mem = {m["round"]: m for m in _read(_memory(ctx))}
    db_of = {i: p.get("db_id") for i, p in (getattr(ctx, "problems", None) or {}).items()}
    return [{**e, "parts": mem.get(e.get("round"), {}).get("parts"), "cause": _cause(e, mem.get(e.get("round")), db_of)} for e in rows[-k:]] if k > 0 else []


def ancestors(ctx) -> list[dict]:
    """지금 parent에 이르기까지 채택된 patch들 (오래된 것부터, 최대 ANCESTORS개). 기록이 없는 commit(v0, champion 복사)에서 멈춘다."""
    rows = _read(_log(ctx))
    by_commit = {e["commit"]: e for e in rows if e.get("commit") and e.get("accepted")}
    mem = {m["round"]: m for m in _read(_memory(ctx))}
    chain, c = [], ctx.parent
    while c in by_commit and len(chain) < ANCESTORS:
        e = by_commit[c]
        chain.append({**e, "parts": mem.get(e.get("round"), {}).get("parts")})
        c = e.get("parent")
    return chain[::-1]


def render(ctx, k: int) -> str:
    rows = attempts(ctx, k)
    chain = ancestors(ctx)
    lines = ["How this version was made (accepted patches, oldest first): "
             + (" -> ".join(f"r{e.get('round')} {e.get('block')} ({', '.join(e['parts']) if e['parts'] else '?'}, net {e.get('net'):+d})" for e in chain)
                if chain else "(no record: starting version)")]
    head = f"Recent attempts on block '{ctx.block_name}' from this version"
    if not rows:
        return "\n".join(lines + [f"{head}: (none yet)"])
    lines += [f"{head} (oldest first):", "round | changed parts | answers changed | fixed / broken | result | cause"]
    for e in rows:
        parts = "?" if e["parts"] is None else (", ".join(e["parts"]) or "(nothing)")
        chg = e.get("changed")
        result = "accepted" if e.get("accepted") else f"rejected by {e.get('rejected_by') or '?'}"
        fb = f"{len(e.get('fixed_ids') or [])} / {len(e.get('broken_ids') or [])}" if chg is not None else "-"
        lines.append(f"r{e.get('round')} | {parts} | {'-' if chg is None else chg} | {fb} | {result} | {e['cause']}")
    last = rows[-STAGNANT:]
    if len(last) == STAGNANT and not any(e.get("accepted") for e in last):
        tried = sorted({p for e in last for p in (e["parts"] or [])})
        lines.append(f"STAGNATION: the last {STAGNANT} attempts were all rejected"
                     + (f" (they changed: {', '.join(tried)})" if tried else "")
                     + ". Do not repeat them. Change a different part, or take a clearly different approach.")
    return "\n".join(lines)


if __name__ == "__main__":   # python -m methods.branch_memory : 가짜 ctx로 확인 (LLM·git 없음)
    import tempfile
    from types import SimpleNamespace

    d = Path(tempfile.mkdtemp())
    cfg = {"log": str(d / "rounds.jsonl")}
    (d / "rounds.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"round": 9, "parent": "P", "block": "code", "changed": 5, "fixed_ids": ["a"], "broken_ids": [], "rejected_by": "accept", "accepted": False},  # 이전 실행
        {"round": 10, "parent": "P", "block": "code", "changed": 5, "net": 3, "fixed_ids": ["a", "b", "c"], "broken_ids": [], "rejected_by": "accept", "accepted": False},
        {"round": 11, "parent": "P", "block": "prompt", "changed": 9, "fixed_ids": [], "broken_ids": ["x"], "rejected_by": "accept", "accepted": False},
        {"round": 12, "parent": "Q", "block": "code", "commit": "P", "net": 1, "changed": 1, "fixed_ids": ["z"], "broken_ids": [], "rejected_by": None, "accepted": True},
        {"round": 13, "parent": "P", "block": "code", "changed": None, "fixed_ids": [], "broken_ids": [], "rejected_by": "screen", "accepted": False, "screen": {"n": 20, "before": 14, "after": 0}},
        {"round": 14, "parent": "P", "block": "code", "changed": 0, "fixed_ids": [], "broken_ids": [], "rejected_by": "accept", "accepted": False},
        {"round": 8, "parent": "V0", "block": "prompt", "commit": "Q", "net": 4, "accepted": True},
        {"round": 16, "parent": "P", "block": "code", "changed": None, "rejected_by": "guard", "accepted": False,
         "reason": "rejected before evaluation: identical to the current block (no change) / identical to the current block"},
        {"round": 15, "parent": "P", "block": "prompt", "rejected_by": "accept", "accepted": False, "reason": "SECRET improver reason"}]) + "\n")
    old = "MAX_ATTEMPTS = 1\n\n\ndef fix(s):\n    return {}\n\n\ndef route(s):\n    return END"
    probs = {i: {"db_id": "music_1"} for i in "abc"}
    mk = lambda rnd, patch=None, block="code", parent="P": SimpleNamespace(config=cfg, round=rnd, parent=parent, block_name=block, block=old, patch=patch, problems=probs)
    assert changed_parts(old, old + "\n# comment") == [] and changed_parts(old, "def route(s") == ["(syntax error)"]
    assert changed_parts(old, old.replace("return END", 'return "fix"') + "\nimport os") == ["other statement", "route"]
    before = {"per_problem": [{"id": "a", "correct": True, "error": None}, {"id": "b", "correct": True, "error": None}, {"id": "c", "correct": False, "error": "result mismatch"}]}
    after = {"per_problem": [{"id": "a", "correct": False, "error": "OperationalError: no such column: T1.x"}, {"id": "b", "correct": False, "error": "result mismatch"},
                             {"id": "c", "correct": False, "error": "result mismatch"}]}
    m10 = mk(10, SimpleNamespace(content=old.replace("return END", 'return "fix"'))); m10.before, m10.after = before, after
    record(m10)
    record(mk(14, SimpleNamespace(content=old.replace("return {}", 'return {"sql": 1}'))))
    record(mk(15))                                                                        # patch가 없는 round는 남기지 않는다
    assert [m["round"] for m in _read(d / "memory.jsonl")] == [10, 14]
    assert _read(d / "memory.jsonl")[0]["broken_errors"] == {"OperationalError: no such column": 1, "result mismatch": 1}   # c는 원래 틀렸으므로 세지 않음
    _START = 10                                                                           # r9는 이전 실행
    out = render(mk(15), 5)
    table = out.split("Recent attempts", 1)[1]
    assert "r9 " not in table and "r11" not in table and "r12" not in table, out          # 이전 실행·다른 블록·다른 parent는 표에서 뺀다
    assert ("r10 | route | 5 | 3 / 0 | rejected by accept | broke: OperationalError: no such column x1; result mismatch x1"
            " / kernel: fixes must span 2+ databases (all in music_1)") in out, out
    assert "r13 | ? | - | - | rejected by screen | screen 14 -> 0 of 20" in out, out      # screen 거부: 바꾼 부분은 모르고 점수는 앎
    assert "r14 | fix | 0 | 0 / 0 | rejected by accept | no answer changed" in out, out
    assert "r16 | ? | - | - | rejected by guard | identical to the current block" in render(mk(17), 8)
    assert "SECRET" not in render(mk(17), 8)                                               # Improver의 reason 문장은 넣지 않는다
    assert out.startswith("How this version was made (accepted patches, oldest first): r8 prompt (?, net +4) -> r12 code (?, net +1)"), out
    assert "STAGNATION: the last 3 attempts were all rejected (they changed: fix)" in out, out   # r13·r16은 바꾼 부분을 모름
    assert "STAGNATION" not in render(mk(15), 2) and render(mk(15), 0).endswith("from this version: (none yet)")
    assert render(mk(15, block="code", parent="Q"), 5).count("\nr1") == 1 and "STAGNATION" not in render(mk(15, parent="Q"), 5)
    k = lambda **kw: _kernel_why({"changed": 5, "net": 2, "fixed_ids": ["a", "x"], "broken_ids": [], **kw}, {"a": "d1", "x": "d2"})
    assert k() is None and k(net=1) == "kernel: 5 answers changed needs net >= 2" and k(net=0) is None
    assert k(broken_ids=["p", "q"]) == "kernel: 5 answers changed allows at most 1 broken"
    assert k(changed=20, net=3) == "kernel: 20 answers changed needs net >= 4" and k(changed=2, net=1, broken_ids=["p"]) == "kernel: 2 answers changed allows at most 0 broken"
    print("branch_memory ok")
