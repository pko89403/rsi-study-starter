"""어느 commit에서 이번 round를 시작할지. 7주차: MLEvolve elite selection (arXiv 2606.06473 식 5).
점수가 있는 버전 중 상위 K개를 1/순위에 비례하는 확률로 뽑는다 (K=3이면 1등 54.5%, 2등 27.3%, 3등 18.2%).
MLEvolve 코드와 같이 진행률 70% 전에는 K=5이고 같은 branch는 최대 3개, 이후에는 K=3이다.
UCT와 soft switch(식 3~4)는 옮기지 않았다: MLEvolve 코드의 보상에 점수가 없어 옮길 근거가 약하다 (7주차 발제 노트 4절 ③)."""
from __future__ import annotations
import json, random
import yaml
from loop.archive import Archive
from methods.branch_memory import branch_of

EARLY_K, LATE_K = 5, 3   # 진행률 SWITCH 전·후의 상위 후보 수
PER_BRANCH = 3           # 진행률 SWITCH 전에 같은 branch에서 넣을 수 있는 최대 수
SWITCH = 0.7             # 진행률 = 이 실행까지 쌓인 round 수 / config.yaml rounds


def _total_rounds(archive: Archive) -> int:
    """shortcut: config.yaml의 rounds를 이번 실행 길이로 본다. make round N=..으로 다르게 돌리면 진행률이 어긋나므로 그때 값을 맞춘다."""
    try:
        return max(1, int(yaml.safe_load((archive.root / "config.yaml").read_text()).get("rounds", 20)))
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError):
        return 20


def select_parent(archive: Archive) -> str:
    scores, parents = archive.state["scores"], archive.state["parents"]
    log = archive.state_file.with_name("rounds.jsonl")   # config.yaml log 기본값과 같은 곳
    entries = [json.loads(l) for l in log.read_text().splitlines() if l.strip()] if log.exists() else []
    if not scores:
        return archive.best or archive.head()
    clones = {e["commit"] for e in entries if e.get("commit") and e.get("changed") == 0}   # parent와 답이 모두 같은 복제본
    early = len(entries) < SWITCH * _total_rounds(archive)
    k, top, per = (EARLY_K if early else LATE_K), [], {}
    for s in sorted((s for s in scores if s not in clones), key=lambda s: -scores[s]):
        b = branch_of(s, parents)
        if early and per.get(b, 0) >= PER_BRANCH:
            continue
        top.append(s); per[b] = per.get(b, 0) + 1
        if len(top) == k:
            break
    if not top:
        return archive.best or archive.head()
    rng = random.Random(len(entries))   # 같은 기록 → 같은 선택 (재현용)
    return rng.choices(top, weights=[1 / r for r in range(1, len(top) + 1)])[0]


if __name__ == "__main__":   # python -m hooks.select_parent : 가짜 archive로 확인 (LLM·git 없음)
    import tempfile
    from collections import Counter
    from pathlib import Path
    from types import SimpleNamespace

    d = Path(tempfile.mkdtemp())
    (d / "config.yaml").write_text("rounds: 10\n")
    par = {"A1": "V0", "A2": "A1", "A3": "A2", "A4": "A3", "B1": "V0", "C1": "V0"}
    sc = {"V0": 60, "A1": 70, "A2": 72, "A3": 74, "A4": 76, "B1": 65, "C1": 64}
    mk = lambda n_logged: SimpleNamespace(root=d, state_file=d / "archive.json", state={"scores": sc, "parents": par}, best="A4", head=lambda: "V0")

    def pick(n_logged: int, trials: int = 3000) -> Counter:
        c = Counter()
        for i in range(trials):   # 같은 기록이면 같은 선택이므로 기록 길이를 바꿔 가며 분포를 본다
            (d / "rounds.jsonl").write_text("".join(json.dumps({"round": j}) + "\n" for j in range(n_logged + i)))
            c[select_parent(mk(n_logged))] += 1
        return c

    early = pick(0, 6)   # 진행률 0: 6 round 모두 초반(0~5 < 7)
    assert set(early) <= {"A4", "A3", "A2", "B1", "C1"} and "A1" not in early, early   # 같은 branch(A)는 최대 3개 → A1 빠짐
    late = pick(7, 3000)  # 진행률 70% 이후: 상위 3개(A4·A3·A2)만
    assert set(late) == {"A4", "A3", "A2"}, late
    assert late["A4"] > late["A3"] > late["A2"], late                                          # 1/rank 비율
    (d / "rounds.jsonl").write_text(json.dumps({"round": 0, "commit": "A4", "changed": 0}) + "\n")
    assert select_parent(mk(1)) != "A4"                                                        # 복제본은 후보에서 뺌
    assert select_parent(SimpleNamespace(root=d, state_file=d / "x.json", state={"scores": {}, "parents": {}}, best=None, head=lambda: "H")) == "H"
    (d / "config.yaml").write_text("rounds: [")                                                 # 설정을 못 읽으면 20 round로 본다
    assert _total_rounds(SimpleNamespace(root=d)) == 20
    print("select_parent ok")
