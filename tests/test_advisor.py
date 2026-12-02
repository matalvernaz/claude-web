"""Advisor wiring: it is an independent on/off, not a set of model entries.

The advisor used to be baked into KNOWN_MODELS as executor+advisor combo keys,
which meant the picker carried every executor twice. It is now one flag
(ADVISOR_MODEL + the "advisor" field on /api/chat), so these tests pin the
replacement: no entry may reintroduce a per-model advisor, the retired keys
still resolve, and the entitlement check still knows an advisor-on run bills
the advisor's family too.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import app as app_module

from tests.test_fableplan import _FakeClient, _stub_run


def test_advisor_is_one_model_not_a_set_of_combo_entries() -> None:
    # The Fable alias: the CLI resolves it to the newest Fable, so the advisor
    # moves forward with the CLI the way the picker's alias rows do.
    assert app_module.ADVISOR_MODEL == "fable"
    # The advisor must also be pickable as a main model, so "consult Fable"
    # and "run on Fable" are not two different vocabularies.
    assert app_module.ADVISOR_MODEL in {
        m["model"] for m in app_module.KNOWN_MODELS if m["key"]
    }


def test_no_entry_carries_its_own_advisor() -> None:
    # A reintroduced advisor_model would silently win over the checkbox at
    # spawn and bring the duplicate-entry problem back with it.
    for m in app_module.KNOWN_MODELS:
        assert "advisor_model" not in m, m["key"]


def test_every_picker_entry_takes_the_advisor() -> None:
    # The CLI allows an advisor ranked at or above the executor. Fable is the
    # catalog's top family, so the advisor fits every model the CLI offers,
    # fableplan's Fable half included.
    for m in app_module.KNOWN_MODELS:
        assert app_module.model_supports_advisor(m["key"]), m["key"]
    # An unknown key reads as "no advisor" rather than raising.
    assert app_module.model_supports_advisor("not-a-model") is False


def test_every_retired_combo_key_still_resolves() -> None:
    # These arrive from a browser whose localStorage predates the split, and
    # from run rows already in state.db. Dropping one 400s a real user's next
    # message, so each must land on a live entry with the advisor on.
    assert app_module.LEGACY_MODEL_KEYS, "the legacy map must not be emptied"
    for legacy, (_target, advisor) in app_module.LEGACY_MODEL_KEYS.items():
        assert legacy not in app_module.MODELS_BY_KEY, legacy
        assert advisor is True, legacy
        key, on = app_module.resolve_model_key(legacy)
        assert key in app_module.MODELS_BY_KEY, legacy
        assert on is True, legacy
        assert app_module.model_supports_advisor(key), legacy


def test_current_keys_resolve_to_themselves_with_no_advisor() -> None:
    for m in app_module.KNOWN_MODELS:
        assert app_module.resolve_model_key(m["key"]) == (m["key"], False)


def test_models_payload_carries_advisor_availability() -> None:
    payload = {m["key"]: m for m in app_module._models_payload()}
    assert payload[""]["advisor_ok"] is True
    assert payload["opus"]["advisor_ok"] is True
    # The old per-entry advisor id is gone; the browser reads a boolean.
    assert "advisor" not in payload[""]
    assert payload[""]["betas"] == []
    assert payload[""]["efforts"] == app_module.EFFORT_LEVELS


def test_entitlement_families_include_the_advisor_only_when_it_is_on() -> None:
    # An advisor-on run consults Fable mid-turn, so a slot entitled to only the
    # executor's family dies partway through a turn rather than at spawn.
    assert app_module._model_families_for_key("claude-opus-5-5") == {"opus"}
    assert app_module._model_families_for_key(
        "claude-opus-5-5", advisor=True) == {"opus", "fable"}
    # A retired key asks for the Fable entitlement it always did, with no
    # caller having to know it was a combo.
    assert app_module._model_families_for_key(
        "opus55-fable51-advisor") == {"opus", "fable"}


def test_fableplan_families_cover_both_halves_and_the_advisor() -> None:
    assert app_module._model_families_for_key("fableplan") == {"opus", "fable"}
    assert app_module._model_families_for_key(
        "fableplan", advisor=True) == {"opus", "fable"}


def test_form_flag_reads_a_checkbox() -> None:
    for on in ("1", "true", "on", "yes", "TRUE"):
        assert app_module._form_flag(on) is True
    for off in ("", "0", "false", "off", "no", None):
        assert app_module._form_flag(off) is False


def test_split_model_entry_still_drives_plan_model_swaps() -> None:
    # Unchanged behaviour, re-pinned on the surviving key: the combo entry this
    # used to run against no longer exists.
    client = _FakeClient()
    run = _stub_run("fableplan", "plan", client)

    asyncio.run(app_module._sync_plan_model(run))
    assert client.calls == ["fable"]

    run.permission_mode = "acceptEdits"
    asyncio.run(app_module._sync_plan_model(run))
    assert client.calls == ["fable", "opus"]


# ─── advisor consent refusal at spawn ───────────────────────────────────────

def _consent_stderr(label: str) -> str:
    """The CLI's own refusal, as captured from a 2.1.258 spawn."""
    return (
        f"{label} as the advisor bills to usage credits, which need to be set "
        "up for your account. Run /model fable in an interactive session to "
        "review and enable."
    )


