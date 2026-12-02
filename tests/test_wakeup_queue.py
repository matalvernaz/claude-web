"""A queued message must still drain when a ScheduleWakeup turn fires.

AGENTS.md carried a 2026-05-18 bug saying the fired wakeup's sentinel
``<<autonomous-loop-dynamic>>`` is dispatched into the next prompt slot
instead of the user's queued message, leaving a "1 QUEUED" chip that never
drains. The CLI now fires wakeups itself: the harness never sees a sentinel,
and the wakeup arrives as an ordinary turn on the same session (verified with
a raw stream-json probe: command_lifecycle, system/init, assistant, result).
These tests lock the property that matters either way: a message the user
queues around a wakeup still reaches the CLI.

The same goes for a background job finishing: the CLI starts the turn itself,
so claude-web only reports it. The later tests pin that report (one
"Claude carried on by itself" notice per such turn, none for a turn the user's
message started) and the reopened chat's copy of it.
"""
import asyncio
import contextlib

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TextBlock,
    ToolUseBlock,
)
from starlette.datastructures import FormData
from starlette.requests import Request

import app as app_module


def _result() -> ResultMessage:
    return ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="wake-session",
    )


async def _wait_idle(run) -> None:
    async with asyncio.timeout(3):
        while not run.between_turns:
            await asyncio.sleep(0.01)


async def _wait_queries(state, count: int) -> None:
    async with asyncio.timeout(3):
        while len(state["queries"]) < count:
            await asyncio.sleep(0.01)


