"""_apply_turn_state: the driver's between_turns transitions per SDK message.

Regression coverage for the 2026-07-10 interrupt wedge: after
``client.interrupt()``, the CLI emits the interrupted turn's ResultMessage and
then echoes the marker ("[Request interrupted by user]") as a bare
UserMessage. Treating that echo as a turn start flipped ``between_turns`` back
to False with no turn running; the driver only polls user_input_queue between
turns, so every queued message sat undelivered until the mid-turn silence cap
tore the run down 30 minutes later.
"""
from __future__ import annotations

import pytest
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

import app as app_module


INTERRUPT_MARKER = "[Request interrupted by user]"


@pytest.fixture()
def run(monkeypatch):
    """A bare ActiveRun with the long-turn push notifier stubbed out."""
    monkeypatch.setattr(app_module, "_notify_turn_complete", lambda run: None)
    return app_module.ActiveRun("turn-state-test")


def _result(subtype: str = "success", is_error: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1000,
        duration_api_ms=900,
        is_error=is_error,
        num_turns=1,
        session_id="test-session",
    )


def _marker_echo() -> UserMessage:
    return UserMessage(content=[TextBlock(text=INTERRUPT_MARKER)], uuid="u-marker")


def _translate(msg, run) -> list[dict]:
    """Real translator output, so the tests lock the no-events invariant the
    interrupt-echo gate depends on."""
    return app_module._sdk_message_to_events(msg, run)


def test_result_message_returns_to_idle(run) -> None:
    run.between_turns = False
    run.partial_text_buf = "leftover"
    app_module._apply_turn_state(run, _result(), [])
    assert run.between_turns is True
    assert run.partial_text_buf == ""


def test_interrupt_echo_keeps_run_idle(run) -> None:
    """The marker echo after an interrupted result must not re-enter mid-turn."""
    run.between_turns = False
    app_module._apply_turn_state(run, _result("error_during_execution", True), [])
    assert run.between_turns is True
    # The driver arms this when it rewrites the interrupted ResultMessage.
    run.expect_interrupt_echo = True

    echo = _marker_echo()
    evts = _translate(echo, run)
    assert evts == []  # bare text UserMessage produces no events
    app_module._apply_turn_state(run, echo, evts)

    assert run.between_turns is True
    assert run.expect_interrupt_echo is False


def test_interrupt_echo_still_records_checkpoint(run) -> None:
    run.between_turns = True
    run.expect_interrupt_echo = True
    echo = _marker_echo()
    app_module._apply_turn_state(run, echo, _translate(echo, run))
    assert run.checkpoints and run.checkpoints[-1]["uuid"] == "u-marker"


SET_MODEL_ECHO = (
    "<local-command-stdout>Set model to claude-fable-5</local-command-stdout>"
)


def test_local_command_echo_keeps_run_idle(run) -> None:
    """set_model echoes its stdout as a bare string-content UserMessage with
    no armed flag. Reading it as a turn start stranded the next queued send
    (2026-08-11: mid-chat Opus 5 → Fable 5 switch hung the conversation)."""
    run.between_turns = True
    echo = UserMessage(content=SET_MODEL_ECHO, uuid="u-cmd")
    evts = _translate(echo, run)
    assert evts == []  # string-content UserMessage produces no events
    app_module._apply_turn_state(run, echo, evts)
    assert run.between_turns is True


def test_local_command_echo_textblock_shape_keeps_run_idle(run) -> None:
    """Same echo if a future CLI wraps it in a TextBlock instead of a str."""
    run.between_turns = True
    echo = UserMessage(content=[TextBlock(text=SET_MODEL_ECHO)], uuid="u-cmd2")
    app_module._apply_turn_state(run, echo, _translate(echo, run))
    assert run.between_turns is True