def _spawn_recorder(monkeypatch, fail_attempts: int,
                    fail_after_connect: bool = False):
    """Patch app.ClaudeSDKClient with a stub that records each attempt's
    extra_args and raises ProcessError for the first `fail_attempts` spawns."""
    attempts: list[dict] = []

    class _Spawn:
        def __init__(self, options):
            self.options = options

        async def __aenter__(self):
            attempts.append(dict(self.options.extra_args or {}))
            if len(attempts) <= fail_attempts and not fail_after_connect:
                raise app_module.ProcessError(
                    "Command failed with exit code 1", exit_code=1,
                )
            return f"client-{len(attempts)}"

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(
        app_module, "ClaudeSDKClient", lambda options: _Spawn(options),
    )
    return attempts


def _spawn_run() -> tuple[SimpleNamespace, list[dict]]:
    events: list[dict] = []
    return SimpleNamespace(
        run_id="t-run", emit=events.append, advisor=True,
    ), events


async def test_sdk_client_respawns_without_advisor_on_consent_refusal(
    monkeypatch,
) -> None:
    attempts = _spawn_recorder(monkeypatch, fail_attempts=1)
    stderr_buf = [_consent_stderr("Fable 5.1")]
    options = app_module.ClaudeAgentOptions(
        extra_args={"advisor": "claude-fable-5-1"},
    )
    run, events = _spawn_run()

    async with app_module._sdk_client(options, run, stderr_buf) as client:
        assert client == "client-2"

    # First spawn carried the flag, the retry dropped it and kept the rest.
    assert attempts == [{"advisor": "claude-fable-5-1"}, {}]
    assert [e["type"] for e in events] == ["advisor_disabled"]
    assert events[0]["advisor"] == "claude-fable-5-1"
    assert "/model fable" in events[0]["message"]
    # The stale refusal must not be re-reported as a later failure's reason.
    assert stderr_buf == []
    # The run must stop claiming an advisor the CLI is not running with, or the
    # checkbox reads "on" over a CLI that has none and re-enabling it no-ops.
    assert run.advisor is False


async def test_sdk_client_keeps_other_extra_args_on_respawn(
    monkeypatch,
) -> None:
    attempts = _spawn_recorder(monkeypatch, fail_attempts=1)
    options = app_module.ClaudeAgentOptions(
        extra_args={"advisor": "claude-fable-5", "some-flag": "x"},
    )
    run, _ = _spawn_run()

    async with app_module._sdk_client(
        options, run, [_consent_stderr("Fable 5")],
    ):
        pass

    assert attempts[1] == {"some-flag": "x"}


