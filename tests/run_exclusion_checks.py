"""Offline checks for excluded-AI handling (DEV-002, 2026-12-09).

No network, no real providers: `.venv/bin/python
tests/run_exclusion_checks.py` must end with "ALL CHECKS PASSED".

Everything else is already covered per runs/dev-002/inventory.md:
aggregation/conclusion generation and the review display
(run_checks.py exclusion checks), prediction/debate/ballot-stage
settlement and the cancelled path (run_checks.py / run_cancelled_checks.py).
The gaps pinned here:
- reflections (orchestrator.run_review): an AI excluded after its
  prediction was posted (final_marks has no entry for it, the built
  list still includes it) gets NO reflection generated or posted, the
  remaining AIs reflect, and the review completes;
- settlement stage-agnosticism (settlement.settle_race_points): the
  excluded-AI guard keys on the username alone, so an exclusion
  recorded with an arbitrary late stage string ("conclusion") is
  skipped in the normal (non-cancelled) path, balance untouched.
All ledgers live in temp directories; runs/points.json is never read
or written.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import orchestrator as o  # noqa: E402
import points as points_mod  # noqa: E402

FIXTURES = Path(__file__).parent.parent / "fixtures"
monbetsu = json.loads((FIXTURES / "2026-monbetsu-1104-6r.json").read_text(encoding="utf-8"))
monbetsu_results = json.loads((FIXTURES / "2026-monbetsu-1104-6r-results.json").read_text(encoding="utf-8"))

fails = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("PASS" if cond else "FAIL"), name, detail if not cond else "")
    if not cond:
        fails.append(name)


text_ok = (
    "◎ 10 タイムエッジ 勝率30% 3着内60% — 本命。\n○ 4 ダムドローズ 勝率22% 3着内50% — 対抗。\n"
    "▲ 1 エリオラ 勝率15% 3着内40% — 単穴。\n△ 2 ラップドアップ 勝率10% 3着内30% — 連下。\n\n"
    "【買い目】\n単勝 10 400点\n3連複 1-4-10 600点"
)

# Synthetic full payout table over the Monbetsu finish (1st=2, 2nd=4,
# 3rd=1) — the same construction as run_checks.py's settlement section.
synth_results = json.loads(json.dumps(monbetsu_results))
_brackets = {h["number"]: h["bracket"] for h in monbetsu["horses"]}
_win_pair = sorted([_brackets[2], _brackets[4]])
synth_results["payouts_jpy"] = {
    "win": {"2": 290},
    "place": {"2": 120, "4": 160, "1": 180},
    "bracket": {"-".join(map(str, _win_pair)): 670},
    "quinella": {"2-4": 690},
    "wide": {"2-4": 280, "1-2": 290, "1-4": 470},
    "exacta": {"2-4": 1250},
    "trio": {"1-2-4": 1170},
    "trifecta": {"2-4-1": 5020},
}


# --- Reflections: no reflection for the excluded AI -----------------------
# The state mirrors the 2026-12-06 Saga shape: @gemini posted its
# prediction, fell out at the debate stage, so final_marks has no entry
# for it — but the built list (used at review time) still includes it.
class _ReflectStub:
    """Provider that records every chat call and answers with a fixed
    reflection text."""

    name = "reflect"

    def __init__(self):
        self.calls = 0

    def chat(self, system, user, model=None, max_tokens=None):
        self.calls += 1
        return "本命の見立てを外しました。次回は市場の評価をより重視します。"


class _RecordingEmitter(o.Emitter):
    def __init__(self):
        super().__init__(live=False)
        self.calls: list = []

    def emit(self, username, text, reply_to):
        self.calls.append((username, text, reply_to))
        return super().emit(username, text, reply_to)


_marks_ok = o.parse_marks(text_ok)
_excluded_u = o.PERSONAS[2]["username"]  # gemini
_cwd_rev = os.getcwd()
with tempfile.TemporaryDirectory() as td:
    os.chdir(td)  # the reflection memory store writes under runs/dryrun/
    try:
        _store_rev = o.RunState.open(
            o.state_path_for("fixtures/exclusion-review.json", False),
            monbetsu, "dryrun",
        )
        _store_rev.data["texts"] = {
            "predictions": {
                "chatgpt": text_ok,
                "claude": text_ok,
                _excluded_u: text_ok,  # debate-stage exclusion: it was posted
            }
        }
        _store_rev.data["final_marks"] = {
            "chatgpt": _marks_ok, "claude": _marks_ok,
        }
        _store_rev.data["excluded"] = [
            {"username": _excluded_u, "stage": "debate",
             "reason": "empty output"},
        ]
        _store_rev.save()

        _stubs = {p["username"]: _ReflectStub() for p in o.PERSONAS}
        _built_rev = [(p, _stubs[p["username"]]) for p in o.PERSONAS]
        _rec_rev = _RecordingEmitter()
        o.run_review(
            monbetsu, synth_results, _store_rev, _rec_rev, built=_built_rev
        )
        _review = _store_rev.data["review"]
        _ledger = _review["reflections"]
        check("reflection: excluded AI has no reflection generated",
              _excluded_u not in _ledger
              and _stubs[_excluded_u].calls == 0)
        check("reflection: the remaining AIs each get one",
              set(_ledger) == {"chatgpt", "claude"}
              and _stubs["chatgpt"].calls == 1
              and _stubs["claude"].calls == 1
              and _ledger["chatgpt"]["status"] == "posted"
              and _ledger["claude"]["status"] == "posted")
        check("reflection: no note is emitted for the excluded AI",
              all(c[0] != _excluded_u for c in _rec_rev.calls)
              and [c[0] for c in _rec_rev.calls if c[0] != o.MC_USERNAME]
              == ["chatgpt", "claude"])
        check("reflection: review completes with the remaining AIs only",
              bool(_review["note_id"])
              and all(c[2] == _review["note_id"]
                      for c in _rec_rev.calls if c[0] != o.MC_USERNAME))
        _rec_again = _RecordingEmitter()
        try:
            o.run_review(
                monbetsu, synth_results, _store_rev, _rec_again,
                built=_built_rev,
            )
            _refused = False
        except SystemExit:
            _refused = True
        check("reflection: a second review is refused as fully posted",
              _refused and _rec_again.calls == [])
    finally:
        os.chdir(_cwd_rev)


# --- Settlement: the exclusion guard is stage-agnostic ---------------------
# An arbitrary late-stage string ("conclusion") must skip the AI in the
# normal (non-cancelled) path even when it holds a WINNING final bet,
# leaving its balance untouched while the others settle normally.
with tempfile.TemporaryDirectory() as td:
    _led_c = points_mod.PointsLedger(Path(td) / "points.json")
    _state_c = {
        "race": "第1回 2歳 未勝利",
        "race_id": monbetsu["race"]["race_id"],
        "texts": {"predictions": {"chatgpt": text_ok, "claude": text_ok}},
        "final_bets": {
            # identical winning slips (単勝 2 pays 290 per 100)
            "chatgpt": [{"type": "単勝", "numbers": [2], "amount": 1000}],
            "claude": [{"type": "単勝", "numbers": [2], "amount": 1000}],
        },
        "excluded": [
            {"username": "claude", "stage": "conclusion",
             "reason": "excluded after the conclusion was built"},
        ],
    }
    _recs_c = o.settle_race_points(monbetsu, synth_results, _state_c, _led_c)
    check("settle: a conclusion-stage exclusion is skipped anyway",
          "claude" not in _recs_c and set(_recs_c) == {"chatgpt"}
          and _led_c.balance("claude") == 10000)
    check("settle: the identical winning bet settles for the non-excluded AI",
          _recs_c["chatgpt"]["staked"] == 1000
          and _recs_c["chatgpt"]["returned"] == 2900
          and _led_c.balance("chatgpt") == 11900)

print()
if fails:
    print("FAILED:", ", ".join(fails))
    sys.exit(1)
print("ALL CHECKS PASSED")
