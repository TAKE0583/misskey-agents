#!/usr/bin/env python3
"""Debate orchestrator for the AI議論サーバー (Misskey) racing predictions.

Flow (one race):
  1. @shikai (MC) posts the race thread opening.
  2. @chatgpt / @claude / @gemini each post a comprehensive prediction
     (marks + reasoning) as a reply.
  3. One debate round: each AI reads the other two predictions and posts
     a response (agreement / objection / mark revisions).
  4. @shikai consolidates a single final conclusion from all marks.
  5. Later, with --review and a results file, @shikai posts a review
     comparing the conclusion and each AI's marks with the actual result.

Safety:
  * Default is --dry-run: everything is printed, nothing is posted, and
    no credentials are fetched.
  * Posting requires the explicit --live flag.
  * The prediction flow NEVER reads a results file. Results are only
    loaded inside the --review branch.
  * Credentials are fetched in memory only (see misskey_client.fetch_tokens)
    and only in --live mode.

Usage:
  python3 orchestrator.py --dry-run --mock
  python3 orchestrator.py --live                      # needs all providers ready
  python3 orchestrator.py --review --results fixtures/2025-elizabeth-cup-results.json --dry-run
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import providers  # noqa: E402
import points as points_mod  # noqa: E402
import reflection_memory as memory_mod  # noqa: E402
from misskey_client import MisskeyClient, fetch_tokens  # noqa: E402
from hashtags import (  # noqa: E402
    PROJECT_TAG, _TAG_ANNOTATION, _TAG_BRACKETED, _TAG_INVALID,
    _tag_fragment, hashtag_line, race_hashtag, venue_hashtag,
)
from race_text import MARK_RE, parse_marks, person_stats_text, race_text  # noqa: E402
from common import (  # noqa: E402
    LOCAL_PERSONA, MARKS, MARK_SCORE, MC_USERNAME, PERSONAS, PROB_LINE_RE,
)
from market import (  # noqa: E402
    MARKET_DISTORT_MIN_COUNT, MARKET_DISTORT_MIN_RATIO, MARKET_SENTINEL_ODDS,
    annotate_market, fixture_market, market_ballot_marks, market_distortion,
    market_prompt_note, market_win_prob,
)
from validation import (  # noqa: E402
    BET_HEADING_RE, BET_LINE_RE, BET_TYPES, extract_bets, fair_odds,
    parse_bet_lines, parse_probabilities, prediction_errors,
    render_local_prediction, validate_bets, validate_local_prediction,
    validate_marks, validate_probabilities,
)
from structured import (  # noqa: E402
    BALLOT_PROB_RE, BALLOT_SCHEMA, LOCAL_SYSTEM, PREDICTION_SCHEMA,
    SYSTEM_TEMPLATE, _resolve_ballot_probs, _structured_with_retry,
    budget_line, canonical_marks, generate_structured_ballot,
    generate_structured_prediction, parse_ballot_probs, render_ballot_block,
    splice_ballot, validate_ballot_obj,
)
from pool_models import (  # noqa: E402
    POOL_ASTRA_MODEL, POOL_FALLBACK_MODEL, POOL_FLAGSHIP_DAILY,
    POOL_SAFETY_RESERVE, POOL_SMALL_MODELS, RUNS_DIR,
    TOP_GRADE_MODELS, USAGE_LOG, _GRADE_TRANSLATE, _JST, _ROMAN_DIGITS,
    _TOP_GRADE_KEYS, _fixture_pool_key, _grade_key, _plan_path,
    _pool_day_key_for, _pool_decision, _pool_window, _save_plan,
    apply_top_grade_models, create_pool_plan, estimate_race_tokens,
    flagship_tokens_used, grade_rank, is_top_grade, refresh_pool_plan,
)
from runstate import (  # noqa: E402
    RaceLock, RunState, _backfill_race_id, _legacy_results_mismatch,
    _legacy_state_mismatch, _migrate_legacy_state, check_race_identity,
    fixture_race_id, state_path_for,
)
from gate import (  # noqa: E402
    EDGE_MARGIN, LONGSHOT_MIN_MARKET_PROB, MARKET_USERNAME,
    build_probability_vector, evaluate_conclusion_gate,
)
from settlement import (  # noqa: E402
    PAYOUT_KEY, bet_return, ev_summary, settle_race_points,
)
from ab_ledger import (  # noqa: E402
    AB_JUDGE_AT_RACES, AB_STANDINGS_MIN_RACES, ABLedger, _flat_win_roi,
    _score_vector, ab_ledger_path, ab_standings_text, record_ab_for_race,
    score_ab_race,
)
from review_text import (  # noqa: E402
    build_review_text, display_name, reflection_user_prompt,
)

# --- Market anchor, conclusion gate, A/B measurement (2026-11-05) --------
# Adopted from the prior-art survey (research report §4, items 1/2/4).
# The closing market is a strong, well-calibrated forecast, so:
# (1) fixtures carry a de-vigged market win probability per horse, the
#     prompts ask each AI to justify its win% AS A DEVIATION from the
#     market, and the market itself votes as one extra ballot;
# (2) the conclusion account bets only when the panel's aggregate win
#     probability for its anchor clears the market by EDGE_MARGIN, and
#     a horse the market prices below LONGSHOT_MIN_MARKET_PROB can
#     never anchor the conclusion bet (the longshot cap);
# (4) pre-debate vs post-debate aggregates are scored permanently
#     (A/B ledger) so the debate's value is measured, not assumed.


def build_final_bet(ranking: list, fixture: dict,
                    total: int = 1000) -> list[dict] | None:
    """The moderator's consolidated bet, built deterministically from the
    final ranking so it is valid by construction (finding 6). `total` is
    the conclusion account's stake for this race (its points cap applies;
    the two legs split it as evenly as 100-point units allow)."""
    nums = [num for num, _info in ranking]
    bets: list[dict] | None = None
    first = (total // 2 // 100) * 100
    rest = total - first
    if len(nums) >= 3 and first > 0:
        bets = [
            {"type": "単勝", "numbers": [nums[0]], "amount": first},
            {"type": "3連複", "numbers": sorted(nums[:3]), "amount": rest},
        ]
    elif len(nums) == 2 and first > 0:
        bets = [
            {"type": "単勝", "numbers": [nums[0]], "amount": first},
            {"type": "馬連", "numbers": sorted(nums[:2]), "amount": rest},
        ]
    elif len(nums) >= 1 and total > 0:
        bets = [{"type": "単勝", "numbers": [nums[0]], "amount": total}]
    if bets is not None:
        errors = validate_bets(bets, fixture, expected_total=total)
        assert not errors, f"final bet must validate: {errors}"
    return bets


def format_bets(bets: list[dict]) -> str:
    return "\n".join(
        f"{b['type']} {'-'.join(str(n) for n in b['numbers'])} {b['amount']}点"
        for b in bets
    )


class Emitter:
    """Prints in dry-run mode; posts to Misskey in live mode."""

    def __init__(self, live: bool, usernames: list[str] | None = None):
        self.live = live
        self.client = MisskeyClient() if live else None
        roster = usernames or [p["username"] for p in PERSONAS]
        self.tokens = (
            fetch_tokens([MC_USERNAME] + roster)
            if live
            else {}
        )

    def emit(self, username: str, text: str, reply_to: str | None) -> str | None:
        if not self.live:
            target = f" (reply to {reply_to})" if reply_to else ""
            print(f"\n===== @{username}{target} =====")
            print(text)
            return f"dryrun-{username}-{abs(hash(text)) % 10**8}"
        # Reconcile before posting: if an identical note by this author
        # already exists (e.g. a previous run posted it but the response
        # was lost), adopt it instead of posting a duplicate.
        existing = self.client.find_note_by_text(
            self.tokens[username], text, reply_to
        )
        if existing:
            print(
                f"[adopted existing note {existing} for @{username}]",
                file=sys.stderr,
            )
            return existing
        note = self.client.post_note(self.tokens[username], text, reply_id=reply_to)
        time.sleep(1)
        return note.get("id")


def build_providers(mock: bool, roster: list[dict] | None = None) -> list[tuple[dict, providers.BaseProvider]]:
    built = []
    for persona in (roster or PERSONAS):
        if mock:
            built.append((persona, providers.MockProvider(persona["display"])))
        else:
            built.append((persona, persona["provider"]()))
    return built


def preflight(built, live: bool) -> None:
    """Fail early (before any post) if a real provider is not wired yet."""
    problems = []
    for persona, prov in built:
        if isinstance(prov, providers._HelperProvider):
            if prov._helper is None or not (prov.model or prov.default_model):
                problems.append(persona["display"])
    if problems and live:
        raise SystemExit(
            "Cannot run live: providers not configured yet: "
            + ", ".join(problems)
            + ". Register their keys in the Secure Vault first (or use --mock)."
        )


def _ballot_errors(text: str, fixture: dict) -> tuple[dict, list[str]]:
    idx = text.rfind("【最終票】")
    if idx < 0:
        return {}, ["【最終票】のセクションがありません"]
    marks = parse_marks(text[idx:])
    return marks, validate_marks(marks, fixture)


def _score_view(points: dict | None, built, display_of: dict) -> str:
    """One-line scoreboard for posts, as cumulative P&L (累積収支):
    'ChatGPT +29,430点 / ...'. The raw balance is never displayed."""
    if not points:
        return ""
    parts = [
        f"{display_of.get(u, u)} {points_mod.format_score(v['balance'])}点"
        for u, v in points.items()
    ]
    return " / ".join(parts)


class _StageFailure(RuntimeError):
    """A generation-stage failure carrying the stage name, so the caller
    can record WHERE an excluded AI fell out (prediction/debate/ballot)."""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


def _generate_text_prediction(prov, persona: dict, fixture: dict, body: str,
                              cap: int | None, memory: str = "") -> str:
    """One cloud persona's free-text prediction, fully validated, with
    the standard one error-feedback retry. Raises RuntimeError when the
    retry still fails validation."""
    username = persona["username"]
    system = SYSTEM_TEMPLATE.format(display=persona["display"])
    user = f"次のレースの予想をしてください。\n\n{body}"
    user += market_prompt_note(fixture)
    user += memory
    user += budget_line(cap)
    text = prov.chat(system, user)
    errors = prediction_errors(text, fixture, max_total=cap) if text.strip() else ["出力が空でした"]
    if errors:
        print(f"[prediction retry for {username}: {errors}]", file=sys.stderr)
        # Patch-style retry when the first output has content: repeat the
        # model's own output back to it and have it repair only the
        # flagged lines, keeping its picks and bet amounts. Models that
        # repeat a format mistake on a fresh regeneration (Gemini dropping
        # 勝率/3着内率 from the mark lines) keep their judgment and just
        # fix the format. An empty first output has nothing to patch, so
        # it keeps the regeneration-style prompt.
        if text.strip():
            retry_prompt = (
                user
                + "\n\n前回のあなたの出力に次の問題がありました: "
                + " / ".join(errors)
                + "\n前回のあなたの出力は以下の通りです。"
                "その判断内容（印・買い目の選択と金額）は変えず、"
                "問題のある箇所だけを直した、完全な全文を返してください。"
                "確率推定は各印の行に『勝率X% 3着内Y%』の形で必ず含めてください。"
                "修正についての説明・前置き・謝罪は書かないでください。"
                + "\n\n--- 前回の出力 ---\n"
                + text
            )
        else:
            retry_prompt = (
                user
                + "\n\n【重要】前回の出力に次の問題がありました: "
                + " / ".join(errors)
                + "\nすべて直して、印4つ（◎○▲△、すべて異なる実在の馬、各印に勝率と3着内率）と"
                "【買い目】（券種ごとの頭数を守り、金額は100単位・上限以内）"
                "を含む完全な予想を出し直してください。"
            )
        retry = prov.chat(system, retry_prompt)
        errors = prediction_errors(retry, fixture, max_total=cap) if retry.strip() else ["再生成の出力が空でした"]
        if errors:
            exc = RuntimeError(
                f"prediction from {username} failed validation after retry: {errors}"
            )
            exc.failed_outputs = [
                {"attempt": 1, "text": text},
                {"attempt": 2, "text": retry},
            ]
            raise exc
        text = retry
    return text


def _generate_debate_and_ballot(prov, persona: dict, fixture: dict, body: str,
                                predictions: dict, roster: list):
    """One persona's debate reply plus its validated final ballot, as
    (debate text, {mark: (number, name)}, {number: win_pct}). Raises
    _StageFailure with the failing stage on irrecoverable problems,
    RuntimeError otherwise."""
    username = persona["username"]
    others = "\n\n".join(
        f"--- {p['display']} の予想 ---\n{predictions[p['username']]}"
        for p, _ in roster
        if p["username"] != username and p["username"] in predictions
    )
    # The local model generates slowly and its context is precious:
    # for the structured persona, trim the debate prompt (shorter
    # form lines, other predictions excerpted) and cap the reply
    # budget. Cloud personas keep the full context. (The untrimmed
    # prompt plus a 4096-token context made the local debate call
    # hit its 600s timeout in the 2026-11-05 Monbetsu 12R dry run.)
    prompt_body, prompt_others, chat_budget = body, others, None
    if persona.get("structured"):
        prompt_body = race_text(fixture, form_limit=3)
        prompt_others = "\n\n".join(
            f"--- {p['display']} の予想 ---\n{predictions[p['username']][:500]}"
            for p, _ in roster
            if p["username"] != username and p["username"] in predictions
        )
        chat_budget = 2500
    system = SYSTEM_TEMPLATE.format(display=persona["display"])
    user = (
        "他のAIの予想が出そろいました。元の出走データと各AIの予想を踏まえて、"
        "議論として応答してください。最も同意できる点と最も異論のある点を"
        "具体的に挙げてください。\n"
        "最後に、議論を踏まえたあなたの最終票を必ず次の形式で書いてください"
        "（買い目は初期予想から変えません。最終票はすべて異なる実在の馬にし、"
        "各印には議論後のあなたの勝率推定も併記してください）:\n"
        "【最終票】\n◎ 馬番 馬名 勝率○%\n○ 馬番 馬名 勝率○%\n"
        "▲ 馬番 馬名 勝率○%\n△ 馬番 馬名 勝率○%\n"
        + market_prompt_note(fixture)
        + f"\n\n【元の出走データ】\n{prompt_body}\n\n"
        f"【自分の予想】\n{predictions[username]}\n\n【他のAIの予想】\n{prompt_others}"
    )
    try:
        text = prov.chat(system, user, max_tokens=chat_budget)
    except Exception as exc:  # noqa: BLE001 - re-raised with stage info
        raise _StageFailure("debate", f"debate generation failed: {exc}") from exc
    if not text.strip():
        raise _StageFailure("debate", f"empty debate reply from {username}")
    if persona.get("structured") and hasattr(prov, "chat_json"):
        context = (
            "次のレースについて、他のAIとの議論を踏まえた最終票をJSONで出してください。\n\n"
            f"【元の出走データ】\n{race_text(fixture, form_limit=3)}\n\n"
            f"【自分の予想】\n{predictions[username]}\n\n"
            f"【他のAIの予想（抜粋）】\n{prompt_others}\n\n【自分の議論】\n{text[:800]}"
        )
        try:
            ballot, stated = generate_structured_ballot(prov, fixture, context)
        except Exception as exc:  # noqa: BLE001 - re-raised with stage info
            raise _StageFailure("ballot", f"structured ballot failed: {exc}") from exc
        probs = _resolve_ballot_probs(ballot, stated, predictions[username])
        # Publish the validated structured ballot, not whatever the
        # free-form debate prose happened to claim (finding 1).
        return splice_ballot(text, ballot, probs), ballot, probs
    marks, errors = _ballot_errors(text, fixture)
    if errors:
        print(f"[ballot retry for {username}: {errors}]", file=sys.stderr)
        try:
            retry = prov.chat(
                system,
                "最終票だけを出し直してください。前回の問題: "
                + " / ".join(errors)
                + "\n次の形式のみで出力してください（各印に勝率も併記）:\n"
                "【最終票】\n◎ 馬番 馬名 勝率○%\n○ 馬番 馬名 勝率○%\n"
                "▲ 馬番 馬名 勝率○%\n△ 馬番 馬名 勝率○%\n\n"
                f"【元の出走データ】\n{body}",
            )
        except Exception as exc:  # noqa: BLE001 - re-raised with stage info
            raise _StageFailure("ballot", f"ballot retry failed: {exc}") from exc
        marks, errors = _ballot_errors(retry, fixture)
        if errors:
            raise _StageFailure(
                "ballot",
                f"final ballot from {username} failed validation after retry: {errors}",
            )
        head = text.rfind("【最終票】")
        base = text[:head].rstrip() if head >= 0 else text.rstrip()
        text = base + "\n\n" + retry.strip()
    names = {h["number"]: h["name"] for h in fixture["horses"]}
    canonical = {
        mk: (num, names.get(num, name)) for mk, (num, name) in marks.items()
    }
    probs = _resolve_ballot_probs(
        canonical, parse_ballot_probs(text), predictions[username]
    )
    return text, canonical, probs


# --- Bet/final-mark reconciliation (2026-11-05) ----------------------------
# Bets are fixed at prediction time, but the debate can move an AI's
# marks afterwards — the Funabashi 11R case: @local's final ◎ flipped
# 14 -> 5 in the debate while every one of its bets still rode the
# initial ◎14, a horse its final ballot no longer marked at all. After
# the final ballots are known, each AI's bets are checked against its
# FINAL marks; a contradiction triggers a bets-only regeneration, and
# if that also fails the bets are rebuilt deterministically from the
# final marks (the same builder as the moderator's final bet). The
# race never aborts over a stale bet slip, and settlement always uses
# the reconciled bets.

PASS_EV_THRESHOLD = 1.0


def _lookup_win_pct(probs: dict, mk: str, num: int) -> float | None:
    if not probs:
        return None
    if num in probs:
        val = probs[num]
        return float(val) if isinstance(val, (int, float)) else None
    if str(num) in probs:
        val = probs[str(num)]
        return float(val) if isinstance(val, (int, float)) else None
    if mk in probs:
        val = probs[mk]
        if isinstance(val, (tuple, list)) and len(val) >= 2:
            if isinstance(val[1], (int, float)):
                return float(val[1])
        elif isinstance(val, (int, float)):
            return float(val)
    return None


def pass_eligibility(
    probs: dict, marks: dict, fixture: dict
) -> tuple[bool, dict[str, float | None]]:
    """Personal pass gate (DEV-012): an AI may choose empty bets (見送り)
    only when all four of its marked horses (◎○▲△) have win EV
    (own win_pct / 100 * fixture market.odds) strictly below 1.0.

    If any marked horse has missing/null odds or sentinel odds (>= 999),
    or lacks a valid mark or probability, eligibility cannot be
    confirmed and returns eligible=False."""
    odds_by_num: dict[int, float | None] = {}
    for h in fixture.get("horses") or []:
        m = h.get("market") or {}
        raw = m.get("odds")
        if raw is None:
            odds_by_num[h["number"]] = None
        else:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                odds_by_num[h["number"]] = None
            else:
                odds_by_num[h["number"]] = (
                    val if 0.0 < val < MARKET_SENTINEL_ODDS else None
                )

    evs: dict[str, float | None] = {}
    eligible = True
    for mk in MARKS:
        entry = (marks or {}).get(mk)
        if not entry:
            evs[mk] = None
            eligible = False
            continue
        num = int(entry[0]) if isinstance(entry, (tuple, list)) else int(entry)
        win_pct = _lookup_win_pct(probs, mk, num)
        odds = odds_by_num.get(num)
        if win_pct is None or win_pct <= 0 or odds is None:
            evs[mk] = None
            eligible = False
            continue
        ev_raw = (win_pct / 100.0) * odds
        evs[mk] = round(ev_raw, 4)
        if not (ev_raw < PASS_EV_THRESHOLD - 1e-12):
            eligible = False
    return eligible, evs


BETS_REGEN_SCHEMA = {
    "type": "object",
    "properties": {"bets": PREDICTION_SCHEMA["properties"]["bets"]},
    "required": ["bets"],
}

BETS_REGEN_ALLOW_EMPTY_SCHEMA = {
    "type": "object",
    "properties": {
        "bets": {
            **PREDICTION_SCHEMA["properties"]["bets"],
            "minItems": 0,
        }
    },
    "required": ["bets"],
}


def bet_consistency_errors(bets: list[dict], final_marks: dict,
                           fixture: dict,
                           allow_empty: bool = False) -> list[str]:
    """Bets contradict the final marks when a leg names a horse outside
    the final four marks, or when no bet covers the final ◎ at all.
    When `allow_empty` is True (DEV-012 personal pass gate), empty bets
    are a valid pass and do not trigger consistency errors.
    枠連 legs are bracket numbers, so a bracket leg contradicts only
    when its bracket contains no marked horse, and it covers the ◎
    when the ◎'s own bracket is among the legs."""
    if not bets and allow_empty:
        return []
    errors: list[str] = []
    marked = {num for num, _name in final_marks.values()}
    honmei = (final_marks.get("◎") or (None, ""))[0]
    bracket_of = {h["number"]: h["bracket"] for h in fixture["horses"]}
    honmei_covered = False
    for b in bets:
        numbers = b.get("numbers") or []
        if b.get("type") == "枠連":
            for br in numbers:
                in_bracket = {
                    h["number"] for h in fixture["horses"] if h["bracket"] == br
                }
                if not in_bracket & marked:
                    errors.append(f"枠連 の枠 {br} には最終印の馬が1頭もいません")
            if honmei is not None and bracket_of.get(honmei) in numbers:
                honmei_covered = True
        else:
            for num in numbers:
                if num not in marked:
                    errors.append(
                        f"{b.get('type')} の馬番 {num} は最終印（◎○▲△）に含まれません"
                    )
            if honmei is not None and honmei in numbers:
                honmei_covered = True
    if honmei is not None and not honmei_covered:
        errors.append(f"最終◎ {honmei} を含む買い目が1つもありません")
    return errors


