"""Improver LLM에 무엇을 줄지. 기본: 규칙 + 대상 블록 계약 + few-shot pool 예시 + 대상 블록 + 진단 + 틀린 문제 + 지난 log 5줄.

KNOBS: 이 hook에서 Improver가 조절해도 되는 파라미터(KNOBS) (이름: (타입, 범위, 기본값)). 값은 ctx.improver로 들어온다.
참가자가 method를 넣을 때 그 method의 파라미터를 여기에 더하면, Improver가 make meta-propose로 값을 다듬는다.
"""
from __future__ import annotations
import ast, json, os, random
from pathlib import Path
from loop.context import RoundContext
from methods import branch_memory   # 7주차 MLEvolve intra-branch evolution + stagnation detection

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


REF_BRANCHES = 2   # 7주차: 정체일 때 참고로 보여 줄 다른 branch 수 (MLEvolve: 다른 branch마다 상위 노드). hook 상수 (meta-eval은 정체를 재현하지 않음)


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
}

# 6주차 reachability: route가 늘 END면 fix()는 실행되지 않는다. 빈 starter 1·2차 실행에서도 code patch 대부분이 fix()만 고쳐 바뀐 답이 0개였다
DEAD_FIX = """
- NOW: route always returns END, so fix() never runs. A change to fix() or MAX_ATTEMPTS alone changes no answer.
  To use fix, make route return "fix" when s["result"]["ok"] is False (for example, only for SQL that fails to run)."""


def route_always_end(block: str) -> bool:
    """code 블록의 마지막 route 정의가 END만 돌려주는지 (AST로만 읽고 실행하지 않는다). route가 없거나 문법 오류면 False."""
    try:
        body = ast.parse(block).body
    except SyntaxError:
        return False
    fn = next((n for n in reversed(body) if isinstance(n, ast.FunctionDef) and n.name == "route"), None)
    rets = [n for n in ast.walk(fn) if isinstance(n, ast.Return)] if fn else []
    return bool(rets) and all(isinstance(r.value, ast.Name) and r.value.id == "END" for r in rets)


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
    # 짝 비교용으로 K_RECENT 환경 변수가 파라미터 값을 덮는다 (K_RECENT=0 make round = 기본 loop)
    k_recent = int(os.environ.get("K_RECENT", knob(ctx, "k_recent")))
    history = branch_memory.render(ctx, k_recent) if k_recent > 0 else f"Recent rounds:\n{log_txt or '(none)'}"
    # MLEvolve: 전역 정체면 multi-branch aggregation, 자기 가지만 정체면 cross-branch reference (k_recent=0이면 둘 다 끔)
    if k_recent > 0:
        extra = branch_memory.render_aggregation(ctx) if branch_memory.aggregation_due(ctx) else ""
        if not extra and branch_memory.stagnant(branch_memory.attempts(ctx, k_recent)):
            extra = branch_memory.render_references(ctx, REF_BRANCHES)
        history += f"\n\n{extra}" if extra else ""
    b = ctx.block_name
    guidance = knob(ctx, "guidance")
    user = (f"Validation score: {ctx.before['correct']}/{ctx.before['n']}\nDiagnosis: {ctx.diagnosis}\n\n"
            f"This round, patch block '{b}' (BLOCK: {b}).\n\n{CONTRACTS.get(b, f'Block {b!r}') + (DEAD_FIX if b == 'code' and route_always_end(ctx.block) else '')}\n\n"
            + (f"Guidance: {guidance}\n\n" if guidance else "")
            + (f"Focus: fix only the {'SQL that fails to run' if target(ctx) == 'exec_error' else 'SQL that runs but returns the wrong result'} "
               "(examples below). Make the smallest change that fixes them; do not rewrite unrelated instructions, so correct answers stay correct.\n\n"
               if target(ctx) != "any" else "")
            + f"{_pool_samples(ctx, knob(ctx, 'show_pool'))}\n\nWrong examples:\n{wrong_txt}\n\n{history}\n\n"
            f"Current block '{b}':\n<<<CURRENT_BLOCK {b}>>>\n{ctx.block}\n<<<END_BLOCK>>>")
    return [{"role": "system", "content": ctx.prompt_text("patch.md")}, {"role": "user", "content": user}]