@pytest.fixture
async def driver(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "_STATE_DB", None)
    monkeypatch.setattr(app_module, "STATE_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(app_module, "ACTIVE_RUNS", {})
    monkeypatch.setattr(app_module, "ACTIVE_RUNS_BY_SESSION", {})
    monkeypatch.setattr(app_module, "_notify_turn_complete", lambda run: None)
    monkeypatch.setattr(app_module.setup_flow, "is_configured", lambda *a, **k: True)
    state = {"queries": [], "messages": asyncio.Queue(), "ready": asyncio.Event()}

    @contextlib.asynccontextmanager
    async def sdk_client(options, run, stderr):
        state["run"] = run

        class Client:
            async def query(self, prompt, **kwargs):
                state["queries"].append(prompt)
                state["ready"].set()

            async def interrupt(self):
                pytest.fail("a wakeup must not interrupt anything")

            async def receive_messages(self):
                yield SystemMessage(
                    subtype="init", data={"session_id": "wake-session"}
                )
                while True:
                    yield await state["messages"].get()

        yield Client()

    monkeypatch.setattr(app_module, "_sdk_client", sdk_client)
    request = Request(
        {"type": "http", "method": "POST", "path": "/api/chat",
         "headers": [], "scheme": "http", "server": ("testserver", 80)},
    )
    request._form = FormData()
    await app_module.api_chat(
        request=request, message="Original task", session_id="", project="",
        model="opus", effort="low", permission_mode="default", fork=False,
        personality_id=None, account_slot="", queue_id="", provider="claude",
        advisor="", panel_review="", user={"sub": "anonymous"},
    )
    await asyncio.wait_for(state["ready"].wait(), 3)
    try:
        yield state
    finally:
        state["run"].task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await state["run"].task
        if app_module._STATE_DB is not None:
            app_module._STATE_DB.close()


async def test_a_queued_message_survives_a_wakeup_firing_at_the_same_moment(driver):
    """The user's message and the wakeup frames land in the same wait round."""
    run = driver["run"]
    driver["messages"].put_nowait(AssistantMessage(
        content=[TextBlock(text="Done.")], model="opus",
    ))
    driver["messages"].put_nowait(_result())
    await _wait_idle(run)

    inject = asyncio.create_task(
        app_module._inject_user_input(run, "do the next thing", [], 0, 0)
    )
    # What the CLI sends when a ScheduleWakeup fires: a fresh init for the
    # same session, then the turn itself.
    driver["messages"].put_nowait(SystemMessage(
        subtype="init", data={"session_id": "wake-session"},
    ))
    driver["messages"].put_nowait(AssistantMessage(
        content=[TextBlock(text="WAKE-ACK")], model="opus",
    ))
    driver["messages"].put_nowait(_result())

    await asyncio.wait_for(inject, 3)
    await _wait_queries(driver, 2)
    assert driver["queries"][-1] == "do the next thing"
    assert run.user_input_queue.empty()


async def test_a_message_queued_mid_wakeup_waits_for_the_wakeup_turn(driver):
    """Typing during the wakeup turn delivers after it, never instead of it."""
    run = driver["run"]
    driver["messages"].put_nowait(AssistantMessage(
        content=[TextBlock(text="Done.")], model="opus",
    ))
    driver["messages"].put_nowait(_result())
    await _wait_idle(run)

    # The wakeup turn opens and is mid-flight when the user types.
    driver["messages"].put_nowait(SystemMessage(
        subtype="init", data={"session_id": "wake-session"},
    ))
    driver["messages"].put_nowait(AssistantMessage(
        content=[TextBlock(text="WAKE-ACK")], model="opus",
    ))
    async with asyncio.timeout(3):
        while run.between_turns:
            await asyncio.sleep(0.01)

    inject = asyncio.create_task(
        app_module._inject_user_input(run, "do the next thing", [], 0, 0)
    )
    await asyncio.sleep(0.05)
    assert driver["queries"] == ["Original task"]

    driver["messages"].put_nowait(_result())
    await asyncio.wait_for(inject, 3)
    await _wait_queries(driver, 2)
    assert driver["queries"][-1] == "do the next thing"
    assert run.user_input_queue.empty()


# ─── turns the CLI starts by itself ─────────────────────────────────────────

def _announcements(run) -> list[dict]:
    return [e for e in run.events if e.get("type") == "unprompted_turn"]


def _results_seen(run) -> int:
    return sum(1 for e in run.events if e.get("type") == "result")


async def _until(predicate) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


def _wake_turn(driver, text: str = "WAKE-ACK") -> None:
    """What the CLI streams when it starts a turn by itself."""
    driver["messages"].put_nowait(SystemMessage(
        subtype="init", data={"session_id": "wake-session"},
    ))
    driver["messages"].put_nowait(AssistantMessage(
        content=[TextBlock(text=text)], model="opus",
    ))
    driver["messages"].put_nowait(_result())


async def _finish_first_turn(driver, content=None):
    run = driver["run"]
    driver["messages"].put_nowait(AssistantMessage(
        content=content or [TextBlock(text="Done.")], model="opus",
    ))
    driver["messages"].put_nowait(_result())
    await _until(lambda: _results_seen(run) == 1 and run.between_turns)
    return run


async def test_each_turn_the_cli_starts_by_itself_is_announced_once(driver):
    run = await _finish_first_turn(driver)
    # The first turn answered the user's message: nothing to announce.
    assert _announcements(run) == []

    for wake in (1, 2):
        _wake_turn(driver, f"WAKE-{wake}")
        await _until(
            lambda wake=wake: _results_seen(run) == 1 + wake and run.between_turns,
        )
        assert len(_announcements(run)) == wake

    # Each notice comes before the text of the turn it announces, so the page
    # shows it as busy before Claude's words arrive.
    order = [
        "notice" if e.get("type") == "unprompted_turn" else "wake"
        for e in run.events
        if e.get("type") == "unprompted_turn" or "WAKE-" in str(e)
    ]
    assert order == ["notice", "wake", "notice", "wake"]
    assert driver["queries"] == ["Original task"]


async def test_a_turn_the_users_message_started_is_not_announced(driver):
    run = await _finish_first_turn(driver)

    await asyncio.wait_for(
        app_module._inject_user_input(run, "do the next thing", [], 0, 0), 3,
    )
    await _wait_queries(driver, 2)
    _wake_turn(driver, "REPLY")
    await _until(lambda: _results_seen(run) == 2 and run.between_turns)

    assert _announcements(run) == []


async def test_a_stale_stop_does_not_mark_the_clis_own_turn_interrupted(driver):
    run = await _finish_first_turn(driver)
    # Stop pressed just as the turn ended: the CLI had nothing to interrupt,
    # so no interrupted result ever came to clear the flag.
    run.interrupting = True
    _wake_turn(driver)
    await _until(lambda: _results_seen(run) == 2 and run.between_turns)

    last = [e for e in run.events if e.get("type") == "result"][-1]
    assert not last.get("interrupted")
    assert last.get("subtype") == "success"


async def test_the_notice_names_the_background_job_that_finished(driver):
    run = await _finish_first_turn(driver, [ToolUseBlock(
        id="toolu_bg", name="Bash",
        input={"command": "make test", "run_in_background": True},
    )])
    driver["messages"].put_nowait(TaskNotificationMessage(
        subtype="task_notification", data={}, task_id="b1", status="completed",
        output_file="/tmp/b1.output", uuid="n1", session_id="wake-session",
        summary='Background command "make test" completed (exit code 0)',
        tool_use_id="toolu_bg",
    ))
    _wake_turn(driver)
    await _until(lambda: _results_seen(run) == 2 and run.between_turns)

    (notice,) = _announcements(run)
    assert notice["text"] == (
        'Background command "make test" completed (exit code 0).'
    )
    assert [e["task_id"] for e in notice["events"]] == ["b1"]
    assert run.pending_notifications == []


# The CLI's own wake-up row, as written to a real session file on 2026-11-15.
_WAKE_ROW = {
    "type": "user",
    "origin": {"kind": "task-notification", "producer": "session-task"},
    "message": {"role": "user", "content": (
        "<task-notification>\n<task-id>bkutwvh3y</task-id>\n"
        "<tool-use-id>toolu_01CnLRvMfZHv3g7Mi1KTEf7Y</tool-use-id>\n"
        "<output-file>/tmp/claude-1000/x/tasks/bkutwvh3y.output</output-file>\n"
        "<status>completed</status>\n"
        "<summary>Background command \"Run the full test suite\" completed "
        "(exit code 0)</summary>\n</task-notification>"
    )},
}


def _write_session(lines: list[dict]) -> str:
    import json
    import uuid

    sid = str(uuid.uuid4())
    path = app_module._sessions_dir(app_module.PROJECTS[0]) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return sid


def test_a_reopened_chat_shows_the_clis_wake_up_as_a_notice() -> None:
    sid = _write_session([
        {"type": "user", "message": {"role": "user", "content": "Run the tests"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Started them in the background."},
        ]}},
        _WAKE_ROW,
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "All green."},
        ]}},
    ])

    msgs = app_module.session_transcript(sid)

    assert [m["role"] for m in msgs] == ["user", "assistant", "notice", "assistant"]
    assert msgs[2] == {
        "role": "notice",
        "title": "Claude carried on by itself",
        "text": 'Background command "Run the full test suite" completed (exit code 0).',
    }
    # It used to come back as something the user typed, markup and all.
    assert not any("task-notification" in str(m.get("text")) for m in msgs)


def test_a_wake_up_row_with_no_summary_still_reads_as_a_notice() -> None:
    row = {**_WAKE_ROW, "message": {"role": "user", "content": [
        {"type": "text", "text": "<task-notification><status>completed</status></task-notification>"},
    ]}}
    sid = _write_session([row])

    (notice,) = app_module.session_transcript(sid)

    assert notice["role"] == "notice"
    assert notice["text"].startswith("A background job or a scheduled wake-up")


def test_the_page_shows_the_notice_and_the_busy_state() -> None:
    from pathlib import Path

    source = (Path(__file__).parents[1] / "static" / "app.js").read_text(encoding="utf-8")
    start = source.index('obj.type === "unprompted_turn"')
    block = source[start:source.index("} else if", start)]
    assert "appendNotice(" in block
    assert "setStreaming(true)" in block
    assert "announce(" in block
    # The retired events have no handler left to show a false "paused".
    assert '"auto_fire_capped"' not in source
    assert 'obj.type === "auto_fire"' not in source
