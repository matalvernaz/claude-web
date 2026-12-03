"""/fork branches the chat, with or without a first message.

Matt, 2026-12-03: "I tried to do it and my message just disappeared, and nothing
happened that I can tell." `/fork <message>` put the message back in the box and
called form.requestSubmit() from inside the form's own submit handler. Browsers
ignore a submit requested while one is still being dispatched, so nothing was sent,
the box was cleared, nothing was announced, and the fork stayed armed, waiting to
branch whatever was typed next.

These tests drive the real page in Chromium against the mocked server from
tests/test_local_ui.py, so nothing here starts a provider.
"""
from __future__ import annotations

from tests.test_local_ui import browser, playwright, ui  # noqa: F401  (shared browser harness)

# Records everything the page speaks through its live region, in order.
SPOKEN = """(() => {
  window.__spoken = [];
  document.addEventListener("DOMContentLoaded", () => {
    const announcer = document.getElementById("status-announcer");
    new MutationObserver(() => {
      const text = announcer.textContent.trim();
      if (text) window.__spoken.push(text);
    }).observe(announcer, {childList: true, characterData: true, subtree: true});
  });
})();"""

# Holds the live run's event stream open, the way a turn that is still working does.
WORKING_STREAM = """(() => {
  const original = window.fetch;
  window.fetch = (url, options) => String(url).includes('/api/chat/stream/working-run')
    ? Promise.resolve(new Response(new ReadableStream({start() {}}),
        {headers: {'Content-Type': 'text/event-stream'}}))
    : original(url, options);
})();"""


def _chat_posts(state) -> list[dict]:
    return [fields for path, fields in state["posts"] if path == "/api/chat"]


def _open_saved_chat(ui, *, working=False):  # noqa: F811
    page, state = ui
    state["session"] = {"provider": "claude", "messages": [
        {"role": "user", "text": "Saved conversation"}]}
    if working:
        state["send_ok"] = True
        state["session"]["live_run"] = {
            "run_id": "working-run", "active": True, "between_turns": False}
        page.add_init_script(WORKING_STREAM)
    page.add_init_script(SPOKEN)
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#send")).to_be_enabled()
    if working:
        playwright.expect(page.get_by_role("button", name="Send now", exact=True)).to_be_visible()
    return page, state


def _send(page, text: str):
    page.locator("#prompt").fill(text)
    page.locator("#prompt").press("Enter")


def test_fork_with_a_first_message_sends_it_as_a_branch(ui):  # noqa: F811
    page, state = _open_saved_chat(ui)
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "/fork Try the other approach instead")
    fork = _chat_posts(state)[0]
    assert fork["fork"] == "true"
    assert fork["message"] == "Try the other approach instead"
    assert fork["session_id"] == "saved"
    # Said out loud, so a screen reader user hears that something happened.
    page.wait_for_function("window.__spoken.some((text) => text.startsWith('Branching this chat'))")


def test_fork_during_a_working_turn_branches_instead_of_steering_it(ui):  # noqa: F811
    page, state = _open_saved_chat(ui, working=True)
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "/fork Try the other approach instead")
    fork = _chat_posts(state)[0]
    assert fork["fork"] == "true"
    assert fork["message"] == "Try the other approach instead"
    assert fork["session_id"] == "saved"
    # The branch must not leak into the turn that is still working.
    assert all(not path.startswith(("/api/chat/send/", "/api/chat/stop/"))
               for path, _ in state["posts"]), state["posts"]


def test_a_first_message_can_run_over_several_lines(ui):  # noqa: F811
    page, state = _open_saved_chat(ui)
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "/fork First line of the branch\nSecond line of the branch")
    fork = _chat_posts(state)[0]
    assert fork["fork"] == "true"
    # A form post sends line breaks as CR LF, like any multi-line message.
    assert fork["message"].replace("\r\n", "\n") == "First line of the branch\nSecond line of the branch"


def test_other_commands_still_send_several_lines_as_a_message(ui):  # noqa: F811
    page, state = _open_saved_chat(ui)
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "/effort high\nis what I want for this one")
    sent = _chat_posts(state)[0]
    assert sent["message"].replace("\r\n", "\n") == "/effort high\nis what I want for this one"
    assert "fork" not in sent


def test_only_the_forked_message_branches(ui):  # noqa: F811
    page, state = _open_saved_chat(ui)
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "/fork Try the other approach instead")
    playwright.expect(page.locator("#send")).to_be_enabled()
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "And a normal follow-up")
    follow_up = _chat_posts(state)[1]
    assert follow_up["message"] == "And a normal follow-up"
    assert "fork" not in follow_up


def test_bare_fork_arms_the_next_message_and_says_so(ui):  # noqa: F811
    page, state = _open_saved_chat(ui)
    page.locator("#prompt").fill("/fork")
    # The slash menu is open on "/fork": the first Enter takes the suggestion,
    # the second runs it.
    page.locator("#prompt").press("Enter")
    playwright.expect(page.locator("#prompt")).to_have_value("/fork ")
    page.locator("#prompt").press("Enter")
    page.wait_for_function("window.__spoken.some((text) => text.startsWith('Fork armed'))")
    assert _chat_posts(state) == []
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "Now the branch")
    fork = _chat_posts(state)[0]
    assert fork["fork"] == "true"
    assert fork["message"] == "Now the branch"
    playwright.expect(page.locator("#send")).to_be_enabled()
    with page.expect_request("**/api/chat", timeout=3000):
        _send(page, "And a normal follow-up")
    assert "fork" not in _chat_posts(state)[1]
