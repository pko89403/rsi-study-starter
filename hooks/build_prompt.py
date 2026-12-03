"""Improver LLM에 무엇을 줄지. 기본: 규칙 + 대상 블록 계약 + few-shot pool 예시 + 대상 블록 + 진단 + 틀린 문제 + 지난 log 5줄.
8주차 사다리 (methods/ladder.py): L1 W6 reachability 계약 / L3 W7 같은 parent 시도 표(기본 log 대신) / L4 W4 SKILLS 계약·SKILLS와 나머지 교대.

KNOBS: 이 hook에서 Improver가 조절해도 되는 파라미터(KNOBS) (이름: (타입, 범위, 기본값)). 값은 ctx.improver로 들어온다.
참가자가 method를 넣을 때 그 method의 파라미터를 여기에 더하면, Improver가 make meta-propose로 값을 다듬는다.
"""
from __future__ import annotations
import ast, json, os, random
from types import SimpleNamespace
from pathlib import Path
from loop.context import RoundContext
from methods import branch_memory, ladder   # W7 MLEvolve intra-branch evolution, 8주차 사다리

KNOBS = {
    "n_wrong": ("int", 3, 20, 10),       # 보여 줄 틀린 문제 수
    "show_pool": ("int", 0, 20, 12),     # 보여 줄 few-shot pool 후보 수
    "guidance": ("str", 400, ""),        # patch 작성 지침 한두 문장
    "k_recent": ("int", 0, 8, 5),        # 7주차: 같은 parent의 최근 시도를 몇 개 보여 줄지. 0이면 기본 loop의 "Recent rounds"
}
KNOB_DOCS = {   # Improver LLM이 읽는 파라미터 설명
    "n_wrong": "how many wrong validation examples (question, predicted SQL, error) the patch prompt shows",
    "show_pool": "how many few-shot pool candidates (id, db, question) the patch prompt lists for choosing FEWSHOT_IDS",
    "guidance": "an instruction sentence added to the patch prompt telling the patch writer how to write patches",
    "k_recent": "how many recent attempts from the same parent version the patch prompt shows as a table (changed parts, answers changed, fixed/broken, result, cause); 0 shows the plain recent log instead",
}


def knob(ctx: RoundContext, name: str):
    return (ctx.improver or {}).get(name, KNOBS[name][-1])


# 이번 round에 겨냥할 오답 유형: any / exec_error / mismatch / rotate(round마다 번갈아).
# 보통은 hooks/on_round_start.py가 round마다 골라 ctx.improver["target_error_class"]에 넣는다. 이 값은 SELF_SELECT=False일 때만 쓰인다.
# KNOBS가 아닌 이유: make meta-eval은 on_round_start를 돌리지 않아, 이 값을 바꿔도 실제 round와 다른 효과를 재게 된다.
TARGET_ERROR_CLASS = "any"


def target(ctx: RoundContext) -> str:
    t = (ctx.improver or {}).get("target_error_class", TARGET_ERROR_CLASS)
    return ["exec_error", "mismatch"][ctx.seed % 2] if t == "rotate" else t


def target_wrong(ctx: RoundContext) -> list[dict]:
    """겨냥한 유형의 오답 (없으면 전체 오답). exec_error = 실행 실패, mismatch = 실행됐지만 결과가 다름."""
    wrong = [p for p in ctx.before["per_problem"] if not p["correct"]]
    t = target(ctx)
    if t == "any":
        return wrong
    pick = [p for p in wrong if (p["error"] == "result mismatch") == (t == "mismatch")]
    return pick or wrong