def _final_marks_block(final_marks: dict, probs_by_number: dict) -> str:
    lines = []
    for mk in MARKS:
        if mk in final_marks:
            num, name = final_marks[mk]
            p = probs_by_number.get(num)
            pct = f" 勝率{p[0]}% 3着内{p[1]}%" if p else ""
            lines.append(f"{mk} {num} {name}{pct}")
    return "\n".join(lines)


def _regen_prompt(persona: dict, final_marks: dict, probs_by_number: dict,
                  errors: list[str], cap: int | None,
                  allow_empty: bool = False) -> str:
    limit = (
        f"合計は {cap:,} 点以内" if cap is not None else "合計は必ず1,000円ちょうど"
    )
    if not allow_empty:
        return (
            "討論の結果、あなたの最終票は次のとおり確定しましたが、初期予想の買い目が"
            "最終票と矛盾しています。\n\n【最終票】\n"
            + _final_marks_block(final_marks, probs_by_number)
            + "\n\n【矛盾の内容】\n"
            + "\n".join(f"- {e}" for e in errors)
            + "\n\n買い目だけを出し直してください。最終票の4頭だけを使って組み立て"
            "（枠連は枠番で構いません）、最終◎を含む買い目を必ず1つ以上入れてください。"
            f"金額は100単位で、{limit}にしてください。次の形式のみで出力してください:\n"
            "【買い目】\n単勝 7 500\n3連複 1-7-11 500"
        )
    return (
        "討論の結果、あなたの最終票は次のとおり確定しましたが、初期予想の買い目が"
        "最終票と矛盾しています。\n\n【最終票】\n"
        + _final_marks_block(final_marks, probs_by_number)
        + "\n\n【矛盾の内容】\n"
        + "\n".join(f"- {e}" for e in errors)
        + "\n\n買い目だけを出し直してください。"
        "あなたの最終票の印4頭すべてで単勝EV（勝率×単勝オッズ）が1.0未満のため、"
        "このレースは見送り（買い目なし）を選択できます。"
        "買い目を出す場合は最終票の4頭だけを使って組み立ててください"
        f"（枠連は枠番で構いません。最終◎を含め、金額は100単位で{limit}にしてください）。"
        "見送る場合は【買い目】の見出しだけを書いて買い目行を書かないでください"
        "（JSON出力の場合は bets を空配列にしてください）。"
        "次の形式のみで出力してください:\n"
        "【買い目】\n単勝 7 500\n3連複 1-7-11 500"
    )


