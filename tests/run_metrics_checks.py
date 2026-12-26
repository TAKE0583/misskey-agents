"""Offline checks for metrics_export.py (read-only Zabbix metrics exporter).

No network or external deps: `python3 tests/run_metrics_checks.py` must end with
"ALL CHECKS PASSED". Uses temporary directories with synthetic ledger/log/state
files plus a loopback HTTP server check.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import metrics_export as me  # noqa: E402

JST = timezone(timedelta(hours=9))

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("PASS" if cond else "FAIL"), name, detail if not cond else "")
    if not cond:
        fails.append(name)


def _write_json(path: Path, obj: object) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


# --- 1. Core metrics computation on synthetic runs_dir ---
with tempfile.TemporaryDirectory() as tmp:
    runs = Path(tmp)

    # Latest settle across all accounts is 2026-12-26T00:00:00+0000 (acct alpha).
    # Cutoffs from ref:
    #   7d:  >= 2026-12-19T00:00:00+0000
    #   30d: >= 2026-11-26T00:00:00+0000
    points = {
        "version": 1,
        "accounts": {
            "alpha": {
                "balance": 12500,  # score = +2500
                "history": [
                    # >30d ago: pnl = -1000
                    {
                        "kind": "settle",
                        "race_id": "r1",
                        "staked": 1000,
                        "returned": 0,
                        "at": "2026-11-10T00:00:00+0000",
                    },
                    # within 30d, outside 7d: pnl = +2000 (hit)
                    {
                        "kind": "settle",
                        "race_id": "r2",
                        "staked": 1000,
                        "returned": 3000,
                        "at": "2026-12-10T00:00:00+0000",
                    },
                    # non-settle adjust must be ignored for races/roi/hit/pnl
                    {
                        "kind": "adjust",
                        "amount": 500,
                        "at": "2026-12-20T00:00:00+0000",
                    },
                    # within 7d (ref): pnl = +1000 (hit)
                    {
                        "kind": "settle",
                        "race_id": "r3",
                        "staked": 2000,
                        "returned": 3000,
                        "at": "2026-12-26T00:00:00+0000",
                    },
                ],
            },
            "beta": {
                "balance": 9000,  # score = -1000
                "history": [
                    # 10d before global ref -> outside 7d, inside 30d
                    {
                        "kind": "settle",
                        "race_id": "r2",
                        "staked": 1000,
                        "returned": 0,
                        "at": "2026-12-16T00:00:00+0000",
                    },
                ],
            },
            "zero": {
                "balance": 10000,  # score = 0, no stakes
                "history": [],
            },
        },
    }
    _write_json(runs / "points.json", points)

    ab = {
        "version": 1,
        "races": {
            "r1": {
                "pre": {"log_loss": 1.0},
                "post": {"log_loss": 0.8},
                "concl": {"decision": "bet"},
            },
            "r2": {
                "pre": {"log_loss": 2.0},
                "post": {"log_loss": None},
                "concl": {"decision": "pass"},
            },
            "r3": {
                "pre": {"log_loss": None},
                "post": {"log_loss": 1.2},
                "concl": {"decision": "ungated"},
            },
            "r4": {
                "pre": {"log_loss": 3.0},
                "post": {"log_loss": 1.0},
                "concl": {"decision": "bet"},
            },
        },
    }
    _write_json(runs / "ab-ledger.json", ab)

    # Usage log: test JST date boundary (2026-12-26 JST starts at 2026-12-25T15:00:00+00:00)
    usage_lines = [
        # 2026-12-25 23:59:59 JST -> yesterday, excluded
        json.dumps(
            {
                "ts": "2026-12-25T14:59:59+00:00",
                "provider": "openai",
                "input_tokens": 999,
                "output_tokens": 999,
            }
        ),
        # 2026-12-26 00:30:00 JST -> today, included
        json.dumps(
            {
                "ts": "2026-12-25T15:30:00+00:00",
                "provider": "openai",
                "input_tokens": 100,
                "output_tokens": 50,
            }
        ),
        # 2026-12-26 10:00:00 JST -> today, included
        json.dumps(
            {
                "ts": "2026-12-26T10:00:00+09:00",
                "provider": "openai",
                "input_tokens": 200,
                "output_tokens": 75,
            }
        ),
        json.dumps(
            {
                "ts": "2026-12-26T11:00:00+09:00",
                "provider": "anthropic",
                "input_tokens": 400,
                "output_tokens": 120,
            }
        ),
    ]
    (runs / "usage.log").write_text("\n".join(usage_lines) + "\n", encoding="utf-8")

    # States: 1 incomplete today (counted), 1 complete today (not counted),
    # 1 win5 incomplete today (excluded), 1 incomplete yesterday (excluded)
    _write_json(
        runs / "2026-nakayama-1226-11r-state.json",
        {"stage": "debate", "updated_at": "2026-12-26T01:00:00+0000"},
    )
    _write_json(
        runs / "2026-hanshin-1226-11r-state.json",
        {"stage": "complete", "updated_at": "2026-12-26T02:00:00+0000"},
    )
    _write_json(
        runs / "win5-2026-12-26-state.json",
        {"stage": "ticket_posted", "updated_at": "2026-12-26T01:30:00+0000"},
    )
    _write_json(
        runs / "2026-urawa-1225-11r-state.json",
        {"stage": "debate", "updated_at": "2026-12-25T14:00:00+0000"},
    )

    # Fixed now: 2026-12-26 12:00:00 JST (== 2026-12-26 03:00:00 UTC)
    fixed_now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=JST)
    m = me.compute_metrics(runs, now=fixed_now)

    check("no errors on clean synthetic runs", m["errors"] == [], str(m["errors"]))
    check("accounts LLD list sorted", m["accounts"] == ["alpha", "beta", "zero"])
    check("generated_at matches now", m["generated_at"] == "2026-12-26T12:00:00+09:00")

    a = m["by_account"]["alpha"]
    check("alpha balance & score", a["balance"] == 12500 and a["score"] == 2500)
    check("alpha staked & returned (ignores adjust)", a["staked_total"] == 4000 and a["returned_total"] == 6000)
    check("alpha roi = 150.0", a["roi"] == 150.0, str(a["roi"]))
    check("alpha races = 3 (settle only)", a["races"] == 3, str(a["races"]))
    check("alpha hit_rate = 66.7", a["hit_rate"] == 66.7, str(a["hit_rate"]))
    check("alpha pnl_7d = 1000", a["pnl_7d"] == 1000, str(a["pnl_7d"]))
    check("alpha pnl_30d = 3000", a["pnl_30d"] == 3000, str(a["pnl_30d"]))
    check("alpha last_settle_at", a["last_settle_at"] == "2026-12-26T00:00:00+0000")
    check("alpha last_settle_age_sec = 10800 (3h)", a["last_settle_age_sec"] == 10800, str(a["last_settle_age_sec"]))

    # Window uses global max settle (alpha's Dec 26), NOT beta's own Dec 16 and NOT wall clock
    b = m["by_account"]["beta"]
    check("beta score = -1000", b["score"] == -1000)
    check("beta pnl_7d = 0 (10d before global ref)", b["pnl_7d"] == 0, str(b["pnl_7d"]))
    check("beta pnl_30d = -1000 (within 30d of global ref)", b["pnl_30d"] == -1000, str(b["pnl_30d"]))

    # Advancing now by 100 days must NOT change pnl_7d / pnl_30d (deterministic ref)
    m_future = me.compute_metrics(runs, now=fixed_now + timedelta(days=100))
    check(
        "pnl windows deterministic regardless of now",
        m_future["by_account"]["alpha"]["pnl_7d"] == 1000
        and m_future["by_account"]["alpha"]["pnl_30d"] == 3000,
    )

    z = m["by_account"]["zero"]
    check("zero staked -> roi is None", z["roi"] is None)
    check("zero races -> hit_rate is None", z["hit_rate"] is None)
    check("zero races -> last_settle_at & age None", z["last_settle_at"] is None and z["last_settle_age_sec"] is None)

    ab_m = m["ab"]
    check("ab races = 4", ab_m["races"] == 4)
    check("ab logloss_pre excludes None (avg of 1,2,3 = 2.0)", ab_m["logloss_pre"] == 2.0, str(ab_m["logloss_pre"]))
    check("ab logloss_post excludes None (avg of 0.8,1.2,1.0 = 1.0)", ab_m["logloss_post"] == 1.0, str(ab_m["logloss_post"]))
    check("ab gate_bet_ratio = 0.5", ab_m["gate_bet_ratio"] == 0.5, str(ab_m["gate_bet_ratio"]))
    check("ab decisions counts", ab_m["decisions"] == {"bet": 2, "pass": 1, "ungated": 1}, str(ab_m["decisions"]))

    u = m["usage_today"]
    check(
        "usage_today openai aggregates JST today only",
        u.get("openai") == {"input_tokens": 300, "output_tokens": 125, "calls": 2},
        str(u),
    )
    check(
        "usage_today anthropic aggregates JST today",
        u.get("anthropic") == {"input_tokens": 400, "output_tokens": 120, "calls": 1},
        str(u),
    )
    check("runs_incomplete_today = 1 (excludes complete, win5-, yesterday)", m["runs_incomplete_today"] == 1, str(m["runs_incomplete_today"]))


# --- 2. history_series sorting & accumulation ---
with tempfile.TemporaryDirectory() as tmp:
    runs = Path(tmp)
    _write_json(
        runs / "points.json",
        {
            "version": 1,
            "accounts": {
                # Out-of-order settles without balance field -> accumulated by at ascending
                "accum": {
                    "balance": 10500,
                    "history": [
                        {
                            "kind": "settle",
                            "staked": 1000,
                            "returned": 2500,  # +1500 -> cum +500
                            "at": "2026-12-02T00:00:00+0000",
                        },
                        {
                            "kind": "adjust",
                            "amount": 9999,
                            "at": "2026-12-01T12:00:00+0000",
                        },
                        {
                            "kind": "settle",
                            "staked": 1000,
                            "returned": 0,  # -1000 -> cum -1000
                            "at": "2026-12-01T00:00:00+0000",
                        },
                    ],
                },
                # With balance field (includes prior adjust) -> uses balance - 10000
                "balanced": {
                    "balance": 11200,
                    "history": [
                        {
                            "kind": "settle",
                            "staked": 1000,
                            "returned": 0,
                            "balance": 9000,
                            "at": "2026-12-01T00:00:00+0000",
                        },
                        {
                            "kind": "adjust",
                            "amount": 1000,
                            "balance": 10000,
                            "at": "2026-12-01T12:00:00+0000",
                        },
                        {
                            "kind": "settle",
                            "staked": 1000,
                            "returned": 2200,
                            "balance": 11200,
                            "at": "2026-12-02T00:00:00+0000",
                        },
                    ],
                },
            },
        },
    )
    hs = me.history_series(runs)
    t1 = int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    t2 = int(datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc).timestamp())
    check(
        "history_series sorts ascending & accumulates score",
        hs["accum"] == [{"ts": t1, "score": -1000}, {"ts": t2, "score": 500}],
        str(hs.get("accum")),
    )
    check(
        "history_series uses balance-10000 when present (tracks adjust)",
        hs["balanced"] == [{"ts": t1, "score": -1000}, {"ts": t2, "score": 1200}],
        str(hs.get("balanced")),
    )


# --- 3. Missing & corrupt files do not crash; errors populated ---
with tempfile.TemporaryDirectory() as tmp:
    empty_runs = Path(tmp)
    m_empty = me.compute_metrics(empty_runs, now=datetime(2026, 12, 26, 12, 0, tzinfo=JST))
    check("empty dir: accounts empty", m_empty["accounts"] == [] and m_empty["by_account"] == {})
    check("empty dir: ab empty", m_empty["ab"] == {})
    check("empty dir: usage_today empty", m_empty["usage_today"] == {})
    check("empty dir: runs_incomplete_today == 0", m_empty["runs_incomplete_today"] == 0)
    err_joined = " | ".join(m_empty["errors"])
    check(
        "empty dir: errors report missing files",
        "points.json" in err_joined and "ab-ledger.json" in err_joined and "usage.log" in err_joined,
        err_joined,
    )
    check("empty dir: history_series returns {}", me.history_series(empty_runs) == {})

with tempfile.TemporaryDirectory() as tmp:
    bad_runs = Path(tmp)
    (bad_runs / "points.json").write_text("{not valid json", encoding="utf-8")
    (bad_runs / "ab-ledger.json").write_text("[]", encoding="utf-8")
    (bad_runs / "usage.log").write_text(
        "corrupt-line\n"
        + json.dumps(
            {
                "ts": "2026-12-26T10:00:00+09:00",
                "provider": "openai",
                "input_tokens": 10,
                "output_tokens": 5,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (bad_runs / "2026-bad-state.json").write_text("{broken", encoding="utf-8")

    m_bad = me.compute_metrics(bad_runs, now=datetime(2026, 12, 26, 12, 0, tzinfo=JST))
    check("corrupt files: no exception & empty broken sections", m_bad["by_account"] == {} and m_bad["ab"] == {})
    check(
        "corrupt usage line skipped while valid line aggregated",
        m_bad["usage_today"] == {"openai": {"input_tokens": 10, "output_tokens": 5, "calls": 1}},
        str(m_bad["usage_today"]),
    )
    bad_err = " | ".join(m_bad["errors"])
    check(
        "corrupt files: all 4 sources reported in errors",
        all(k in bad_err for k in ("points.json", "ab-ledger.json", "usage.log", "2026-bad-state.json")),
        bad_err,
    )
    check("corrupt points.json: history_series returns {}", me.history_series(bad_runs) == {})


# --- 4. HTTP server endpoints & optional METRICS_TOKEN auth ---
def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


with tempfile.TemporaryDirectory() as tmp:
    runs = Path(tmp)
    _write_json(
        runs / "points.json",
        {
            "version": 1,
            "accounts": {
                "chatgpt": {
                    "balance": 11000,
                    "history": [
                        {
                            "kind": "settle",
                            "staked": 1000,
                            "returned": 2000,
                            "balance": 11000,
                            "at": "2026-12-26T00:00:00+0000",
                        }
                    ],
                }
            },
        },
    )
    _write_json(runs / "ab-ledger.json", {"version": 1, "races": {}})
    (runs / "usage.log").write_text("", encoding="utf-8")

    # (a) No token configured -> open access on all endpoints
    srv_open = me.make_server(runs, host="127.0.0.1", port=0, token="", quiet=True)
    port_open = srv_open.server_address[1]
    t_open = threading.Thread(target=srv_open.serve_forever, daemon=True)
    t_open.start()
    try:
        st, body = _http_get(f"http://127.0.0.1:{port_open}/healthz")
        check("http open: /healthz 200 ok", st == 200 and body == {"ok": True})
        st, body = _http_get(f"http://127.0.0.1:{port_open}/metrics.json")
        check("http open: /metrics.json 200", st == 200 and body["by_account"]["chatgpt"]["score"] == 1000)
        st, body = _http_get(f"http://127.0.0.1:{port_open}/history.json")
        check("http open: /history.json 200", st == 200 and len(body["chatgpt"]) == 1)
        st, _ = _http_get(f"http://127.0.0.1:{port_open}/nope")
        check("http open: unknown path 404", st == 404)
    finally:
        srv_open.shutdown()
        srv_open.server_close()

    # (b) Token configured -> /healthz open, /metrics.json & /history.json require X-Metrics-Token
    srv_auth = me.make_server(runs, host="127.0.0.1", port=0, token="secret-xyz", quiet=True)
    port_auth = srv_auth.server_address[1]
    t_auth = threading.Thread(target=srv_auth.serve_forever, daemon=True)
    t_auth.start()
    try:
        st, body = _http_get(f"http://127.0.0.1:{port_auth}/healthz")
        check("http auth: /healthz requires no token", st == 200 and body == {"ok": True})
        st, _ = _http_get(f"http://127.0.0.1:{port_auth}/metrics.json")
        check("http auth: /metrics.json missing token -> 401", st == 401)
        st, _ = _http_get(f"http://127.0.0.1:{port_auth}/metrics.json", {"X-Metrics-Token": "wrong"})
        check("http auth: /metrics.json wrong token -> 401", st == 401)
        st, body = _http_get(f"http://127.0.0.1:{port_auth}/metrics.json", {"X-Metrics-Token": "secret-xyz"})
        check("http auth: /metrics.json valid token -> 200", st == 200 and body["accounts"] == ["chatgpt"])
        st, _ = _http_get(f"http://127.0.0.1:{port_auth}/history.json")
        check("http auth: /history.json missing token -> 401", st == 401)
        st, body = _http_get(f"http://127.0.0.1:{port_auth}/history.json", {"X-Metrics-Token": "secret-xyz"})
        check("http auth: /history.json valid token -> 200", st == 200 and body["chatgpt"][0]["score"] == 1000)
    finally:
        srv_auth.shutdown()
        srv_auth.server_close()


print()
if fails:
    print(f"{len(fails)} CHECK(S) FAILED: {fails}")
    raise SystemExit(1)
print("ALL CHECKS PASSED")