async def test_sdk_client_does_not_retry_unrelated_process_error(
    monkeypatch,
) -> None:
    attempts = _spawn_recorder(monkeypatch, fail_attempts=1)
    options = app_module.ClaudeAgentOptions(
        extra_args={"advisor": "claude-fable-5-1"},
    )
    run, events = _spawn_run()

    try:
        async with app_module._sdk_client(
            options, run, ["error: unknown option '--advisor'"],
        ):
            raise AssertionError("spawn should not have succeeded")
    except app_module.ProcessError:
        pass

    assert len(attempts) == 1
    assert events == []


async def test_sdk_client_does_not_retry_without_an_advisor_flag(
    monkeypatch,
) -> None:
    attempts = _spawn_recorder(monkeypatch, fail_attempts=1)
    run, _ = _spawn_run()

    try:
        async with app_module._sdk_client(
            app_module.ClaudeAgentOptions(),
            run, [_consent_stderr("Fable 5.1")],
        ):
            raise AssertionError("spawn should not have succeeded")
    except app_module.ProcessError:
        pass

    assert len(attempts) == 1


async def test_sdk_client_does_not_retry_a_midturn_death(monkeypatch) -> None:
    # A ProcessError raised after the client is in hand is a mid-turn death.
    # Respawning there would replay a turn that already produced output.
    attempts = _spawn_recorder(
        monkeypatch, fail_attempts=0, fail_after_connect=True,
    )
    options = app_module.ClaudeAgentOptions(
        extra_args={"advisor": "claude-fable-5-1"},
    )
    run, events = _spawn_run()

    try:
        async with app_module._sdk_client(
            options, run, [_consent_stderr("Fable 5.1")],
        ):
            raise app_module.ProcessError(
                "Command failed with exit code 1", exit_code=1,
            )
    except app_module.ProcessError:
        pass

    assert len(attempts) == 1
    assert events == []


# ─── error summaries carry the CLI's own reason ─────────────────────────────

def test_with_cli_reason_promotes_the_last_stderr_line() -> None:
    tail = "Ignoring 8 permissions.allow entries\n" + _consent_stderr("Fable 5")
    summary = app_module._with_cli_reason(
        "ProcessError: Command failed with exit code 1\nError output: "
        "Check stderr output for details",
        tail,
    )

    assert summary.startswith(
        "ProcessError: Command failed with exit code 1 Error output:",
    )
    assert "as the advisor bills to usage credits" in summary
    assert "\n" not in summary


def test_with_cli_reason_without_stderr_returns_the_summary() -> None:
    assert app_module._with_cli_reason("Boom: x", "") == "Boom: x"
    assert app_module._with_cli_reason("Boom: x", "\n  \n") == "Boom: x"


def test_with_cli_reason_caps_a_long_reason() -> None:
    summary = app_module._with_cli_reason("Boom: x", "y" * 5000)
    assert len(summary) <= len("Boom: x — ") + app_module._ERROR_REASON_CAP


def test_advisor_disabled_notice_is_rendered_and_spoken() -> None:
    source = (Path(__file__).parents[1] / "static" / "app.js").read_text(
        encoding="utf-8",
    )
    start = source.index('obj.type === "advisor_disabled"')
    block = source[start:source.index("} else if", start)]

    assert 'className = "msg info"' in block
    assert "announce(advisorNote)" in block


# ─── the advisor is named at spawn, never left to the saved default ─────────
# The CLI falls back to the advisorModel saved in settings.json, and every
# account home links the one shared file, which held Fable on 2026-12-02. So a
# chat with the checkbox off got the advisor anyway on every account with
# Fable. The fix spells "none" out in the CLI's flag-settings layer.

