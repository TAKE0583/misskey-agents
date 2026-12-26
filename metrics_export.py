"""Read-only metrics exporter for misskey-agents (Zabbix monitoring).

Reads only the existing ledger/log/state files under runs_dir:
  - points.json
  - ab-ledger.json
  - usage.log
  - *-state.json

Standard library only; never mutates runs_dir or raises on missing/corrupt data.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STARTING_BALANCE = 10_000
JST = timezone(timedelta(hours=9))
DEFAULT_RUNS_DIR = Path("runs")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9311


def _parse_ts(raw: Any) -> datetime | None:
    """Parse an ISO-8601 / %Y-%m-%dT%H:%M:%S%z timestamp string into an aware datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=JST)
    return dt


def _normalize_now(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(JST)
    if isinstance(now, str):
        parsed = _parse_ts(now)
        if parsed is None:
            raise ValueError(f"invalid now timestamp: {now!r}")
        return parsed.astimezone(JST)
    if now.tzinfo is None:
        return now.replace(tzinfo=JST)
    return now.astimezone(JST)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _read_json(path: Path, label: str, errors: list[str]) -> Any:
    if not path.exists():
        errors.append(f"{label}: missing")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        errors.append(f"{label}: {exc}")
        return None


def _compute_points(
    runs_dir: Path, now_jst: datetime, errors: list[str]
) -> tuple[list[str], dict[str, dict[str, Any]], str | None]:
    data = _read_json(runs_dir / "points.json", "points.json", errors)
    if data is None:
        return [], {}, None
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        errors.append("points.json: invalid schema (missing dict 'accounts')")
        return [], {}, None

    raw_accounts: dict[str, Any] = data["accounts"]
    parsed_settles: dict[str, list[tuple[datetime | None, dict[str, Any]]]] = {}
    all_settle_dts: list[datetime] = []

    for acct, info in raw_accounts.items():
        if not isinstance(info, dict):
            parsed_settles[acct] = []
            continue
        hist = info.get("history", [])
        if not isinstance(hist, list):
            errors.append(f"points.json: account {acct!r} history is not a list")
            parsed_settles[acct] = []
            continue
        entries: list[tuple[datetime | None, dict[str, Any]]] = []
        for h in hist:
            if isinstance(h, dict) and h.get("kind") == "settle":
                dt = _parse_ts(h.get("at"))
                if dt is not None:
                    all_settle_dts.append(dt)
                entries.append((dt, h))
        parsed_settles[acct] = entries

    ref_dt = max(all_settle_dts) if all_settle_dts else None
    cutoff_7d = (ref_dt - timedelta(days=7)) if ref_dt is not None else None
    cutoff_30d = (ref_dt - timedelta(days=30)) if ref_dt is not None else None

    account_names = sorted(raw_accounts.keys())
    by_account: dict[str, dict[str, Any]] = {}

    for acct in account_names:
        info = raw_accounts[acct]
        if not isinstance(info, dict):
            errors.append(f"points.json: account {acct!r} is not a dict")
            continue

        balance_raw = info.get("balance", STARTING_BALANCE)
        balance = balance_raw if _is_number(balance_raw) else STARTING_BALANCE
        score = balance - STARTING_BALANCE

        entries = parsed_settles.get(acct, [])
        races = len(entries)
        staked_total = 0
        returned_total = 0
        hits = 0
        pnl_7d = 0
        pnl_30d = 0
        last_dt: datetime | None = None
        last_at: str | None = None

        for dt, h in entries:
            staked = h.get("staked", 0)
            returned = h.get("returned", 0)
            staked = staked if _is_number(staked) else 0
            returned = returned if _is_number(returned) else 0

            staked_total += staked
            returned_total += returned
            if returned > 0:
                hits += 1

            pnl = returned - staked
            if dt is not None:
                if cutoff_7d is not None and dt >= cutoff_7d:
                    pnl_7d += pnl
                if cutoff_30d is not None and dt >= cutoff_30d:
                    pnl_30d += pnl
                if last_dt is None or dt > last_dt:
                    last_dt = dt
                    last_at = h.get("at")

        roi = round(returned_total / staked_total * 100.0, 1) if staked_total > 0 else None
        hit_rate = round(hits / races * 100.0, 1) if races > 0 else None
        last_age = (
            max(0, int((now_jst - last_dt).total_seconds()))
            if last_dt is not None
            else None
        )

        by_account[acct] = {
            "balance": balance,
            "score": score,
            "staked_total": staked_total,
            "returned_total": returned_total,
            "roi": roi,
            "races": races,
            "hit_rate": hit_rate,
            "pnl_7d": pnl_7d,
            "pnl_30d": pnl_30d,
            "last_settle_at": last_at,
            "last_settle_age_sec": last_age,
        }

    window_ref_at = ref_dt.isoformat() if ref_dt is not None else None
    return list(by_account.keys()), by_account, window_ref_at


def _compute_ab(runs_dir: Path, errors: list[str]) -> dict[str, Any]:
    data = _read_json(runs_dir / "ab-ledger.json", "ab-ledger.json", errors)
    if data is None:
        return {}
    if not isinstance(data, dict) or "races" not in data:
        errors.append("ab-ledger.json: invalid schema (missing 'races')")
        return {}

    races_raw = data["races"]
    if isinstance(races_raw, dict):
        entries = list(races_raw.values())
    elif isinstance(races_raw, list):
        entries = races_raw
    else:
        errors.append("ab-ledger.json: invalid 'races' type")
        return {}

    n_races = len(entries)
    pre_vals: list[float] = []
    post_vals: list[float] = []
    decisions: dict[str, int] = {}

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pre = entry.get("pre")
        if isinstance(pre, dict) and _is_number(pre.get("log_loss")):
            pre_vals.append(float(pre["log_loss"]))
        post = entry.get("post")
        if isinstance(post, dict) and _is_number(post.get("log_loss")):
            post_vals.append(float(post["log_loss"]))
        concl = entry.get("concl")
        if isinstance(concl, dict):
            dec = concl.get("decision")
            if isinstance(dec, str) and dec:
                decisions[dec] = decisions.get(dec, 0) + 1

    bet_count = decisions.get("bet", 0)
    return {
        "races": n_races,
        "logloss_pre": round(sum(pre_vals) / len(pre_vals), 4) if pre_vals else None,
        "logloss_post": round(sum(post_vals) / len(post_vals), 4) if post_vals else None,
        "gate_bet_ratio": round(bet_count / n_races, 4) if n_races > 0 else None,
        "decisions": dict(sorted(decisions.items())),
    }


def _compute_usage_today(
    runs_dir: Path, now_jst: datetime, errors: list[str]
) -> dict[str, dict[str, int]]:
    path = runs_dir / "usage.log"
    if not path.exists():
        errors.append("usage.log: missing")
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"usage.log: {exc}")
        return {}

    today = now_jst.date()
    by_provider: dict[str, dict[str, int]] = {}
    malformed = 0

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue
        dt = _parse_ts(obj.get("ts"))
        if dt is None or dt.astimezone(JST).date() != today:
            continue
        provider = str(obj.get("provider") or "unknown")
        bucket = by_provider.setdefault(
            provider, {"input_tokens": 0, "output_tokens": 0, "calls": 0}
        )
        in_tok = obj.get("input_tokens", 0)
        out_tok = obj.get("output_tokens", 0)
        bucket["input_tokens"] += int(in_tok) if _is_number(in_tok) else 0
        bucket["output_tokens"] += int(out_tok) if _is_number(out_tok) else 0
        bucket["calls"] += 1

    if malformed:
        errors.append(f"usage.log: {malformed} malformed line(s)")

    return dict(sorted(by_provider.items()))