CONTRACTS = {
    "prompt": """Block 'prompt' (sql_agent/run.py). How it is used by code outside the block, which you cannot change:
- FEWSHOT_IDS: list of ids from data/fewshot_pool.json. The outside code loads them and passes them to
  build_messages(question, schema, fewshot) as `fewshot`: a list of dicts with keys "question", "schema", "sql".
  You do NOT need to read any file. Never use open(), os, subprocess, or imports inside the block.
- build_messages must return a list of chat messages (dicts with "role" and "content").
- The model answering is small; keep the prompt short and concrete.""",
    "code": """Block 'code' (sql_agent/run.py): the bodies of the SQL agent's graph nodes. The wiring is FIXED outside the block:
  START -> select_schema -> generate -> execute -> route -> ("fix" -> execute again | END)
- Keep these top-level names: MAX_ATTEMPTS (int), select_schema(s), generate(s), fix(s), route(s).
- s is the agent state dict with keys: question, schema, db_id, fewshot, sql, result, attempts.
  A node returns a dict with only the keys it changes. route(s) returns the string "fix" or END.
- execute (outside the block) runs s["sql"] on this problem's database and sets s["result"] = {"ok": bool, "rows": [...], "error": str|None}.
  It does not know the gold answer.
- ask(messages) -> str calls the LLM. Names available without import: END, ask, build_messages, extract_sql.
- v0: select_schema returns {} (no change) and route always returns END (no retry). Keep the block under ~40 lines.
- The graph does not read MAX_ATTEMPTS. It has an effect only if route checks it. Outside the block, fix runs at most 5 times per question.""",
    # W4 SkillAxe (4주차 4b): trigger에 걸린 질문에만 붙는 국소 규칙. 바뀐 답이 적어 kernel 문턱이 낮다 (L4)
    "skills": """Block 'prompt' (sql_agent/run.py). This round you can change only the skill list SKILLS.
- Write your patch as one line, the full new list:
      SKILLS = [{"when": ["phrase", "other phrase"], "rule": "what the SQL agent must do for such questions"}]
  The loop keeps only this list. It ignores every other change (SYSTEM_PROMPT, build_messages, FEWSHOT_IDS stay as they are).
- A skill adds its rule to the system message only for questions whose lowercase text contains one of its "when" phrases,
  so other answers stay unchanged.
- Take the phrases from the wrong questions below, and choose words that mark a type of question (for example "average", "for each",
  "more than"). Do not use words that most questions contain, and do not copy a whole question.
- The rule must say what to do in SQL for that type of question. Do not repeat what SYSTEM_PROMPT already says.
- If the current block has SKILLS, write the full new list: keep the skills that help, change or remove the others, add new ones.
- The model answering is small; keep each rule short and concrete.""",
}
SKILLS_KEPT = """
- This round you change SYSTEM_PROMPT, FEWSHOT_IDS or build_messages. The skill list SKILLS and the code that applies it
  are kept by the loop as they are: do not write them."""


def aspect(ctx: RoundContext) -> str:
    """L4에서 prompt 블록의 이번 round 부분: "skills" 또는 "prompt". L4 미만이거나 code round면 늘 "prompt".
    블록은 on_round_start(UCB1)가 고르므로 prompt round가 몰릴 수 있다. 그래서 round 번호가 아니라
    이 round 앞에 있었던 prompt round 수의 홀짝으로 정한다 (0, 2, 4번째 prompt round = SKILLS). 같은 round에서 다시 불러도 값이 같다."""
    if not (ladder.on(4) and ctx.block_name == "prompt"):
        return "prompt"
    log = Path(((getattr(ctx, "config", None) or {}).get("log")) or "logs/rounds.jsonl")
    rows = [json.loads(l) for l in log.read_text().splitlines() if l.strip()] if log.exists() else []
    before = sum(1 for e in rows if e.get("block") == "prompt" and e.get("round", 0) < ctx.round)
    return "skills" if before % 2 == 0 else "prompt"


def split_block(src: str) -> tuple[str, str | None]:
    """prompt 블록을 (나머지, 마지막 SKILLS 정의 줄)로 나눈다. SKILLS 적용 wrapper(_base_build_messages)는 버리고,
    build_messages가 여러 번 정의돼 있으면 마지막 것만 남긴다. SyntaxError는 호출한 쪽이 처리한다."""
    lines, drop, skills, defs = src.splitlines(), set(), None, []
    for n in ast.parse(src).body:
        span = set(range(n.lineno - 1, n.end_lineno))
        target = n.targets[0] if isinstance(n, ast.Assign) else n.target if isinstance(n, ast.AnnAssign) else None
        name = target.id if isinstance(target, ast.Name) else None
        if name == "SKILLS":
            skills = "\n".join(lines[n.lineno - 1:n.end_lineno]); drop |= span
        elif name == "_base_build_messages":
            drop |= span
        elif isinstance(n, ast.FunctionDef) and n.name == "build_messages":
            if any(isinstance(x, ast.Name) and x.id == "_base_build_messages" for x in ast.walk(n)):
                drop |= span
            else:
                defs.append(span)
    for span in defs[:-1]:
        drop |= span
    core = "\n".join(l for i, l in enumerate(lines) if i not in drop)
    return core.strip("\n"), skills