async def _spawn_options(monkeypatch, tmp_path, advisor: str):
    """Start a chat through api_chat and return the options the CLI got."""
    import contextlib

    from starlette.datastructures import FormData
    from starlette.requests import Request

    monkeypatch.setattr(app_module, "_STATE_DB", None)
    monkeypatch.setattr(app_module, "STATE_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(app_module, "ACTIVE_RUNS", {})
    monkeypatch.setattr(app_module, "ACTIVE_RUNS_BY_SESSION", {})
    monkeypatch.setattr(app_module, "_notify_turn_complete", lambda run: None)
    monkeypatch.setattr(app_module.setup_flow, "is_configured", lambda *a, **k: True)
    captured: dict = {}
    spawned = asyncio.Event()

    @contextlib.asynccontextmanager
    async def sdk_client(options, run, stderr):
        captured["options"] = options
        captured["run"] = run
        spawned.set()
        await asyncio.Event().wait()
        yield None

    monkeypatch.setattr(app_module, "_sdk_client", sdk_client)
    request = Request(
        {"type": "http", "method": "POST", "path": "/api/chat",
         "headers": [], "scheme": "http", "server": ("testserver", 80)},
    )
    request._form = FormData()
    await app_module.api_chat(
        request=request, message="Hello", session_id="", project="",
        model="opus", effort="low", permission_mode="default", fork=False,
        personality_id=None, account_slot="", queue_id="", provider="claude",
        advisor=advisor, panel_review="", user={"sub": "anonymous"},
    )
    await asyncio.wait_for(spawned.wait(), 3)
    captured["run"].task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await captured["run"].task
    if app_module._STATE_DB is not None:
        app_module._STATE_DB.close()
    return captured["options"]


async def test_a_chat_with_the_advisor_off_tells_the_cli_none(monkeypatch, tmp_path):
    import json

    options = await _spawn_options(monkeypatch, tmp_path, advisor="")

    assert "advisor" not in (options.extra_args or {})
    assert options.settings is not None, "silence hands the CLI the saved default"
    assert json.loads(options.settings) == {"advisorModel": ""}


async def test_a_chat_with_the_advisor_on_names_it(monkeypatch, tmp_path):
    options = await _spawn_options(monkeypatch, tmp_path, advisor="1")

    assert options.extra_args["advisor"] == app_module.ADVISOR_MODEL
    # --advisor already wins over the flag layer; an "off" there would only
    # muddy what the chat asked for.
    assert options.settings is None


async def test_a_consent_respawn_turns_the_advisor_off_outright(monkeypatch) -> None:
    import json

    # Dropping --advisor alone would hand the choice back to the saved
    # default, which is the advisor the account just refused.
    _spawn_recorder(monkeypatch, fail_attempts=1)
    options = app_module.ClaudeAgentOptions(
        extra_args={"advisor": "fable"},
    )
    run, _ = _spawn_run()

    async with app_module._sdk_client(options, run, [_consent_stderr("Fable 5.1")]):
        pass

    assert options.settings is not None, "silence hands the CLI the saved default"
    assert json.loads(options.settings) == {"advisorModel": ""}


def test_the_disabled_notice_leaves_the_saved_preference_alone() -> None:
    # One account refusing Fable must not switch the advisor off for every
    # later chat: the next new chat should go to an account that has Fable.
    source = (Path(__file__).parents[1] / "static" / "app.js").read_text(
        encoding="utf-8",
    )
    start = source.index('obj.type === "advisor_disabled"')
    block = source[start:source.index("} else if", start)]
    assert "ADVISOR_KEY" not in block
    assert "advisorToggle.checked = false" in block


# ─── switching the advisor on a live chat ───────────────────────────────────

def test_the_installed_sdk_still_has_the_control_channel() -> None:
    # The switch goes through the SDK's private control-request channel (it
    # has no public verb for apply_flag_settings). An SDK release that moves
    # it should fail here, not leave the advisor switch quietly broken.
    import inspect

    from claude_agent_sdk import ClaudeSDKClient
    from claude_agent_sdk._internal.query import Query

    assert inspect.iscoroutinefunction(Query._send_control_request)
    params = list(inspect.signature(Query._send_control_request).parameters)
    assert params[:2] == ["self", "request"]
    assert "self._query = Query(" in inspect.getsource(ClaudeSDKClient)


class _ControlClient:
    """A live CLI as the SDK holds it, recording control requests."""

    def __init__(self, fail: Exception | None = None):
        self.requests: list[dict] = []
        self.fail = fail
        client = self

        class _Query:
            async def _send_control_request(self, request, timeout=60.0):
                client.requests.append(request)
                if client.fail is not None:
                    raise client.fail
                return {}

        self._query = _Query()


async def _live_chat(monkeypatch, client, *, advisor=False, slot="shared"):
    monkeypatch.setattr(app_module, "ACTIVE_RUNS", {})
    monkeypatch.setattr(app_module, "ACTIVE_RUNS_BY_SESSION", {})
    monkeypatch.setattr(app_module, "_persist_event", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "_persist_run_meta", lambda *a, **k: None)
    # No recorded refusals unless a test says so: the real cache is shared
    # with other tests, which leave their own denials in it.
    monkeypatch.setattr(app_module, "_denied_families", lambda slot: set())
    run = app_module.ActiveRun("advisor-switch", owner_sub="anonymous",
                               account_slot=slot)
    run.provider = "claude"
    run.model = "opus"
    run.advisor = advisor
    run.session_id = "advisor-session"
    run.client = client
    run.task = asyncio.create_task(asyncio.sleep(3600))
    app_module.ACTIVE_RUNS[run.run_id] = run
    app_module.ACTIVE_RUNS_BY_SESSION[run.session_id] = run
    return run


async def _switch(advisor: str, account_slot: str = ""):
    return await app_module.api_chat_set_advisor(
        session_id="advisor-session", advisor=advisor, account_slot=account_slot,
        user={"sub": "anonymous"},
    )


def _advisor_events(run) -> list[dict]:
    return [e for e in run.events if e.get("type") == "advisor_changed"]


async def test_switching_on_uses_the_clis_per_chat_setting(monkeypatch) -> None:
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client)
    try:
        assert (await _switch("1"))["advisor"] is True
    finally:
        run.task.cancel()

    assert client.requests == [{
        "subtype": "apply_flag_settings",
        "settings": {"advisorModel": app_module.ADVISOR_MODEL},
    }]
    assert run.advisor is True
    assert _advisor_events(run)[-1]["advisor"] is True
    # The old switch typed /advisor into the chat, which also rewrote the
    # saved default in the shared settings.json for everyone.
    assert run.user_input_queue.empty()