def test_bare_user_message_without_flag_starts_turn(run) -> None:
    """A ScheduleWakeup firing inside the CLI opens a turn with a bare user
    echo; without the armed flag it must still count as turn activity."""
    run.between_turns = True
    msg = UserMessage(content=[TextBlock(text="wakeup prompt")], uuid="u-wake")
    app_module._apply_turn_state(run, msg, _translate(msg, run))
    assert run.between_turns is False


def test_flag_consumed_once(run) -> None:
    run.between_turns = True
    run.expect_interrupt_echo = True
    echo = _marker_echo()
    app_module._apply_turn_state(run, echo, _translate(echo, run))
    assert run.between_turns is True

    followup = UserMessage(content=[TextBlock(text="next turn")], uuid="u-next")
    app_module._apply_turn_state(run, followup, _translate(followup, run))
    assert run.between_turns is False


def test_stale_flag_ignored_mid_turn(run) -> None:
    """The gate requires between_turns: a bare user message arriving mid-turn
    with a stale flag is normal turn activity, and the flag is dropped."""
    run.between_turns = False
    run.expect_interrupt_echo = True
    msg = UserMessage(content=[TextBlock(text="mid-turn echo")], uuid="u-mid")
    app_module._apply_turn_state(run, msg, _translate(msg, run))
    assert run.between_turns is False
    assert run.expect_interrupt_echo is False


def test_tool_result_user_message_is_turn_activity(run) -> None:
    run.between_turns = False
    msg = UserMessage(
        content=[ToolResultBlock(tool_use_id="t1", content="ok")],
        uuid="u-tool",
    )
    evts = _translate(msg, run)
    assert evts  # tool results do produce events
    app_module._apply_turn_state(run, msg, evts)
    assert run.between_turns is False
    # Tool-result echoes are not rewind anchors.
    assert not run.checkpoints


def test_assistant_message_starts_turn_and_stamps_clock(run) -> None:
    run.between_turns = True
    before = run.turn_started_at
    msg = AssistantMessage(content=[TextBlock(text="hi")], model="m")
    app_module._apply_turn_state(run, msg, [{"type": "assistant"}])
    assert run.between_turns is False
    assert run.turn_started_at >= before


def _subagent_messages() -> list:
    """What a running Agent forwards: a tool call, its result, then narration.
    Every one carries the parent Agent call's tool_use id."""
    return [
        AssistantMessage(
            content=[ToolUseBlock(id="tu_sub", name="Bash", input={"command": "ls"})],
            model="sonnet", parent_tool_use_id="tu_agent",
        ),
        UserMessage(
            content=[ToolResultBlock(tool_use_id="tu_sub", content="ok")],
            uuid="u-sub-result", parent_tool_use_id="tu_agent",
        ),
        AssistantMessage(
            content=[TextBlock(text="Pushing the scripts to the Mac.")],
            model="sonnet", parent_tool_use_id="tu_agent",
        ),
    ]


def test_background_subagent_after_the_result_keeps_the_run_idle(run) -> None:
    """A background Agent outlives the turn that started it. Its messages must
    not reopen that turn, or queued input waits until the agent finishes
    (2026-10-31: a chat froze while its background agent worked)."""
    run.between_turns = False
    app_module._apply_turn_state(run, _result(), [])
    for msg in _subagent_messages():
        app_module._apply_turn_state(run, msg, _translate(msg, run))
        assert run.between_turns is True


def test_foreground_subagent_keeps_the_turn_running(run) -> None:
    run.between_turns = False
    for msg in _subagent_messages():
        app_module._apply_turn_state(run, msg, _translate(msg, run))
        assert run.between_turns is False


def test_subagent_message_leaves_the_interrupt_echo_armed(run) -> None:
    """A background agent talking between the interrupted result and the
    marker echo must not use up the flag the echo needs."""
    run.between_turns = False
    app_module._apply_turn_state(run, _result("error_during_execution", True), [])
    run.expect_interrupt_echo = True
    for msg in _subagent_messages():
        app_module._apply_turn_state(run, msg, _translate(msg, run))
    assert run.expect_interrupt_echo is True

    echo = _marker_echo()
    app_module._apply_turn_state(run, echo, _translate(echo, run))
    assert run.between_turns is True
    assert run.expect_interrupt_echo is False