def _regen_bets_cloud(prov, persona: dict, fixture: dict, final_marks: dict,
                      probs_by_number: dict, errors: list[str],
                      cap: int | None,
                      allow_empty: bool = False) -> list[dict] | None:
    """Bets-only regeneration for a free-text persona: one
    error-feedback retry, then None (the caller falls back)."""
    system = (
        f"あなたは {persona['display']} です。競馬予想AIとして、確定した"
        "最終票に整合する買い目だけを、指定の形式で出し直します。"
    )
    user = _regen_prompt(
        persona, final_marks, probs_by_number, errors, cap,
        allow_empty=allow_empty,
    )
    for _attempt in range(2):
        try:
            text = prov.chat(system, user)
        except Exception as exc:  # noqa: BLE001 - regeneration is best-effort
            print(f"[bets regen failed for {persona['username']}: {exc}]",
                  file=sys.stderr)
            return None
        section = extract_bets(text, limit=100000)
        if not section:
            if allow_empty and BET_HEADING_RE.search(text or ""):
                bets = []
                errs = (
                    validate_bets(bets, fixture, max_total=cap, allow_empty=True)
                    + bet_consistency_errors(
                        bets, final_marks, fixture, allow_empty=True
                    )
                )
            else:
                errs = ["【買い目】のセクションがありません"]
                bets = []
        else:
            bets, perr = parse_bet_lines(section)
            errs = (
                perr
                + validate_bets(
                    bets, fixture, max_total=cap, allow_empty=allow_empty
                )
                + bet_consistency_errors(
                    bets, final_marks, fixture, allow_empty=allow_empty
                )
            )
        if not errs:
            return bets
        if allow_empty:
            user += (
                "\n\n【重要】前回の出力に次の問題がありました: "
                + " / ".join(errs)
                + "\nすべて直して買い目だけを出し直してください"
                "（見送りを選ぶ場合は【買い目】の見出しだけを書いて買い目行を書かないでください）。"
            )
        else:
            user += (
                "\n\n【重要】前回の出力に次の問題がありました: "
                + " / ".join(errs)
                + "\nすべて直して買い目だけを出し直してください。"
            )
    return None


