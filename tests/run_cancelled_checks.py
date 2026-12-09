"""Offline checks for cancelled-race handling (DEV-001, 2026-12-09).

No network: the cancellation page is a minimal HTML replica of the
netkeiba result-page shape (Payout_Detail_Table rows whose 組番 cell is
返還, plus the 取り止め sentence from the real 2026-12-06 pages), and
the settlement checks use a temp ledger.
`.venv/bin/python tests/run_cancelled_checks.py` must end with
"ALL CHECKS PASSED".
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import build_fixture as bf  # noqa: E402
import points as points_mod  # noqa: E402
import settlement  # noqa: E402
import review_text  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402
from hashtags import hashtag_line  # noqa: E402

fails = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("PASS" if cond else "FAIL"), name, detail if not cond else "")
    if not cond:
        fails.append(name)


# --- detect_cancellation ------------------------------------------------
# Real-page shape (NAR, 2026-12-06 Kochi 11R): every ticket type's
# 組番 cell reads 返還, the 払戻金 cell 100円, and the body carries the
# 取り止め sentence. 佐賀6R (weather) phrases it 天候不良のため.
CANCEL_HTML = """
<html><body>
<p>本レースは、落雷の影響により取り止めとなりました。</p>
<table class="Payout_Detail_Table">
<tr><th>単勝</th><td>返還</td><td>100円</td></tr>
<tr><th>複勝</th><td>返還</td><td>100円</td></tr>
<tr><th>馬連</th><td>返還</td><td>100円</td></tr>
<tr><th>3連単</th><td>返還</td><td>100円</td></tr>
</table>
</body></html>
"""
WEATHER_HTML = """
<html><body>
<p>天候不良のため取り止めとなりました。</p>
<table class="Payout_Detail_Table">
<tr><th>単勝</th><td>返還</td><td>100円</td></tr>
</table>
</body></html>
"""
REFUND_ONLY_HTML = """
<html><body>
<table class="Payout_Detail_Table">
<tr><th>単勝</th><td>返還</td><td>100円</td></tr>
</table>
</body></html>
"""
NORMAL_HTML = """
<html><body>
<p>レースは無事に施行されました。</p>
<table class="Payout_Detail_Table">
<tr><th>単勝</th><td>4</td><td>300円</td></tr>
<tr><th>3連複</th><td>1-4-7</td><td>1,200円</td></tr>
</table>
</body></html>
"""

soup_cancel = BeautifulSoup(CANCEL_HTML, "html.parser")
soup_weather = BeautifulSoup(WEATHER_HTML, "html.parser")
soup_refund = BeautifulSoup(REFUND_ONLY_HTML, "html.parser")
soup_normal = BeautifulSoup(NORMAL_HTML, "html.parser")

check("cancel: refund rows + 取り止め文 -> reason extracted",
      bf.detect_cancellation(soup_cancel)
      == "本レースは、落雷の影響により取り止めとなりました。")
check("cancel: weather page -> reason extracted",
      bf.detect_cancellation(soup_weather)
      == "天候不良のため取り止めとなりました。")
check("cancel: refund rows without a sentence -> empty reason",
      bf.detect_cancellation(soup_refund) == "")
check("cancel: normal payout table -> None",
      bf.detect_cancellation(soup_normal) is None)
check("cancel: refund rows are dropped by parse_payouts (why the "
      "fallback would die on a cancelled page)",
      bf.parse_payouts(soup_cancel) == {})

# --- settle_race_points: cancelled race refunds every bet -----------------
cancelled_results = {
    "race_id": "202655120611",
    "race": "第1回 中止確認（G3）",
    "date": "2026-12-06",
    "venue": "高知競馬場",
    "winning_time": None,
    "race_summary": "",
    "finish": [],
    "payouts_jpy": {},
    "cancelled": True,
    "cancel_reason": "天候不良のため取り止めとなりました。",
    "sources": ["netkeiba race_id=202655120611 (keiba-scraping)"],
}
fixture_cancel = {
    "race": {"race_id": "202655120611", "name": "中止確認", "grade": "G3"},
    "horses": [{"number": 1, "name": "サンプル一号", "bracket": 1}],
}
text_gemini = (
    "◎ 3 アイアンテール 勝率25% 3着内50% — 本命。\n\n"
    "【買い目】\n単勝 3 300点\n馬連 2-3 700点"
)
text_local = (
    "◎ 5 ローカルホース 勝率20% 3着内40% — 対抗。\n\n"
    "【買い目】\n単勝 5 1000点"
)
state_cancel = {
    "race": "第1回 中止確認（G3）",
    "race_id": "202655120611",
    "texts": {
        "predictions": {
            # final_bets entry wins for chatgpt (staked 400 + 600)
            "chatgpt": "superseded by final_bets",
            # no final_bets entry: parsed from the prediction text
            "gemini": text_gemini,
            # excluded at the debate stage: has BOTH a text and a
            # final_bets entry and must never be settled
            "local": text_local,
        }
    },
    "final_bets": {
        "chatgpt": [
            {"type": "単勝", "numbers": [2], "amount": 400},
            {"type": "3連複", "numbers": [1, 2, 4], "amount": 600},
        ],
        "local": [{"type": "単勝", "numbers": [5], "amount": 1000}],
    },
    "excluded": [{"username": "local"}],
    "final_bet": "単勝 2 500点\n3連複 1-2-4 500点",
}

with tempfile.TemporaryDirectory() as td:
    led = points_mod.PointsLedger(Path(td) / "points.json")
    recs = settlement.settle_race_points(
        fixture_cancel, cancelled_results, state_cancel, led
    )
    check("refund: final_bets AI settles staked == returned",
          recs["chatgpt"]["staked"] == 1000
          and recs["chatgpt"]["returned"] == 1000
          and led.balance("chatgpt") == 10000)
    check("refund: text-parsed AI settles staked == returned",
          recs["gemini"]["staked"] == 1000
          and recs["gemini"]["returned"] == 1000
          and led.balance("gemini") == 10000)
    check("refund: conclusion final bet settles staked == returned",
          recs[settlement.MC_USERNAME]["staked"] == 1000
          and recs[settlement.MC_USERNAME]["returned"] == 1000
          and led.balance(settlement.MC_USERNAME) == 10000)
    check("refund: excluded AI is never settled",
          "local" not in recs and led.balance("local") == 10000)
    recs2 = settlement.settle_race_points(
        fixture_cancel, cancelled_results, state_cancel, led
    )
    check("refund: re-settling is idempotent",
          all(led.balance(u) == 10000
              for u in ("chatgpt", "gemini", settlement.MC_USERNAME, "local"))
          and recs2["chatgpt"] == recs["chatgpt"])

# --- settle_race_points: gate pass on a cancelled race stays 0/0 -----------
state_gate = dict(state_cancel)
del state_gate["final_bet"]
state_gate["conclusion_gate"] = {"decision": "pass"}
with tempfile.TemporaryDirectory() as td:
    led = points_mod.PointsLedger(Path(td) / "points.json")
    recs = settlement.settle_race_points(
        fixture_cancel, cancelled_results, state_gate, led
    )
    check("refund: gate pass on a cancelled race stays 0/0",
          recs[settlement.MC_USERNAME]["staked"] == 0
          and recs[settlement.MC_USERNAME]["returned"] == 0
          and led.balance(settlement.MC_USERNAME) == 10000)

# --- settle_race_points: no final bet, no gate -> conclusion untouched -----
state_no_conclusion = dict(state_cancel)
del state_no_conclusion["final_bet"]
with tempfile.TemporaryDirectory() as td:
    led = points_mod.PointsLedger(Path(td) / "points.json")
    recs = settlement.settle_race_points(
        fixture_cancel, cancelled_results, state_no_conclusion, led
    )
    check("refund: no final bet and no gate -> conclusion not recorded",
          settlement.MC_USERNAME not in recs
          and led.balance(settlement.MC_USERNAME) == 10000)

# --- build_review_text: cancelled race gets the dedicated text -------------
review_state = {
    "race": "第1回 中止確認（G3）",
    "race_id": "202655120611",
    "excluded": [{"username": "local", "stage": "debate"}],
    "review": {
        "points": {
            "chatgpt": {"staked": 1000, "returned": 1000, "balance": 10000},
            "gemini": {"staked": 1000, "returned": 1000, "balance": 9000},
            "shikai": {"staked": 1000, "returned": 1000, "balance": 12000},
        },
        "standings": {"chatgpt": 10000, "gemini": 9000, "shikai": 12000},
        "ab": {"skipped": "レース中止のためA/B記録なし"},
    },
}
cancel_text = review_text.build_review_text(
    fixture_cancel, cancelled_results, review_state
)
check("review: starts with the 【回顧】 header",
      cancel_text.startswith("【回顧】第1回 中止確認（G3）"))
check("review: states the cancellation with the reason",
      "中止" in cancel_text and "天候不良のため取り止めとなりました。" in cancel_text)
check("review: states all bets were refunded", "返還" in cancel_text)
check("review: excluded-AI line is kept",
      "不参加のAI（生成段階で除外され、精算・反省の対象外）: @local（debate段階）"
      in cancel_text)
check("review: settlement block in the points_rec format",
      "精算（累積収支）：" in cancel_text
      and "  ChatGPT: 賭け 1,000点 → 払戻 1,000点（+0点）累積収支 ±0点"
      in cancel_text
      and "  Gemini: 賭け 1,000点 → 払戻 1,000点（+0点）累積収支 -1,000点"
      in cancel_text
      and "  結論口座: 賭け 1,000点 → 払戻 1,000点（+0点）累積収支 +2,000点"
      in cancel_text)
check("review: standings line when present",
      "現在の順位（累積収支）: 1位 結論口座 +2,000点 / 2位 ChatGPT ±0点"
      " / 3位 Gemini -1,000点" in cancel_text)
check("review: no finish table / winning time",
      "着順" not in cancel_text and "勝ちタイム" not in cancel_text)
check("review: ends with the hashtag line",
      cancel_text.endswith("\n" + hashtag_line(fixture_cancel)))
check("review: no EV section", "期待値の検証" not in cancel_text)

# also with no reason and a bare state: still safe, still no 着順
bare_results = dict(cancelled_results, cancel_reason="")
bare_text = review_text.build_review_text(
    fixture_cancel, bare_results, None
)
check("review: no reason / no state -> plain cancelled note",
      "レースは中止となりました。" in bare_text
      and "返還" in bare_text
      and "着順" not in bare_text and "勝ちタイム" not in bare_text)

print()
if fails:
    print("FAILED:", ", ".join(fails))
    sys.exit(1)
print("ALL CHECKS PASSED")