def test_subagent_message_records_no_checkpoint(run) -> None:
    run.between_turns = True
    for msg in _subagent_messages():
        app_module._apply_turn_state(run, msg, _translate(msg, run))
    assert not run.checkpoints


# ─── turns the CLI starts by itself ─────────────────────────────────────────
# The CLI wakes the model on its own when a background job finishes or a
# scheduled wake-up fires. Nothing claude-web sends starts those turns, so the
# driver has to recognise one from what the CLI streams while it is idle.

def _init():
    from claude_agent_sdk.types import SystemMessage
    return SystemMessage(subtype="init", data={"session_id": "test-session"})


def test_init_opens_a_turn_the_cli_started() -> None:
    assert app_module._opens_unprompted_turn(_init()) is True


def test_the_main_models_output_opens_a_turn() -> None:
    from claude_agent_sdk.types import StreamEvent
    assert app_module._opens_unprompted_turn(AssistantMessage(
        content=[TextBlock(text="Back.")], model="opus",
    )) is True
    assert app_module._opens_unprompted_turn(StreamEvent(
        uuid="s1", session_id="test-session", event={"type": "message_start"},
    )) is True


def test_what_arrives_between_turns_without_a_turn_does_not_open_one() -> None:
    from claude_agent_sdk.types import SystemMessage, TaskNotificationMessage
    # A finished background job's own notice comes before the turn it causes.
    notice = TaskNotificationMessage(
        subtype="task_notification", data={}, task_id="t1", status="completed",
        output_file="/tmp/t1.output", summary="done", uuid="n1",
        session_id="test-session", tool_use_id="toolu_1",
    )
    assert app_module._opens_unprompted_turn(notice) is False
    assert app_module._opens_unprompted_turn(
        SystemMessage(subtype="status", data={}),
    ) is False
    # Echoes of an interrupt or a local command, and the turn's own result.
    assert app_module._opens_unprompted_turn(_marker_echo()) is False
    assert app_module._opens_unprompted_turn(_result()) is False
    # A background subagent keeps talking after the main turn's result; that
    # is the old turn's work, not a new one.
    for msg in _subagent_messages():
        assert app_module._opens_unprompted_turn(msg) is False


def test_the_result_re_arms_the_announcement(run) -> None:
    run.between_turns = False
    run.unprompted_turn_announced = True
    app_module._apply_turn_state(run, _result(), [])
    assert run.unprompted_turn_announced is False


def test_the_announcement_takes_the_finished_jobs_with_it(run) -> None:
    events: list[dict] = []
    run.emit = events.append
    run.pending_notifications = [
        {"task_id": "t1", "description": None, "status": "completed",
         "summary": 'Background command "make test" completed (exit code 0)'},
        {"task_id": "t2", "description": None, "status": "failed",
         "summary": "Monitor   stopped:\n target gone."},
    ]

    app_module._announce_unprompted_turn(run)

    assert run.unprompted_turn_announced is True
    assert run.pending_notifications == []
    assert len(events) == 1
    event = events[0]
    assert event["type"] == "unprompted_turn"
    assert event["title"] == "Claude carried on by itself"
    assert event["text"] == (
        'Background command "make test" completed (exit code 0). '
        "Monitor stopped: target gone."
    )
    assert [e["task_id"] for e in event["events"]] == ["t1", "t2"]


def test_an_announcement_with_nothing_buffered_still_says_why(run) -> None:
    events: list[dict] = []
    run.emit = events.append
    app_module._announce_unprompted_turn(run)
    assert events[0]["text"] == (
        "A background job or a scheduled wake-up started this turn, not a message."
    )
    assert events[0]["events"] == []
