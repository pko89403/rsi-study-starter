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


def route_always_end(block: str) -> bool:
    """code 블록의 마지막 route 정의가 END만 돌려주는지 (AST로만 읽고 실행하지 않는다). route가 없거나 문법 오류면 False."""
    try:
        body = ast.parse(block).body
    except SyntaxError:
        return False
    fn = next((n for n in reversed(body) if isinstance(n, ast.FunctionDef) and n.name == "route"), None)
    rets = [n for n in ast.walk(fn) if isinstance(n, ast.Return)] if fn else []
    return bool(rets) and all(isinstance(r.value, ast.Name) and r.value.id == "END" for r in rets)


def changed_parts(old: str, new: str) -> list[str]:
    """두 블록에서 달라진 최상위 정의 이름. 이름이 없는 문장(식, import 등)은 'other statement'로 묶는다."""
    try:
        a, b = top_level_defs(old), top_level_defs(new)
    except SyntaxError:
        return ["(syntax error)"]
    names = {k if k.isidentifier() else "other statement" for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    if "SKILLS" in names:   # SKILLS round: review_patch가 붙이는 적용 wrapper는 Improver가 바꾼 부분이 아니다
        names -= {"_base_build_messages", "build_messages"}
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
    if ctx.block_name == "code":
        entry["route_end"] = route_always_end(ctx.block)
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
        if m is None or "parts" not in m:
            return "no answer changed"
        if m.get("route_end") and set(m["parts"]) <= {"fix", "MAX_ATTEMPTS"}:
            return "no answer changed: the changed code never runs (route always returns END)"   # 맞는 수정이 실행되지 않아 효과 0으로 남는다
        return "no answer changed: the change ran but every answer stayed the same"
    errs = (m or {}).get("broken_errors")
    parts = ["broke: " + "; ".join(f"{k} x{n}" for k, n in sorted(errs.items(), key=lambda kv: -kv[1]))] if errs else []
    if rb == "accept" and (why := _kernel_why(e, db_of)):
        parts.append(why)
    return " / ".join(parts) or "-"


def _read(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []


def attempts(ctx, k: int, aspect_of=None) -> list[dict]:
    """이 실행에서 같은 parent·같은 블록으로 나온 최근 k개 시도 (오래된 것부터).
    aspect_of(round) -> str를 주면 블록 안에서도 같은 부분(예: 4b의 SKILLS round와 SYSTEM_PROMPT round)끼리만 센다."""
    global _START
    if _START is None:
        _START = ctx.round
    rows = [e for e in _read(_log(ctx))
            if e.get("round", 0) >= _START and e.get("parent") == ctx.parent and e.get("block") == ctx.block_name
            and (aspect_of is None or aspect_of(e.get("round", 0)) == aspect_of(ctx.round))]
    mem = {m["round"]: m for m in _read(_memory(ctx))}
    db_of = {i: p.get("db_id") for i, p in (getattr(ctx, "problems", None) or {}).items()}
    return [{**e, "parts": mem.get(e.get("round"), {}).get("parts"), "cause": _cause(e, mem.get(e.get("round")), db_of)} for e in rows[-k:]] if k > 0 else []


def ancestors(ctx) -> list[dict]:
    """지금 parent에 이르기까지 거쳐 온 patch들 (오래된 것부터, 최대 ANCESTORS개). 기록이 없는 commit(v0, champion 복사)에서 멈춘다.
    elite selection은 kernel이 거부한 버전 위에도 쌓으므로, 채택 여부와 관계없이 평가된 버전이면 따라간다."""
    rows = _read(_log(ctx))
    by_commit = {e["commit"]: e for e in rows if e.get("commit")}
    mem = {m["round"]: m for m in _read(_memory(ctx))}
    chain, c = [], ctx.parent
    while c in by_commit and len(chain) < ANCESTORS:
        e = by_commit[c]
        chain.append({**e, "parts": mem.get(e.get("round"), {}).get("parts")})
        c = e.get("parent")
    return chain[::-1]


def stagnant(rows: list[dict]) -> bool:
    """MLEvolve의 branch 정체: 최근 STAGNANT번 동안 채택도 개선(net > 0)도 없음 (Table 4)."""
    last = rows[-STAGNANT:]
    return len(last) == STAGNANT and not any(e.get("accepted") or (e.get("net") or 0) > 0 for e in last)


def branch_of(sha: str, parents: dict) -> str:
    """버전이 속한 branch = 뿌리(parent가 없는 버전, 보통 v0) 바로 아래 조상. 뿌리 자신은 자기 branch."""
    path = [sha]
    while parents.get(path[-1]) and len(path) <= len(parents) + 1:
        path.append(parents[path[-1]])
    return path[-2] if len(path) >= 2 else path[-1]


def _archive(ctx) -> dict:
    path = _log(ctx).parent / "archive.json"
    return json.loads(path.read_text()) if path.exists() else {"scores": {}, "parents": {}}


def clones(ctx) -> set[str]:
    """parent와 100문제 SQL이 모두 같은 자식(kernel_accept의 changed == 0). parent의 복제본이라 후보에서 뺀다."""
    return {e["commit"] for e in _read(_log(ctx)) if e.get("commit") and e.get("changed") == 0}


def _lineage(sha: str, parents: dict) -> list[str]:
    """sha와 그 조상들 (sha부터 뿌리까지)."""
    out, c = [], sha
    while c and c not in out:
        out.append(c); c = parents.get(c)
    return out


def side_branches(ctx) -> dict[str, list[str]]:
    """지금 parent 기준의 옆 가지들: {가지 시작 버전: 그 가지의 버전들(점수 순)}.
    옆 가지 = parent의 조상도 자손도 아닌 버전. 조상 줄에서 갈라진 지점 바로 아래 버전으로 묶는다.
    (1차 실행에서 'v0 바로 아래 조상'으로 묶었더니 모든 버전이 한 가지라 참고가 한 번도 켜지지 않았다)"""
    a = _archive(ctx)
    scores, parents, skip = a.get("scores", {}), a.get("parents", {}), clones(ctx)
    line = set(_lineage(ctx.parent, parents))
    groups: dict[str, list[str]] = {}
    for s in sorted(scores, key=lambda s: -scores[s]):
        if s in skip or s in line:
            continue
        path = _lineage(s, parents)
        hit = next((i for i, c in enumerate(path) if c in line), None)
        if hit is not None and path[hit] == ctx.parent:
            continue                                  # parent의 자손: 자기 가지
        key = path[hit - 1] if hit else path[-1]       # 조상 줄 바로 아래 (조상 줄과 안 만나면 그 뿌리)
        groups.setdefault(key, []).append(s)
    return groups


def references(ctx, n: int) -> list[tuple[str, float]]:
    """옆 가지마다 최고 버전 하나씩, 점수 순으로 n개 (MLEvolve cross-branch reference: 다른 branch의 상위 노드)."""
    scores = _archive(ctx).get("scores", {})
    best = sorted((v[0] for v in side_branches(ctx).values()), key=lambda s: -scores[s])
    return [(s, scores[s]) for s in best[:n]]


def _block_at(sha: str, path: str, name: str) -> str | None:
    """commit의 evolve 파일에서 블록 내용을 읽는다 (git show, 읽기만)."""
    import subprocess
    from loop.patch import find_block
    r = subprocess.run(["git", "show", f"{sha}:{path}"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    se = find_block(r.stdout, name)
    return r.stdout[se[0]:se[1]].rstrip("\n") if se else None


def render_references(ctx, n: int, versions: list[tuple[str, float]] | None = None, head: str | None = None) -> str:
    """정체일 때만 부르는 참고 블록. 지금 블록과 같은 것은 뺀다."""
    path = (ctx.config.get("evolve_files") or ["sql_agent/run.py"])[0]
    out = []
    for sha, score in (references(ctx, n) if versions is None else versions):
        src = _block_at(sha, path, ctx.block_name)
        if src and src.strip() != (ctx.block or "").strip():
            out.append(f"--- version {sha} from another branch (validation {score:g}) ---\n{src}")
    if not out:
        return ""
    return ((head or "Reference versions of this block from other branches (read-only). Take ideas that fit, do not copy a whole block:")
            + "\n" + "\n\n".join(out))


# ③ MLEvolve multi-branch aggregation: 전역 정체(GLOBAL_STAGNANT round 연속 채택 없음)면 가지별 최고 버전을 합친 새 버전을 요구한다.
# MLEvolve 코드는 이 판정이 늘 참이라 시간 조건(6~10시간)으로 최대 2번 켜진다 (7주차 발제 노트). 여기서는 판정을 실제로 하고 횟수만 같게 둔다
GLOBAL_STAGNANT = 6
AGG_MAX = 2
AGG_BRANCHES = 3


def _agg_log(ctx) -> Path:
    return _log(ctx).parent / "aggregation.jsonl"


def aggregation_due(ctx) -> bool:
    """이 실행에서 마지막 채택(또는 마지막 aggregation) 뒤로 GLOBAL_STAGNANT round가 지났고, aggregation이 AGG_MAX번 미만이면 참."""
    global _START
    if _START is None:
        _START = ctx.round
    rows = [e for e in _read(_log(ctx)) if _START <= e.get("round", 0) < ctx.round]   # 이번 round 이전 기록만
    done = sorted({m["round"] for m in _read(_agg_log(ctx)) if m.get("round", 0) >= _START and m["round"] != ctx.round})
    if ctx.round in {m["round"] for m in _read(_agg_log(ctx))}:
        return True                                   # 같은 round에서 build_prompt를 다시 부른 경우 (resample)
    if len(done) >= AGG_MAX:
        return False
    since = max([e["round"] for e in rows if e.get("accepted")] + done + [_START - 1])
    return sum(1 for e in rows if e["round"] > since) >= GLOBAL_STAGNANT


def render_aggregation(ctx) -> str:
    """가지별 최고 버전(지금 parent 포함)의 같은 블록을 보여 주고 합치라고 요구한다. 보여 줄 다른 가지가 없으면 빈 문자열."""
    scores = _archive(ctx).get("scores", {})
    others = sorted((v[0] for v in side_branches(ctx).values()), key=lambda s: -scores[s])[:AGG_BRANCHES - 1]
    if not others:
        return ""
    body = render_references(ctx, 0, [(s, scores[s]) for s in others],
                             "AGGREGATION: no version was accepted for a while. Below are the best versions of this block from other branches. "
                             "Write ONE new version of this block that combines what the current block and these versions do well. "
                             "Keep changes that each of them needs; do not just copy one of them:")
    if body:
        with open(_agg_log(ctx), "a") as f:
            f.write(json.dumps({"round": ctx.round, "parent": ctx.parent, "block": ctx.block_name, "with": others}) + "\n")
    return body


def render(ctx, k: int, aspect_of=None) -> str:
    rows = attempts(ctx, k, aspect_of)
    chain = ancestors(ctx)
    step = lambda e: (f"r{e.get('round')} {e.get('block')} ({', '.join(e['parts']) if e['parts'] else '?'}, "
                      f"net {'?' if e.get('net') is None else format(e.get('net'), '+d')}"
                      + ("" if e.get("accepted") else f", rejected by {e.get('rejected_by') or '?'} but built on") + ")")
    lines = ["How this version was made (patches it is built on, oldest first): "
             + (" -> ".join(step(e) for e in chain) if chain else "(no record: starting version)")]
    head = f"Recent attempts on block '{ctx.block_name}'" + (f" ({aspect_of(ctx.round)} part)" if aspect_of else "") + " from this version"
    if not rows:
        return "\n".join(lines + [f"{head}: (none yet)"])
    lines += [f"{head} (oldest first):", "round | changed parts | answers changed | fixed / broken | result | cause"]
    for e in rows:
        parts = "?" if e["parts"] is None else (", ".join(e["parts"]) or "(nothing)")
        chg = e.get("changed")
        result = "accepted" if e.get("accepted") else f"rejected by {e.get('rejected_by') or '?'}"
        fb = f"{len(e.get('fixed_ids') or [])} / {len(e.get('broken_ids') or [])}" if chg is not None else "-"
        lines.append(f"r{e.get('round')} | {parts} | {'-' if chg is None else chg} | {fb} | {result} | {e['cause']}")
    # validation을 올렸지만 kernel이 거부한 시도는 정체가 아니다. 버리지 말고 거부 원인을 채우라고 알린다
    blocked = [e for e in rows if (e.get("net") or 0) > 0 and not e.get("accepted")]
    if blocked:
        e = blocked[-1]
        lines.append(f"IMPROVED BUT REJECTED: r{e.get('round')} raised validation (net {e.get('net'):+d}, fixed {len(e.get('fixed_ids') or [])}, "
                     f"broke {len(e.get('broken_ids') or [])}) but was rejected by {e.get('rejected_by') or '?'}: {e['cause']}. "
                     "Keep that change and add what the rule needs. Do not drop it.")
    # MLEvolve의 branch 정체: 최근 STAGNANT번 동안 개선(net > 0)이 없음 (Table 4). 거부 여부가 아니라 점수로 판정한다
    last = rows[-STAGNANT:]
    if stagnant(rows):
        tried = sorted({p for e in last for p in (e["parts"] or [])})
        lines.append(f"STAGNATION: none of the last {STAGNANT} attempts raised validation"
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
    assert changed_parts("x = 1", "x = 1\nSKILLS = [1]\n_base_build_messages = 2\ndef build_messages(q):\n    return 1") == ["SKILLS"]   # wrapper는 뺌
    assert changed_parts("def build_messages(q):\n    return 0", "def build_messages(q):\n    return 1") == ["build_messages"]   # SKILLS 없으면 그대로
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
    assert out.startswith("How this version was made (patches it is built on, oldest first): r8 prompt (?, net +4) -> r12 code (?, net +1)"), out
    assert "r14 | fix | 0 | 0 / 0 | rejected by accept | no answer changed: the changed code never runs" in out, out   # parent의 route가 늘 END
    # 거부된 버전 위에 쌓은 계보: V0 -> R1(거부, commit G) -> R4(채택, commit H)
    d5 = Path(tempfile.mkdtemp())
    (d5 / "rounds.jsonl").write_text(json.dumps({"round": 1, "parent": "V0", "block": "prompt", "commit": "G", "net": 2, "accepted": False, "rejected_by": "accept"}) + "\n"
                                     + json.dumps({"round": 4, "parent": "G", "block": "code", "commit": "H", "net": 3, "accepted": True}) + "\n")
    o5 = render(SimpleNamespace(config={"log": str(d5 / "rounds.jsonl")}, round=5, parent="H", block_name="code"), 5)
    assert o5.startswith("How this version was made (patches it is built on, oldest first): r1 prompt (?, net +2, rejected by accept but built on) -> r4 code (?, net +3)"), o5
    # 바뀐 답 0개: route가 이미 fix로 보내는 버전에서 route를 또 고친 경우
    live = old.replace("return END", 'return "fix"')
    assert _cause({"changed": 0}, {"parts": ["route"], "route_end": False}, {}) == "no answer changed: the change ran but every answer stayed the same"
    assert _cause({"changed": 0}, {"parts": ["fix"], "route_end": True}, {}).endswith("never runs (route always returns END)")
    assert _cause({"changed": 0}, None, {}) == "no answer changed" and not route_always_end(live) and route_always_end(old)
    assert "STAGNATION: none of the last 3 attempts raised validation (they changed: fix)" in out, out   # r13·r16은 바꾼 부분을 모름
    assert "IMPROVED BUT REJECTED: r10 raised validation (net +3, fixed 3, broke 0) but was rejected by accept: " in out, out
    assert "fixes must span 2+ databases (all in music_1). Keep that change" in out, out
    assert "STAGNATION" not in render(mk(15), 2) and render(mk(15), 0).endswith("from this version: (none yet)")
    assert render(mk(15, block="code", parent="Q"), 5).count("\nr1") == 1 and "STAGNATION" not in render(mk(15, parent="Q"), 5)
    # 최근 3번 안에 net > 0이 있으면 정체가 아니다. aspect_of를 주면 블록 안의 부분끼리만 센다
    d2 = Path(tempfile.mkdtemp()); cfg2 = {"log": str(d2 / "rounds.jsonl")}
    (d2 / "rounds.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"round": 21, "parent": "P", "block": "prompt", "changed": 4, "net": 2, "fixed_ids": ["a", "b"], "broken_ids": [], "rejected_by": "accept", "accepted": False},
        {"round": 22, "parent": "P", "block": "prompt", "changed": None, "rejected_by": "screen", "accepted": False, "screen": {"n": 20, "before": 14, "after": 9}},
        {"round": 23, "parent": "P", "block": "prompt", "changed": 9, "net": -1, "fixed_ids": [], "broken_ids": ["x"], "rejected_by": "accept", "accepted": False},
        {"round": 24, "parent": "P", "block": "prompt", "changed": 0, "net": 0, "fixed_ids": [], "broken_ids": [], "rejected_by": "accept", "accepted": False}]) + "\n")
    m2 = lambda rnd: SimpleNamespace(config=cfg2, round=rnd, parent="P", block_name="prompt", problems={"a": {"db_id": "d1"}, "b": {"db_id": "d1"}})
    _START = 21
    o2 = render(m2(25), 5)
    assert "STAGNATION" in o2 and "IMPROVED BUT REJECTED: r21" in o2, o2                 # 마지막 3개(r22~24)에 개선 없음
    o3 = render(m2(24), 5)   # r24는 아직 없다고 치면 마지막 3개에 r21(net +2)이 들어감
    (d2 / "rounds.jsonl").write_text("\n".join(l for l in (d2 / "rounds.jsonl").read_text().splitlines() if '"round": 24' not in l) + "\n")
    o3 = render(m2(24), 5)
    assert "STAGNATION" not in o3 and "IMPROVED BUT REJECTED: r21" in o3, o3
    odd = lambda r: "skills" if r % 2 else "prompt"                                        # 홀수 round = SKILLS 부분이라고 가정
    o4 = render(m2(25), 5, odd)
    assert "(skills part)" in o4 and "r21 |" in o4 and "r23 |" in o4 and "r22 |" not in o4, o4
    par = {"A": "V0", "A2": "A", "B": "V0", "B2": "B", "C": "V0"}
    assert branch_of("A2", par) == "A" and branch_of("A", par) == "A" and branch_of("V0", par) == "V0"
    d3 = Path(tempfile.mkdtemp())
    (d3 / "archive.json").write_text(json.dumps({"scores": {"V0": 68, "A": 70, "A2": 72, "B": 71, "B2": 73, "C": 69}, "parents": par}))
    (d3 / "rounds.jsonl").write_text(json.dumps({"round": 1, "commit": "B2", "changed": 0}) + "\n")   # B2는 복제본
    m3 = SimpleNamespace(config={"log": str(d3 / "rounds.jsonl")}, parent="A2")
    assert references(m3, 2) == [("B", 71), ("C", 69)], references(m3, 2)               # 자기 가지·복제본(B2)·조상(A, V0) 제외, 가지마다 하나
    assert references(SimpleNamespace(config=m3.config, parent="A"), 5) == [("B", 71), ("C", 69)]   # A2는 A의 자손이라 빠짐
    # 한 줄기 트리에서도 옆 가지를 찾는다: V0 -> X -> Y -> P, X -> S1 (73), Y -> S2 (75), P -> D (자손)
    d4 = Path(tempfile.mkdtemp())
    (d4 / "archive.json").write_text(json.dumps({"scores": {"V0": 69, "X": 73, "Y": 75, "P": 77, "S1": 73, "S2": 75, "S2b": 74, "D": 77},
                                                  "parents": {"X": "V0", "Y": "X", "P": "Y", "S1": "X", "S2": "Y", "S2b": "S2", "D": "P"}}))
    (d4 / "rounds.jsonl").write_text("")
    m4 = SimpleNamespace(config={"log": str(d4 / "rounds.jsonl")}, parent="P", round=10)
    assert side_branches(m4) == {"S2": ["S2", "S2b"], "S1": ["S1"]}, side_branches(m4)
    assert references(m4, 5) == [("S2", 75), ("S1", 73)]
    # aggregation: 6 round 연속 채택 없음 → 켜짐, 최대 2번
    _START = 1
    (d4 / "rounds.jsonl").write_text("".join(json.dumps({"round": r, "accepted": r == 2}) + "\n" for r in range(1, 9)))
    assert aggregation_due(SimpleNamespace(config=m4.config, round=9)), "r3~r8: 6 round 동안 채택 없음"
    (d4 / "rounds.jsonl").write_text("".join(json.dumps({"round": r, "accepted": r == 4}) + "\n" for r in range(1, 9)))
    assert not aggregation_due(SimpleNamespace(config=m4.config, round=9)), "r5~r8: 4 round뿐"
    (d4 / "rounds.jsonl").write_text("".join(json.dumps({"round": r, "accepted": False}) + "\n" for r in range(1, 30)))
    (d4 / "aggregation.jsonl").write_text(json.dumps({"round": 7}) + "\n" + json.dumps({"round": 14}) + "\n")
    assert not aggregation_due(SimpleNamespace(config=m4.config, round=30)), "최대 2번"
    assert aggregation_due(SimpleNamespace(config=m4.config, round=14)), "같은 round 재호출은 그대로"
    (d4 / "aggregation.jsonl").write_text(json.dumps({"round": 7}) + "\n")
    assert not aggregation_due(SimpleNamespace(config=m4.config, round=12)) and aggregation_due(SimpleNamespace(config=m4.config, round=14))   # 마지막 aggregation 뒤로 6 round
    assert stagnant([{"net": 0}, {"net": None}, {"net": -1}]) and not stagnant([{"net": 2}, {"net": 0}, {"net": -1}]) and not stagnant([{"net": 0}])
    k = lambda **kw: _kernel_why({"changed": 5, "net": 2, "fixed_ids": ["a", "x"], "broken_ids": [], **kw}, {"a": "d1", "x": "d2"})
    assert k() is None and k(net=1) == "kernel: 5 answers changed needs net >= 2" and k(net=0) is None
    assert k(broken_ids=["p", "q"]) == "kernel: 5 answers changed allows at most 1 broken"
    assert k(changed=20, net=3) == "kernel: 20 answers changed needs net >= 4" and k(changed=2, net=1, broken_ids=["p"]) == "kernel: 2 answers changed allows at most 0 broken"
    print("branch_memory ok")