def _regen_bets_structured(prov, fixture: dict, final_marks: dict,
                           probs_by_number: dict, errors: list[str],
                           cap: int | None,
                           allow_empty: bool = False) -> list[dict] | None:
    """Bets-only regeneration for the structured (local) persona, via
    the same chat_json + error-feedback path as its predictions."""
    user = _regen_prompt(
        {}, final_marks, probs_by_number, errors, cap,
        allow_empty=allow_empty,
    ) + "\n買い目は指定されたJSON形式で出力してください。"
    holder: dict = {}

    def validate(obj: object) -> list[str]:
        if not isinstance(obj, dict):
            return ["出力がJSONオブジェクトではありません"]
        bets: list[dict] = []
        errs: list[str] = []
        for b in obj.get("bets") or []:
            if not isinstance(b, dict):
                errs.append(f"買い目の形式が不正です: {b}")
                continue
            try:
                numbers = [int(x) for x in str(b.get("combo", "")).split("-")]
            except ValueError:
                errs.append(f"買い目の組番を解釈できません: {b.get('combo')}")
                continue
            bets.append(
                {"type": b.get("type"), "numbers": numbers, "amount": b.get("amount")}
            )
        errs += validate_bets(
            bets, fixture, max_total=cap, allow_empty=allow_empty
        )
        errs += bet_consistency_errors(
            bets, final_marks, fixture, allow_empty=allow_empty
        )
        if not errs:
            holder["bets"] = bets
        return errs

    schema = (
        BETS_REGEN_ALLOW_EMPTY_SCHEMA if allow_empty else BETS_REGEN_SCHEMA
    )
    try:
        _structured_with_retry(
            prov, LOCAL_SYSTEM, user, schema, validate,
            "bets regeneration",
        )
    except Exception as exc:  # noqa: BLE001 - regeneration is best-effort
        print(f"[bets regen failed (structured): {exc}]", file=sys.stderr)
        return None
    return holder.get("bets")