async def test_switching_off_sends_an_empty_advisor(monkeypatch) -> None:
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client, advisor=True)
    try:
        assert (await _switch(""))["advisor"] is False
    finally:
        run.task.cancel()

    assert client.requests == [{
        "subtype": "apply_flag_settings", "settings": {"advisorModel": ""},
    }]
    assert run.advisor is False
    assert run.user_input_queue.empty()


async def test_an_account_known_to_refuse_fable_cannot_switch_it_on(monkeypatch) -> None:
    from fastapi import HTTPException

    client = _ControlClient()
    run = await _live_chat(monkeypatch, client, slot="1")
    monkeypatch.setattr(
        app_module, "_denied_families",
        lambda slot: {"fable"} if slot == "1" else set(),
    )
    try:
        try:
            await _switch("1")
            raise AssertionError("the switch should have been refused")
        except HTTPException as exc:
            assert exc.status_code == 409
            assert "can't use Fable" in exc.detail
        # Switching it off is always allowed.
        run.advisor = True
        assert (await _switch(""))["advisor"] is False
    finally:
        run.task.cancel()

    assert client.requests == [{
        "subtype": "apply_flag_settings", "settings": {"advisorModel": ""},
    }]


async def test_a_switch_the_cli_rejects_is_reported_not_claimed(monkeypatch) -> None:
    from fastapi import HTTPException

    client = _ControlClient(fail=RuntimeError("Unknown control request"))
    run = await _live_chat(monkeypatch, client)
    try:
        try:
            await _switch("1")
            raise AssertionError("a failed switch must not report success")
        except HTTPException as exc:
            assert exc.status_code == 502
            assert "Unknown control request" in exc.detail
    finally:
        run.task.cancel()

    assert run.advisor is False
    assert _advisor_events(run) == []


