"""Offline checks for top-level local_status reporting (DEV-003).

No network, no real providers: `.venv/bin/python
tests/run_local_status_checks.py` must end with "ALL CHECKS PASSED".

Verifies that prediction run result dicts (and saved run states) expose
top-level `local_status` derived from `excluded` when @local
(LOCAL_PERSONA) is in the roster, and omit the key otherwise:
1. @local completes the run -> `{"status": "completed"}`
2. @local is excluded at prediction (and debate) stage ->
   `{"status": "excluded", "stage": ..., "reason": ..., "at": ...}`
   mirroring the @local entry in `excluded`
3. @local is not in the roster -> `"local_status"` key is absent
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import orchestrator as o  # noqa: E402
import providers  # noqa: E402

FIXTURES = Path(__file__).parent.parent / "fixtures"
monbetsu = json.loads(
    (FIXTURES / "2026-monbetsu-1104-6r.json").read_text(encoding="utf-8")
)

fails: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("PASS" if cond else "FAIL"), name, detail if not cond else "")
    if not cond:
        fails.append(name)


class _FailPredictionProvider:
    """Stub provider that fails immediately at prediction time."""

    name = "fail_pred"

    def chat(self, system, user, model=None, max_tokens=None):
        raise providers.ProviderError("take-pc network timeout")

    def chat_json(self, system, user, schema, model=None, max_tokens=None):
        raise providers.ProviderError("take-pc network timeout")


class _FailDebateProvider(providers.MockProvider):
    """Stub provider that succeeds at prediction, then fails at debate."""

    def __init__(self, label: str):
        super().__init__(label)
        self._calls = 0

    def chat(self, system, user, model=None, max_tokens=None):
        self._calls += 1
        if self._calls > 1:
            raise providers.ProviderError("take-pc dropped during debate")
        return super().chat(system, user, model=model, max_tokens=max_tokens)


# --- 1. @local completes the run ------------------------------------------
_roster_with_local = o.PERSONAS + [o.LOCAL_PERSONA]
_built_ok = o.build_providers(mock=True, roster=_roster_with_local)
_gen_ok = o._generate_prediction_texts(monbetsu, _built_ok)
check(
    "completed: local_status is present with status == 'completed'",
    "local_status" in _gen_ok
    and _gen_ok["local_status"] == {"status": "completed"},
    repr(_gen_ok.get("local_status")),
)
check(
    "completed: excluded list is empty",
    _gen_ok["excluded"] == [],
    repr(_gen_ok["excluded"]),
)


# --- 2. @local excluded at prediction stage -------------------------------
_built_excl_pred = [
    (p, providers.MockProvider(p["display"])) for p in o.PERSONAS
] + [(o.LOCAL_PERSONA, _FailPredictionProvider())]
_gen_excl_pred = o._generate_prediction_texts(monbetsu, _built_excl_pred)
_excl_entries = [
    e for e in _gen_excl_pred["excluded"]
    if e["username"] == o.LOCAL_PERSONA["username"]
]
_ls_pred = _gen_excl_pred.get("local_status")
check(
    "excluded (prediction): local entry exists in excluded",
    len(_excl_entries) == 1,
    repr(_gen_excl_pred["excluded"]),
)
check(
    "excluded (prediction): local_status has status/stage/reason/at matching excluded",
    isinstance(_ls_pred, dict)
    and set(_ls_pred) == {"status", "stage", "reason", "at"}
    and _ls_pred["status"] == "excluded"
    and _ls_pred["stage"] == "prediction"
    and _ls_pred["stage"] == _excl_entries[0]["stage"]
    and "take-pc network timeout" in _ls_pred["reason"]
    and _ls_pred["reason"] == _excl_entries[0]["reason"]
    and bool(_ls_pred["at"])
    and _ls_pred["at"] == _excl_entries[0]["at"],
    repr(_ls_pred),
)


# --- 2b. @local excluded at debate stage ----------------------------------
_built_excl_debate = [
    (p, providers.MockProvider(p["display"])) for p in o.PERSONAS
] + [(o.LOCAL_PERSONA, _FailDebateProvider(o.LOCAL_PERSONA["display"]))]
_gen_excl_debate = o._generate_prediction_texts(monbetsu, _built_excl_debate)
_excl_debate = [
    e for e in _gen_excl_debate["excluded"]
    if e["username"] == o.LOCAL_PERSONA["username"]
]
_ls_debate = _gen_excl_debate.get("local_status")
check(
    "excluded (debate): local_status mirrors debate-stage exclusion from excluded",
    len(_excl_debate) == 1
    and isinstance(_ls_debate, dict)
    and set(_ls_debate) == {"status", "stage", "reason", "at"}
    and _ls_debate["status"] == "excluded"
    and _ls_debate["stage"] == "debate"
    and _ls_debate["reason"] == _excl_debate[0]["reason"]
    and _ls_debate["at"] == _excl_debate[0]["at"],
    repr(_ls_debate),
)


# --- 2c. Another AI excluded while @local completes -----------------------
_built_other_excl = [
    (o.PERSONAS[0], _FailPredictionProvider()),
    (o.PERSONAS[1], providers.MockProvider(o.PERSONAS[1]["display"])),
    (o.PERSONAS[2], providers.MockProvider(o.PERSONAS[2]["display"])),
    (o.LOCAL_PERSONA, providers.MockProvider(o.LOCAL_PERSONA["display"])),
]
_gen_other_excl = o._generate_prediction_texts(monbetsu, _built_other_excl)
check(
    "other AI excluded: @local still reports completed",
    len(_gen_other_excl["excluded"]) == 1
    and _gen_other_excl["excluded"][0]["username"] == o.PERSONAS[0]["username"]
    and _gen_other_excl.get("local_status") == {"status": "completed"},
    repr(_gen_other_excl.get("local_status")),
)


# --- 3. @local not in roster ----------------------------------------------
_built_no_local = o.build_providers(mock=True, roster=o.PERSONAS)
_gen_no_local = o._generate_prediction_texts(monbetsu, _built_no_local)
check(
    "no @local in roster: local_status key is absent",
    "local_status" not in _gen_no_local,
    repr(_gen_no_local.get("local_status")),
)


class _SilentEmitter(o.Emitter):
    """Dry-run emitter that returns synthetic note IDs without stdout noise."""

    def __init__(self):
        super().__init__(live=False)

    def emit(self, username, text, reply_to):
        return f"dryrun-{username}-{abs(hash(text)) % 10**8}"


# --- 4. Persisted state via run_prediction --------------------------------
_cwd = os.getcwd()
with tempfile.TemporaryDirectory() as td:
    os.chdir(td)
    try:
        _store_ok = o.RunState.open(
            o.state_path_for("fixtures/local-status-ok.json", False),
            monbetsu,
            "dryrun",
        )
        o.run_prediction(monbetsu, _SilentEmitter(), _built_ok, _store_ok)
        _saved_ok = json.loads(_store_ok.path.read_text(encoding="utf-8"))
        check(
            "state persistence: local_status == completed in saved state",
            _saved_ok.get("local_status") == {"status": "completed"},
            repr(_saved_ok.get("local_status")),
        )

        _store_with = o.RunState.open(
            o.state_path_for("fixtures/local-status-with.json", False),
            monbetsu,
            "dryrun",
        )
        o.run_prediction(
            monbetsu, _SilentEmitter(), _built_excl_pred, _store_with
        )
        _saved_with = json.loads(_store_with.path.read_text(encoding="utf-8"))
        check(
            "state persistence: local_status written at top level when @local excluded",
            isinstance(_saved_with.get("local_status"), dict)
            and _saved_with["local_status"]["status"] == "excluded"
            and _saved_with["local_status"]["stage"] == "prediction",
            repr(_saved_with.get("local_status")),
        )

        _store_without = o.RunState.open(
            o.state_path_for("fixtures/local-status-without.json", False),
            monbetsu,
            "dryrun",
        )
        o.run_prediction(
            monbetsu, _SilentEmitter(), _built_no_local, _store_without
        )
        _saved_without = json.loads(
            _store_without.path.read_text(encoding="utf-8")
        )
        check(
            "state persistence: local_status omitted from saved state when @local absent",
            "local_status" not in _saved_without,
            repr(_saved_without.get("local_status")),
        )
    finally:
        os.chdir(_cwd)


print()
if fails:
    print("FAILED:", ", ".join(fails))
    sys.exit(1)
print("ALL CHECKS PASSED")
