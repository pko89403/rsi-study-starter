"""어느 commit에서 이번 round를 시작할지. 기본(L0·L1): 최고 점수 commit.
8주차 사다리 L2 이상: 탐색 일정 하나로 두 주차의 parent 선택을 잇는다 (select_parent는 parent 하나만 돌려주므로 둘을 따로 두면 충돌한다).
- 진행률 SWITCH 전: W3 DGM open-ended exploration. 점수가 있는 버전 전체에서 sigmoid(λ(정답률 − 상위 3개 평균)) × 1/(1 + 자식 수) 비율로 뽑는다
  (DGM 부록 C.2, 3주차 hooks/select_parent.py). 자식이 적은 버전·거부된 버전·옆 가지에서도 출발한다.
- 진행률 SWITCH 후: W7 MLEvolve elite selection (식 5). 상위 ELITE_K개를 1/순위 비율로 뽑는다.
W7 UCT는 넣지 않는다: W3의 1/(1 + 자식 수)가 '덜 가 본 노드 우대' 역할을 이미 한다."""
from __future__ import annotations
import json, math, random
import yaml
from loop.archive import Archive
from methods import ladder

SWITCH = 0.5          # 진행률 = 이 실행까지 쌓인 round 수 / config.yaml rounds
LAMBDA = 10.0         # W3 DGM: 점수 차이를 얼마나 크게 반영할지 (DGM 값)
CENTER_TOP = 3        # W3 DGM: 기준점 = 상위 3개 정답률 평균
N_PROBLEMS = 100      # validation 문제 수 (archive 점수 = 맞힌 문제 수)
ELITE_K = 3           # W7 elite: 상위 후보 수


def _total_rounds(archive: Archive) -> int:
    """shortcut: config.yaml의 rounds를 이번 실행 길이로 본다. make round N=..으로 다르게 돌리면 진행률이 어긋나므로 그때 값을 맞춘다."""
    try:
        return max(1, int(yaml.safe_load((archive.root / "config.yaml").read_text()).get("rounds", 20)))
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError):
        return 20


def select_parent(archive: Archive) -> str:
    if not ladder.on(2):
        return archive.best or archive.head()
    scores, parents = archive.state["scores"], archive.state["parents"]
    log = archive.state_file.with_name("rounds.jsonl")   # config.yaml log 기본값과 같은 곳
    entries = [json.loads(l) for l in log.read_text().splitlines() if l.strip()] if log.exists() else []
    if not scores:
        return archive.best or archive.head()
    clones = {e["commit"] for e in entries if e.get("commit") and e.get("changed") == 0}   # parent와 답이 모두 같은 복제본
    cands = [s for s in scores if s not in clones] or list(scores)
    rng = random.Random(len(entries))   # 같은 기록 → 같은 선택 (재현용)
    if len(entries) < SWITCH * _total_rounds(archive):   # W3 DGM
        top = sorted((scores[s] for s in cands), reverse=True)[:CENTER_TOP]
        center = sum(top) / len(top) / N_PROBLEMS
        kids = dict.fromkeys(cands, 0)
        for c, p in parents.items():
            if p in kids and c in kids:
                kids[p] += 1
        w = [1 / (1 + math.exp(-LAMBDA * (scores[s] / N_PROBLEMS - center))) / (1 + kids[s]) for s in cands]
        return rng.choices(cands, weights=w)[0]
    top = sorted(cands, key=lambda s: -scores[s])[:ELITE_K]   # W7 elite
    return rng.choices(top, weights=[1 / r for r in range(1, len(top) + 1)])[0]


if __name__ == "__main__":   # python -m hooks.select_parent : 가짜 archive로 확인 (LLM·git 없음)
    import tempfile
    from collections import Counter
    from pathlib import Path
    from types import SimpleNamespace

    d = Path(tempfile.mkdtemp())
    (d / "config.yaml").write_text("rounds: 10\n")
    par = {"A": "V0", "A2": "A", "A3": "A2", "B": "V0", "C": "V0"}
    sc = {"V0": 69, "A": 73, "A2": 75, "A3": 77, "B": 72, "C": 60}
    for a3_kids in range(3):   # A3에 자식을 달수록 DGM 초반에는 덜 뽑힌다
        par.update({f"K{i}": "A3" for i in range(a3_kids)})
    mk = lambda: SimpleNamespace(root=d, state_file=d / "archive.json", state={"scores": sc, "parents": par}, best="A3", head=lambda: "V0")

    def pick(start: int, trials: int) -> Counter:
        c = Counter()
        for i in range(trials):   # 같은 기록이면 같은 선택이므로 기록 길이를 바꿔 가며 분포를 본다
            (d / "rounds.jsonl").write_text("".join(json.dumps({"round": j}) + "\n" for j in range(start + i % 5)))
            c[select_parent(mk())] += 1
        return c

    ladder.LEVEL = 1
    assert select_parent(mk()) == "A3"                                                    # L1: starter 기본 (champion)
    ladder.LEVEL = 2
    early = pick(0, 5)
    assert set(early) <= set(sc) and len(set(early)) >= 2, early                           # 초반 DGM: 여러 버전에서 출발
    late = pick(5, 5)
    assert set(late) <= {"A3", "A2", "A"}, late                                           # 후반 elite: 상위 3개만
    # DGM 비중: 같은 점수면 자식이 적은 쪽이 더 크다
    w = lambda s, k: 1 / (1 + math.exp(-LAMBDA * (sc[s] / N_PROBLEMS - 0.75))) / (1 + k)
    assert w("A3", 0) > w("A3", 2) and w("A3", 0) > w("C", 0)
    (d / "rounds.jsonl").write_text(json.dumps({"round": 0, "commit": "A3", "changed": 0}) + "\n" * 1)
    late2 = Counter()
    for i in range(6, 11):
        (d / "rounds.jsonl").write_text(json.dumps({"round": 0, "commit": "A3", "changed": 0}) + "\n" + "".join(json.dumps({"round": j}) + "\n" for j in range(i)))
        late2[select_parent(mk())] += 1
    assert "A3" not in late2, late2                                                       # 복제본은 후보에서 뺌
    assert select_parent(SimpleNamespace(root=d, state_file=d / "x.json", state={"scores": {}, "parents": {}}, best=None, head=lambda: "H")) == "H"
    (d / "config.yaml").write_text("rounds: [")
    assert _total_rounds(SimpleNamespace(root=d)) == 20                                   # 설정을 못 읽으면 20 round
    print("select_parent ok")
