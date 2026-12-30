"""Offline checks for personal AI pass gate (DEV-012 Run A).

No network, no real providers: `.venv/bin/python
tests/run_pass_gate_checks.py` must end with "ALL CHECKS PASSED".

Covers:
- validation.validate_bets allow_empty flag (default False vs True,
  existing rules unchanged);
- orchestrator.pass_eligibility (all 4 EVs < 1.0, boundary == 1.0,
  > 1.0, null odds, sentinel >= 999 odds, missing market);
- orchestrator._reconcile_bets and _generate_prediction_texts
  (eligible empty bets accepted directly and via cloud/structured
  regeneration, ineligible empty bets rejected and regenerated/fallen
  back, state pass_gate recording, non-exclusion and ranking inclusion);
- settlement.settle_race_points (passed AI settled as 0/0 idempotently,
  distinct from excluded AI, both normal and cancelled races);
- orchestrator.run_review (passed AI stays eligible for reflections).
All ledgers and states live in temp directories.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import orchestrator as o  # noqa: E402
import points as points_mod  # noqa: E402
import review_text  # noqa: E402
import settlement  # noqa: E402
import structured  # noqa: E402
import validation  # noqa: E402

FIXTURES = Path(__file__).parent.parent / "fixtures"
monbetsu = json.loads(
    (FIXTURES / "2026-monbetsu-1104-6r.json").read_text(encoding="utf-8")
)
monbetsu_results = json.loads(
    (FIXTURES / "2026-monbetsu-1104-6r-results.json").read_text(encoding="utf-8")
)
_names = {h["number"]: h["name"] for h in monbetsu["horses"]}

fails: list[str] = []
passed_count = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed_count
    if cond:
        passed_count += 1
    else:
        fails.append(name)
    print(("PASS" if cond else "FAIL"), name, detail if not cond else "")


def _stamp_odds(fx: dict, odds_map: dict[int, float | None]) -> dict:
    out = copy.deepcopy(fx)
    valid_odds = {
        n: v for n, v in odds_map.items() if v is not None and 0 < v < 999.0
    }
    tot = sum(1.0 / v for v in valid_odds.values()) if valid_odds else 0.0
    for h in out["horses"]:
        num = h["number"]
        od = odds_map.get(num)
        h["market"] = {
            "odds": od,
            "win_prob": (1.0 / od / tot) if (od and 0 < od < 999.0 and tot > 0) else None,
            "snapshot_time": "2026-12-30T12:00:00+0900",
        }
    return out


# Synthetic full payout table over Monbetsu finish (1st=2, 2nd=4, 3rd=1)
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

# --- 1. validate_bets allow_empty -----------------------------------------
check(
    "validate_bets: empty bets rejected by default (allow_empty=False)",
    validation.validate_bets([], monbetsu) == ["買い目がありません"]
    and validation.validate_bets([], monbetsu, max_total=3000) == ["買い目がありません"],
)
check(
    "validate_bets: empty bets allowed when allow_empty=True",
    validation.validate_bets([], monbetsu, allow_empty=True) == []
    and validation.validate_bets([], monbetsu, max_total=3000, allow_empty=True) == [],
)
check(
    "validate_bets: non-empty bets keep exact same rules with allow_empty=True",
    validation.validate_bets(
        [{"type": "単勝", "numbers": [1], "amount": 1000}],
        monbetsu,
        allow_empty=True,
    ) == []
    and validation.validate_bets(
        [{"type": "単勝", "numbers": [1], "amount": 900}],
        monbetsu,
        allow_empty=True,
    ) != []
    and validation.validate_bets(
        [{"type": "単勝", "numbers": [1], "amount": 600}],
        monbetsu,
        expected_total=600,
        allow_empty=True,
    ) == []
    and validation.validate_bets(
        [{"type": "単勝", "numbers": [1], "amount": 500}],
        monbetsu,
        expected_total=600,
        allow_empty=True,
    ) != []
    and validation.validate_bets(
        [{"type": "単勝", "numbers": [1], "amount": 3100}],
        monbetsu,
        max_total=3000,
        allow_empty=True,
    ) != [],
)

# --- 2. pass_eligibility --------------------------------------------------
marks_4 = {
    "◎": (10, _names[10]),
    "○": (4, _names[4]),
    "▲": (1, _names[1]),
    "△": (2, _names[2]),
}
probs_4 = {10: 30, 4: 20, 1: 15, 2: 10}

# All 4 EVs < 1.0: 0.75, 0.80, 0.90, 0.95
fx_all_low = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: 4.0, 1: 6.0, 2: 9.5},
)
elig_ok, evs_ok = o.pass_eligibility(probs_4, marks_4, fx_all_low)
check(
    "pass_eligibility: defined in validation and re-exported by orchestrator",
    validation.pass_eligibility is o.pass_eligibility,
)
check(
    "pass_eligibility: all 4 EVs < 1.0 -> eligible=True with exact EVs",
    elig_ok is True
    and evs_ok == {"◎": 0.75, "○": 0.8, "▲": 0.9, "△": 0.95},
    f"got {(elig_ok, evs_ok)}",
)

# Exact boundary EV == 1.0 on ○ (20% * 5.0 = 1.0) -> not eligible
fx_boundary = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: 5.0, 1: 6.0, 2: 9.5},
)
elig_bnd, evs_bnd = o.pass_eligibility(probs_4, marks_4, fx_boundary)
check(
    "pass_eligibility: EV == 1.0 on one mark -> eligible=False",
    elig_bnd is False and evs_bnd["○"] == 1.0 and evs_bnd["◎"] == 0.75,
    f"got {(elig_bnd, evs_bnd)}",
)

# One mark EV > 1.0 (△: 10% * 12.0 = 1.2) -> not eligible
fx_one_high = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: 4.0, 1: 6.0, 2: 12.0},
)
elig_hi, evs_hi = o.pass_eligibility(probs_4, marks_4, fx_one_high)
check(
    "pass_eligibility: EV > 1.0 on one mark -> eligible=False",
    elig_hi is False and evs_hi["△"] == 1.2,
    f"got {(elig_hi, evs_hi)}",
)

# Null odds on one marked horse -> not eligible, ev is None
fx_null = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: None, 1: 6.0, 2: 9.5},
)
elig_null, evs_null = o.pass_eligibility(probs_4, marks_4, fx_null)
check(
    "pass_eligibility: null odds on one marked horse -> eligible=False",
    elig_null is False and evs_null["○"] is None and evs_null["◎"] == 0.75,
    f"got {(elig_null, evs_null)}",
)

# Sentinel odds (999.0 and 999.9) on one marked horse -> not eligible, ev is None
fx_sent_999 = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: 4.0, 1: 999.0, 2: 9.5},
)
elig_s999, evs_s999 = o.pass_eligibility(probs_4, marks_4, fx_sent_999)
fx_sent_9999 = _stamp_odds(
    monbetsu,
    {**{n: 20.0 for n in _names}, 10: 2.5, 4: 4.0, 1: 999.9, 2: 9.5},
)
elig_s9999, evs_s9999 = o.pass_eligibility(probs_4, marks_4, fx_sent_9999)
check(
    "pass_eligibility: sentinel odds (>= 999) on marked horse -> eligible=False",
    elig_s999 is False and evs_s999["▲"] is None
    and elig_s9999 is False and evs_s9999["▲"] is None,
    f"got {(elig_s999, evs_s999)} / {(elig_s9999, evs_s9999)}",
)

# No market data in fixture at all -> not eligible
elig_nomkt, evs_nomkt = o.pass_eligibility(probs_4, marks_4, monbetsu)
check(
    "pass_eligibility: fixture without market data -> eligible=False",
    elig_nomkt is False and all(v is None for v in evs_nomkt.values()),
    f"got {(elig_nomkt, evs_nomkt)}",
)

# String-keyed final_probs and parse_probabilities dict formats also work
elig_str, evs_str = o.pass_eligibility(
    {"10": 30, "4": 20, "1": 15, "2": 10}, marks_4, fx_all_low
)
elig_parsed, evs_parsed = o.pass_eligibility(
    {"◎": (10, 30, 60), "○": (4, 20, 50), "▲": (1, 15, 40), "△": (2, 10, 30)},
    marks_4,
    fx_all_low,
)
check(
    "pass_eligibility: accepts str-keyed final_probs and parse_probabilities formats",
    elig_str is True and evs_str == evs_ok
    and elig_parsed is True and evs_parsed == evs_ok,
)

# --- 3. _reconcile_bets & _generate_prediction_texts ----------------------
pred_empty_bets = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n\n"
    "【買い目】\n"
)


class _EmptyRegenStub:
    name = "empty_regen"

    def __init__(self, reply: str = "【買い目】\n"):
        self.reply = reply
        self.calls = 0

    def chat(self, system, user, model=None, max_tokens=None):
        self.calls += 1
        return self.reply


# 3a. Direct _reconcile_bets: eligible AI with empty bets -> accepted without regen
_stub_ok = _EmptyRegenStub()
_p_ok = {"username": "ai_pass", "display": "見送りAI"}
_cache_ok: dict = {}
_fb_ok, _rev_ok, _pg_ok = o._reconcile_bets(
    fx_all_low,
    [(_p_ok, _stub_ok)],
    {"ai_pass": pred_empty_bets},
    {"ai_pass": marks_4},
    {"ai_pass": {"cap": 3000}},
    _cache_ok,
    lambda: None,
    final_probs={"ai_pass": probs_4},
)
check(
    "reconcile: eligible AI with empty bets accepted directly (no regen)",
    _fb_ok["ai_pass"] == []
    and _rev_ok == {}
    and _stub_ok.calls == 0
    and _pg_ok["ai_pass"]["pass_eligible"] is True
    and _pg_ok["ai_pass"]["passed"] is True
    and _pg_ok["ai_pass"]["evs"] == evs_ok,
    f"got fb={_fb_ok}, pg={_pg_ok}, calls={_stub_ok.calls}",
)

# 3b. Direct _reconcile_bets: ineligible AI with empty bets -> error -> regen -> fallback
_stub_bad = _EmptyRegenStub("【買い目】\n")
_p_bad = {"username": "ai_nopass", "display": "見送り不可AI"}
_cache_bad: dict = {}
_fb_bad, _rev_bad, _pg_bad = o._reconcile_bets(
    fx_one_high,
    [(_p_bad, _stub_bad)],
    {"ai_nopass": pred_empty_bets},
    {"ai_nopass": marks_4},
    {"ai_nopass": {"cap": 3000}},
    _cache_bad,
    lambda: None,
    final_probs={"ai_nopass": probs_4},
)
check(
    "reconcile: ineligible AI with empty bets triggers regen and falls back",
    _stub_bad.calls == 2
    and len(_fb_bad["ai_nopass"]) >= 1
    and _rev_bad["ai_nopass"]["method"] == "deterministic-fallback"
    and _pg_bad["ai_nopass"]["pass_eligible"] is False
    and _pg_bad["ai_nopass"]["passed"] is False,
    f"got calls={_stub_bad.calls}, fb={_fb_bad}, rev={_rev_bad}, pg={_pg_bad}",
)

# 3b2. Direct _reconcile_bets with points=None: 3000pt consistent bet accepted
# without regen; ineligible empty bet still triggers regen
pred_3000_bet = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n\n"
    "【買い目】\n単勝 10 3000点"
)
_stub_nocap_ok = _EmptyRegenStub()
_p_nocap_ok = {"username": "ai_3000", "display": "3000点AI"}
_fb_nc, _rev_nc, _pg_nc = o._reconcile_bets(
    fx_one_high,
    [(_p_nocap_ok, _stub_nocap_ok)],
    {"ai_3000": pred_3000_bet},
    {"ai_3000": marks_4},
    None,
    {},
    lambda: None,
    final_probs={"ai_3000": probs_4},
)
check(
    "reconcile: points=None accepts consistent 3000pt bet without regen",
    _fb_nc["ai_3000"] == [{"type": "単勝", "numbers": [10], "amount": 3000}]
    and _rev_nc == {}
    and _stub_nocap_ok.calls == 0
    and _pg_nc["ai_3000"]["passed"] is False,
    f"got fb={_fb_nc}, rev={_rev_nc}, calls={_stub_nocap_ok.calls}",
)

_stub_nocap_empty = _EmptyRegenStub("【買い目】\n")
_p_nocap_empty = {"username": "ai_empty_nocap", "display": "空不可AI"}
_fb_nce, _rev_nce, _pg_nce = o._reconcile_bets(
    fx_one_high,
    [(_p_nocap_empty, _stub_nocap_empty)],
    {"ai_empty_nocap": pred_empty_bets},
    {"ai_empty_nocap": marks_4},
    None,
    {},
    lambda: None,
    final_probs={"ai_empty_nocap": probs_4},
)
check(
    "reconcile: points=None still triggers regen for ineligible empty bets",
    _stub_nocap_empty.calls == 2
    and len(_fb_nce["ai_empty_nocap"]) >= 1
    and _rev_nce["ai_empty_nocap"]["method"] == "deterministic-fallback"
    and _pg_nce["ai_empty_nocap"]["passed"] is False,
    f"got calls={_stub_nocap_empty.calls}, fb={_fb_nce}, rev={_rev_nce}",
)


# 3c. End-to-end _generate_prediction_texts: eligible cloud AI flips marks and
# passes on regeneration; stays active, NOT excluded, votes in ranking.
class _FlipPassCloudStub:
    name = "flip_pass"

    def __init__(self, regen_reply: str):
        self.regen_reply = regen_reply

    def chat(self, system, user, model=None, max_tokens=None):
        if "次のレースの予想をしてください" in user:
            return (
                f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
                f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
                f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
                f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n\n"
                "【買い目】\n単勝 10 1000点"
            )
        if "買い目だけを出し直してください" in user:
            return self.regen_reply
        # Debate: flip ◎ to 2 (contradicts initial 単勝 10)
        return (
            "議論しました。本命を変えます。\n\n【最終票】\n"
            f"◎ 2 {_names[2]} 勝率10%\n"
            f"○ 10 {_names[10]} 勝率30%\n"
            f"▲ 4 {_names[4]} 勝率20%\n"
            f"△ 1 {_names[1]} 勝率15%"
        )


_p_cloud1 = {"username": "chatgpt", "display": "ChatGPT"}
_p_cloud2 = {"username": "claude", "display": "Claude"}
_gen_pass = o._generate_prediction_texts(
    fx_all_low,
    [
        (_p_cloud1, _FlipPassCloudStub("【買い目】\n")),
        (_p_cloud2, _FlipPassCloudStub("【買い目】\n単勝 2 1000点")),
    ],
)
check(
    "e2e: eligible cloud AI passes on regen, stays active and in final_marks",
    _gen_pass["final_bets"]["chatgpt"] == []
    and _gen_pass["bet_revisions"]["chatgpt"]["method"] == "regenerated"
    and _gen_pass["pass_gate"]["chatgpt"]["pass_eligible"] is True
    and _gen_pass["pass_gate"]["chatgpt"]["passed"] is True
    and len(_gen_pass["pass_gate"]["chatgpt"]["evs"]) == 4
    and _gen_pass["excluded"] == []
    and "chatgpt" in _gen_pass["final_marks"]
    and "見送り" in _gen_pass["texts"]["conclusion"],
    f"got pg={_gen_pass['pass_gate']}, fb={_gen_pass['final_bets']}, excl={_gen_pass['excluded']}",
)
check(
    "e2e: eligible AI that still chooses to bet records eligible=True, passed=False",
    _gen_pass["final_bets"]["claude"] == [{"type": "単勝", "numbers": [2], "amount": 1000}]
    and _gen_pass["pass_gate"]["claude"]["pass_eligible"] is True
    and _gen_pass["pass_gate"]["claude"]["passed"] is False,
)

# 3d. End-to-end: ineligible AI tries empty regen -> rejected -> fallback bets
_gen_nopass = o._generate_prediction_texts(
    fx_one_high,
    [
        (_p_cloud1, _FlipPassCloudStub("【買い目】\n")),
        (_p_cloud2, _FlipPassCloudStub("【買い目】\n単勝 2 1000点")),
    ],
)
check(
    "e2e: ineligible AI empty regen rejected -> deterministic fallback bets",
    len(_gen_nopass["final_bets"]["chatgpt"]) >= 1
    and _gen_nopass["bet_revisions"]["chatgpt"]["method"] == "deterministic-fallback"
    and _gen_nopass["pass_gate"]["chatgpt"]["pass_eligible"] is False
    and _gen_nopass["pass_gate"]["chatgpt"]["passed"] is False,
)


# 3e. Structured (local) persona passes on regen with {"bets": []}
class _LocalFlipPassStub:
    name = "local_pass"

    def __init__(self):
        self.regen_schema = None

    def chat(self, system, user, model=None, max_tokens=None):
        return "議論します。本命を入れ替えます。"

    def chat_json(self, system, user, schema, model=None, max_tokens=None):
        props = schema.get("properties") or {}
        if "marks" in props and "bets" in props:
            return {
                "marks": [
                    {"mark": "◎", "number": 10, "win_pct": 30, "top3_pct": 60, "reason": "本命"},
                    {"mark": "○", "number": 4, "win_pct": 20, "top3_pct": 50, "reason": "対抗"},
                    {"mark": "▲", "number": 1, "win_pct": 15, "top3_pct": 40, "reason": "単穴"},
                    {"mark": "△", "number": 2, "win_pct": 10, "top3_pct": 30, "reason": "連下"},
                ],
                "bets": [{"type": "単勝", "combo": "10", "amount": 1000}],
                "comment": "",
            }
        if "marks" in props:
            return {
                "marks": [
                    {"mark": "◎", "number": 2, "win_pct": 10, "top3_pct": 30, "reason": "変更"},
                    {"mark": "○", "number": 10, "win_pct": 30, "top3_pct": 60, "reason": "対抗"},
                    {"mark": "▲", "number": 4, "win_pct": 20, "top3_pct": 50, "reason": "単穴"},
                    {"mark": "△", "number": 1, "win_pct": 15, "top3_pct": 40, "reason": "連下"},
                ],
                "comment": "",
            }
        self.regen_schema = schema
        return {"bets": []}


_local_stub = _LocalFlipPassStub()
_local_p = {"username": "local", "display": "ローカル", "structured": True}
_gen_local = o._generate_prediction_texts(
    fx_all_low, [(_local_p, _local_stub)]
)
check(
    "e2e: structured persona passes on regen with empty bets (minItems=0)",
    _gen_local["final_bets"]["local"] == []
    and _gen_local["bet_revisions"]["local"]["method"] == "regenerated"
    and _gen_local["pass_gate"]["local"]["pass_eligible"] is True
    and _gen_local["pass_gate"]["local"]["passed"] is True
    and _local_stub.regen_schema["properties"]["bets"]["minItems"] == 0,
)

# --- 4. settlement.settle_race_points -------------------------------------
text_bet = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n\n"
    "【買い目】\n単勝 2 1000点"
)

state_mix = {
    "race": "第1回 2歳 未勝利",
    "race_id": monbetsu["race"]["race_id"],
    "texts": {
        "predictions": {
            "chatgpt": text_bet,  # passed (even though initial text had bets)
            "claude": text_bet,   # normal betting AI (wins 2900)
            "gemini": text_bet,   # excluded AI (must NOT be settled)
        }
    },
    "final_bets": {
        "chatgpt": [],
        "claude": [{"type": "単勝", "numbers": [2], "amount": 1000}],
    },
    "pass_gate": {
        "chatgpt": {
            "pass_eligible": True,
            "passed": True,
            "evs": evs_ok,
        },
        "claude": {
            "pass_eligible": False,
            "passed": False,
            "evs": evs_hi,
        },
    },
    "excluded": [
        {"username": "gemini", "stage": "debate", "reason": "empty output"},
    ],
    "final_bet": None,
}

with tempfile.TemporaryDirectory() as td:
    led = points_mod.PointsLedger(Path(td) / "points.json")
    recs = settlement.settle_race_points(fx_all_low, synth_results, state_mix, led)
    check(
        "settle: passed AI settles as staked 0 / returned 0, balance unchanged",
        "chatgpt" in recs
        and recs["chatgpt"]["staked"] == 0
        and recs["chatgpt"]["returned"] == 0
        and led.balance("chatgpt") == 10000
        and len(led.data["accounts"]["chatgpt"]["history"]) == 1,
        f"got {recs.get('chatgpt')}",
    )
    check(
        "settle: passed AI is distinct from excluded AI (bettor settles, excluded omitted)",
        "claude" in recs
        and recs["claude"]["staked"] == 1000
        and recs["claude"]["returned"] == 2900
        and led.balance("claude") == 11900
        and "gemini" not in recs
        and "gemini" not in led.data["accounts"],
    )
    recs2 = settlement.settle_race_points(fx_all_low, synth_results, state_mix, led)
    check(
        "settle: re-running settlement is idempotent (no duplicate record)",
        recs2["chatgpt"] == recs["chatgpt"]
        and led.balance("chatgpt") == 10000
        and len(led.data["accounts"]["chatgpt"]["history"]) == 1
        and led.balance("claude") == 11900
        and len(led.data["accounts"]["claude"]["history"]) == 1,
    )

# Cancelled race: passed AI also settles 0/0 idempotently, excluded omitted
cancelled_results = {
    "race_id": monbetsu["race"]["race_id"],
    "race": "第1回 2歳 未勝利",
    "date": "2026-11-04",
    "venue": "門別競馬場",
    "winning_time": None,
    "race_summary": "",
    "finish": [],
    "payouts_jpy": {},
    "cancelled": True,
    "cancel_reason": "天候不良のため取り止めとなりました。",
}
with tempfile.TemporaryDirectory() as td:
    led_c = points_mod.PointsLedger(Path(td) / "points.json")
    recs_c = settlement.settle_race_points(
        fx_all_low, cancelled_results, state_mix, led_c
    )
    recs_c2 = settlement.settle_race_points(
        fx_all_low, cancelled_results, state_mix, led_c
    )
    check(
        "settle (cancelled): passed AI settles 0/0 idempotently, bettor refunded, excluded omitted",
        recs_c["chatgpt"]["staked"] == 0
        and recs_c["chatgpt"]["returned"] == 0
        and recs_c2["chatgpt"] == recs_c["chatgpt"]
        and len(led_c.data["accounts"]["chatgpt"]["history"]) == 1
        and recs_c["claude"]["staked"] == 1000
        and recs_c["claude"]["returned"] == 1000
        and "gemini" not in recs_c,
    )

# --- 5. run_review: passed AI still gets reflection (not excluded) --------
class _ReflectStub:
    name = "reflect"

    def __init__(self):
        self.calls = 0
        self.prompts: list[tuple[str, str]] = []

    def chat(self, system, user, model=None, max_tokens=None):
        self.calls += 1
        self.prompts.append((system, user))
        return "期待値不足で見送りましたが、展開の読みを振り返ります。"


class _RecordingEmitter(o.Emitter):
    def __init__(self):
        super().__init__(live=False)
        self.calls: list = []

    def emit(self, username, text, reply_to):
        self.calls.append((username, text, reply_to))
        return super().emit(username, text, reply_to)


_cwd = os.getcwd()
with tempfile.TemporaryDirectory() as td:
    os.chdir(td)
    try:
        store = o.RunState.open(
            o.state_path_for("fixtures/pass-gate-review.json", False),
            fx_all_low,
            "dryrun",
        )
        store.data.update({
            "texts": state_mix["texts"],
            "final_marks": {
                "chatgpt": {k: list(v) for k, v in marks_4.items()},
                "claude": {k: list(v) for k, v in marks_4.items()},
            },
            "final_bets": state_mix["final_bets"],
            "bets": {"chatgpt": "", "claude": "単勝 2 1000点"},
            "pass_gate": state_mix["pass_gate"],
            "excluded": state_mix["excluded"],
            "points": {"enabled": True},
        })
        store.save()

        stubs = {p["username"]: _ReflectStub() for p in o.PERSONAS}
        built = [(p, stubs[p["username"]]) for p in o.PERSONAS]
        em = _RecordingEmitter()
        o.run_review(fx_all_low, synth_results, store, em, built=built)
        rev = store.data["review"]
        check(
            "review: passed AI settles 0/0 and still reflects; excluded AI does neither",
            rev["points"]["chatgpt"]["staked"] == 0
            and rev["points"]["chatgpt"]["returned"] == 0
            and "gemini" not in rev["points"]
            and stubs["chatgpt"].calls == 1
            and stubs["claude"].calls == 1
            and stubs["gemini"].calls == 0
            and rev["reflections"]["chatgpt"]["status"] == "posted"
            and "gemini" not in rev["reflections"],
        )
        check(
            "review: passed AI gets pass reflection system prompt; non-passed AI unchanged",
            "見送りの判断" in stubs["chatgpt"].prompts[0][0]
            and "【見送り】" in stubs["chatgpt"].prompts[0][1]
            and "【あなたの買い目】" not in stubs["chatgpt"].prompts[0][1]
            and stubs["claude"].prompts[0][0]
            == o.REFLECTION_SYSTEM.format(display="Claude")
            and "【見送り】" not in stubs["claude"].prompts[0][1]
            and "【あなたの買い目】" in stubs["claude"].prompts[0][1],
        )
    finally:
        os.chdir(_cwd)

# --- 6. Run B: _regen_prompt, prompts, entry validation, review text ------
_probs_by_num = {10: (30, 60), 4: (20, 50), 1: (15, 40), 2: (10, 30)}
_rp_false = o._regen_prompt(
    _p_cloud1, marks_4, _probs_by_num, ["矛盾"], 3000, allow_empty=False
)
_rp_true = o._regen_prompt(
    _p_cloud1, marks_4, _probs_by_num, ["矛盾"], 3000, allow_empty=True
)
check(
    "_regen_prompt: allow_empty=False requires 必ず1つ以上 and does not mention 見送り",
    "必ず1つ以上" in _rp_false and "見送り" not in _rp_false,
)
check(
    "_regen_prompt: allow_empty=True omits 必ず1つ以上 and explains 見送り",
    "必ず1つ以上" not in _rp_true
    and "見送り" in _rp_true
    and "1.0未満" in _rp_true
    and "勝率(%)÷100×単勝オッズ" in _rp_true
    and "bets を空配列" in _rp_true,
)


class _CaptureRegenCloudStub:
    name = "capture_regen"

    def __init__(self):
        self.users: list[str] = []

    def chat(self, system, user, model=None, max_tokens=None):
        self.users.append(user)
        return "【買い目】\n単勝 99 1000点" if len(self.users) == 1 else "【買い目】\n"


_cap_cloud = _CaptureRegenCloudStub()
_res_cloud = o._regen_bets_cloud(
    _cap_cloud, _p_cloud1, fx_all_low, marks_4, _probs_by_num, ["矛盾"],
    3000, allow_empty=True,
)
check(
    "_regen_bets_cloud: passes allow_empty=True to _regen_prompt and retry prompt",
    _res_cloud == []
    and len(_cap_cloud.users) == 2
    and "必ず1つ以上" not in _cap_cloud.users[0]
    and "見送り" in _cap_cloud.users[0]
    and "見送り" in _cap_cloud.users[1].split("【重要】")[-1],
)


class _CaptureRegenStructStub:
    name = "capture_regen_struct"

    def __init__(self):
        self.users: list[str] = []

    def chat_json(self, system, user, schema, model=None, max_tokens=None):
        self.users.append(user)
        return {"bets": []}


_cap_struct = _CaptureRegenStructStub()
_res_struct = o._regen_bets_structured(
    _cap_struct, fx_all_low, marks_4, _probs_by_num, ["矛盾"],
    3000, allow_empty=True,
)
check(
    "_regen_bets_structured: passes allow_empty=True to _regen_prompt",
    _res_struct == []
    and len(_cap_struct.users) == 1
    and "必ず1つ以上" not in _cap_struct.users[0]
    and "見送り" in _cap_struct.users[0],
)

check(
    "prompts: SYSTEM_TEMPLATE and LOCAL_SYSTEM explain personal pass gate",
    "見送り" in structured.SYSTEM_TEMPLATE
    and "1.0未満" in structured.SYSTEM_TEMPLATE
    and "勝率(%)÷100×単勝オッズ" in structured.SYSTEM_TEMPLATE
    and "見送り" in structured.LOCAL_SYSTEM
    and "1.0未満" in structured.LOCAL_SYSTEM
    and "勝率(%)÷100×単勝オッズ" in structured.LOCAL_SYSTEM
    and "空配列" in structured.LOCAL_SYSTEM,
)

# prediction_errors: eligible empty 【買い目】 passes; ineligible fails; missing section fails
pred_no_section = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n"
)
pred_prose_and_empty_heading = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n"
    "期待値が低いため買い目は見送ります。\n\n"
    "【買い目】\n"
)
check(
    "prediction_errors: eligible prose with empty 【買い目】 has no errors",
    validation.prediction_errors(pred_empty_bets, fx_all_low, max_total=3000) == []
    and validation.prediction_errors(
        pred_prose_and_empty_heading, fx_all_low, max_total=3000
    ) == [],
    f"got {validation.prediction_errors(pred_empty_bets, fx_all_low, max_total=3000)}",
)
_err_inelig = validation.prediction_errors(pred_empty_bets, fx_one_high, max_total=3000)
_err_nosec = validation.prediction_errors(pred_no_section, fx_all_low, max_total=3000)
check(
    "prediction_errors: ineligible empty 【買い目】 and missing section still fail",
    "買い目がありません" in _err_inelig
    and "【買い目】のセクションがありません" in _err_nosec,
    f"got inelig={_err_inelig}, nosec={_err_nosec}",
)
pred_broken_bet_before_empty_heading = (
    f"◎ 10 {_names[10]} 勝率30% 3着内60% — 本命。\n"
    f"○ 4 {_names[4]} 勝率20% 3着内50% — 対抗。\n"
    f"▲ 1 {_names[1]} 勝率15% 3着内40% — 単穴。\n"
    f"△ 2 {_names[2]} 勝率10% 3着内30% — 連下。\n"
    "買い目メモ：単勝 99 abc点\n\n"
    "【買い目】\n"
)
_err_broken_guard = validation.prediction_errors(
    pred_broken_bet_before_empty_heading, fx_all_low, max_total=3000
)
check(
    "prediction_errors: broken bet-like line before empty 【買い目】 is rejected even when eligible",
    bool(_err_broken_guard) and "買い目がありません" in _err_broken_guard,
    f"got {_err_broken_guard}",
)

# validate_local_prediction: eligible empty bets passes; ineligible fails
local_obj_empty = {
    "marks": [
        {"mark": "◎", "number": 10, "win_pct": 30, "top3_pct": 60, "reason": "本命"},
        {"mark": "○", "number": 4, "win_pct": 20, "top3_pct": 50, "reason": "対抗"},
        {"mark": "▲", "number": 1, "win_pct": 15, "top3_pct": 40, "reason": "単穴"},
        {"mark": "△", "number": 2, "win_pct": 10, "top3_pct": 30, "reason": "連下"},
    ],
    "bets": [],
    "comment": "EV不足のため見送り。",
}
check(
    "validate_local_prediction: eligible empty bets passes, ineligible fails",
    validation.validate_local_prediction(local_obj_empty, fx_all_low, max_total=3000) == []
    and "買い目がありません"
    in validation.validate_local_prediction(local_obj_empty, fx_one_high, max_total=3000),
)


class _InitialPassSchemaStub:
    name = "init_pass_schema"

    def __init__(self):
        self.seen_schema = None

    def chat_json(self, system, user, schema, model=None, max_tokens=None):
        self.seen_schema = schema
        return copy.deepcopy(local_obj_empty)


_schema_stub = _InitialPassSchemaStub()
_rendered_pass = structured.generate_structured_prediction(
    _schema_stub, fx_all_low, cap=3000
)
check(
    "generate_structured_prediction: uses minItems=0 copy without mutating PREDICTION_SCHEMA",
    _schema_stub.seen_schema["properties"]["bets"]["minItems"] == 0
    and structured.PREDICTION_SCHEMA["properties"]["bets"]["minItems"] == 1
    and "【買い目】" in _rendered_pass,
)

# reflection_user_prompt & build_review_text for passed AI
_refl_state = {
    "final_marks": {
        "chatgpt": {k: list(v) for k, v in marks_4.items()},
        "claude": {k: list(v) for k, v in marks_4.items()},
    },
    "bets": {"chatgpt": "", "claude": "単勝 2 1000点"},
    "pass_gate": state_mix["pass_gate"],
    "conclusion_ranking": [{"number": 10, "name": _names[10], "score": 10}],
    "review": {
        "points": {
            "chatgpt": {"staked": 0, "returned": 0, "balance": 10000},
            "claude": {"staked": 1000, "returned": 2900, "balance": 11900},
        },
        "standings": {"claude": 11900, "chatgpt": 10000},
    },
}
_refl_pass = review_text.reflection_user_prompt(
    fx_all_low, synth_results, _refl_state, "chatgpt"
)
_refl_bet = review_text.reflection_user_prompt(
    fx_all_low, synth_results, _refl_state, "claude"
)
check(
    "reflection_user_prompt: passed AI gets 見送り note with EVs and no 買い目; bettor keeps 買い目",
    "【見送り】" in _refl_pass
    and "0点" in _refl_pass
    and "◎ 10番 EV 0.75" in _refl_pass
    and "○ 4番 EV 0.80" in _refl_pass
    and "▲ 1番 EV 0.90" in _refl_pass
    and "△ 2番 EV 0.95" in _refl_pass
    and "【あなたの買い目】" not in _refl_pass
    and "【見送り】" not in _refl_bet
    and "【あなたの買い目】" in _refl_bet,
    f"got:\n{_refl_pass}",
)
_refl_state_none_ev = copy.deepcopy(_refl_state)
_refl_state_none_ev["pass_gate"]["chatgpt"]["evs"] = {
    "◎": 0.75, "○": None, "▲": 0.9, "△": 0.95,
}
_refl_none_ev = review_text.reflection_user_prompt(
    fx_all_low, synth_results, _refl_state_none_ev, "chatgpt"
)
_refl_state_no_evs = copy.deepcopy(_refl_state)
_refl_state_no_evs["pass_gate"]["chatgpt"] = {"pass_eligible": True, "passed": True}
_refl_no_evs = review_text.reflection_user_prompt(
    fx_all_low, synth_results, _refl_state_no_evs, "chatgpt"
)
check(
    "reflection_user_prompt: None EV renders EV 不明 and missing evs degrades gracefully",
    "○ 4番 EV 不明" in _refl_none_ev
    and "◎ 10番 EV 0.75" in _refl_none_ev
    and "【見送り】" in _refl_no_evs
    and "見送り判定時の単勝EV" not in _refl_no_evs,
    f"got none_ev:\n{_refl_none_ev}\nno_evs:\n{_refl_no_evs}",
)

_rev_txt = review_text.build_review_text(fx_all_low, synth_results, _refl_state)
check(
    "build_review_text: mentions passed AI display name and 見送り (not non-passed AI)",
    "ChatGPT は個人ゲートにより見送りました（買い目なし）。" in _rev_txt
    and "Claude は個人ゲートにより見送りました" not in _rev_txt,
    f"got:\n{_rev_txt}",
)


# _generate_prediction_texts dry-run: eligible AI starts with empty bets from initial prediction
class _InitialPassCloudStub:
    name = "init_pass_cloud"

    def chat(self, system, user, model=None, max_tokens=None):
        if "次のレースの予想をしてください" in user:
            return pred_empty_bets
        return (
            "議論しました。印はそのまま見送り維持です。\n\n【最終票】\n"
            f"◎ 10 {_names[10]} 勝率30%\n"
            f"○ 4 {_names[4]} 勝率20%\n"
            f"▲ 1 {_names[1]} 勝率15%\n"
            f"△ 2 {_names[2]} 勝率10%"
        )


class _InitialPassLocalStub:
    name = "init_pass_local"

    def chat(self, system, user, model=None, max_tokens=None):
        return "議論します。見送り方針で印は維持します。"

    def chat_json(self, system, user, schema, model=None, max_tokens=None):
        props = schema.get("properties") or {}
        if "bets" in props:
            return copy.deepcopy(local_obj_empty)
        return {"marks": copy.deepcopy(local_obj_empty["marks"]), "comment": ""}


_gen_init_pass = o._generate_prediction_texts(
    fx_all_low,
    [
        (_p_cloud1, _InitialPassCloudStub()),
        (_local_p, _InitialPassLocalStub()),
    ],
)
check(
    "e2e: eligible cloud and local AIs complete from initial empty bets with pass_gate.passed=True",
    _gen_init_pass["excluded"] == []
    and _gen_init_pass["bet_revisions"] == {}
    and _gen_init_pass["final_bets"]["chatgpt"] == []
    and _gen_init_pass["final_bets"]["local"] == []
    and _gen_init_pass["pass_gate"]["chatgpt"]["pass_eligible"] is True
    and _gen_init_pass["pass_gate"]["chatgpt"]["passed"] is True
    and _gen_init_pass["pass_gate"]["local"]["pass_eligible"] is True
    and _gen_init_pass["pass_gate"]["local"]["passed"] is True
    and "chatgpt" in _gen_init_pass["final_marks"]
    and "local" in _gen_init_pass["final_marks"],
    f"got pg={_gen_init_pass['pass_gate']}, rev={_gen_init_pass['bet_revisions']}, excl={_gen_init_pass['excluded']}",
)

print()
print(f"SUMMARY: {passed_count} PASS / {len(fails)} FAIL")
if fails:
    print("FAILED:", ", ".join(fails))
    sys.exit(1)
print("ALL CHECKS PASSED")