async def test_an_unchanged_switch_sends_nothing(monkeypatch) -> None:
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client, advisor=True)
    try:
        assert (await _switch("1"))["unchanged"] is True
    finally:
        run.task.cancel()
    assert client.requests == []


async def test_the_in_process_advisor_is_only_set_at_spawn(monkeypatch) -> None:
    from fastapi import HTTPException

    client = _ControlClient()
    run = await _live_chat(monkeypatch, client)
    monkeypatch.setattr(app_module, "INPROCESS_ADVISOR", True)
    try:
        try:
            await _switch("1")
            raise AssertionError("the switch should have been refused")
        except HTTPException as exc:
            assert exc.status_code == 409
    finally:
        run.task.cancel()
    # Applying the flag would have turned on the server-side advisor that the
    # in-process one stands in for.
    assert client.requests == []


def _picker_resolves_as_sent(monkeypatch) -> None:
    """Resolve the picker's slot as sent: the test user has no credential rows,
    so the real resolver would fall back to the shared account."""
    monkeypatch.setattr(
        app_module, "_resolve_account_for_run",
        lambda user, session_id=None, override_slot=None: {"slot": override_slot or "shared"},
    )
    monkeypatch.setattr(app_module, "_failover_settings", lambda sub: {"enabled": False})


async def test_a_switch_after_an_account_change_waits_for_the_new_account(monkeypatch) -> None:
    """Matt, 2026-12-02: account switches should be seamless. After a switch
    to an account with Fable, ticking the box reached the old account's CLI,
    which refused it, and the box flipped back off. The next message starts a
    new CLI on the new account anyway, so the choice waits for that spawn."""
    from fastapi import HTTPException

    client = _ControlClient()
    run = await _live_chat(monkeypatch, client, slot="cred:1")
    run.requested_account_slot = "cred:1"
    monkeypatch.setattr(
        app_module, "_denied_families",
        lambda slot: {"fable"} if slot == "cred:1" else set(),
    )
    _picker_resolves_as_sent(monkeypatch)
    try:
        answer = await _switch("1", account_slot="cred:2")
        assert answer == {"ok": True, "advisor": True, "deferred": True}
        assert client.requests == []
        assert run.advisor is False
        assert _advisor_events(run) == []
        # With the picker still on this CLI's account the refusal stands.
        try:
            await _switch("1", account_slot="cred:1")
            raise AssertionError("the switch should have been refused")
        except HTTPException as exc:
            assert exc.status_code == 409
            assert exc.detail == app_module.ADVISOR_REFUSED_BY_ACCOUNT
    finally:
        run.task.cancel()


async def test_a_follow_up_gives_the_cli_the_advisor_the_box_shows(monkeypatch) -> None:
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client)
    try:
        await app_module._match_advisor_to_checkbox(run, True)
        assert client.requests == [{
            "subtype": "apply_flag_settings",
            "settings": {"advisorModel": app_module.ADVISOR_MODEL},
        }]
        assert run.advisor is True
        changed = _advisor_events(run)[-1]
        assert changed["advisor"] is True
        # The box already showed it, and the page is saying "Sent".
        assert changed["quiet"] is True

        await app_module._match_advisor_to_checkbox(run, False)
        assert client.requests[-1] == {
            "subtype": "apply_flag_settings", "settings": {"advisorModel": ""},
        }
        assert run.advisor is False

        # Already matching: nothing goes to the CLI.
        await app_module._match_advisor_to_checkbox(run, False)
        assert len(client.requests) == 2
    finally:
        run.task.cancel()