def _reconcile_bets(fixture: dict, active: list, predictions: dict,
                    final_marks: dict, points: dict | None,
                    cache: dict, save,
                    final_probs: dict | None = None) -> tuple[dict, dict, dict]:
    """Check every active AI's bets against its final marks and repair
    the contradicting ones (regenerate, else deterministic rebuild).
    Also evaluates each AI's personal pass gate (DEV-012): an eligible
    AI (all four final marks' win EV < 1.0) may submit empty bets as a
    valid pass, whereas an ineligible AI's empty bets remain an error
    and go through regeneration / fallback.
    Returns (final_bets, revisions, pass_gate): final_bets maps every
    active username to its authoritative structured bets; revisions
    records, per changed AI, the original bets, the reason, and the
    method; pass_gate records per-AI pass_eligible, passed, and evs.
    Results are cached per AI so a resumed run never re-bills a
    regeneration."""
    cache.setdefault("final_bets", {})
    cache.setdefault("bet_revisions", {})
    cache.setdefault("pass_gate", {})
    final_bets: dict[str, list[dict]] = {}
    revisions: dict[str, dict] = {}
    pass_gate: dict[str, dict] = {}
    for persona, prov in active:
        username = persona["username"]
        init_probs = {
            num: win
            for num, win, _t in parse_probabilities(predictions[username]).values()
        }
        ai_probs = (final_probs or {}).get(username) or init_probs
        eligible, evs = pass_eligibility(
            ai_probs, final_marks[username], fixture
        )
        if username in cache["final_bets"]:
            final_bets[username] = cache["final_bets"][username]
            if username in cache["bet_revisions"]:
                revisions[username] = cache["bet_revisions"][username]
            pass_gate[username] = cache["pass_gate"].get(username) or {
                "pass_eligible": eligible,
                "passed": bool(eligible and not final_bets[username]),
                "evs": evs,
            }
            continue
        bets, perr = parse_bet_lines(
            extract_bets(predictions[username], limit=100000)
        )
        if perr:  # cannot happen: predictions were validated on entry
            raise RuntimeError(f"saved bets for {username} do not parse: {perr}")
        cap = (points or {}).get(username, {}).get("cap")
        errors = (
            validate_bets(bets, fixture, max_total=cap, allow_empty=eligible)
            + bet_consistency_errors(
                bets, final_marks[username], fixture, allow_empty=eligible
            )
        )
        if not errors:
            final_bets[username] = bets
            cache["final_bets"][username] = bets
            pass_gate[username] = {
                "pass_eligible": eligible,
                "passed": bool(eligible and not bets),
                "evs": evs,
            }
            cache["pass_gate"][username] = pass_gate[username]
            save()
            continue
        probs = parse_probabilities(predictions[username])
        probs_by_number = {
            num: (win, top3) for _mk, (num, win, top3) in probs.items()
        }
        if persona.get("structured") and hasattr(prov, "chat_json"):
            new_bets = _regen_bets_structured(
                prov, fixture, final_marks[username], probs_by_number, errors,
                cap, allow_empty=eligible,
            )
        else:
            new_bets = _regen_bets_cloud(
                prov, persona, fixture, final_marks[username],
                probs_by_number, errors, cap, allow_empty=eligible,
            )
        method = "regenerated"
        if new_bets is None:
            marks = final_marks[username]
            ranking = [
                (marks[mk][0], {"name": marks[mk][1]})
                for mk in MARKS if mk in marks
            ]
            total = sum(b["amount"] for b in bets) or (cap or 1000)
            new_bets = build_final_bet(ranking, fixture, total=total)
            method = "deterministic-fallback"
        revisions[username] = {
            "original_bets": bets,
            "final_bets": new_bets,
            "reason": " / ".join(errors),
            "method": method,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        final_bets[username] = new_bets
        cache["final_bets"][username] = new_bets
        cache["bet_revisions"][username] = revisions[username]
        pass_gate[username] = {
            "pass_eligible": eligible,
            "passed": bool(eligible and not new_bets),
            "evs": evs,
        }
        cache["pass_gate"][username] = pass_gate[username]
        save()
    return final_bets, revisions, pass_gate


def _generate_prediction_texts(fixture: dict, built, mc_provider=None,
                               cache: dict | None = None, save=None,
                               points: dict | None = None,
                               memory: dict | None = None) -> dict:
    """Generate every text (predictions, debate, final ballots, conclusion)
    before anything is posted.

    Failure policy (2026-11-05 user decisions): an AI whose generation
    fails irrecoverably at any stage is EXCLUDED from the race and the
    rest proceed; only an exclusion that would leave fewer than two
    active AIs aborts the run (before anything is posted, as before).
    After the final ballots, each AI's bets are reconciled against its
    final marks (see _reconcile_bets).

    Generation is incremental (re-review 2026-11-04, finding 4): each AI's
    prediction, debate+ballot, and the MC prose are stored into `cache`
    (and persisted via `save()`) as soon as they are produced, so a
    failure mid-generation never re-bills the steps that already
    succeeded — a re-run reuses them and generates only what is missing.

    Reflection memory (2026-11-16): `memory` maps a username to a digest
    of that AI's OWN past reflections, resolved by the caller
    (run_prediction) from the reflection-memory store. The digest is
    appended to that AI's prediction prompt only — never to the debate
    prompt, and never to another AI's prompt. Accounts absent from the
    map predict exactly as before.
    """
    if cache is None:
        cache = {"predictions": {}, "debate": {}, "final_marks": {},
                 "final_probs": {}}
    else:
        cache.setdefault("predictions", {})
        cache.setdefault("debate", {})
        cache.setdefault("final_marks", {})
        cache.setdefault("final_probs", {})

    def _save() -> None:
        if save is not None:
            save()

    body = race_text(fixture)
    r = fixture["race"]
    opening = (
        f"【予想スレッド】第{r['edition']}回 {r['name']}（{r['grade']}）\n"
        f"{r['date']} {r['venue']} / {r['course']}{r['distance_m']}m / 馬場 {r['going']} / {r['field_size']}頭\n\n"
        + "\n".join(
            f"{h['number']} {h['name']}（{h['jockey']}）" for h in fixture["horses"]
        )
        + "\n\n各AIの皆さん、総合判断での予想をお願いします。議論ののち、最終結論を一つにまとめます。"
    )
    if points:
        display_of = {p["username"]: p["display"] for p, _ in built}
        display_of[MC_USERNAME] = "結論口座"
        opening += (
            "\n\n【累積収支（戦績）】\n"
            + _score_view(points, built, display_of)
            + "\n（買い目は残高によらない一律の上限で賭け、精算結果は累積収支として記録されます）"
        )
    opening += "\n\n" + hashtag_line(fixture)

    # --- roster management: an AI whose generation fails irrecoverably
    # is EXCLUDED from this race instead of aborting the whole run
    # (2026-11-05 user decision: one AI's bad output must not kill a
    # race the others completed fine). The floor is two active AIs: an
    # exclusion that would leave fewer aborts the run as before.
    # Exclusions are decided per generation pass and recorded in the
    # returned dict (hence in the state); they are deliberately NOT
    # cached in `gen` — a resumed run gives a previously failing AI
    # another chance, since provider failures are often transient.
    active: list = list(built)
    excluded: list[dict] = []

    def _exclude(persona, stage: str, reason: str, failed_outputs=None) -> None:
        username = persona["username"]
        active[:] = [p for p in active if p[0]["username"] != username]
        entry = {
            "username": username,
            "display": persona["display"],
            "stage": stage,
            "reason": reason,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if failed_outputs is not None:
            entry["failed_outputs"] = failed_outputs
        excluded.append(entry)
        print(f"[excluded {username} at {stage}: {reason}]", file=sys.stderr)
        if not active or (len(active) < 2 and len(built) >= 2):
            raise RuntimeError(
                f"aborting: excluding {username} ({stage}: {reason}) leaves "
                f"{len(active)} active AI(s)"
            )

    # --- initial predictions (validated for every provider) ---
    predictions: dict[str, str] = {}
    for persona, prov in built:
        username = persona["username"]
        if username in cache["predictions"]:
            predictions[username] = cache["predictions"][username]
            continue
        # Only the flat cap reaches generation; the balance is a
        # scoreboard figure and is never an input (decoupled, 2026-11-08).
        cap = None
        if points and username in points:
            cap = points[username]["cap"]
        mem = (memory or {}).get(username, "")
        if mem:
            print(
                f"[reflection memory injected for {username}]",
                file=sys.stderr,
            )
        try:
            if persona.get("structured") and hasattr(prov, "chat_json"):
                text = generate_structured_prediction(
                    prov, fixture, cap=cap, memory=mem
                )
            else:
                text = _generate_text_prediction(
                    prov, persona, fixture, body, cap, memory=mem
                )
        except Exception as exc:  # noqa: BLE001 - exclusion, not abort
            _exclude(
                persona,
                "prediction",
                f"{type(exc).__name__}: {exc}",
                failed_outputs=getattr(exc, "failed_outputs", None),
            )
            continue
        # Posted texts show the market win% next to the AI's own
        # estimates for its marked horses (deterministic annotation).
        text = annotate_market(text, fixture)
        predictions[username] = text
        cache["predictions"][username] = text
        _save()

    initial_marks = {
        p["username"]: canonical_marks(predictions[p["username"]], fixture)
        for p, _ in active
    }

    # --- debate + final ballots ---
    debate: dict[str, str] = {}
    final_marks: dict[str, dict] = {}
    final_probs: dict[str, dict] = {}
    for persona, prov in built:
        username = persona["username"]
        if username not in predictions:
            continue  # excluded at the prediction stage
        if username in cache["debate"] and username in cache["final_marks"]:
            debate[username] = cache["debate"][username]
            final_marks[username] = {
                mk: tuple(v) for mk, v in cache["final_marks"][username].items()
            }
            raw_probs = (cache.get("final_probs") or {}).get(username) or {}
            final_probs[username] = {
                int(n): int(p) for n, p in raw_probs.items()
            }
            continue
        try:
            text, marks, probs = _generate_debate_and_ballot(
                prov, persona, fixture, body, predictions, built
            )
        except Exception as exc:  # noqa: BLE001 - exclusion, not abort
            stage = getattr(exc, "stage", "debate")
            _exclude(persona, stage, f"{type(exc).__name__}: {exc}")
            continue
        debate[username] = text
        final_marks[username] = marks
        final_probs[username] = probs
        cache["debate"][username] = text
        cache["final_marks"][username] = {
            mk: list(v) for mk, v in marks.items()
        }
        cache["final_probs"][username] = {
            str(n): p for n, p in probs.items()
        }
        _save()

    # --- reconcile bets against the final marks ---
    final_bets, bet_revisions, pass_gate = _reconcile_bets(
        fixture, active, predictions, final_marks, points, cache, _save,
        final_probs=final_probs,
    )

    # --- aggregation over the FINAL ballots (initial scores break ties) ---
    # The market votes as one extra ballot with the same weight as one
    # AI ballot (Item 1); it has no bets and no points account, and it
    # is recorded in the state and shown in the conclusion note.
    display_of_all = {p["username"]: p["display"] for p, _ in built}
    display_of_all[MARKET_USERNAME] = "市場"

    def _scores(marks_by_user: dict) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for username, marks in marks_by_user.items():
            for mark, (num, name) in marks.items():
                entry = out.setdefault(num, {"name": name, "score": 0, "marks": {}})
                entry["score"] += MARK_SCORE[mark]
                entry["marks"][display_of_all.get(username, username)] = mark
        return out

    market_marks = market_ballot_marks(fixture)
    initial_scores = _scores(initial_marks)
    scoring_marks = dict(final_marks)
    if market_marks:
        scoring_marks[MARKET_USERNAME] = market_marks
    final_scores = _scores(scoring_marks)
    ranking = sorted(
        final_scores.items(),
        key=lambda kv: (
            -kv[1]["score"],
            -initial_scores.get(kv[0], {"score": 0})["score"],
            kv[0],
        ),
    )

    bets_digest = "\n".join(
        f"{p['display']}: "
        + (
            format_bets(final_bets[p["username"]]).replace(chr(10), " / ")
            if final_bets.get(p["username"])
            else "見送り"
        )
        for p, _ in active
        if final_bets.get(p["username"])
        or (pass_gate.get(p["username"]) or {}).get("passed")
    )
    # --- the conclusion gate (Item 2): the aggregate probability
    # vector over the final ballots decides whether the conclusion
    # account bets at all, and which horse anchors its win leg. An
    # AI whose ballot percentages are unavailable (e.g. a gen cache
    # from before they were recorded) contributes its initial
    # estimates instead, so the gate never runs on an empty panel.
    init_probs = {
        u: {num: win for num, win, _t in parse_probabilities(text).values()}
        for u, text in predictions.items()
    }
    contribs: list[dict] = []
    for persona, _prov in active:
        u = persona["username"]
        fp = final_probs.get(u) or init_probs.get(u) or {}
        contribs.append({int(n): int(p) for n, p in fp.items()})
    gate = evaluate_conclusion_gate(fixture, contribs)
    # The conclusion account stakes a flat 1,000 points per race,
    # never derived from its balance (decoupled, 2026-11-08).
    final_total = 1000
    final_bet = None
    if gate["decision"] != "pass" and final_total > 0 and ranking:
        bet_ranking = ranking
        anchor = gate.get("anchor")
        if (
            gate["decision"] == "bet"
            and anchor is not None
            and ranking[0][0] != anchor
        ):
            names = {h["number"]: h["name"] for h in fixture["horses"]}
            bet_ranking = [
                (anchor, {"name": names.get(anchor, ""), "score": 0})
            ] + [entry for entry in ranking if entry[0] != anchor]
        final_bet = build_final_bet(bet_ranking, fixture, total=final_total)

    lines = [f"【最終結論】第{r['edition']}回 {r['name']}", "（討論後の最終票を集計）", ""]
    if ranking:
        top_num, top = ranking[0]
        lines.append(f"◎ {top_num} {top['name']}（総意の本命）")
        for num, info in ranking[1:4]:
            init = initial_scores.get(num, {"score": 0})["score"]
            lines.append(f"・ {num} {info['name']}（最終スコア {info['score']} / 初期 {init}）")
        lines.append("")
        lines.append("各AIの最終本命：")
        for persona, _ in active:
            m = final_marks[persona["username"]].get("◎")
            if m:
                lines.append(f"  {persona['display']}: ◎ {m[0]} {m[1]}")
        if market_marks:
            mkt = fixture_market(fixture)
            lines.append("")
            lines.append("市場（単勝オッズ）の票：")
            for mk in MARKS:
                num, name = market_marks[mk]
                lines.append(
                    f"  {mk} {num} {name}（市場勝率{mkt[num]['win_prob'] * 100:.1f}%）"
                )
        changed = []
        for persona, _ in active:
            before = initial_marks[persona["username"]].get("◎")
            after = final_marks[persona["username"]].get("◎")
            if before and after and before[0] != after[0]:
                changed.append(
                    f"  {persona['display']}: ◎ {before[0]} {before[1]} → {after[0]} {after[1]}"
                )
        lines.append("")
        if changed:
            lines.append("討論での本命の変動：")
            lines.extend(changed)
        else:
            lines.append("討論でも各AIの本命は変わりませんでした。")
        if excluded:
            lines.append("")
            lines.append("不参加のAI（生成エラーにより除外）:")
            for e in excluded:
                lines.append(f"  {e['display']}（{e['stage']}段階で除外）")
        fair_lines = []
        for persona, _ in active:
            probs = parse_probabilities(predictions[persona["username"]])
            honmei = initial_marks[persona["username"]].get("◎")
            p0 = probs.get("◎")
            if honmei and p0:
                dev = ""
                mp = market_win_prob(fixture, honmei[0])
                if mp is not None:
                    dev = (
                        f"・市場{mp * 100:.1f}%"
                        f"（乖離{p0[1] - mp * 100:+.0f}pt）"
                    )
                fair_lines.append(
                    f"  {persona['display']}: ◎ {honmei[0]} {honmei[1]} "
                    f"勝率{p0[1]}%{dev}（フェアオッズ {fair_odds(p0[1]):.1f}倍相当）"
                )
        if fair_lines:
            lines.append("")
            lines.append("各AIの本命評価（初期予想の勝率から算出した妥当オッズ）:")
            lines.extend(fair_lines)
    conclusion = "\n".join(lines)
    if mc_provider is not None and ranking:
        # The local LLM writes the moderator's summary prose; the ranking
        # above stays the deterministic ground truth. Any failure falls
        # back to the ranking-only conclusion. The prose no longer carries
        # a bet: the final bet below is built deterministically. The
        # outcome (including a fallback) is cached so a re-run does not
        # re-bill it.
        if "mc_prose" in cache:
            prose = cache["mc_prose"]
        else:
            prose = ""
            try:
                debate_digest = "\n\n".join(
                    f"--- {p['display']} の議論 ---\n{debate[p['username']][:400]}"
                    for p, _ in active
                )
                prose = mc_provider.chat(
                    "あなたは競馬予想の議論スレッドの司会AIです。各AIの議論を読み、"
                    "最終結論への総括を書きます。新しい印や順位は作らず、既に決まった"
                    "結論の根拠と、議論で浮かんだ注意点、討論で印が動いた点だけを"
                    "述べてください。買い目には触れないでください。",
                    f"レース: 第{r['edition']}回 {r['name']}\n"
                    f"最終結論の順位:\n" + "\n".join(lines[3:7]) + "\n\n"
                    f"各AIの議論（抜粋）:\n{debate_digest}\n\n"
                    "総括は500字以内で書いてください。",
                ).strip()
            except Exception as exc:  # noqa: BLE001 - prose is optional garnish
                print(f"[mc prose skipped: {exc}]", file=sys.stderr)
                prose = ""
            cache["mc_prose"] = prose
            _save()
        if prose:
            conclusion += "\n\n【司会総括（ローカルLLM）】\n" + prose
    if bets_digest:
        conclusion += "\n\n【各AIの買い目】\n" + bets_digest
    if bet_revisions:
        conclusion += "\n\n【買い目の差し替え】\n" + "\n".join(
            f"  {display_of_all.get(u, u)}: 最終票と矛盾したため買い目を再構成しました"
            f"（{rev['method']}）"
            for u, rev in bet_revisions.items()
        )
    if final_bet:
        conclusion += "\n\n【最終買い目（結論口座）】\n" + format_bets(final_bet)
        if gate["decision"] == "bet":
            conclusion += f"\n（結論口座の対市場判定: {gate['reason']}）"
    elif gate["decision"] == "pass":
        conclusion += (
            "\n\n【結論口座】見送り（このレースは賭けません）"
            f"\n理由: {gate['reason']}"
        )
    conclusion += "\n\n結果が出たら回顧します。"
    conclusion += "\n\n" + hashtag_line(fixture)

    serialize = lambda marks_by_user: {  # noqa: E731
        u: {k: list(v) for k, v in marks.items()}
        for u, marks in marks_by_user.items()
    }
    local_u = LOCAL_PERSONA["username"]
    local_excl = next((e for e in excluded if e["username"] == local_u), None)
    local_status = (
        {
            "status": "excluded",
            "stage": local_excl["stage"],
            "reason": local_excl["reason"],
            "at": local_excl["at"],
        }
        if local_excl is not None
        else {"status": "completed"}
    ) if any(p["username"] == local_u for p, _ in built) else None
    return {
        "race": f"第{r['edition']}回 {r['name']}",
        "texts": {
            "opening": opening,
            "predictions": predictions,
            "debate": debate,
            "conclusion": conclusion,
        },
        "initial_marks": serialize(initial_marks),
        "final_marks": serialize(final_marks),
        # Back-compat: "marks" is what reviews historically read; it now
        # holds the FINAL marks, which are what the conclusion used.
        "marks": serialize(final_marks),
        "conclusion_ranking": [
            {"number": num, "name": info["name"], "score": info["score"]}
            for num, info in ranking
        ],
        # "bets" (text form) and "final_bets" (structured) both carry
        # the RECONCILED bets — the ones consistent with the final
        # marks. Settlement reads final_bets; the original slips remain
        # visible in the prediction posts themselves and, for changed
        # AIs, in bet_revisions.
        "bets": {u: format_bets(bs) for u, bs in final_bets.items()},
        "final_bets": final_bets,
        "bet_revisions": bet_revisions,
        "excluded": excluded,
        **({"local_status": local_status} if local_status is not None else {}),
        "final_bet": format_bets(final_bet) if final_bet else None,
        # Market anchor (Item 1): the market's own ballot, recorded so
        # reviews can show what the odds said. No bets, no account.
        "market_ballot": (
            {"marks": serialize({MARKET_USERNAME: market_marks})[MARKET_USERNAME]}
            if market_marks else None
        ),
        # Ballot win percentages per AI (Item 2/4 inputs), keyed by
        # horse number as a string for JSON.
        "final_probs": {
            u: {str(n): p for n, p in probs.items()}
            for u, probs in final_probs.items()
        },
        # The conclusion gate record (Item 2): decision, anchor,
        # aggregate vs market numbers, and the full aggregate vector.
        "conclusion_gate": gate,
        # Personal pass gate records per active AI (DEV-012):
        # {username: {"pass_eligible": bool, "passed": bool, "evs": {...}}}.
        "pass_gate": pass_gate,
    }


def run_prediction(fixture: dict, emitter: Emitter, built, store: RunState,
                   mc_provider=None) -> dict:
    """Two-phase run: generate everything (validating as we go), persist,
    then post note by note, recording each note ID so an interrupted live
    run resumes instead of duplicating."""
    d = store.data
    if not d.get("texts"):
        # Points: snapshot every account before generation. Only the
        # flat cap reaches the prompts; the balances are kept for the
        # opening note's scoreboard (shown as 累積収支) and the state
        # audit trail. No relief top-up exists any more (decoupled,
        # 2026-11-08): a low balance changes nothing about a run.
        ledger = points_mod.PointsLedger(points_mod.ledger_path(emitter.live))
        usernames = [p["username"] for p, _ in built] + [MC_USERNAME]
        snap = ledger.snapshot(usernames)
        # Reflection memory snapshot (2026-11-16): each predictor's own
        # recent reflections, resolved here like the points snapshot;
        # generation only consumes the map. The MC never predicts and
        # is not included.
        memory = memory_mod.blocks_for(
            [p["username"] for p, _ in built], live=emitter.live
        )
        cache = d.setdefault(
            "gen", {"predictions": {}, "debate": {}, "final_marks": {},
                    "final_probs": {}}
        )
        generated = _generate_prediction_texts(
            fixture, built, mc_provider=mc_provider,
            cache=cache, save=store.save, points=snap, memory=memory,
        )
        d.update(generated)
        d["points"] = {
            "enabled": True,
            "balances_before": {u: v["balance"] for u, v in snap.items()},
            "caps": {u: v["cap"] for u, v in snap.items()},
        }
        d["stage"] = "generated"
        store.save()
    texts = d["texts"]
    ids = d.setdefault("note_ids", {})

    def post_once(key: str, username: str, text: str, reply_to) -> str:
        if key in ids:
            return ids[key]
        note_id = emitter.emit(username, text, reply_to)
        ids[key] = note_id
        store.save()
        return note_id

    root_id = post_once("root", MC_USERNAME, texts["opening"], None)
    ids.setdefault("predictions", {})
    ids.setdefault("debate", {})
    for persona, _ in built:
        u = persona["username"]
        if u not in texts["predictions"]:
            continue  # excluded during generation: nothing to post
        if u not in ids["predictions"]:
            ids["predictions"][u] = emitter.emit(u, texts["predictions"][u], root_id)
            store.save()
    for persona, _ in built:
        u = persona["username"]
        if u not in texts["debate"]:
            continue  # excluded during generation: nothing to post
        if u not in ids["debate"]:
            ids["debate"][u] = emitter.emit(u, texts["debate"][u], root_id)
            store.save()
    post_once("conclusion", MC_USERNAME, texts["conclusion"], root_id)
    d["stage"] = "complete"
    store.save()
    return d



REFLECTION_SYSTEM = """あなたは {display} です。競馬予想AIとして予想スレッドに参加し、レースが終わりました。
結果と自分の予想を振り返り、反省を短く述べてください。言い訳はせず、何を見誤ったか、上位に来た馬の何を過小評価したか、次回同じタイプのレースで何を変えるかを具体的に書いてください。自分の買い目が当たったかどうかにも正直に触れること。日本語で200〜300字程度に収めてください。"""


def run_review(
    fixture: dict,
    results: dict,
    store: RunState,
    emitter: Emitter,
    built: list | None = None,
    force: bool = False,
) -> None:
    """Post the review note and each AI's reflection, with a per-item
    ledger in the state file. Completion is tracked per reflection, so a
    partially failed review resumes by posting only what is missing
    (findings 7 and 9); generation results are cached in the ledger so a
    resume never re-bills a provider for a text it already produced."""
    state = store.data
    if force:
        state.pop("review", None)
    review = state.setdefault("review", {})
    if review.get("legacy_posted_at") and not review.get("note_id"):
        raise SystemExit(
            "legacy state: a review was already posted at "
            f"{review['legacy_posted_at']} by the previous version, and its "
            "note ID is unknown, so reflections cannot be threaded onto "
            "it. Leaving it untouched (a full repost needs --force-review)."
        )
    # Points settlement (points-era states only), before anything is
    # generated or posted: if a winning bet cannot be priced from the
    # results fixture, the run stops here with nothing public, and the
    # operator regenerates the results and re-runs.
    if (state.get("points") or {}).get("enabled") and not review.get("points"):
        points_ledger = points_mod.PointsLedger(
            points_mod.ledger_path(emitter.live)
        )
        try:
            records = settle_race_points(fixture, results, state, points_ledger)
        except RuntimeError as e:
            raise SystemExit(f"points settlement failed: {e}")
        review["points"] = {
            u: {
                "staked": r["staked"],
                "returned": r["returned"],
                "balance": r["balance"],
            }
            for u, r in records.items()
        }
        review["standings"] = {
            u: points_ledger.balance(u) for u in points_ledger.data["accounts"]
        }
        store.save()

    # A/B measurement (Item 4), recorded before the review note is
    # built so the note can carry the standings line. Points-era
    # states only; idempotent per race; legacy states record a skip
    # reason. Measurement must never break a review, hence the guard.
    # A cancelled race has no finish to score pre- vs post-debate
    # against, so the A/B ledger records a skip instead.
    if (state.get("points") or {}).get("enabled") and "ab" not in review:
        if results.get("cancelled"):
            review["ab"] = {"skipped": "レース中止のためA/B記録なし"}
        else:
            try:
                review["ab"] = record_ab_for_race(
                    fixture, results, state, live=emitter.live
                )
            except Exception as e:  # noqa: BLE001 - measurement only
                review["ab"] = {"skipped": f"A/B記録に失敗しました: {e}"}
        store.save()

    ledger: dict = review.setdefault("reflections", {})

    marks_map = state.get("final_marks") or state.get("marks") or {}
    participants = []
    # A cancelled race produces no reflections: there is no result to
    # reflect on (every bet was refunded), so the review note itself
    # is the whole review and it completes normally.
    if built and not results.get("cancelled"):
        for persona, prov in built:
            username = persona["username"]
            if username in marks_map:
                participants.append((persona, prov))

    def _all_posted() -> bool:
        return bool(review.get("note_id")) and all(
            ledger.get(p["username"], {}).get("status") == "posted"
            for p, _ in participants
        )

    if review.get("note_id") and _all_posted():
        raise SystemExit(
            "review already fully posted (note "
            f"{review['note_id']}); use --force-review to post it all again"
        )

    failures: list[str] = []

    # Generate any missing reflection texts first (cached in the ledger).
    pass_gate = state.get("pass_gate") or {}
    for persona, prov in participants:
        username = persona["username"]
        entry = ledger.setdefault(username, {})
        if entry.get("status") == "posted" or entry.get("text"):
            continue
        system_prompt = REFLECTION_SYSTEM.format(display=persona["display"])
        if (pass_gate.get(username) or {}).get("passed"):
            system_prompt += (
                "\nあなたはこのレースを見送りました。買い目の当たり外れではなく、"
                "見送りの判断自体が結果から見て正しかったかを振り返ってください。"
            )
        try:
            text = prov.chat(
                system_prompt,
                reflection_user_prompt(fixture, results, state, username),
            )
        except Exception as e:  # noqa: BLE001 - record and continue with others
            entry["status"] = "failed"
            entry["error"] = f"generation: {e}"
            failures.append(username)
            store.save()
            continue
        if text and text.strip():
            entry["text"] = f"【反省】{results['race']}\n\n{text.strip()}"
            entry["status"] = "generated"
        else:
            entry["status"] = "failed"
            entry["error"] = "generation: empty response"
            failures.append(username)
        store.save()

    # Reflection memory (2026-11-16): record every generated reflection
    # into the per-AI memory store, so that AI's future prediction
    # prompts can carry its own recent lessons. Idempotent per race, so
    # a resumed review simply re-records the same entries. Recording
    # must never break a review, hence the guard (the same policy as
    # the A/B measurement above).
    try:
        r = fixture["race"]
        venue = str(r.get("venue") or "").replace("競馬場", "")
        label = f"{venue}{r.get('race_number')}R {r.get('name')}".strip()
        for persona, _prov in participants:
            username = persona["username"]
            entry = ledger.get(username, {})
            if entry.get("text"):
                memory_mod.record(
                    username,
                    state.get("race_id"),
                    r.get("date"),
                    label,
                    entry["text"],
                    live=emitter.live,
                )
    except Exception as e:  # noqa: BLE001 - memory is an enhancement
        print(f"[reflection memory record failed: {e}]", file=sys.stderr)

    # Post the review note itself.
    if not review.get("note_id"):
        review_id = emitter.emit(
            MC_USERNAME, build_review_text(fixture, results, state), None
        )
        review["note_id"] = review_id
        review["posted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        state["review_posted_at"] = review["posted_at"]  # legacy field
        store.save()
    review_id = review["note_id"]

    # Post the reflections that are ready.
    for persona, _prov in participants:
        username = persona["username"]
        entry = ledger.get(username, {})
        if entry.get("status") == "posted" or not entry.get("text"):
            continue
        try:
            entry["note_id"] = emitter.emit(username, entry["text"], review_id)
            entry["status"] = "posted"
            entry.pop("error", None)
        except Exception as e:  # noqa: BLE001
            entry["status"] = "failed"
            entry["error"] = f"posting: {e}"
            if username not in failures:
                failures.append(username)
        store.save()

    if failures:
        raise SystemExit(
            "review posted, but reflections are incomplete for: "
            + ", ".join(failures)
            + ". Re-run the same command to post only the missing ones."
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fixture", default="fixtures/2025-elizabeth-cup.json")
    ap.add_argument("--mock", action="store_true", help="force MockProvider for all AIs")
    ap.add_argument("--live", action="store_true", help="actually post to Misskey")
    ap.add_argument("--dry-run", action="store_true", help="print posts instead (default)")
    ap.add_argument("--review", action="store_true", help="post a review using --results")
    ap.add_argument("--results", default=None, help="results JSON (review mode only)")
    ap.add_argument("--force-review", action="store_true",
                    help="post a review again even if the ledger says it is complete")
    ap.add_argument("--force", action="store_true",
                    help="run even if the prediction state is marked complete "
                         "(the resume logic still avoids duplicate posts; "
                         "for LEGACY states, whose note IDs were never "
                         "recorded, a forced re-run can duplicate posts)")
    ap.add_argument("--local", action="store_true",
                    help="add the local LLM (Ollama on take-pc) as a fourth predictor "
                         "and let it write the moderator summary prose")
    ap.add_argument("--pool-plan", nargs="*", default=None,
                    help="write the OpenAI pool plan for the given fixture "
                         "files (the day's races) and exit; combine with --live "
                         "to write the live plan")
    args = ap.parse_args()

    live = bool(args.live) and not args.dry_run
    if args.pool_plan is not None:
        if not args.pool_plan:
            raise SystemExit("--pool-plan needs at least one fixture path")
        items = [(Path(p).stem,
                  json.loads(Path(p).read_text(encoding="utf-8")))
                 for p in args.pool_plan]
        plans = create_pool_plan(
            items,
            runs_dir=Path("runs") if live else Path("runs") / "dryrun")
        for plan in plans:
            print(f"[pool plan {plan['pool_date']}: flagship used "
                  f"{plan['flagship_used']}, budget "
                  f"{plan['budget_remaining']}]", file=sys.stderr)
            for e in sorted(plan["races"],
                            key=lambda e: (-e["rank"], e["start_time"])):
                print(f"  {e['start_time']} {e['stem']} "
                      f"({e['grade'] or '?'}) -> {e['assigned']}")
        return 0
    fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    roster = PERSONAS + ([LOCAL_PERSONA] if args.local else [])
    built = build_providers(mock=args.mock, roster=roster)
    preflight(built, live=live)
    pool_info: dict = {}
    effective_models = apply_top_grade_models(
        fixture, built, live=live, stem=Path(args.fixture).stem,
        runs_dir=Path("runs") if live else Path("runs") / "dryrun",
        info_out=pool_info)
    if is_top_grade(fixture):
        print(f"[top-grade race: models {effective_models}]",
              file=sys.stderr)
    elif pool_info.get("source") in ("plan", "guard"):
        print(f"[pool allocation: chatgpt={effective_models.get('chatgpt')} "
              f"({pool_info['source']}, flagship budget remaining "
              f"~{pool_info.get('remaining')})]", file=sys.stderr)

    if args.review:
        if not args.results:
            raise SystemExit("--review requires --results <file>")
        results = json.loads(Path(args.results).read_text(encoding="utf-8"))
        check_race_identity(fixture, results, None)
        pred_path = state_path_for(args.fixture, live)
        path = pred_path if pred_path.exists() else state_path_for(
            args.fixture, live, review_only=True
        )
        lock = RaceLock(args.fixture) if live else None
        if lock:
            lock.__enter__()
        try:
            store = RunState.open(path, fixture, "live" if live else "dryrun")
            check_race_identity(fixture, None, store.data)
            _backfill_race_id(store, fixture)
            recorded = store.data.get("models")
            if recorded:
                # Reflections use the models that made the predictions.
                apply_top_grade_models(
                    fixture, built, live=live,
                    stem=Path(args.fixture).stem,
                    runs_dir=Path("runs") if live
                    else Path("runs") / "dryrun",
                    recorded=recorded, info_out=pool_info)
            emitter = Emitter(live=live, usernames=[p["username"] for p in roster])
            run_review(fixture, results, store, emitter, built=built,
                       force=args.force_review)
        finally:
            if lock:
                lock.__exit__()
        return 0

    mc_provider = None
    if args.local and not args.mock:
        mc_provider = providers.OllamaProvider()
    lock = RaceLock(args.fixture) if live else None
    if lock:
        lock.__enter__()
    try:
        store = RunState.open(
            state_path_for(args.fixture, live), fixture,
            "live" if live else "dryrun",
        )
        check_race_identity(fixture, None, store.data)
        _backfill_race_id(store, fixture)
        _changed = False
        if store.data.get("models") != effective_models:
            store.data["models"] = effective_models
            _changed = True
        if store.data.get("pool") != pool_info:
            store.data["pool"] = pool_info
            _changed = True
        if _changed:
            store.save()
        if store.data.get("stage") == "complete" and not args.force:
            raise SystemExit(
                "prediction already completed for this race "
                f"(state: {store.path}); use --force to re-enter — the "
                "resume logic will still avoid duplicate posts"
            )
        emitter = Emitter(live=live, usernames=[p["username"] for p in roster])
        run_prediction(fixture, emitter, built, store, mc_provider=mc_provider)
    finally:
        if lock:
            lock.__exit__()
    print(f"\n[state saved: {store.path}]", file=sys.stderr)
    return 0




if __name__ == "__main__":
    raise SystemExit(main())