# 6주차 reachability: route가 늘 END면 fix()는 실행되지 않는다. 빈 starter 1·2차 실행에서도 code patch 대부분이 fix()만 고쳐 바뀐 답이 0개였다
DEAD_FIX = """
- NOW: route always returns END, so fix() never runs. A change to fix() or MAX_ATTEMPTS alone changes no answer.
  To use fix, make route return "fix" when s["result"]["ok"] is False (for example, only for SQL that fails to run)."""


route_always_end = branch_memory.route_always_end   # review_patch·diagnose가 여기서 가져간다


def _pool_samples(ctx: RoundContext, n: int) -> str:
    if n == 0:
        return "few-shot pool: (not shown)"
    pool = json.loads(Path(ctx.config["fewshot_pool"]).read_text())
    rows = []
    for ex in pool[:n]:
        rows.append(f"- {ex['id']} ({ex['db_id']}, {ex.get('hardness','')}): {ex['question']}")
    return f"few-shot pool: {len(pool)} examples. First {n} ids:\n" + "\n".join(rows)


def build_prompt(ctx: RoundContext) -> list[dict]:
    wrong = target_wrong(ctx)
    random.Random(ctx.seed).shuffle(wrong)   # round마다 다른 오답 표본 (같은 입력 → 같은 patch 반복을 막는다)
    wrong = wrong[: knob(ctx, "n_wrong")]
    wrong_txt = "\n".join(f"- {ctx.problem(p['id'])['question']}\n  predicted: {ctx.prediction(p['id'])}\n  error: {p['error']}" for p in wrong)
    log_txt = "\n".join(json.dumps({k: r.get(k) for k in ("round", "block", "reason", "accepted", "rejected_by", "net")}) for r in ctx.recent_log)
    b = ctx.block_name
    a = aspect(ctx)
    # W7 intra-branch evolution (L3): 기본 log 5줄 대신 같은 parent의 시도 표. L4면 SKILLS round와 나머지 round를 따로 센다
    # W7 cross-branch reference·multi-branch aggregation은 사전에 뺐다 (methods/ladder.py)
    k_recent = int(os.environ.get("K_RECENT", knob(ctx, "k_recent")))
    if ladder.on(3) and k_recent > 0:
        aspect_of = (lambda r: aspect(SimpleNamespace(round=r, block_name=b, config=ctx.config))) if b == "prompt" and ladder.on(4) else None
        history = branch_memory.render(ctx, k_recent, aspect_of)
    else:
        history = f"Recent rounds:\n{log_txt or '(none)'}"
    if b == "prompt" and a == "skills":
        contract = CONTRACTS["skills"]
    else:
        contract = CONTRACTS.get(b, f"Block {b!r}") + (SKILLS_KEPT if b == "prompt" and ladder.on(4) else "")
    if b == "code" and ladder.on(1) and route_always_end(ctx.block):   # W6 reachability (L1)
        contract += DEAD_FIX
    shown = ctx.block
    if b == "prompt" and ladder.on(4) and a == "prompt":   # SKILLS는 읽기 전용으로 보여 준다
        try:
            core, skills = split_block(ctx.block)
            shown = core + (f"\n\n# kept by the loop this round (read-only):\n{skills}" if skills else "")
        except SyntaxError:
            pass
    guidance = knob(ctx, "guidance")
    user = (f"Validation score: {ctx.before['correct']}/{ctx.before['n']}\nDiagnosis: {ctx.diagnosis}\n\n"
            f"This round, patch block '{b}' (BLOCK: {b}).\n\n{contract}\n\n"
            + (f"Guidance: {guidance}\n\n" if guidance else "")
            + (f"Focus: fix only the {'SQL that fails to run' if target(ctx) == 'exec_error' else 'SQL that runs but returns the wrong result'} "
               "(examples below). Make the smallest change that fixes them; do not rewrite unrelated instructions, so correct answers stay correct.\n\n"
               if target(ctx) != "any" else "")
            + f"{_pool_samples(ctx, knob(ctx, 'show_pool'))}\n\nWrong examples:\n{wrong_txt}\n\n{history}\n\n"
            f"Current block '{b}':\n<<<CURRENT_BLOCK {b}>>>\n{shown}\n<<<END_BLOCK>>>")
    return [{"role": "system", "content": ctx.prompt_text("patch.md")}, {"role": "user", "content": user}]