def _compute_runs_incomplete_today(
    runs_dir: Path, now_jst: datetime, errors: list[str]
) -> int:
    if not runs_dir.is_dir():
        return 0
    today = now_jst.date()
    incomplete = 0
    for path in sorted(runs_dir.glob("*-state.json")):
        if path.name.startswith("win5-"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{path.name}: invalid schema")
            continue
        dt = _parse_ts(data.get("updated_at"))
        if dt is None:
            continue
        if dt.astimezone(JST).date() == today and data.get("stage") != "complete":
            incomplete += 1
    return incomplete


def compute_metrics(
    runs_dir: str | Path, now: datetime | str | None = None
) -> dict[str, Any]:
    """Compute all exporter metrics from runs_dir without raising on missing/broken files."""
    runs_path = Path(runs_dir)
    now_jst = _normalize_now(now)
    errors: list[str] = []

    accounts, by_account, window_ref_at = _compute_points(runs_path, now_jst, errors)
    ab = _compute_ab(runs_path, errors)
    usage_today = _compute_usage_today(runs_path, now_jst, errors)
    runs_incomplete_today = _compute_runs_incomplete_today(runs_path, now_jst, errors)

    return {
        "generated_at": now_jst.isoformat(timespec="seconds"),
        "window_ref_at": window_ref_at,
        "accounts": accounts,
        "by_account": by_account,
        "ab": ab,
        "usage_today": usage_today,
        "runs_incomplete_today": runs_incomplete_today,
        "errors": errors,
    }


def history_series(runs_dir: str | Path) -> dict[str, list[dict[str, int]]]:
    """Build per-account ascending settle score series [{ts, score}, ...] for Zabbix backfill."""
    runs_path = Path(runs_dir)
    errors: list[str] = []
    data = _read_json(runs_path / "points.json", "points.json", errors)
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        return {}

    result: dict[str, list[dict[str, int]]] = {}
    for acct in sorted(data["accounts"].keys()):
        info = data["accounts"][acct]
        if not isinstance(info, dict):
            continue
        hist = info.get("history", [])
        if not isinstance(hist, list):
            continue

        dated_settles: list[tuple[datetime, int, dict[str, Any]]] = []
        for idx, h in enumerate(hist):
            if not isinstance(h, dict) or h.get("kind") != "settle":
                continue
            dt = _parse_ts(h.get("at"))
            if dt is None:
                continue
            dated_settles.append((dt, idx, h))

        dated_settles.sort(key=lambda item: (item[0], item[1]))

        series: list[dict[str, int]] = []
        running_score = 0
        for dt, _idx, h in dated_settles:
            bal = h.get("balance")
            if _is_number(bal):
                running_score = int(bal - STARTING_BALANCE)
            else:
                staked = h.get("staked", 0)
                returned = h.get("returned", 0)
                staked = staked if _is_number(staked) else 0
                returned = returned if _is_number(returned) else 0
                running_score += int(returned - staked)
            series.append({"ts": int(dt.timestamp()), "score": running_score})

        result[acct] = series

    return result


def make_server(
    runs_dir: str | Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str | None = None,
    quiet: bool = False,
) -> ThreadingHTTPServer:
    """Create a read-only HTTP server serving /healthz, /metrics.json, and /history.json."""
    runs_path = Path(runs_dir)
    expected_token = token if token is not None else os.environ.get("METRICS_TOKEN", "")

    class MetricsHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            provided = self.headers.get("X-Metrics-Token", "")
            if hmac.compare_digest(provided, expected_token):
                return True
            self._send_json(401, {"error": "unauthorized"})
            return False

        def do_GET(self) -> None:  # noqa: N802
            route = urlsplit(self.path).path
            if route == "/healthz":
                self._send_json(200, {"ok": True})
                return
            if route == "/metrics.json":
                if not self._check_auth():
                    return
                self._send_json(200, compute_metrics(runs_path))
                return
            if route == "/history.json":
                if not self._check_auth():
                    return
                self._send_json(200, history_series(runs_path))
                return
            self._send_json(404, {"error": "not found"})

        def log_message(self, fmt: str, *args: Any) -> None:
            if not quiet:
                super().log_message(fmt, *args)

    return ThreadingHTTPServer((host, port), MetricsHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only metrics exporter for misskey-agents (Zabbix monitoring)."
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=DEFAULT_RUNS_DIR,
        help="Path to runs directory (default: runs)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dump", action="store_true", help="Print metrics JSON to stdout")
    mode.add_argument(
        "--history", action="store_true", help="Print history series JSON to stdout"
    )
    mode.add_argument("--serve", action="store_true", help="Run HTTP metrics server")
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help=f"Bind host for --serve (default: {DEFAULT_HOST})"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Bind port for --serve (default: {DEFAULT_PORT})",
    )

    args = parser.parse_args(argv)
    if args.dump:
        print(json.dumps(compute_metrics(args.runs_dir), ensure_ascii=False, indent=2))
        return 0
    if args.history:
        print(json.dumps(history_series(args.runs_dir), ensure_ascii=False, indent=2))
        return 0

    server = make_server(args.runs_dir, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