async def test_a_follow_up_on_an_account_that_refuses_fable_turns_the_box_off(monkeypatch) -> None:
    """Switched to an account with Fable and back before sending: the box
    shows the saved choice (on) but the chat stayed on an account that can't
    have it. The box goes off with the reason, as at a refused spawn."""
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client, slot="cred:1")
    monkeypatch.setattr(
        app_module, "_denied_families",
        lambda slot: {"fable"} if slot == "cred:1" else set(),
    )
    try:
        await app_module._match_advisor_to_checkbox(run, True)
    finally:
        run.task.cancel()
    assert client.requests == []
    assert run.advisor is False
    notices = [e for e in run.events if e.get("type") == "advisor_disabled"]
    assert [n["message"] for n in notices] == [app_module.ADVISOR_REFUSED_BY_ACCOUNT]


async def test_a_follow_up_the_cli_wont_match_puts_the_box_back(monkeypatch) -> None:
    client = _ControlClient(fail=RuntimeError("Unknown control request"))
    run = await _live_chat(monkeypatch, client)
    try:
        await app_module._match_advisor_to_checkbox(run, True)
    finally:
        run.task.cancel()
    assert run.advisor is False
    # The box goes back to what the CLI has, out loud; the message still goes in.
    assert _advisor_events(run)[-1]["advisor"] is False
    assert not _advisor_events(run)[-1].get("quiet")


async def test_a_follow_up_leaves_the_in_process_advisor_alone(monkeypatch) -> None:
    client = _ControlClient()
    run = await _live_chat(monkeypatch, client)
    monkeypatch.setattr(app_module, "INPROCESS_ADVISOR", True)
    try:
        await app_module._match_advisor_to_checkbox(run, True)
    finally:
        run.task.cancel()
    assert client.requests == []
    assert run.advisor is False


async def test_a_follow_up_matches_the_advisor_before_the_message_goes_in(monkeypatch) -> None:
    """The wiring: /api/chat/send reads the box from the form and the CLI
    has the advisor before the message is queued for it."""
    from starlette.datastructures import FormData
    from starlette.requests import Request

    client = _ControlClient()
    run = await _live_chat(monkeypatch, client)
    run.between_turns = True
    run.personality_id = app_module._resolve_personality_for_run(
        {"sub": "anonymous"}, session_id=run.session_id)["id"]
    _picker_resolves_as_sent(monkeypatch)
    queued_at: list[int] = []
    real_inject = app_module._inject_user_input

    async def inject(run_, text, *args, **kwargs):
        queued_at.append(len(client.requests))
        return await real_inject(run_, text, *args, **kwargs)

    monkeypatch.setattr(app_module, "_inject_user_input", inject)

    async def send(form):
        request = Request({"type": "http", "method": "POST", "headers": [],
                           "path": f"/api/chat/send/{run.run_id}",
                           "scheme": "http", "server": ("testserver", 80)})
        request._form = FormData(form)
        return await app_module.api_chat_send(
            request=request, run_id=run.run_id, message="Carry on", provider="claude",
            personality_id=None, account_slot="shared", steer=False, queue_id="",
            user={"sub": "anonymous"},
        )

    try:
        first = await send([("advisor", "1")])
        assert first.status_code == 202, first.body
        assert queued_at == [1]
        assert client.requests == [{
            "subtype": "apply_flag_settings",
            "settings": {"advisorModel": app_module.ADVISOR_MODEL},
        }]
        assert run.advisor is True
        # A page from before the field sends none: nothing changes.
        assert (await send([])).status_code == 202
        assert len(client.requests) == 1
        assert run.advisor is True
    finally:
        run.task.cancel()
