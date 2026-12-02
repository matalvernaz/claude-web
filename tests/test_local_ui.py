"""Run the real chat UI against mocked HTTP/SSE, without starting providers."""
from __future__ import annotations

import json
import os
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from jinja2 import Environment, FileSystemLoader

REQUIRE_BROWSER = os.environ.get("CLAUDE_WEB_REQUIRE_BROWSER") == "1"
if REQUIRE_BROWSER:
    import playwright.sync_api as playwright
else:
    playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]
CLOUD_CAPS = {"accounts": True, "usage": True, "permission_modes": True}
LOCAL_CAPS = {
    "accounts": False, "usage": False, "permission_modes": ["default"],
    "fork": False, "rewind": False, "plan_mode": False,
}
LOCAL_MODELS = [
    {"key": "qwen3:30b", "label": "Qwen", "efforts": ["off", "on"],
     "default_effort": "on", "effort_labels": {"off": "Thinking off", "on": "Thinking on"},
     "is_default": True},
    {"key": "gpt-oss:20b", "label": "GPT OSS", "efforts": ["low", "medium", "high"],
     "default_effort": "medium"},
    {"key": "coder:30b", "label": "Coder", "efforts": []},
]


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as manager:
        try:
            instance = manager.chromium.launch()
        except playwright.Error as exc:
            if REQUIRE_BROWSER:
                pytest.fail(f"Playwright Chromium required: {exc}")
            pytest.skip(f"Playwright Chromium unavailable: {exc}")
        yield instance
        instance.close()


@pytest.fixture
def ui(browser):
    context = browser.new_context(viewport={"width": 1920, "height": 1080})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    cloud_model = {"key": "claude-test", "label": "Claude", "efforts": ["low", "high"]}
    state = {
        "providers": {"provider_switch": True, "providers": [
            {"key": "claude", "label": "Claude", "available": True,
             "models": [cloud_model], "capabilities": CLOUD_CAPS},
            {"key": "local", "label": "Local", "available": True,
             "models": LOCAL_MODELS, "capabilities": LOCAL_CAPS},
        ]},
        "session": {"provider": "local", "model": "gpt-oss:20b", "effort": "high",
                    "messages": [{"role": "user", "text": "Saved conversation"}]},
        "posts": [], "initial_local": False, "providers_error": False,
        "providers_pending": False, "pending_routes": [],
    }
    template = Environment(loader=FileSystemLoader(ROOT / "templates")).get_template("index.html")

    def render_html():
        # Rendered per request so a test can swap in a real Claude model list
        # (state["claude_models"]) before it loads the page.
        models = state.get("claude_models") or [cloud_model]
        return template.render(
            site_title="Test chat", asset_version=lambda _: "test", models=models,
            models_json=json.dumps(models), effort_levels=["low", "high"],
            account={"active": "shared", "shared_label": "Shared", "credentials": []},
            personalities_payload={"active": 1, "personalities": [{"id": 1, "name": "Default"}]},
            sessions=[], multi_project=False,
        )

    def route(request_route):
        request = request_route.request
        path = urlparse(request.url).path
        if request.method == "POST":
            message = BytesParser(policy=default).parsebytes(
                ("Content-Type: " + request.headers["content-type"] + "\r\n\r\n").encode()
                + request.post_data_buffer,
            )
            fields = {part.get_param("name", header="content-disposition"): part.get_content()
                      for part in message.iter_parts()}
            state["posts"].append((path, fields))
            if path.startswith("/api/chat/send/"):
                if state.get("hold_send"):
                    state.setdefault("held_sends", []).append(request_route)
                    return
                if state.get("codex_selection_error"):
                    request_route.fulfill(status=400, json={'ok': False, 'error': 'codex_selection_unavailable',
                                                          'detail': 'The captured Fast setting is no longer available.'})
                    return
                if state.get("send_ok"):
                    request_route.fulfill(status=202, json={"ok": True})
                    return
                if state.get("change_settings_during_send"):
                    page.evaluate("""() => {
                        const model = document.getElementById('model-select');
                        model.value = 'coder:30b';
                        model.dispatchEvent(new Event('change'));
                    }""")
                request_route.fulfill(status=409, json={"error": state.get("conflict", "model_changed")})
            elif path == "/api/chat":
                request_route.fulfill(content_type="text/event-stream",
                                      body=state.get("chat_sse", 'data: {"type":"result"}\n\n'))
            elif path == "/api/chat/advisor" and "advisor_reply" in state:
                request_route.fulfill(json=state["advisor_reply"])
            else:
                request_route.fulfill(json={})
        elif path == "/":
            html = render_html()
            body = html.replace('<option value="claude" selected>Claude</option>',
                                '<option value="local" selected>Local</option>') if state["initial_local"] else html
            request_route.fulfill(content_type="text/html", body=body)
        elif path.startswith("/static/"):
            asset = ROOT / path.lstrip("/")
            request_route.fulfill(path=asset) if asset.is_file() else request_route.fulfill(status=404)
        elif path == "/api/providers":
            if state["providers_pending"]:
                state["pending_routes"].append(request_route)
            elif state["providers_error"] == "network":
                request_route.abort()
            else:
                request_route.fulfill(status=503 if state["providers_error"] else 200, json=state["providers"])
        elif path == "/api/sessions/saved":
            request_route.fulfill(json=state["session"])
        elif path == "/api/sessions":
            request_route.fulfill(json={"sessions": []})
        elif path == "/api/claude-cli/status":
            request_route.fulfill(json={"cli_present": True})
        else:
            request_route.fulfill(json={})

    page.route("**/*", route)
    yield page, state
    context.close()
    assert errors == []


def assert_local_controls(page):
    playwright.expect(page.locator("#local-effort-control")).to_be_visible()
    for selector in ("#effort-select-label", "#account-select", "#failover-toggle", "#manage-accounts", "#show-usage"):
        playwright.expect(page.locator(selector)).to_be_hidden()
    playwright.expect(page.locator("#permission-mode-select")).to_have_value("default")


def _long_saved_conversation(state, count=300):
    state["session"] = {"provider": "claude", "messages": [
        {"role": "assistant" if i % 2 else "user", "text": f"Message {i}\n\n**Saved text**"}
        for i in range(count)
    ]}


@pytest.mark.parametrize("native_scheduler", [True, False])
def test_long_history_yields_to_input_and_keeps_every_message(ui, native_scheduler):
    page, state = ui
    _long_saved_conversation(state)
    page.add_init_script("""(() => {
      const nativeScheduler = NATIVE_SCHEDULER;
      window.historyProbe = [];
      window.historyScrollReads = 0;
      const height = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollHeight');
      Object.defineProperty(Element.prototype, 'scrollHeight', {...height, get() {
        if (this.id === 'transcript') window.historyScrollReads++;
        return height.get.call(this);
      }});
      const probe = () => {
        const transcript = document.getElementById('transcript');
        const count = transcript?.querySelectorAll('.msg').length || 0;
        if (count > 0 && count < 300) {
          window.historyProbe.push({count, busy: transcript.getAttribute('aria-busy'),
            disabled: document.getElementById('send').disabled});
          const prompt = document.getElementById('prompt');
          prompt.value = 'Keep this draft';
          document.getElementById('chat-form').requestSubmit();
        }
      };
      if (nativeScheduler) {
        const scheduler = window.scheduler;
        const realYield = scheduler.yield.bind(scheduler);
        scheduler.yield = () => realYield().then(probe);
      } else {
        Object.defineProperty(window, 'scheduler', {value: undefined});
        setInterval(probe, 0);
      }
    })();""".replace("NATIVE_SCHEDULER", json.dumps(native_scheduler)))
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#transcript .msg")).to_have_count(300)
    playwright.expect(page.locator("#transcript")).to_have_attribute("aria-busy", "false")
    playwright.expect(page.locator("#send")).to_be_enabled()
    playwright.expect(page.locator("#provider-status")).to_be_hidden()
    playwright.expect(page.locator("#prompt")).to_have_value("Keep this draft")
    probes = page.evaluate("window.historyProbe")
    assert probes and all(p["busy"] == "true" and p["disabled"] for p in probes)
    assert page.evaluate("window.historyScrollReads") < 20
    assert state["posts"] == []
    assert page.locator("#transcript .body").all_text_contents() == [
        f"Message {i}\nSaved text\n" if i % 2 else f"Message {i}\n\n**Saved text**"
        for i in range(300)
    ]


def test_new_chat_cancels_a_partly_rendered_history(ui):
    page, state = ui
    _long_saved_conversation(state)
    page.add_init_script("""(() => {
      window.scheduler.yield = () => new Promise(resolve => { window.finishHistoryYield = resolve; });
    })();""")
    page.goto("http://local-ui.test/?session=saved")
    page.wait_for_function("typeof window.finishHistoryYield === 'function'")
    assert 0 < page.locator("#transcript .msg").count() < 300
    playwright.expect(page.locator("#provider-status")).to_contain_text("Loading conversation")
    page.locator("#new-chat").click()
    page.evaluate("window.finishHistoryYield()")
    playwright.expect(page.locator("#transcript")).to_be_empty()
    playwright.expect(page.locator("#transcript")).to_have_attribute("aria-busy", "false")
    playwright.expect(page.locator("#send")).to_be_enabled()
    page.locator("#prompt").fill("Start fresh")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    assert len(state["posts"]) == 1
    assert not state["posts"][0][1].get("session_id")
    assert "Message " not in page.locator("#transcript").inner_text()


def test_history_fetch_failure_clears_loading_state(ui):
    page, state = ui
    page.route("**/api/sessions/saved", lambda route: route.fulfill(status=503))
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#status")).to_contain_text("Could not load session: HTTP 503")
    playwright.expect(page.locator("#transcript")).to_have_attribute("aria-busy", "false")
    page.locator("#new-chat").click()
    playwright.expect(page.locator("#send")).to_be_enabled()
    assert state["posts"] == []


def test_new_chat_aborts_a_pending_history_fetch(ui):
    page, state = ui
    page.add_init_script("""(() => {
      const realFetch = window.fetch;
      window.fetch = (url, options) => {
        if (!String(url).includes('/api/sessions/saved')) return realFetch(url, options);
        return new Promise((resolve, reject) => {
          options.signal.addEventListener('abort', () => {
            window.historyFetchAborted = true;
            reject(new DOMException('Aborted', 'AbortError'));
          });
        });
      };
    })();""")
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#send")).to_be_disabled()
    page.locator("#new-chat").click()
    assert page.evaluate("window.historyFetchAborted")
    playwright.expect(page.locator("#transcript")).to_be_empty()
    playwright.expect(page.locator("#transcript")).to_have_attribute("aria-busy", "false")
    playwright.expect(page.locator("#send")).to_be_enabled()
    playwright.expect(page.locator("#status")).to_be_empty()
    assert state["posts"] == []


def test_long_history_attaches_to_live_events_only_after_replay(ui):
    page, state = ui
    _long_saved_conversation(state)
    state["session"]["live_run"] = {
        "run_id": "history-run", "active": True, "between_turns": False, "next_idx": 41,
    }
    events = [
        {"type": "assistant", "_idx": 41,
         "message": {"content": [{"type": "text", "text": "Latest reply"}]}},
        {"type": "result", "_idx": 42}, {"type": "_done"},
    ]
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    page.add_init_script("""(() => {
      const realFetch = window.fetch;
      window.fetch = (url, options) => {
        if (!String(url).includes('/api/chat/stream/history-run')) return realFetch(url, options);
        window.historyCountAtAttach = document.querySelectorAll('#transcript .msg').length;
        window.historyStreamURL = String(url);
        return Promise.resolve(new Response(STREAM, {headers: {'Content-Type': 'text/event-stream'}}));
      };
    })();""".replace("STREAM", json.dumps(stream)))
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#transcript .msg")).to_have_count(301)
    assert page.evaluate("window.historyCountAtAttach") == 300
    assert page.evaluate("window.historyStreamURL").endswith("?start_index=41")
    playwright.expect(page.locator("#transcript .body").last).to_have_text("Latest reply")
    playwright.expect(page.locator("#transcript")).to_have_attribute("aria-busy", "false")
    playwright.expect(page.locator("#send")).to_be_enabled()


def _codex_question_session(page, state, *, live=False, closed=False):
    state["providers"]["providers"].append({
        "key": "codex", "label": "Codex", "available": True,
        "models": [{"key": "gpt-test", "label": "GPT", "efforts": []}],
        "capabilities": CLOUD_CAPS,
    })
    state["session"] = {"provider": "codex", "messages": [{
        "role": "async_question", "type": "async_question", "id": "codex-async:q1",
        "provider": "codex", "session_id": "saved", "closed": closed,
        "questions": [{"question": "Which account?", "options": [
            {"label": "Alex"}, {"label": "Office"}]}],
    }]}
    if live:
        state["send_ok"] = True
        state["session"]["live_run"] = {
            "run_id": "codex-run", "active": True, "between_turns": False,
        }
        page.add_init_script("""(() => {
          const realFetch = window.fetch;
          window.fetch = (url, opts) => String(url).includes('/api/chat/stream/codex-run')
            ? Promise.resolve(new Response(new ReadableStream({start() {}}),
                {headers: {'Content-Type': 'text/event-stream'}}))
            : realFetch(url, opts);
        })();""")
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator(".question-fieldset legend")).to_have_text("Which account?")


@pytest.mark.parametrize("live", [True, False])
def test_codex_async_question_can_be_answered_during_or_after_a_turn(ui, live):
    page, state = ui
    _codex_question_session(page, state, live=live)
    assert state["posts"] == []  # preselection never submits itself
    playwright.expect(page.get_by_role("radio", name="Alex", exact=True)).to_be_checked()
    page.get_by_role("radio", name="Office", exact=True).check()
    page.get_by_role("button", name="Submit answers", exact=True).click()
    playwright.expect(page.locator(".permission-resolved")).to_contain_text("Which account?: Office")
    assert len(state["posts"]) == 1
    path, payload = state["posts"][0]
    assert path == ("/api/chat/send/codex-run" if live else "/api/chat")
    assert payload["provider"] == "codex"
    assert "Which account?\nOffice" in payload["message"].replace("\r\n", "\n")
    if not live:
        assert payload["session_id"] == "saved"


def test_codex_async_question_accepts_free_text_and_retries_a_failed_send(ui):
    page, state = ui
    _codex_question_session(page, state)
    # The answer box shows once "Other" is picked (see test_question_other_box).
    page.get_by_role("radio", name="Other:", exact=True).check()
    page.get_by_role("textbox", name="Other answer for: Which account?").fill("The account labelled Alex")
    page.route("**/api/chat", lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}))
    page.get_by_role("button", name="Submit answers", exact=True).click()
    playwright.expect(page.get_by_role("button", name="Submit answers", exact=True)).to_be_enabled()
    playwright.expect(page.get_by_role("textbox", name="Other answer for: Which account?")).to_have_value("The account labelled Alex")
    page.unroute("**/api/chat")
    page.get_by_role("button", name="Submit answers", exact=True).click()
    playwright.expect(page.locator(".permission-resolved")).to_contain_text("The account labelled Alex")
    assert "The account labelled Alex" in state["posts"][0][1]["message"]


def test_codex_async_question_skip_needs_no_pending_rpc_and_old_questions_are_readonly(ui):
    page, state = ui
    _codex_question_session(page, state)
    page.get_by_role("button", name="Skip", exact=True).click()
    playwright.expect(page.locator(".permission-resolved")).to_have_text("Question skipped")
    assert state["posts"] == []
    state["session"]["messages"][0]["closed"] = True
    page.reload()
    playwright.expect(page.get_by_role("radio", name="Alex", exact=True)).to_be_disabled()
    playwright.expect(page.get_by_role("button", name="Submit answers", exact=True)).to_have_count(0)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_composer_can_steer_without_stopping_or_waiting_for_the_turn(ui, provider):
    page, state = ui
    state["providers"]["providers"].append({
        "key": "codex", "label": "Codex", "available": True,
        "models": [{"key": "gpt-test", "label": "GPT", "efforts": []}],
        "capabilities": CLOUD_CAPS,
    })
    state["send_ok"] = True
    state["session"] = {"provider": provider, "messages": [], "live_run": {
        "run_id": "working-run", "active": True, "between_turns": False,
    }}
    page.add_init_script("""(() => {
      const original = window.fetch;
      window.fetch = (url, options) => String(url).includes('/api/chat/stream/working-run')
        ? Promise.resolve(new Response(new ReadableStream({start() {}}),
            {headers: {'Content-Type': 'text/event-stream'}}))
        : original(url, options);
    })();""")
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.get_by_role("button", name="Send now", exact=True)).to_be_visible()
    page.locator("#prompt").fill("Keep going, but check the timeout too.")
    page.locator("#prompt").press("Enter")
    page.wait_for_function("document.querySelector('#prompt').value === ''")
    assert len(state["posts"]) == 1
    path, fields = state["posts"][0]
    assert path == "/api/chat/send/working-run"
    assert fields["steer"] == "true"
    assert fields["message"] == "Keep going, but check the timeout too."
    assert all("/stop/" not in path for path, _ in state["posts"])
    page.locator("#prompt").fill("Do this after the current work.")
    page.get_by_role("button", name="Queue for later", exact=True).click()
    playwright.expect(page.locator("#queue-area")).to_contain_text("Do this after")
    assert len(state["posts"]) == 1


def test_codex_question_from_live_stream_stays_answerable_after_result(ui):
    page, state = ui
    _codex_question_session(page, state)
    question = dict(state["session"]["messages"][0])
    events = [
        {"type": "system", "subtype": "init", "session_id": "saved", "provider": "codex"},
        question, {"type": "result"},
    ]
    state["session"]["messages"] = []
    state["chat_sse"] = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    page.reload()
    page.locator("#prompt").fill("Help me sign in")
    page.locator("#send").click()
    playwright.expect(page.get_by_role("radio", name="Alex", exact=True)).to_be_visible()
    state["chat_sse"] = 'data: {"type":"result"}\n\n'
    page.get_by_role("radio", name="Office", exact=True).check()
    page.get_by_role("button", name="Submit answers", exact=True).click()
    playwright.expect(page.locator(".permission-resolved")).to_contain_text("Which account?: Office")
    assert len(state["posts"]) == 2
    assert state["posts"][1][0] == "/api/chat"
    assert state["posts"][1][1]["session_id"] == "saved"


@pytest.mark.parametrize("kind,word", [("add", "Added"), ("delete", "Removed")])
def test_patch_whole_file_content_preserves_literal_prefixes(ui, kind, word):
    page, state = ui
    state["session"] = {"provider": "codex", "messages": [
        {"role": "tool_use", "name": "ApplyPatch", "input": {"changes": [
            {"path": "notes.txt", "kind": kind, "diff": "plain\n-negative\n+positive\n"},
        ]}},
    ]}
    page.goto("http://local-ui.test/?session=saved")
    body = page.locator(".diff-body")
    playwright.expect(body).to_contain_text(f"{word} line: ")
    assert body.text_content().count(f"{word} line: ") == 3
    assert "-negative" in body.inner_text()
    assert "+positive" in body.inner_text()
    assert ("Removed line:" if kind == "add" else "Added line:") not in body.inner_text()


def test_patch_approval_keeps_newlines(ui):
    page, state = ui
    event = {"type": "permission_request", "id": "patch-lines", "tool": "ApplyPatch",
             "input": {"changes": [{"path": "a.py", "kind": "update", "diff": "@@ -1 +1 @@\n-old\n+new"}]}}
    state["chat_sse"] = f"data: {json.dumps(event)}\n\n"
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Fix it")
    page.locator("#send").click()
    pre = page.locator(".permission-input")
    playwright.expect(pre).to_contain_text("new")
    assert "\n" in pre.text_content()


def test_partial_question_answers_explicitly_include_unanswered_questions(ui):
    page, state = ui
    event = {"type": "question_request", "id": "three-questions", "questions": [
        {"question": f"Question {number}", "multiSelect": number != 2,
         "options": [{"label": "Yes"}, {"label": "No"}]} for number in range(1, 4)
    ]}
    state["chat_sse"] = f"data: {json.dumps(event)}\n\n"
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Ask me")
    page.locator("#send").click()
    page.get_by_role("group", name="Question 1", exact=True).get_by_label("Yes", exact=True).check()
    page.get_by_role("group", name="Question 3", exact=True).get_by_label("No", exact=True).check()
    with page.expect_response("**/api/permission/three-questions"):
        page.get_by_role("button", name="Submit answers", exact=True).click()
    sent = json.loads(state["posts"][-1][1]["payload"])
    assert sent["answers"] == {"Question 1": ["Yes"], "Question 2": "", "Question 3": ["No"]}
    playwright.expect(page.locator(".permission-resolved")).to_contain_text("Question 2: Not answered")


def test_an_apply_patch_approval_without_diffs_names_its_files(ui):
    """A fileChange approval can arrive without the per-file diffs (the item
    was never seen, so the input is just the file list). The card must say
    which files, not render empty."""
    page, state = ui
    state["chat_sse"] = "".join(f"data: {json.dumps(e)}\n\n" for e in [
        {"type": "system", "subtype": "init", "session_id": "saved"},
        {"type": "permission_request", "id": "patch-1", "tool": "ApplyPatch",
         "input": {"files": ["a.py", "b.py"]}, "allow_session_supported": True},
    ])
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Fix both files")
    page.locator("#send").click()
    playwright.expect(page.locator(".permission-input-path")).to_have_text("a.py, b.py")
    playwright.expect(page.locator("article.msg.permission")).to_contain_text("a.py")


def _account_page_with_link_request(page, state, flow):
    """Serve /account for one slot whose link request answers with ``flow``
    on every status poll; a pasted code lands in ``state["code"]``."""
    template = Environment(loader=FileSystemLoader(ROOT / "templates")).get_template("account.html")
    html = template.render(
        asset_version=lambda _: "test", user={"sub": "test"},
        account={"shared_label": "Shared", "credentials": [{
            "id": 2, "label": "Alex", "configured": False,
            "auto_email": "test@example.com", "auto_signin_available": True,
        }]}, codex_account={"credentials": []},
    )

    def route(request_route):
        request = request_route.request
        path = urlparse(request.url).path
        if path == "/account":
            state["page_loads"] = state.get("page_loads", 0) + 1
            request_route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/"):
            asset = ROOT / path.lstrip("/")
            request_route.fulfill(path=asset) if asset.is_file() else request_route.fulfill(status=404)
        elif path.endswith("/oauth/auto_signin"):
            request_route.fulfill(json={**flow, "stage": "launching browser", "error": None,
                                        "magic_link": None, "awaiting_verification": False})
        elif path.endswith("/oauth/verification_code"):
            state["verification"] = request.post_data_json["code"]
            flow.update(stage="signing in with your code", awaiting_verification=False, error=None)
            request_route.fulfill(json=flow)
        elif path.endswith("/status"):
            state["polls"] = state.get("polls", 0) + 1
            if state.get("on_poll"):
                state["on_poll"](state["polls"])
            request_route.fulfill(json={"flow": flow, "credential": {"configured": False}})
        elif path.endswith("/oauth/code"):
            state["code"] = request.post_data_json["code"]
            request_route.fulfill(json={"flow": {"status": "done"}, "configured": True})
        else:
            request_route.fulfill(json={})

    page.route("**/*", route)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto("http://account-ui.test/account")
    page.get_by_role("button", name="Get sign-in link", exact=True).click()


def test_automatic_signin_failure_exposes_the_existing_link_and_code_form(browser):
    context = browser.new_context()
    page = context.new_page()
    state = {"code": None}
    flow = {"status": "awaiting_code", "url": "https://claude.ai/oauth?state=test",
            "stage": None, "error": "Browser security verification did not finish automatically.",
            "magic_link": None}
    try:
        _account_page_with_link_request(page, state, flow)
        playwright.expect(page.locator("#oauth-error")).to_contain_text("did not finish automatically")
        playwright.expect(page.get_by_role("link", name="Open the Claude sign-in page")).to_have_attribute("href", flow["url"])
        playwright.expect(page.locator("#oauth-magic-link-block")).to_be_hidden()
        playwright.expect(page.locator("#oauth-code")).to_be_visible()
        page.locator("#oauth-code").fill("test-code#test-state")
        page.get_by_role("button", name="Finish sign-in", exact=True).click()
        page.wait_for_load_state()
        assert state["code"] == "test-code#test-state"
    finally:
        context.close()


def test_the_link_arrives_with_a_code_form_and_the_browser_finishes_after_the_code(browser):
    context = browser.new_context()
    page = context.new_page()
    flow = {"status": "awaiting_code", "url": "https://claude.ai/oauth?state=test",
            "stage": "waiting for the sign-in email", "error": None, "magic_link": None,
            "awaiting_verification": False}
    state = {"code": None, "configured": False}

    def on_poll(n):
        # Poll 1: still reading mail. Poll 2: link in hand, browser parked
        # waiting for the person's code. After the code: stages, then done.
        if n == 2:
            flow.update(stage="waiting for your verification code", awaiting_verification=True,
                        magic_link="https://claude.ai/magic-link#token")
        if state.get("verification") and n >= state["verification_poll"] + 2:
            flow.update(status="done", stage=None)

    state["on_poll"] = on_poll
    try:
        _account_page_with_link_request(page, state, flow)
        playwright.expect(page.locator("#oauth-status")).to_contain_text("waiting for the sign-in email")
        playwright.expect(page.locator("#oauth-magic-link-block")).to_be_hidden()
        link = page.get_by_role("link", name="Open your sign-in link")
        playwright.expect(link).to_have_attribute("href", "https://claude.ai/magic-link#token", timeout=10000)
        playwright.expect(page.locator("#oauth-status")).to_contain_text("short verification code")
        # A screen-reader user lands on the link when it arrives; the short
        # code goes in the form under it, and the long-code form stays out
        # of the way while the server's browser is doing the work.
        assert page.evaluate("document.activeElement.id") == "oauth-magic-link"
        playwright.expect(page.locator("#oauth-code")).to_be_hidden()
        field = page.get_by_role("textbox", name="Verification code from claude.ai")
        field.fill("482913")
        state["verification_poll"] = state["polls"]
        page.get_by_role("button", name="Continue", exact=True).click()
        playwright.expect(page.locator("#oauth-verification-form")).to_be_hidden()
        assert state["verification"] == "482913"
        playwright.expect(page.locator("#oauth-status")).to_contain_text("signing in with your code", timeout=10000)
        # "done" reloads the page so the slot renders as signed in.
        for _ in range(50):
            if state["page_loads"] >= 2:
                break
            page.wait_for_timeout(200)
        assert state["page_loads"] >= 2
        assert state["code"] is None  # the long code never went through the person
    finally:
        context.close()


def test_a_refused_verification_code_reopens_the_form_with_the_reason(browser):
    context = browser.new_context()
    page = context.new_page()
    flow = {"status": "awaiting_code", "url": "https://claude.ai/oauth?state=test",
            "stage": "waiting for your verification code", "error": None,
            "magic_link": "https://claude.ai/magic-link#token", "awaiting_verification": True}
    state = {"code": None}

    def on_poll(n):
        if state.get("verification"):
            flow.update(stage="waiting for your verification code", awaiting_verification=True,
                        error="claude.ai did not accept that code. Check it and try again.")

    state["on_poll"] = on_poll
    try:
        _account_page_with_link_request(page, state, flow)
        field = page.get_by_role("textbox", name="Verification code from claude.ai")
        field.fill("000000")
        page.get_by_role("button", name="Continue", exact=True).click()
        playwright.expect(page.locator("#oauth-error")).to_contain_text("did not accept that code", timeout=10000)
        playwright.expect(field).to_be_visible()
        playwright.expect(field).to_be_enabled()
        playwright.expect(page.get_by_role("button", name="Continue", exact=True)).to_be_enabled()
    finally:
        context.close()


def _account_page_ready_to_sign_in(page, state):
    """Serve /account for one unconfigured slot and open its sign-in section.
    Any hit to oauth/start is recorded in ``state["oauth_starts"]``."""
    template = Environment(loader=FileSystemLoader(ROOT / "templates")).get_template("account.html")
    html = template.render(
        asset_version=lambda _: "test", user={"sub": "test"},
        account={"shared_label": "Shared", "credentials": [{
            "id": 2, "label": "Alex", "configured": False,
        }]}, codex_account={"credentials": []},
    )
    state.setdefault("oauth_starts", [])

    def route(request_route):
        request = request_route.request
        path = urlparse(request.url).path
        if path == "/account":
            request_route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/"):
            asset = ROOT / path.lstrip("/")
            request_route.fulfill(path=asset) if asset.is_file() else request_route.fulfill(status=404)
        elif path.endswith("/oauth/start"):
            state["oauth_starts"].append(request.post_data_json)
            request_route.fulfill(json={"status": "starting"})
        else:
            request_route.fulfill(json={})

    page.route("**/*", route)
    page.goto("http://account-ui.test/account")
    page.get_by_role("button", name="Sign in", exact=True).click()


def test_api_key_radio_reveals_the_key_box_in_place_without_stealing_focus(browser):
    context = browser.new_context()
    page = context.new_page()
    state = {}
    try:
        _account_page_ready_to_sign_in(page, state)
        block = page.locator("#apikey-block")
        start = page.locator("#oauth-start")
        # Default: subscription selected, key box hidden, Start sign-in shown.
        playwright.expect(block).to_be_hidden()
        playwright.expect(start).to_be_visible()

        # Choosing the API-key radio reveals the box in place and drops the
        # now-meaningless Start sign-in button. Focus must NOT jump into the
        # input — the owner navigates by screen reader and asked for reveal
        # only, so the box stays off the focus path until they tab to it.
        page.get_by_role("radio", name="Paste an API key I already have").check()
        playwright.expect(block).to_be_visible()
        playwright.expect(start).to_be_hidden()
        playwright.expect(page.locator("#apikey-input")).to_be_visible()
        assert page.evaluate("document.activeElement.id") != "apikey-input"

        # Submitting the OAuth form while the key radio is selected must not
        # start an OAuth flow (the server only accepts claudeai/console/token).
        page.evaluate("document.getElementById('oauth-form').requestSubmit()")
        page.wait_for_timeout(100)
        assert state["oauth_starts"] == []

        # Back to an OAuth variant hides the box and restores Start sign-in.
        page.get_by_role("radio", name="Claude subscription (claude.ai)").check()
        playwright.expect(block).to_be_hidden()
        playwright.expect(start).to_be_visible()

        # Leave the section in API-key mode, then close and reopen: opening it
        # must reset to the default (subscription checked, box hidden, Start
        # shown), not reappear still showing the key box.
        page.get_by_role("radio", name="Paste an API key I already have").check()
        playwright.expect(block).to_be_visible()
        page.get_by_role("button", name="Close", exact=True).click()
        page.get_by_role("button", name="Sign in", exact=True).click()
        playwright.expect(block).to_be_hidden()
        playwright.expect(start).to_be_visible()
        playwright.expect(
            page.get_by_role("radio", name="Claude subscription (claude.ai)")
        ).to_be_checked()
    finally:
        context.close()


def test_local_boot_and_keyboard_effort_follow_model_capabilities(ui):
    page, state = ui
    state["initial_local"] = True
    page.add_init_script("localStorage.setItem('claude-web.provider', 'local')")
    page.goto("http://local-ui.test/")
    assert_local_controls(page)
    slider = page.get_by_role("slider", name="Effort:")
    playwright.expect(slider).to_have_attribute("max", "1")
    playwright.expect(slider).to_have_attribute("aria-valuetext", "Thinking on")
    slider.focus()
    slider.press("ArrowLeft")
    playwright.expect(slider).to_have_attribute("aria-valuetext", "Thinking off")
    page.locator("#model-select").select_option("gpt-oss:20b")
    playwright.expect(slider).to_have_attribute("max", "2")
    playwright.expect(slider).to_have_attribute("aria-valuetext", "medium")
    slider.focus()
    slider.press("End")
    playwright.expect(slider).to_have_attribute("aria-valuetext", "high")
    assert page.evaluate("localStorage.getItem('claude-web.effort.local')") == "high"
    page.locator("#model-select").select_option("coder:30b")
    playwright.expect(slider).to_be_disabled()
    playwright.expect(slider).to_have_attribute("aria-valuetext", "Not adjustable")
    page.locator("#provider-select").select_option("claude")
    playwright.expect(page.locator("#local-effort-control")).to_be_hidden()
    playwright.expect(page.locator("#show-usage")).to_be_visible()
    playwright.expect(page.locator("#account-select")).to_be_visible()
    assert state["posts"] == []


@pytest.mark.parametrize("availability", ["offline", "unconfigured", "http_error", "network"])
def test_saved_local_unavailable_never_falls_back_to_cloud(ui, availability):
    page, state = ui
    if availability == "offline":
        state["providers"]["providers"][1].update(available=False, models=[])
    elif availability == "unconfigured":
        state["providers"]["providers"] = state["providers"]["providers"][:1]
    else:
        state["providers_error"] = availability
    page.add_init_script("localStorage.setItem('claude-web.provider', 'local')")
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#provider-select")).to_have_value("local")
    playwright.expect(page.locator("#provider-select")).to_be_visible()
    playwright.expect(page.locator("#provider-status")).to_contain_text("Local is unavailable")
    playwright.expect(page.locator("#send")).to_be_disabled()
    assert_local_controls(page)
    page.locator("#prompt").fill("Keep this message local")
    page.locator("#prompt").press("Enter")
    playwright.expect(page.locator("#prompt")).to_have_value("Keep this message local")
    assert state["posts"] == []
    assert page.evaluate("localStorage.getItem('claude-web.provider')") == "local"
    page.locator("#new-chat").click()
    playwright.expect(page.locator("#send")).to_be_disabled()
    page.locator("#provider-select").select_option("claude")
    playwright.expect(page.locator("#provider-status")).to_be_hidden()
    playwright.expect(page.locator("#send")).to_be_enabled()
    playwright.expect(page.locator("#model-select")).to_have_value("claude-test")
    page.locator("#prompt").fill("Use Claude explicitly")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    assert state["posts"][0][1]["provider"] == "claude"


def test_an_unavailable_provider_shows_the_servers_reason(ui):
    """The reason names the fix (start Ollama, link a key). Replacing it with
    "Reload to retry" hides the one thing the user needs to do."""
    page, state = ui
    state["providers"]["providers"][1].update(
        available=False, models=[],
        reason="No local model is running. Start Ollama, then reload.",
    )
    page.add_init_script("localStorage.setItem('claude-web.provider', 'local')")
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#provider-status")).to_contain_text(
        "No local model is running. Start Ollama, then reload."
    )
    playwright.expect(page.locator("#provider-status")).not_to_contain_text(
        "Reload to retry"
    )


@pytest.mark.parametrize("switch_to_cloud", [False, True])
@pytest.mark.parametrize("discovery_fails", [False, True])
def test_pending_discovery_blocks_keyboard_submit_and_preserves_choice(ui, switch_to_cloud, discovery_fails):
    page, state = ui
    state["providers_pending"] = True
    page.add_init_script("localStorage.setItem('claude-web.provider', 'local')")
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#provider-select")).to_have_value("local")
    playwright.expect(page.locator("#send")).to_be_disabled()
    playwright.expect(page.locator("#provider-status")).to_contain_text("Checking")
    page.locator("#prompt").fill("Wait for my selected provider")
    page.locator("#prompt").press("Enter")
    playwright.expect(page.locator("#prompt")).to_have_value("Wait for my selected provider")
    assert state["posts"] == []
    if switch_to_cloud:
        page.locator("#provider-select").select_option("claude")
    assert state["pending_routes"]
    for route in state["pending_routes"]:
        route.fulfill(status=503 if discovery_fails else 200, json=state["providers"])
    expected_provider = "claude" if switch_to_cloud else "local"
    playwright.expect(page.locator("#provider-select")).to_have_value(expected_provider)
    if discovery_fails and not switch_to_cloud:
        playwright.expect(page.locator("#send")).to_be_disabled()
        playwright.expect(page.locator("#provider-status")).to_contain_text("Local is unavailable")
        assert state["posts"] == []
    else:
        playwright.expect(page.locator("#send")).to_be_enabled()
        with page.expect_response("**/api/chat"):
            page.locator("#prompt").press("Enter")
        assert state["posts"][0][1]["provider"] == expected_provider
        if not switch_to_cloud:
            assert "account_slot" not in state["posts"][0][1]


@pytest.mark.parametrize("pending", ["providers", "session"])
def test_session_submit_waits_for_provider_and_saved_settings(ui, pending):
    page, state = ui
    session_routes = []
    if pending == "providers":
        state["providers_pending"] = True
    else:
        page.route("**/api/sessions/saved", lambda route: session_routes.append(route))
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#send")).to_be_disabled()
    page.locator("#prompt").fill("Continue the saved local conversation")
    page.locator("#prompt").press("Enter")
    playwright.expect(page.locator("#prompt")).to_have_value("Continue the saved local conversation")
    assert state["posts"] == []
    routes = state["pending_routes"] if pending == "providers" else session_routes
    assert routes
    for route in routes:
        route.fulfill(json=state["providers"] if pending == "providers" else state["session"])
    playwright.expect(page.locator("#send")).to_be_enabled()
    playwright.expect(page.locator("#provider-select")).to_have_value("local")
    playwright.expect(page.locator("#model-select")).to_have_value("gpt-oss:20b")
    playwright.expect(page.locator("#local-effort-range")).to_have_attribute("aria-valuetext", "high")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    fields = state["posts"][0][1]
    assert (fields["provider"], fields["model"], fields["effort"]) == ("local", "gpt-oss:20b", "high")
    assert fields["session_id"] == "saved"
    assert "account_slot" not in fields


@pytest.mark.parametrize("pending", ["session", "providers", "codex_account", "session_error"])
def test_new_local_chat_survives_abandoned_cloud_session_load(ui, pending):
    page, state = ui
    state["session"].update(provider="claude", model="claude-test")
    routes = []
    if pending == "providers":
        state["providers_pending"] = True
        routes = state["pending_routes"]
    elif pending == "codex_account":
        state["session"].update(provider="codex", account_slot="cred:1")
        state["providers"]["providers"].append({
            "key": "codex", "label": "Codex", "available": True,
            "models": [{"key": "codex-test"}], "capabilities": CLOUD_CAPS,
        })
        page.route("**/api/providers?codex_account_slot=*", lambda route: routes.append(route))
    else:
        page.route("**/api/sessions/saved", lambda route: routes.append(route))
    page.add_init_script("localStorage.setItem('claude-web.provider', 'local')")
    pending_url = {
        "providers": "**/api/providers",
        "codex_account": "**/api/providers?codex_account_slot=*",
    }.get(pending, "**/api/sessions/saved")
    with page.expect_request(pending_url):
        page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#send")).to_be_disabled()
    assert routes
    page.locator("#new-chat").click()
    page.locator("#provider-select").select_option("local")
    payload = state["providers"] if pending in ("providers", "codex_account") else state["session"]
    for route in routes:
        route.fulfill(status=503 if pending == "session_error" else 200, json=payload)
    # All mocked boot requests are now complete, including the abandoned load.
    page.wait_for_load_state("networkidle")
    playwright.expect(page.locator("#provider-select")).to_have_value("local")
    playwright.expect(page.locator("#transcript")).to_be_empty()
    playwright.expect(page.locator("#status")).not_to_contain_text("Could not load session")
    playwright.expect(page.locator("#send")).to_be_enabled()
    page.locator("#prompt").fill("Start a new Local conversation")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    fields = state["posts"][0][1]
    assert fields["provider"] == "local"
    assert not fields.get("session_id")
    assert "account_slot" not in fields


@pytest.mark.parametrize("source,target", [("local", "claude"), ("claude", "local")])
def test_session_restoration_and_provider_switch_start_fresh(ui, source, target):
    page, state = ui
    state["session"]["provider"] = source
    page.add_init_script("localStorage.setItem('claude-web.effort.local', 'low')")
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#provider-select")).to_have_value(source)
    playwright.expect(page.locator("#transcript")).to_contain_text("Saved conversation")
    if source == "local":
        playwright.expect(page.locator("#model-select")).to_have_value("gpt-oss:20b")
        playwright.expect(page.locator("#local-effort-range")).to_have_attribute("aria-valuetext", "high")
    page.locator("#provider-select").select_option(target)
    playwright.expect(page).to_have_url("http://local-ui.test/")
    playwright.expect(page.locator("#transcript")).to_be_empty()


@pytest.mark.parametrize("availability", ["offline", "providers_error", "model_removed"])
def test_unavailable_local_session_keeps_model_effort_and_local_controls(ui, availability):
    page, state = ui
    state["providers_error"] = availability == "providers_error"
    if availability == "model_removed":
        state["providers"]["providers"][1]["models"] = [LOCAL_MODELS[0]]
    else:
        state["providers"]["providers"][1].update(available=False, models=[])
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#provider-select")).to_have_value("local")
    playwright.expect(page.locator("#model-select")).to_have_value("gpt-oss:20b")
    playwright.expect(page.locator("#effort-select")).to_have_value("high")
    playwright.expect(page.locator("#local-effort-range")).to_be_disabled()
    playwright.expect(page.locator("#local-effort-help")).to_contain_text("unavailable")
    assert_local_controls(page)
    page.locator("#provider-select").select_option("claude")
    playwright.expect(page).to_have_url("http://local-ui.test/")


@pytest.mark.parametrize("conflict", ["model_changed", "effort_changed"])
@pytest.mark.parametrize("change_settings_during_send", [False, True])
def test_local_settings_reach_live_send_and_fresh_run_after_conflict(ui, conflict, change_settings_during_send):
    page, state = ui
    state["conflict"] = conflict
    state["change_settings_during_send"] = change_settings_during_send
    state["session"]["live_run"] = {"run_id": "local-run", "active": True, "between_turns": True}
    page.add_init_script("""
        const nativeFetch = window.fetch;
        window.fetch = (url, options) => {
          if (String(url).includes('/api/chat/stream/local-run')) {
            return Promise.resolve(new Response(new ReadableStream({
              start(controller) {
                options.signal.addEventListener('abort', () => controller.error(
                  new DOMException('Aborted', 'AbortError')));
              }
            }), {headers: {'Content-Type': 'text/event-stream'}}));
          }
          return nativeFetch(url, options);
        };
    """)
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#model-select")).to_have_value("gpt-oss:20b")
    page.wait_for_function("sessionStorage.getItem('claude-web.active-run') === 'local-run'")
    if conflict == "model_changed":
        page.locator("#model-select").select_option("qwen3:30b")
        expected_model, expected_effort = "qwen3:30b", "on"
    else:
        page.locator("#local-effort-range").focus()
        page.locator("#local-effort-range").press("Home")
        expected_model, expected_effort = "gpt-oss:20b", "low"
    assert state["posts"] == []
    page.locator("#prompt").fill("Continue the work")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    assert [path for path, _ in state["posts"]] == ["/api/chat/send/local-run", "/api/chat"]
    for _, fields in state["posts"]:
        assert fields["provider"] == "local"
        assert fields["model"] == expected_model
        assert fields["effort"] == expected_effort
        assert fields["message"] == "Continue the work"
        assert "account_slot" not in fields
    assert state["posts"][1][1]["session_id"] == "saved"


@pytest.mark.parametrize("opener, heading", [
    ("header-menu-toggle", "menu-sheet-title"),
    ("toggle-sessions", "sessions-sheet-title"),
])
def test_phone_sheets_open_on_their_heading(ui, opener, heading):
    """showModal() focuses a sheet's first control, and iOS answers focus on a
    select or a search box by opening the picker or the keyboard over the sheet
    before anything was chosen. Nothing in the sheet but its heading may take
    focus on the way in."""
    page, _state = ui
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("http://local-ui.test/")
    page.evaluate("""() => {
        window.sheetFocus = [];
        document.addEventListener('focusin', (e) => {
            if (e.target.closest('dialog')) window.sheetFocus.push(e.target.id || e.target.tagName);
        }, true);
    }""")
    page.locator(f"#{opener}").click()
    playwright.expect(page.locator(f"#{heading}")).to_be_focused()
    assert page.evaluate("window.sheetFocus") == [heading]


def test_model_notice_is_shown_spoken_and_splits_the_reply(ui):
    # A safeguard refusal: the CLI retries on a fallback model and says so. The
    # notice must be in the transcript, spoken, and sit between the refused
    # attempt and the fallback model's reply rather than after both.
    page, state = ui
    summary = "Fable 5.1's safeguards flagged a message. This chat is now on Opus 4.8."
    full = ("Fable 5.1's safeguards flagged this message. Our intentionally broad "
            "safeguards can sometimes flag legitimate coding and cybersecurity "
            "tasks. Switched to Opus 4.8.\n\nDetails: `[cyber]`")
    events = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "First attempt"}]}},
        {"type": "model_notice", "subtype": "model_refusal_fallback", "title": "Model switched",
         "summary": summary, "message": full, "original_model": "claude-fable-5-1",
         "fallback_model": "claude-opus-4-8", "scope": "session"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fallback answer"}]}},
        {"type": "result"},
    ]
    state["chat_sse"] = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    page.add_init_script("""
        window.__announced = [];
        document.addEventListener('DOMContentLoaded', () => {
            const el = document.getElementById('status-announcer');
            new MutationObserver(() => {
                if (el.textContent) window.__announced.push(el.textContent);
            }).observe(el, {childList: true, characterData: true, subtree: true});
        });
    """)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Audit this binary")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()

    notice = page.locator("#transcript article.msg.info", has_text="Switched to Opus 4.8")
    playwright.expect(notice).to_have_count(1)
    playwright.expect(notice.get_by_role("heading")).to_have_text("Model switched")
    playwright.expect(page.locator("#transcript")).to_contain_text("Fallback answer")
    texts = page.locator("#transcript article").all_text_contents()
    first = next(i for i, t in enumerate(texts) if "First attempt" in t)
    note = next(i for i, t in enumerate(texts) if "Switched to Opus 4.8" in t)
    reply = next(i for i, t in enumerate(texts) if "Fallback answer" in t)
    assert first < note < reply
    assert "Fallback answer" not in texts[first]
    page.wait_for_function(
        "summary => window.__announced.includes(summary)", arg=summary, timeout=15000,
    )


def test_reopened_chat_shows_past_model_notices(ui):
    page, state = ui
    state["session"] = {"provider": "claude", "model": "claude-test", "messages": [
        {"role": "user", "text": "Audit this binary"},
        {"role": "notice", "title": "Model switched",
         "text": "Fable 5.1's safeguards flagged this message. Switched to Opus 4.8."},
        {"role": "assistant", "text": "Here is the audit."},
    ]}
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/?session=saved")

    notice = page.locator("#transcript article.msg.info", has_text="Switched to Opus 4.8")
    playwright.expect(notice).to_have_count(1)
    playwright.expect(notice.get_by_role("heading")).to_have_text("Model switched")
    texts = page.locator("#transcript article").all_text_contents()
    assert [i for i, t in enumerate(texts) if "Audit this binary" in t][0] \
        < [i for i, t in enumerate(texts) if "Switched to Opus 4.8" in t][0] \
        < [i for i, t in enumerate(texts) if "Here is the audit." in t][0]


def _use_real_claude_models(state):
    import app as app_module

    models = app_module._models_payload()
    state["claude_models"] = models
    state["providers"]["providers"][0]["models"] = models
    return models


@pytest.mark.parametrize("saved, expected, advisor", [
    # An explicit id the opus alias row now covers.
    ("claude-opus-5-5", "opus", None),
    # A retired advisor combo: its executor, then the alias, advisor on.
    ("opus55-fable51-advisor", "opus", "1"),
    ("claude-opus-4-7-1m", "claude-opus-4-7", None),
    # The CLI resolves Haiku to a dated id; the saved bare id still matches.
    ("claude-haiku-4-5", "haiku", None),
    ("claude-sonnet-4-6", "claude-sonnet-4-6", None),
])
def test_saved_claude_pick_follows_the_cli_list(ui, saved, expected, advisor):
    page, state = ui
    _use_real_claude_models(state)
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        f"localStorage.setItem('claude-web.model', {json.dumps(saved)});"
    )
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#model-select")).to_have_value(expected)
    assert page.evaluate("localStorage.getItem('claude-web.model')") == expected
    if advisor:
        assert page.evaluate("localStorage.getItem('claude-web.advisor')") == advisor


@pytest.mark.parametrize("saved, running", [("", True), ("1", False)])
def test_a_reopened_running_chat_shows_its_own_advisor(ui, saved, running):
    """The box shows what the chat's CLI really has, not the saved choice.

    Reopened from the list, a chat running with the advisor used to show the
    saved choice for new chats instead: unticked while the advisor ran.
    """
    page, state = ui
    model = {"key": "claude-test", "label": "Claude", "efforts": ["low", "high"],
             "advisor_ok": True}
    state["claude_models"] = [model]
    state["providers"]["providers"][0].update(
        models=[model], capabilities={**CLOUD_CAPS, "advisor": True},
    )
    state["session"] = {
        "provider": "claude", "model": "claude-test",
        "messages": [{"role": "user", "text": "Fix the build"}],
        "live_run": {"run_id": "run-1", "active": True, "between_turns": True,
                     "next_idx": 3, "advisor": running},
    }
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        f"localStorage.setItem('claude-web.advisor', {json.dumps(saved)});"
    )
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#advisor-toggle-label")).to_be_visible()
    box = page.locator("#advisor-toggle")
    if running:
        playwright.expect(box).to_be_checked()
    else:
        playwright.expect(box).not_to_be_checked()
    # Showing the chat's state must not rewrite the choice for new chats.
    assert page.evaluate("localStorage.getItem('claude-web.advisor')") == saved
    page.locator("#new-chat").click()
    if saved == "1":
        playwright.expect(box).to_be_checked()
    else:
        playwright.expect(box).not_to_be_checked()


def _advisor_accounts(state):
    """Claude with an advisor-capable model and a second account, Alex."""
    model = {"key": "claude-test", "label": "Claude", "efforts": ["low", "high"],
             "advisor_ok": True}
    state["claude_models"] = [model]
    state["providers"]["providers"][0].update(
        models=[model], capabilities={**CLOUD_CAPS, "advisor": True},
        accounts={"active": "shared", "shared_label": "Shared",
                  "credentials": [{"id": 1, "label": "Alex", "configured": True}]},
    )


_SPOKEN = """
  window.__spoken = [];
  document.addEventListener('DOMContentLoaded', () => {
    const el = document.getElementById('status-announcer');
    new MutationObserver(() => window.__spoken.push(el.textContent.trim()))
      .observe(el, {childList: true, characterData: true, subtree: true});
  });
"""


def test_switching_accounts_brings_back_an_advisor_the_last_account_refused(ui):
    """Matt, 2026-12-02: account switches should be seamless. An account
    without Fable turns the advisor off for the chat; switching to one that
    has Fable must bring it back, not leave the chat without it."""
    page, state = ui
    _advisor_accounts(state)
    state["chat_sse"] = "".join(f"data: {json.dumps(event)}\n\n" for event in [
        {"type": "run_started", "run_id": "run-2", "_idx": 0},
        {"type": "advisor_disabled", "_idx": 1, "advisor": "fable",
         "message": "Advisor fable is switched off for this chat."},
        {"type": "result", "_idx": 2, "subtype": "success", "result": "Done."},
    ])
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.advisor', '1');" + _SPOKEN
    )
    page.goto("http://local-ui.test/")
    box = page.locator("#advisor-toggle")
    playwright.expect(box).to_be_checked()
    page.locator("#prompt").fill("Go")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    playwright.expect(box).not_to_be_checked()
    assert page.evaluate("localStorage.getItem('claude-web.advisor')") == "1"

    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")
    playwright.expect(box).to_be_checked()
    page.wait_for_function(
        "window.__spoken.some(t => t.includes('Account switched') && t.endsWith('Advisor on.'))")

    # The next message reaches the server as a fresh start on Alex, and it
    # asks for the advisor again.
    state["conflict"] = "account_changed"
    page.locator("#prompt").fill("Carry on")
    with page.expect_response(lambda r: r.url.endswith("/api/chat") and r.request.method == "POST"):
        page.locator("#send").click()
    fresh = [fields for path, fields in state["posts"] if path == "/api/chat"][-1]
    assert fresh.get("message") == "Carry on"
    assert fresh.get("advisor") == "1"
    assert fresh.get("account_slot") == "cred:1"


def test_switching_accounts_follows_a_saved_choice_of_no_advisor(ui):
    """The case Matt hit: the box is off, so a switch to an account with Fable
    must not turn the advisor on. Here the chat had one from elsewhere."""
    page, state = ui
    _advisor_accounts(state)
    state["session"] = {
        "provider": "claude", "model": "claude-test",
        "messages": [{"role": "user", "text": "Fix the build"}],
        "live_run": {"run_id": "run-1", "active": True, "between_turns": True,
                     "next_idx": 3, "advisor": True},
    }
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.advisor', '');" + _SPOKEN
    )
    page.goto("http://local-ui.test/?session=saved")
    box = page.locator("#advisor-toggle")
    playwright.expect(box).to_be_checked()
    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")
    playwright.expect(box).not_to_be_checked()
    page.wait_for_function(
        "window.__spoken.some(t => t.includes('Account switched') && t.endsWith('Advisor off.'))")


def test_switching_accounts_says_nothing_about_an_unchanged_advisor(ui):
    page, state = ui
    _advisor_accounts(state)
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.advisor', '');" + _SPOKEN
    )
    page.goto("http://local-ui.test/")
    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")
    page.wait_for_function("window.__spoken.some(t => t.includes('Account switched'))")
    spoken = [t for t in page.evaluate("window.__spoken") if "Account switched" in t]
    assert spoken[-1].endswith("Takes effect on your next message.")
    playwright.expect(page.locator("#advisor-toggle")).not_to_be_checked()


# Keeps run-1's stream open; window.__emit(event) sends an event down it.
_OPEN_STREAM = """(() => {
  const original = window.fetch;
  window.fetch = (url, options) => String(url).includes('/api/chat/stream/run-1')
    ? Promise.resolve(new Response(new ReadableStream({start(stream) {
        window.__emit = (event) => stream.enqueue(
          new TextEncoder().encode('data: ' + JSON.stringify(event) + '\\n\\n'));
      }}), {headers: {'Content-Type': 'text/event-stream'}}))
    : original(url, options);
})();"""


def _idle_live_chat(state, advisor):
    state["session"] = {
        "provider": "claude", "model": "claude-test",
        "messages": [{"role": "user", "text": "Fix the build"}],
        "live_run": {"run_id": "run-1", "active": True, "between_turns": True,
                     "next_idx": 3, "advisor": advisor},
    }


def test_ticking_the_advisor_after_an_account_switch_waits_for_the_new_account(ui):
    """Ticked between a switch and the next message, the box used to reach the
    old account's CLI, whose refusal flipped it back off although the new
    account has Fable. The server now leaves it to the new account's spawn."""
    page, state = ui
    _advisor_accounts(state)
    _idle_live_chat(state, advisor=False)
    state["advisor_reply"] = {"ok": True, "advisor": True, "deferred": True}
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.advisor', '');" + _SPOKEN + _OPEN_STREAM
    )
    page.goto("http://local-ui.test/?session=saved")
    box = page.locator("#advisor-toggle")
    playwright.expect(box).not_to_be_checked()
    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")
    page.wait_for_function("window.__spoken.some(t => t.includes('Account switched'))")
    with page.expect_response("**/api/chat/advisor"):
        box.check()
    asked = [fields for path, fields in state["posts"] if path == "/api/chat/advisor"][-1]
    assert asked.get("advisor") == "1"
    assert asked.get("account_slot") == "cred:1"
    page.wait_for_function(
        "window.__spoken.includes('Advisor on. It will be attached when this chat continues.')")
    playwright.expect(box).to_be_checked()

    # The next message carries the box; the server turns it away to a fresh
    # start on Alex, which asks for the advisor.
    state["conflict"] = "account_changed"
    page.locator("#prompt").fill("Carry on")
    with page.expect_response(lambda r: r.url.endswith("/api/chat") and r.request.method == "POST"):
        page.locator("#send").click()
    follow_up = [fields for path, fields in state["posts"] if path == "/api/chat/send/run-1"][-1]
    assert follow_up.get("advisor") == "1"
    assert follow_up.get("account_slot") == "cred:1"
    fresh = [fields for path, fields in state["posts"] if path == "/api/chat"][-1]
    assert fresh.get("advisor") == "1"
    assert fresh.get("account_slot") == "cred:1"


def test_a_follow_up_after_switching_back_carries_the_box(ui):
    """Switched to Alex and back before sending: the chat stays on its CLI,
    so the message has to carry what the box shows for the server to match
    the CLI to it."""
    page, state = ui
    _advisor_accounts(state)
    _idle_live_chat(state, advisor=False)
    state["send_ok"] = True
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.advisor', '1');" + _SPOKEN + _OPEN_STREAM
    )
    page.goto("http://local-ui.test/?session=saved")
    box = page.locator("#advisor-toggle")
    playwright.expect(box).not_to_be_checked()
    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")
    playwright.expect(box).to_be_checked()
    page.locator("#account-select").select_option("shared")
    page.locator("#account-select").press("Enter")
    page.wait_for_function(
        "window.__spoken.filter(t => t.includes('Account switched')).length === 2")
    spoken = [t for t in page.evaluate("window.__spoken") if "Account switched" in t]
    assert spoken[-1].endswith("Takes effect on your next message.")
    playwright.expect(box).to_be_checked()
    page.locator("#prompt").fill("Carry on")
    with page.expect_response("**/api/chat/send/run-1"):
        page.locator("#send").click()
    follow_up = [fields for path, fields in state["posts"] if path == "/api/chat/send/run-1"][-1]
    assert follow_up.get("advisor") == "1"
    assert follow_up.get("account_slot") == "shared"

    # The server matched the CLI to the box; that says nothing over "Sent".
    # The page speaks in order, with a pause after each message, so a
    # switch made after it marks the point by which it would have been heard.
    page.evaluate("window.__emit({type: 'advisor_changed', advisor: true, model: 'fable',"
                  " quiet: true, _idx: 3})")
    page.evaluate("window.__emit({type: 'advisor_changed', advisor: false, model: '', _idx: 4})")
    page.wait_for_function("window.__spoken.includes('Advisor off.')")
    assert not any(t.startswith("Advisor on") for t in page.evaluate("window.__spoken"))


def test_context_meter_takes_the_window_from_the_turn(ui):
    # Nothing in the picker knows a window until a turn reports one; the
    # result carries it by model id and the meter must use it straight away.
    page, state = ui
    _use_real_claude_models(state)
    state["chat_sse"] = "data: " + json.dumps({
        "type": "result", "input_tokens": 500000,
        "context_windows": {"claude-opus-5-5": 1000000, "claude-haiku-4-5": 200000},
    }) + "\n\n"
    page.add_init_script(
        "localStorage.setItem('claude-web.provider', 'claude');"
        "localStorage.setItem('claude-web.model', 'opus');"
    )
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("How full is the context?")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    playwright.expect(page.locator("#context-text")).to_have_text("500.0k / 1000.0k (50%)")


def test_usage_dialog_shows_plan_windows_from_the_last_message_on_a_token_slot(ui):
    """An account on a year-long token can't query Anthropic's usage service,
    but every message brings back the window headers; the dialog renders
    those (as of the last message) instead of claiming the token expired."""
    page, state = ui
    usage = {
        "today": {"turns": 3, "cost_usd": 0, "cache_hit_pct": None, "has_billed_usage": False},
        "currency": "USD", "usd_rate": 1,
        "rate_limit": {
            "captured_at": 1791218280,
            "info": {
                "status": "allowed", "rateLimitType": "five_hour", "resetsAt": 1791259200,
                "overageStatus": "rejected", "overageDisabledReason": "out_of_credits",
                "unifiedWindows": {
                    "five_hour": {"utilization": 0.4, "resetsAt": 1791259200},
                    "seven_day": {"utilization": 0.36, "resetsAt": 1791612000},
                    "seven_day_overage_included": {"utilization": 0.38, "resetsAt": 1791612000},
                },
            },
        },
    }
    page.route("**/api/usage?*", lambda r: r.fulfill(json=usage))
    page.route("**/api/usage/history*", lambda r: r.fulfill(json={}))
    page.route("**/api/usage/live?*", lambda r: r.fulfill(
        json={"slot": "shared", "mode": "oauth_token", "error": "usage_needs_sign_in"}))
    page.goto("http://local-ui.test/")
    page.locator("#show-usage").click()
    body = page.locator("#usage-body")
    playwright.expect(body).to_contain_text("Plan windows")
    playwright.expect(body).to_contain_text("as of this account's last message")
    rows = body.locator("table tbody tr")
    playwright.expect(rows).to_have_count(3)
    playwright.expect(rows.nth(0)).to_contain_text("5-hour")
    playwright.expect(rows.nth(0)).to_contain_text("40%")
    playwright.expect(rows.nth(1)).to_contain_text("7-day")
    playwright.expect(rows.nth(1)).to_contain_text("36%")
    playwright.expect(rows.nth(2)).to_contain_text("7-day Fable")
    playwright.expect(body).to_contain_text("Extra usage: rejected (out of credits)")
    live = page.locator("#usage-live")
    playwright.expect(live).to_contain_text("plan windows below come from the account's most recent message")
    playwright.expect(body).not_to_contain_text("session token is expired")



def test_usage_dialog_says_when_a_token_accounts_model_limits_stop(ui):
    page, state = ui
    usage = {"today": {"turns": 0, "has_billed_usage": False}, "currency": "USD", "usd_rate": 1,
             "rate_limit": None}
    page.route("**/api/usage?*", lambda r: r.fulfill(json=usage))
    page.route("**/api/usage/history*", lambda r: r.fulfill(json={}))
    page.route("**/api/usage/live?*", lambda r: r.fulfill(json={
        "slot": "shared", "mode": "oauth_token", "error": None,
        "account": {"email": "x"}, "organization": {},
        "limits": [{"label": "Week — Fable", "percent": 57, "resets_at": "2026-10-10T05:59:59+00:00"}],
        "extra_usage": None, "sign_in_expires_at": 1793706573,
    }))
    page.goto("http://local-ui.test/")
    page.locator("#show-usage").click()
    live = page.locator("#usage-live")
    playwright.expect(live).to_contain_text("Week — Fable")
    playwright.expect(live).to_contain_text("57%")
    playwright.expect(live).to_contain_text("four-week sign-in, which ends")
    playwright.expect(live).to_contain_text("Nov")


RT_THREADS = [
    {"thread_id": 344, "topic": "Started by Claude over MCP", "project_key": None,
     "participants": ["gpt-5"], "messages": 3, "open": True,
     "created_at": "2026-10-09T17:09:29+00:00", "last_activity": "2026-10-09T17:20:00+00:00",
     "closed_at": None},
    {"thread_id": 31, "topic": "Asked from the panel page", "project_key": "-home-test",
     "participants": ["gemini-pro"], "messages": 2, "open": True,
     "created_at": "2026-05-22T15:38:52+00:00", "last_activity": "2026-05-22T15:40:00+00:00",
     "closed_at": None},
]


def _roundtable_page(browser, path="/roundtable"):
    """Serve the roundtable page with a mocked thread API. Each list request's
    query string lands in ``state["list_queries"]``."""
    context = browser.new_context()
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    state = {"list_queries": [], "errors": errors}
    html = Environment(loader=FileSystemLoader(ROOT / "templates")).get_template("roundtable.html").render(
        site_title="Test", asset_version=lambda _: "test", user={"sub": "anonymous"},
        available=True, default_project="-home-test",
        projects=[{"key": "-home-test", "path": "/home/test", "name": "test"},
                  {"key": "-home-test-app", "path": "/home/test/app", "name": "app"}],
        participants=[], participants_json="[]", coding_profiles=[],
        manifest_bg_color="#000000", manifest_short_name="Test",
    )

    def route(request_route):
        url = urlparse(request_route.request.url)
        if url.path == "/roundtable":
            request_route.fulfill(content_type="text/html", body=html)
        elif url.path.startswith("/static/"):
            asset = ROOT / url.path.lstrip("/")
            request_route.fulfill(path=asset) if asset.is_file() else request_route.fulfill(status=404)
        elif url.path == "/api/roundtable/threads":
            query = parse_qs(url.query)
            state["list_queries"].append(query)
            project = query.get("project", [""])[0]
            request_route.fulfill(json={"threads": [
                t for t in RT_THREADS
                if not project or t["project_key"] == (None if project == "__unbound__" else project)
            ]})
        elif url.path.startswith("/api/roundtable/threads/"):
            thread = next(t for t in RT_THREADS if t["thread_id"] == int(url.path.rsplit("/", 1)[1]))
            request_route.fulfill(json={"thread": thread, "usage": {}, "messages": [
                {"idx": 0, "speaker": "GPT Sol", "content": "Panel reply", "ts": thread["last_activity"]},
            ]})
        else:
            request_route.fulfill(json={})

    page.route("**/*", route)
    page.goto("http://roundtable-ui.test" + path)
    return context, page, state


def test_roundtable_thread_browser_lists_threads_the_ai_started(browser):
    context, page, state = _roundtable_page(browser)
    try:
        page.get_by_role("button", name="Advanced view").click()
        threads = page.locator("#thread-list")
        playwright.expect(threads).to_contain_text("Started by Claude over MCP")
        playwright.expect(threads).to_contain_text("Asked from the panel page")
        assert "project" not in state["list_queries"][-1]
        assert state["errors"] == []
    finally:
        context.close()


def test_roundtable_thread_filter_is_separate_from_the_project_context(browser):
    context, page, state = _roundtable_page(browser)
    try:
        page.get_by_role("button", name="Advanced view").click()
        threads = page.locator("#thread-list")
        playwright.expect(threads).to_contain_text("Started by Claude over MCP")
        page.get_by_label("Show threads").select_option(label="Not tied to a project")
        playwright.expect(threads).not_to_contain_text("Asked from the panel page")
        playwright.expect(threads).to_contain_text("Started by Claude over MCP")
        assert state["list_queries"][-1]["project"] == ["__unbound__"]
        page.get_by_label("Show threads").select_option(label="test")
        playwright.expect(threads).not_to_contain_text("Started by Claude over MCP")
        assert state["list_queries"][-1]["project"] == ["-home-test"]
        # The assistant's project context is its own control: changing it
        # neither refetches nor refilters the browser.
        queries = len(state["list_queries"])
        page.locator("#project-filter").select_option("")
        page.wait_for_timeout(300)
        assert len(state["list_queries"]) == queries
        assert page.locator("#thread-filter").input_value() == "-home-test"
        assert state["errors"] == []
    finally:
        context.close()


def test_roundtable_link_to_a_thread_opens_it(browser):
    context, page, state = _roundtable_page(browser, "/roundtable?thread=344")
    try:
        playwright.expect(page.locator("#advanced-pane")).to_be_visible()
        playwright.expect(page.locator("#thread-detail-topic")).to_have_text("Started by Claude over MCP")
        playwright.expect(page.locator("#thread-messages")).to_contain_text("Panel reply")
        playwright.expect(page.get_by_role("button", name="Advanced view")).to_have_attribute("aria-pressed", "true")
        assert state["errors"] == []
    finally:
        context.close()


PANEL_TURN = [
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu-panel", "name": "mcp__panel__review",
         "input": {"stage": "plan", "repo": "/r", "message": "Change **hello** to howdy in greet.py."}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "tu-panel", "content": "Sent to the panel (round 1 of 3)"},
    ]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "It's with the panel."}]}},
    {"type": "result"},
    {"type": "panel_round", "stage": "plan", "round": 1, "max_rounds": 3, "repo": "/r",
     "thread_id": 77, "participants": ["GPT Sol", "Gemini Pro"]},
    {"type": "panel_reply", "stage": "plan", "round": 1, "participant": "GPT Sol",
     "verdict": "approve", "text": "Fine.\nVERDICT: APPROVE"},
    {"type": "panel_reply", "stage": "plan", "round": 1, "participant": "Gemini Pro",
     "verdict": "changes", "text": "STYLE.md says howdy.\nVERDICT: CHANGES NEEDED"},
    {"type": "panel_verdict", "stage": "plan", "round": 1, "max_rounds": 3,
     "outcome": "changes", "thread_id": 77, "errors": []},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Gemini has a point."}]}},
    {"type": "result"},
]


def _watch_announcements(page):
    page.add_init_script("""
        window.__announced = [];
        document.addEventListener('DOMContentLoaded', () => {
            const el = document.getElementById('status-announcer');
            new MutationObserver(() => {
                if (el.textContent) window.__announced.push(el.textContent);
            }).observe(el, {childList: true, characterData: true, subtree: true});
        });
    """)


def test_panel_review_rides_a_new_chat_and_the_argument_plays_out_in_it(ui):
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    state["chat_sse"] = "".join(f"data: {json.dumps(e)}\n\n" for e in PANEL_TURN)
    _watch_announcements(page)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    toggle = page.get_by_role("checkbox", name="Panel review")
    playwright.expect(toggle).to_be_visible()
    toggle.check()
    page.locator("#prompt").fill("Change the greeting")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()

    transcript = page.locator("#transcript")
    playwright.expect(transcript).to_contain_text("Gemini has a point.")
    chat_post = next(fields for path, fields in state["posts"] if path == "/api/chat")
    assert chat_post["panel"] == "1"
    headings = transcript.get_by_role("heading").all_text_contents()
    order = ["Agent to the panel: plan", "Panel review: plan, round 1 of 3",
             "GPT Sol: approves", "Gemini Pro: wants changes", "Panel verdict"]
    positions = [headings.index(h) for h in order]
    assert positions == sorted(positions)
    submission = page.locator("article.panel-submission")
    playwright.expect(submission.locator("strong")).to_have_text("hello")
    playwright.expect(transcript).not_to_contain_text("Sent to the panel")
    verdict = page.locator("article.panel-verdict")
    playwright.expect(verdict).to_contain_text("They want changes")
    playwright.expect(verdict.get_by_role("link")).to_have_attribute("href", "/roundtable?thread=77")
    page.wait_for_function(
        "() => window.__announced.some(t => t.includes('Gemini Pro wants changes'))", timeout=15000)
    page.wait_for_function(
        "() => window.__announced.some(t => t.startsWith('Panel verdict: They want changes'))",
        timeout=15000)


def test_panel_review_is_hidden_where_the_provider_cannot_do_it(ui):
    page, state = ui
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#panel-toggle-label")).to_be_hidden()


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_reopened_panel_chat_reads_as_the_argument_it_was(ui, provider):
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    state["providers"]["providers"][0]["key"] = provider
    state["session"] = {"provider": provider, "model": "claude-test",
                        "panel": {"enabled": True, "thread_id": 77}, "messages": [
        {"role": "user", "text": "Change the greeting"},
        {"role": "tool_use", "name": "mcp__panel__review", "summary": "",
         "input": {"stage": "changes", "repo": "/r", "message": "Changed greet.py."}},
        {"role": "tool_result", "text": "Sent to the panel (round 1 of 3)", "is_error": False},
        {"role": "panel_result", "text": "[Review panel] This message is from claude-web's review panel, "
                                         "not typed by Matt.\nRound 1 of 3 on your changes: approved.\n\n"
                                         "### GPT Sol: approves\nGood."},
        {"role": "assistant", "text": "Committing."},
    ]}
    page.add_init_script(f"localStorage.setItem('claude-web.provider', '{provider}')")
    page.goto("http://local-ui.test/?session=saved")
    transcript = page.locator("#transcript")
    playwright.expect(transcript).to_contain_text("Committing.")
    playwright.expect(page.locator("article.panel-submission")).to_contain_text("Changed greet.py.")
    result = page.locator("article.panel-result")
    playwright.expect(result.get_by_role("heading", name="Review panel")).to_be_visible()
    playwright.expect(result).to_contain_text("Round 1 of 3 on your changes: approved.")
    playwright.expect(result).not_to_contain_text("[Review panel]")
    playwright.expect(transcript).not_to_contain_text("Sent to the panel")
    playwright.expect(page.get_by_role("checkbox", name="Panel review")).to_be_checked()


DECLINED = ("Matt said no to a panel review this time, so nothing was sent. Carry on "
            "without the panel, and don't ask again for this same work.")


def test_a_declined_request_says_nothing_went_to_the_panel(ui):
    """Only the "Sent to the panel" note is hidden (the round's own article
    says it better); a request the user turned down must say so, or the
    "Claude to the panel" section reads as if it went."""
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    turn = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu-ask", "name": "mcp__panel__review",
             "input": {"stage": "plan", "repo": "/r", "message": "Rewrite the engine."}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu-ask", "content": DECLINED},
        ]}},
        {"type": "result"},
    ]
    state["chat_sse"] = "".join(f"data: {json.dumps(e)}\n\n" for e in turn)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Rewrite the engine")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    playwright.expect(page.locator("#transcript")).to_contain_text("nothing was sent")


def test_a_reopened_chat_shows_a_declined_request_was_not_sent(ui):
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    state["session"] = {"provider": "claude", "model": "claude-test",
                        "panel": {"enabled": False}, "messages": [
        {"role": "user", "text": "Rewrite the engine"},
        {"role": "tool_use", "name": "mcp__panel__review", "summary": "",
         "input": {"stage": "plan", "repo": "/r", "message": "Rewrite the engine."}},
        {"role": "tool_result", "text": DECLINED, "is_error": False},
        {"role": "assistant", "text": "Rewriting it now."},
    ]}
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/?session=saved")
    transcript = page.locator("#transcript")
    playwright.expect(transcript).to_contain_text("Rewriting it now.")
    playwright.expect(transcript).to_contain_text("nothing was sent")


def test_the_panels_deadlock_card_says_the_panel_is_asking(ui):
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    card = {"type": "question_request", "id": "panel-q", "asker": "The review panel",
            "timeout_seconds": 900, "questions": [{
                "question": "The panel still has objections to Claude's plan after 3 rounds. What now?",
                "header": "Panel", "multiSelect": False, "options": [
                    {"label": "Go ahead anyway", "description": "Treat it as approved: Claude makes the changes."},
                    {"label": "Keep discussing", "description": "Give them up to 3 more rounds."},
                    {"label": "Stop", "description": "Claude stops here and waits for you."},
                ]}]}
    state["chat_sse"] = f"data: {json.dumps(card)}\n\n"
    _watch_announcements(page)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Change the greeting")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    dialog = page.locator("dialog[open]")
    playwright.expect(dialog.get_by_role("heading", name="The review panel is asking")).to_be_visible()
    playwright.expect(dialog).not_to_contain_text("Claude is asking")
    dialog.get_by_label("Go ahead anyway", exact=False).check()
    with page.expect_request("**/api/permission/panel-q") as req:
        dialog.get_by_role("button", name="Submit answers").click()
    sent = req.value.post_data
    assert "Go ahead anyway" in sent
    page.wait_for_function(
        "() => window.__announced.some(t => t.startsWith('The review panel is asking'))", timeout=15000)


def test_with_panel_review_off_claude_asks_before_sending_and_the_user_settles_it(ui):
    import panel
    page, state = ui
    state["providers"]["providers"][0]["capabilities"] = {**CLOUD_CAPS, "panel": True}
    card = {"type": "question_request", "id": "panel-ask", "timeout_seconds": 900,
            "questions": panel.ask_card("plan", "claude-web", "It rewrites the engine.", again=False)}
    verdict = {"type": "panel_verdict", "stage": "plan", "round": 3, "max_rounds": 3,
               "outcome": "unresolved", "thread_id": 77, "errors": []}
    state["chat_sse"] = f"data: {json.dumps(card)}\n\ndata: {json.dumps(verdict)}\n\n"
    _watch_announcements(page)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'claude')")
    page.goto("http://local-ui.test/")
    page.locator("#prompt").fill("Rewrite the engine")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    dialog = page.locator("dialog[open]")
    playwright.expect(dialog.get_by_role("heading", name="Claude is asking")).to_be_visible()
    playwright.expect(dialog).to_contain_text(
        "Can I send my plan for claude-web to the review panel? It rewrites the engine.")
    for label in (panel.ASK_SEND, panel.ASK_KEEP_ON, panel.ASK_SKIP):
        playwright.expect(dialog.get_by_label(label, exact=False)).to_be_visible()
    dialog.get_by_label(panel.ASK_SEND, exact=False).check()
    with page.expect_request("**/api/permission/panel-ask") as req:
        dialog.get_by_role("button", name="Submit answers").click()
    assert panel.ASK_SEND in req.value.post_data
    playwright.expect(page.locator("article.panel-verdict")).to_contain_text(
        "Panel review is off, so it's your call")
    page.wait_for_function(
        "() => window.__announced.some(t => t.startsWith('Panel verdict: They still have objections'))",
        timeout=15000)


def test_default_names_the_model_of_the_account_picked(ui):
    """Default runs whatever the account defaults to, and accounts can differ
    (Claude Code defaults to Opus where the server's catalog covers the account
    and to Sonnet where it doesn't), so the row follows the account picker."""
    page, state = ui
    models = [
        {"key": "", "label": "Default (Sonnet 5.5)", "efforts": [],
         "labels_by_account": {"shared": "Default (Sonnet 5.5)", "cred:1": "Default (Opus 5.5)"}},
        {"key": "opus", "label": "Opus 5.5", "efforts": ["low", "high"]},
    ]
    state["claude_models"] = models
    claude = state["providers"]["providers"][0]
    claude["models"] = models
    claude["accounts"] = {"active": "shared", "shared_label": "Shared",
                          "credentials": [{"id": 1, "label": "Alex", "configured": True}]}
    page.goto("http://local-ui.test/")
    default = page.locator('#model-select option[value=""]')
    playwright.expect(default).to_have_text("Default (Sonnet 5.5)")

    page.locator("#account-select").select_option("cred:1")
    page.locator("#account-select").press("Enter")

    playwright.expect(default).to_have_text("Default (Opus 5.5)")
    assert state["posts"][-1][0] == "/api/account/active"


# ── DeepSeek ──────────────────────────────────────────────────────────────────
# Another provider that runs Claude Code against someone else's server, with
# accounts like Claude and Codex: each person links their own API keys. It
# takes the ordinary effort picker (its levels are named), shows the picked
# account's balance in the Usage dialog, and like Local it is fixed to its own chats.

DEEPSEEK_CAPS = {
    "plan_mode": True, "fork": True, "rewind": True, "accounts": True, "usage": False, "advisor": False,
    "failover": False,
    "permission_modes": ["default", "plan", "acceptEdits", "dontAsk", "bypassPermissions"],
}
DEEPSEEK_MODELS = [
    {"key": "deepseek-flash", "label": "DeepSeek V4.1 Flash", "efforts": ["low", "high", "max"],
     "default_effort": "high", "context": 1048576, "is_default": True},
    {"key": "deepseek-v4-pro", "label": "DeepSeek V4 Pro", "efforts": ["low", "high", "max"],
     "default_effort": "high", "context": 1048576},
]
DEEPSEEK_ACCOUNTS = {
    "enabled": True, "active": "cred:7", "shared_label": "Shared DeepSeek", "shared_configured": False,
    "credentials": [
        {"id": 7, "label": "Personal", "configured": True},
        {"id": 8, "label": "Work", "configured": True},
        {"id": 9, "label": "Old", "configured": False},
    ],
}


def _with_deepseek(state):
    state["providers"]["providers"].append({
        "key": "deepseek", "label": "DeepSeek", "available": True,
        "models": DEEPSEEK_MODELS, "capabilities": DEEPSEEK_CAPS, "accounts": DEEPSEEK_ACCOUNTS,
    })


def test_deepseek_takes_the_ordinary_effort_picker_and_sends_its_choices(ui):
    page, state = ui
    _with_deepseek(state)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'deepseek')")
    page.goto("http://local-ui.test/")
    playwright.expect(page.locator("#provider-select")).to_have_value("deepseek")
    playwright.expect(page.locator("#local-effort-control")).to_be_hidden()
    playwright.expect(page.locator("#effort-select-label")).to_be_visible()
    playwright.expect(page.locator("#show-usage")).to_be_visible()
    playwright.expect(page.locator("#model-select")).to_have_value("deepseek-flash")
    page.locator("#model-select").select_option("deepseek-v4-pro")
    page.locator("#effort-select").select_option("max")
    # DeepSeek keeps its own effort pick, so Claude's isn't overwritten.
    assert page.evaluate("localStorage.getItem('claude-web.effort.deepseek')") == "max"
    assert page.evaluate("localStorage.getItem('claude-web.effort')") is None
    page.locator("#prompt").fill("Hello DeepSeek")
    with page.expect_response("**/api/chat"):
        page.locator("#send").click()
    fields = state["posts"][0][1]
    assert (fields["provider"], fields["model"], fields["effort"]) == ("deepseek", "deepseek-v4-pro", "max")
    assert fields["account_slot"] == "cred:7"


def test_the_header_offers_each_persons_deepseek_accounts(ui):
    page, state = ui
    _with_deepseek(state)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'deepseek')")
    page.goto("http://local-ui.test/")
    accounts = page.locator("#account-select")
    playwright.expect(accounts).to_be_visible()
    playwright.expect(accounts).to_have_value("cred:7")
    labels = accounts.locator("option").all_text_contents()
    # No shared key here, and an account without a key says so plainly.
    assert labels == ["Shared DeepSeek (no key)", "Personal", "Work", "Old (no key)"]
    # Account failover is Claude's, so its toggle stays out of the way.
    playwright.expect(page.locator("#failover-toggle")).to_be_hidden()


@pytest.mark.parametrize("sufficient", [True, False])
def test_the_usage_dialog_reads_out_the_balance_of_the_account_in_use(ui, sufficient):
    page, state = ui
    _with_deepseek(state)
    asked = []

    def balance(route):
        asked.append(parse_qs(urlparse(route.request.url).query))
        route.fulfill(json={
            "available": True, "sufficient": sufficient, "account_slot": "cred:7", "account_label": "Personal",
            "balances": [{"currency": "USD", "total": "19.97", "granted": "0.00", "topped_up": "19.97"}]})

    page.route("**/api/deepseek/usage*", balance)
    page.add_init_script("localStorage.setItem('claude-web.provider', 'deepseek')")
    page.goto("http://local-ui.test/")
    page.locator("#show-usage").click()
    body = page.locator("#usage-body")
    playwright.expect(body).to_contain_text("DeepSeek: Personal")
    playwright.expect(body).to_contain_text("19.97 USD left")
    assert asked[0]["account_slot"] == ["cred:7"]
    if sufficient:
        playwright.expect(body).not_to_contain_text("top it up")
    else:
        playwright.expect(body).to_contain_text("top it up")


def test_a_reopened_deepseek_chat_restores_its_settings_and_leaving_it_starts_fresh(ui):
    page, state = ui
    _with_deepseek(state)
    state["session"] = {"provider": "deepseek", "model": "deepseek-v4-pro", "effort": "low",
                        "account_slot": "cred:8",
                        "messages": [{"role": "user", "text": "Saved conversation"}]}
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.locator("#provider-select")).to_have_value("deepseek")
    playwright.expect(page.locator("#model-select")).to_have_value("deepseek-v4-pro")
    playwright.expect(page.locator("#effort-select")).to_have_value("low")
    playwright.expect(page.locator("#account-select")).to_have_value("cred:8")
    # Provider switching is on in this fixture, and still a DeepSeek chat can't carry over.
    page.locator("#provider-select").select_option("claude")
    playwright.expect(page).to_have_url("http://local-ui.test/")
    playwright.expect(page.locator("#transcript")).to_be_empty()


def _deepseek_account_page(page, state, deepseek_account):
    template = Environment(loader=FileSystemLoader(ROOT / "templates")).get_template("account.html")
    html = template.render(
        asset_version=lambda _: "test", user={"sub": "test"},
        account={"shared_label": "Shared", "credentials": []}, codex_account={"credentials": []},
        deepseek_account=deepseek_account,
    )
    state.setdefault("posts", [])

    def route(request_route):
        request = request_route.request
        path = urlparse(request.url).path
        if path == "/account":
            request_route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/"):
            asset = ROOT / path.lstrip("/")
            request_route.fulfill(path=asset) if asset.is_file() else request_route.fulfill(status=404)
        elif path.startswith("/api/account/deepseek/"):
            state["posts"].append((request.method, path, request.post_data_json))
            request_route.fulfill(status=state.get("status", 200), json=state.get("reply", {}))
        else:
            request_route.fulfill(json={})

    page.route("**/*", route)
    page.goto("http://account-ui.test/account")


def test_a_deepseek_key_is_linked_from_the_accounts_page(browser):
    context = browser.new_context()
    page = context.new_page()
    state = {"status": 400, "reply": {"detail": "DeepSeek refused this API key. Check it on platform.deepseek.com and link it again."}}
    try:
        _deepseek_account_page(page, state, dict(DEEPSEEK_ACCOUNTS, credentials=[]))
        playwright.expect(page.get_by_role("heading", name="DeepSeek accounts")).to_be_visible()
        playwright.expect(page.locator("#deepseek-none")).to_contain_text("haven't linked")
        key = page.get_by_label("DeepSeek API key", exact=True)
        playwright.expect(key).to_have_attribute("type", "password")
        page.get_by_label("Show the DeepSeek key", exact=True).check()
        playwright.expect(key).to_have_attribute("type", "text")
        page.get_by_label("Name for this account").fill("Personal")
        key.fill("sk-typed-in")
        page.get_by_role("button", name="Check and save key").click()
        # A refused key is said out loud and nothing is kept.
        alert = page.locator("#deepseek-add-error")
        playwright.expect(alert).to_have_attribute("role", "alert")
        playwright.expect(alert).to_contain_text("refused this API key")
        assert state["posts"] == [("POST", "/api/account/deepseek/credentials",
                                   {"label": "Personal", "api_key": "sk-typed-in"})]
    finally:
        context.close()


def test_a_deepseek_key_is_replaced_in_a_hidden_field(browser):
    context = browser.new_context()
    page = context.new_page()
    state = {}
    try:
        _deepseek_account_page(page, state, DEEPSEEK_ACCOUNTS)
        items = page.locator("#deepseek-cred-list .cred-item")
        playwright.expect(items).to_have_count(3)
        playwright.expect(items.nth(0)).to_contain_text("Key saved. Your default")
        playwright.expect(items.nth(2)).to_contain_text("No key")
        items.nth(1).get_by_role("button", name="Replace key").click()
        playwright.expect(page.get_by_role("heading", name="New key for Work")).to_be_visible()
        replace = page.locator("#deepseek-replace-key")
        playwright.expect(replace).to_be_focused()
        playwright.expect(replace).to_have_attribute("type", "password")
        replace.fill("sk-new-work")
        with page.expect_navigation():
            page.locator("#deepseek-replace-submit").click()
        assert state["posts"][0] == ("POST", "/api/account/deepseek/credentials/8/apikey", {"api_key": "sk-new-work"})
    finally:
        context.close()


def test_the_accounts_page_has_no_deepseek_section_where_it_is_off(browser):
    context = browser.new_context()
    page = context.new_page()
    try:
        _deepseek_account_page(page, {}, {"enabled": False, "credentials": []})
        playwright.expect(page.get_by_role("heading", name="DeepSeek accounts")).to_have_count(0)
    finally:
        context.close()


def codex_catalog(state):
    models = [{"key": "gpt-6.2-sol", "label": "GPT-6.2-Sol", "description": "Coding and everyday work.",
               "efforts": ["low", "ultra"], "default_effort": "low", "is_default": True,
               "effort_descriptions": {"low": "Quick", "ultra": "Delegates"},
               "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}]},
              {"key": "gpt-6.1-terra", "label": "GPT-6.1 Terra", "efforts": ["low"], "default_effort": "low"}]
    entry = {"key": "codex", "label": "Codex", "available": True, "models": models,
             "capabilities": CLOUD_CAPS, "account_slot": "shared"}
    state["providers"]["providers"].append(entry)
    return entry


def test_codex_restores_speed_and_default_effort_before_sending(ui):
    page, state = ui
    codex_catalog(state)
    state["session"] = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "ultra",
                        "service_tier": "priority", "account_slot": "shared", "messages": []}
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.get_by_role("combobox", name="Speed", exact=True)).to_have_value("priority")
    playwright.expect(page.get_by_label("Effort level", exact=True)).to_have_value("ultra")
    playwright.expect(page.locator("#codex-speed-help")).to_contain_text("increased usage")
    page.get_by_role("combobox", name="Speed", exact=True).select_option("default")
    page.get_by_label("Effort level", exact=True).select_option("")
    page.locator("#prompt").fill("Use the defaults")
    page.get_by_role("button", name="Send", exact=True).click()
    posted = next(fields for path, fields in state["posts"] if path == "/api/chat")
    assert posted["service_tier"] == "default" and posted["effort"] == ""


def test_codex_refresh_preserves_missing_model_and_blocks_send(ui):
    page, state = ui
    entry = codex_catalog(state)
    state["session"] = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "",
                        "service_tier": "default", "account_slot": "shared", "messages": []}
    page.route("**/api/codex/models/refresh", lambda route: route.fulfill(json={"account_slot": "shared", "models": entry["models"][1:]}))
    page.goto("http://local-ui.test/?session=saved")
    page.get_by_role("button", name="Refresh models", exact=True).click()
    playwright.expect(page.locator("#codex-model-status")).to_contain_text("Models refreshed")
    playwright.expect(page.get_by_label("Model", exact=True)).to_have_value("gpt-6.2-sol")
    playwright.expect(page.get_by_role("button", name="Send", exact=True)).to_be_disabled()
    page.get_by_label("Model", exact=True).select_option("gpt-6.1-terra")
    playwright.expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()


def test_codex_refresh_error_keeps_prior_catalog_and_reports_failure(ui):
    page, state = ui
    codex_catalog(state)
    state["session"] = {"provider": "codex", "model": "gpt-6.2-sol", "account_slot": "shared", "messages": []}
    page.route("**/api/codex/models/refresh", lambda route: route.fulfill(status=502, json={"detail": "Catalog offline"}))
    page.goto("http://local-ui.test/?session=saved")
    page.get_by_role("button", name="Refresh models", exact=True).click()
    playwright.expect(page.locator("#codex-model-status")).to_contain_text("Catalog offline")
    playwright.expect(page.get_by_label("Model", exact=True)).to_have_value("gpt-6.2-sol")
    playwright.expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()


def test_codex_refresh_keeps_a_selection_changed_while_fetching(ui):
    page, state = ui
    entry = codex_catalog(state)
    state["session"] = {"provider": "codex", "model": "gpt-6.2-sol", "account_slot": "shared", "messages": []}
    pending = []
    page.route("**/api/codex/models/refresh", lambda route: pending.append(route))
    page.goto("http://local-ui.test/?session=saved")
    page.get_by_role("button", name="Refresh models", exact=True).click()
    page.get_by_label("Model", exact=True).select_option("gpt-6.1-terra")
    assert len(pending) == 1
    pending[0].fulfill(json={"account_slot": "shared", "models": entry["models"]})
    playwright.expect(page.locator("#codex-model-status")).to_contain_text("Models refreshed")
    playwright.expect(page.get_by_label("Model", exact=True)).to_have_value("gpt-6.1-terra")


def test_codex_reopen_does_not_replace_a_signed_out_account_with_shared(ui):
    page, state = ui
    entry = codex_catalog(state)
    entry["accounts"] = {"active": "shared", "shared_configured": True, "shared_label": "Shared",
                         "credentials": [{"id": 7, "label": "Mine", "configured": False}]}
    state["session"] = {"provider": "codex", "model": "gpt-6.2-sol", "account_slot": "cred:7",
                        "history_error": "Sign in to this account", "messages": []}
    page.goto("http://local-ui.test/?session=saved")
    playwright.expect(page.get_by_label("Account", exact=True)).to_have_value("cred:7")
    playwright.expect(page.get_by_role("button", name="Send", exact=True)).to_be_disabled()


@pytest.mark.parametrize('leave_codex', [False, True])
@pytest.mark.parametrize('delayed_stage', ['post', 'catalog'])
@pytest.mark.parametrize('fails', [False, True])
def test_stale_codex_account_switch_cannot_reapply_old_ui(ui, leave_codex, delayed_stage, fails):
    page, state = ui
    entry = codex_catalog(state)
    entry['accounts'] = {'active': 'shared', 'shared_label': 'Shared', 'shared_configured': True,
                         'credentials': [{'id': 1, 'label': 'First', 'configured': True}, {'id': 2, 'label': 'Second', 'configured': True}]}
    state['session'] = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'account_slot': 'shared', 'messages': []}
    pending = []

    def activate(route):
        request = route.request
        form = BytesParser(policy=default).parsebytes(
            ('Content-Type: ' + request.headers['content-type'] + '\r\n\r\n').encode() + request.post_data_buffer)
        fields = {part.get_param('name', header='content-disposition'): part.get_content() for part in form.iter_parts()}
        if delayed_stage == 'post' and fields['active'] == 'cred:1':
            pending.append(route)
        else:
            route.fulfill(json={**entry['accounts'], 'active': fields['active']})

    page.route('**/api/account/active', activate)

    def catalogs(route):
        slot = parse_qs(urlparse(route.request.url).query).get('codex_account_slot', ['shared'])[0]
        if delayed_stage == 'catalog' and slot == 'cred:1':
            pending.append(route)
        else:
            models = [{**model, 'label': 'Second catalog' if slot == 'cred:2' else model['label']} for model in entry['models']]
            route.fulfill(json={'providers': [{**entry, 'models': models, 'account_slot': slot}], 'provider_switch': True})

    page.route('**/api/providers?**', catalogs)
    page.goto('http://local-ui.test/?session=saved')
    page.get_by_label('Account', exact=True).select_option('cred:1')
    page.get_by_label('Account', exact=True).press('Enter')
    page.wait_for_timeout(30)
    assert pending
    if leave_codex:
        page.get_by_label('AI provider', exact=True).select_option('claude')
    else:
        page.get_by_label('Account', exact=True).select_option('cred:2')
        page.get_by_label('Account', exact=True).press('Enter')
        playwright.expect(page.locator('#model-select option:checked')).to_have_text('Second catalog')

    if fails:
        pending[0].fulfill(status=403, json={'detail': 'Old account failed'})
    elif delayed_stage == 'post':
        pending[0].fulfill(json={**entry['accounts'], 'active': 'cred:1'})
    else:
        pending[0].fulfill(json={'providers': [{**entry, 'account_slot': 'cred:1'}], 'provider_switch': True})
    if leave_codex:
        playwright.expect(page.get_by_label('AI provider', exact=True)).to_have_value('claude')
        playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_be_hidden()
    else:
        playwright.expect(page.get_by_label('Account', exact=True)).to_have_value('cred:2')
        playwright.expect(page.locator('#model-select option:checked')).to_have_text('Second catalog')


@pytest.mark.parametrize('changed', ['speed', 'effort'])
@pytest.mark.parametrize('turn_ends_before_conflict', [False, True])
def test_changed_codex_settings_queue_normal_submit_on_the_same_stream(ui, changed, turn_ends_before_conflict):
    page, state = ui
    codex_catalog(state)
    state['session'] = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': '', 'service_tier': 'default',
                        'account_slot': 'shared', 'messages': [], 'live_run': {'run_id': 'codex-settings', 'active': True, 'between_turns': False}}
    state['hold_send'] = True
    page.add_init_script("""(() => {
      const realFetch = window.fetch;
      window.streamAborts = 0;
      window.fetch = (url, options) => {
        if (!String(url).includes('/api/chat/stream/codex-settings')) return realFetch(url, options);
        return Promise.resolve(new Response(new ReadableStream({start(controller) {
          window.emitRunEvent = event => controller.enqueue(new TextEncoder().encode('data: ' + JSON.stringify(event) + '\\n\\n'));
          options.signal.addEventListener('abort', () => { window.streamAborts++; controller.error(new DOMException('Aborted', 'AbortError')); });
        }}), {headers: {'Content-Type': 'text/event-stream'}}));
      };
    })();""")
    page.goto('http://local-ui.test/?session=saved')
    page.wait_for_function('typeof window.emitRunEvent === "function"')
    control = page.get_by_role('combobox', name='Speed' if changed == 'speed' else 'Effort level', exact=True)
    control.select_option('priority' if changed == 'speed' else 'ultra')
    page.locator('#prompt').fill('Use these settings next')
    with page.expect_request('**/api/chat/send/codex-settings'):
        page.locator('#send').click()
    control.select_option('default' if changed == 'speed' else '')
    if turn_ends_before_conflict:
        page.evaluate('window.emitRunEvent({type: "result", is_error: false})')
        playwright.expect(page.locator('#stop')).to_be_hidden()
    state['hold_send'] = False
    state['send_ok'] = True
    if turn_ends_before_conflict:
        with page.expect_response(lambda response: '/api/chat/send/codex-settings' in response.url and response.status == 202):
            state['held_sends'][0].fulfill(status=409, json={'error': 'codex_settings_require_queue'})
    else:
        state['held_sends'][0].fulfill(status=409, json={'error': 'codex_settings_require_queue'})
    playwright.expect(page.locator('#queue-area')).to_contain_text('Use these settings next')
    if not turn_ends_before_conflict:
        assert len([path for path, _ in state['posts'] if path.startswith('/api/chat/send/')]) == 1
        page.evaluate('window.emitRunEvent({type: "partial_text", text: "The original response is still arriving."})')
        playwright.expect(page.locator('#transcript')).to_contain_text('The original response is still arriving.')
        with page.expect_response(lambda response: '/api/chat/send/codex-settings' in response.url and response.status == 202):
            page.evaluate('window.emitRunEvent({type: "result", is_error: false})')
    sends = [fields for path, fields in state['posts'] if path.startswith('/api/chat/send/')]
    assert len(sends) == 2 and sends[0]['steer'] == 'true' and 'steer' not in sends[1]
    for fields in sends:
        assert fields['service_tier'] == ('priority' if changed == 'speed' else 'default')
        assert fields['effort'] == ('ultra' if changed == 'effort' else '')
    assert not any(path == '/api/chat' for path, _ in state['posts'])
    assert page.evaluate('window.streamAborts') == 0
    assert page.evaluate('sessionStorage.getItem("claude-web.active-run")') == 'codex-settings'


def _codex_reconnect(page, info):
    page.route('**/api/chat/active?**', lambda route: route.fulfill(json=info))
    page.add_init_script("""(() => {
      sessionStorage.setItem('claude-web.active-run', 'codex-reconnect');
      const realFetch = window.fetch;
      window.fetch = (url, options) => {
        if (!String(url).includes('/api/chat/stream/codex-reconnect')) return realFetch(url, options);
        window.resumeStreamURL = String(url);
        return Promise.resolve(new Response(new ReadableStream({start(controller) {
          window.emitResumeEvent = event => controller.enqueue(new TextEncoder().encode('data: ' + JSON.stringify(event) + '\\n\\n'));
          options.signal.addEventListener('abort', () => controller.error(new DOMException('Aborted', 'AbortError')));
        }}), {headers: {'Content-Type': 'text/event-stream'}}));
      };
    })();""")


@pytest.mark.parametrize('catalog_result', ['502', 'discarded'])
@pytest.mark.parametrize('account_slot', ['shared', 'cred:7'])
def test_codex_reconnect_reads_live_response_when_catalog_cannot_be_verified(ui, catalog_result, account_slot):
    page, state = ui
    entry = codex_catalog(state)
    entry['accounts'] = {'active': 'shared', 'shared_label': 'Shared', 'shared_configured': True,
                         'credentials': [{'id': 7, 'label': 'Mine', 'configured': True}]}
    verified_models = json.loads(json.dumps(entry['models']))
    # The boot catalog cannot validate the saved run's current options.
    entry['models'][0].update(efforts=['low'], service_tiers=[])
    info = {'active': True, 'buffered_events': 10, 'next_idx': 10, 'between_turns': False, 'provider': 'codex',
            'run_id': 'codex-reconnect', 'session_id': 'saved', 'account_slot': account_slot,
            'model': 'gpt-6.2-sol', 'effort': 'ultra', 'service_tier': 'priority'}
    _codex_reconnect(page, info)
    lookups = []

    def catalog(route):
        lookups.append(route.request.url)
        if catalog_result == '502':
            route.fulfill(status=502, json={'detail': 'Temporary catalog failure'})
        else:
            page.get_by_label('AI provider', exact=True).select_option('codex')
            route.fulfill(json={'providers': [{**entry, 'account_slot': account_slot}], 'provider_switch': True})

    page.route('**/api/providers?**', catalog)
    page.goto('http://local-ui.test/')
    page.wait_for_function('typeof window.emitResumeEvent === "function"', timeout=5000)
    assert len(lookups) == 1 and parse_qs(urlparse(lookups[0]).query)['codex_account_slot'] == [account_slot]
    page.evaluate('window.emitResumeEvent({type: "partial_text", text: "The healthy run is still responding."})')
    playwright.expect(page.locator('#transcript')).to_contain_text('The healthy run is still responding.')
    playwright.expect(page.get_by_label('Account', exact=True)).to_have_value(account_slot)
    playwright.expect(page.get_by_label('Model', exact=True)).to_have_value(info['model'])
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    playwright.expect(page.locator('#send')).to_be_disabled()
    assert page.evaluate('sessionStorage.getItem("claude-web.active-run")') == 'codex-reconnect'
    page.locator('#prompt').fill('Do not send until models are verified')
    page.locator('#prompt').press('Enter')
    assert state['posts'] == []
    page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': account_slot, 'models': verified_models}))
    page.get_by_role('button', name='Refresh models', exact=True).click()
    playwright.expect(page.locator('#codex-model-status')).to_contain_text('Models refreshed')
    playwright.expect(page.locator('#send')).to_be_enabled()
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')


@pytest.mark.parametrize('event_index', [9, 10, 11])
def test_codex_reconnect_picker_replay_respects_the_settings_snapshot_index(ui, event_index):
    page, state = ui
    entry = codex_catalog(state)
    info = {'active': True, 'buffered_events': 10, 'next_idx': 10, 'between_turns': False, 'provider': 'codex',
            'run_id': 'codex-reconnect', 'session_id': 'saved', 'account_slot': 'shared',
            'model': 'gpt-6.1-terra', 'effort': 'low', 'service_tier': 'default'}
    _codex_reconnect(page, info)
    state['send_ok'] = True
    page.goto('http://local-ui.test/')
    page.wait_for_function('typeof window.emitResumeEvent === "function"', timeout=5000)
    event = {'type': 'model_changed', '_idx': event_index, 'model': entry['models'][0]['key'], 'effort': 'ultra', 'service_tier': 'priority'}
    page.evaluate('event => { window.emitResumeEvent(event); window.emitResumeEvent({type: "partial_text", _idx: event._idx + 1, text: "Replay complete"}); }', event)
    playwright.expect(page.locator('#transcript')).to_contain_text('Replay complete')
    expected = info if event_index < info['next_idx'] else event
    playwright.expect(page.get_by_label('Model', exact=True)).to_have_value(expected['model'])
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value(expected['effort'])
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value(expected['service_tier'])
    page.locator('#prompt').fill('Continue with the restored settings')
    with page.expect_response('**/api/chat/send/codex-reconnect'):
        page.locator('#send').click()
    sent = next(fields for path, fields in state['posts'] if path == '/api/chat/send/codex-reconnect')
    for key in ['model', 'effort', 'service_tier']:
        assert sent[key] == expected[key]
    assert not any(path == '/api/chat' for path, _ in state['posts'])


@pytest.mark.parametrize('navigation', ['url', 'sidebar'])
@pytest.mark.parametrize('account_slot', ['shared', 'cred:7'])
@pytest.mark.parametrize('catalog_result', ['502', 'empty', 'missing', 'effort', 'speed', 'both'])
def test_saved_codex_open_preserves_unchecked_settings_until_catalog_recovers(ui, navigation, account_slot, catalog_result):
    page, state = ui
    entry = codex_catalog(state)
    entry['account_slot'] = account_slot
    entry['accounts'] = {'active': account_slot, 'shared_label': 'Shared', 'shared_configured': True,
                         'credentials': [{'id': 7, 'label': 'Mine', 'configured': True}]}
    verified_models = json.loads(json.dumps(entry['models']))
    if catalog_result == '502':
        entry['models'][0].update(efforts=['low'], service_tiers=[])
    settings = {'model': 'gpt-6.2-sol', 'effort': 'ultra', 'service_tier': 'priority', 'account_slot': account_slot}
    state['session'] = {'provider': 'codex', 'messages': [{'role': 'user', 'text': 'Saved conversation'}], **settings}

    def catalog(route):
        if catalog_result == '502':
            route.fulfill(status=502, json={'detail': 'Catalog unavailable'})
        else:
            models = json.loads(json.dumps(entry['models']))
            if catalog_result == 'missing':
                models = models[1:]
            elif catalog_result == 'empty':
                models = []
            else:
                if catalog_result in ('effort', 'both'):
                    models[0]['efforts'] = ['low']
                if catalog_result in ('speed', 'both'):
                    models[0]['service_tiers'] = []
            route.fulfill(json={'providers': [{**entry, 'models': models}], 'provider_switch': True})

    page.route('**/api/providers?**', catalog)
    if navigation == 'url':
        page.goto('http://local-ui.test/?session=saved')
    else:
        page.route('**/api/sessions', lambda route: route.fulfill(json=[
            {'id': 'saved', 'title': 'Saved Codex conversation', 'provider': 'codex', 'mtime': '2026-11-20T12:00:00Z'}]))
        page.goto('http://local-ui.test/')
        page.locator('a[data-session="saved"]').click()
    playwright.expect(page.locator('#transcript')).to_contain_text('Saved conversation')
    playwright.expect(page.get_by_label('Account', exact=True)).to_have_value(account_slot)
    playwright.expect(page.get_by_label('Model', exact=True)).to_have_value(settings['model'])
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.locator('#effort-select option[value="ultra"]')).to_have_count(1)
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    playwright.expect(page.locator('#send')).to_be_disabled()
    if catalog_result == 'missing':
        playwright.expect(page.locator('#provider-status')).to_contain_text('This Codex model is unavailable')
    elif catalog_result in ('effort', 'both'):
        playwright.expect(page.locator('#provider-status')).to_contain_text('This Codex effort is unavailable')
        playwright.expect(page.locator('#effort-select option[value="ultra"]')).to_have_js_property('disabled', True)
    elif catalog_result == 'speed':
        playwright.expect(page.locator('#provider-status')).to_contain_text('This Codex speed is unavailable')
    if catalog_result in ('speed', 'both'):
        playwright.expect(page.locator('#codex-speed option[value="priority"]')).to_have_js_property('disabled', True)
    page.locator('#prompt').fill('Continue with the saved settings')
    page.locator('#prompt').press('Enter')
    assert state['posts'] == []
    page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': account_slot, 'models': verified_models}))
    page.get_by_role('button', name='Refresh models', exact=True).click()
    playwright.expect(page.locator('#send')).to_be_enabled()
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    sent = next(fields for path, fields in state['posts'] if path == '/api/chat')
    for key, value in settings.items():
        assert sent[key] == value


@pytest.mark.parametrize('unavailable', ['effort', 'speed', 'both'])
def test_codex_unavailable_saved_options_can_be_replaced_explicitly(ui, unavailable):
    page, state = ui
    entry = codex_catalog(state)
    if unavailable in ('effort', 'both'):
        entry['models'][0]['efforts'] = ['low']
    if unavailable in ('speed', 'both'):
        entry['models'][0]['service_tiers'] = []
    state['session'] = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'ultra', 'service_tier': 'priority',
                        'account_slot': 'shared', 'messages': []}
    page.goto('http://local-ui.test/?session=saved')
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    playwright.expect(page.locator('#send')).to_be_disabled()
    page.get_by_role('combobox', name='Effort level', exact=True).select_option('')
    # Replacing Effort must not silently replace a separately unavailable Speed.
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    if unavailable in ('speed', 'both'):
        playwright.expect(page.locator('#send')).to_be_disabled()
    else:
        playwright.expect(page.locator('#send')).to_be_enabled()
    page.get_by_role('combobox', name='Speed', exact=True).select_option('default')
    playwright.expect(page.locator('#send')).to_be_enabled()
    page.locator('#prompt').fill('Use the replacements I chose')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    sent = next(fields for path, fields in state['posts'] if path == '/api/chat')
    assert sent['model'] == 'gpt-6.2-sol' and sent['effort'] == '' and sent['service_tier'] == 'default'
    assert not any(path == '/api/codex/models/refresh' for path, _ in state['posts'])


def test_explicit_codex_model_change_uses_valid_options_for_the_new_model(ui):
    page, state = ui
    entry = codex_catalog(state)
    entry['models'][0].update(efforts=['low'], service_tiers=[])
    state['session'] = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': 'ultra', 'service_tier': 'priority',
                        'account_slot': 'shared', 'messages': []}
    page.goto('http://local-ui.test/?session=saved')
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    playwright.expect(page.locator('#send')).to_be_disabled()
    page.get_by_label('Model', exact=True).select_option('gpt-6.1-terra')
    playwright.expect(page.locator('#send')).to_be_enabled()
    page.locator('#prompt').fill('Use this different model instead')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    sent = next(fields for path, fields in state['posts'] if path == '/api/chat')
    assert sent['model'] == 'gpt-6.1-terra' and sent['effort'] == '' and sent['service_tier'] == 'default'


def _codex_selection_rejection_session(page, state, *, between_turns):
    entry = codex_catalog(state)
    state['session'] = {'provider': 'codex', 'model': 'gpt-6.2-sol', 'effort': '', 'service_tier': 'default',
                        'account_slot': 'shared', 'messages': [],
                        'live_run': {'run_id': 'codex-rejected', 'active': True, 'between_turns': between_turns}}
    page.add_init_script("""(() => {
      const realFetch = window.fetch;
      window.rejectedStreamAborts = 0;
      window.rejectedRunSends = 0;
      window.fetch = (url, options) => {
        if (String(url).includes('/api/chat/send/codex-rejected')) window.rejectedRunSends++;
        if (!String(url).includes('/api/chat/stream/codex-rejected')) return realFetch(url, options);
        return Promise.resolve(new Response(new ReadableStream({start(controller) {
          window.emitRejectedRunEvent = event => controller.enqueue(new TextEncoder().encode('data: ' + JSON.stringify(event) + '\\n\\n'));
          options.signal.addEventListener('abort', () => { window.rejectedStreamAborts++; controller.error(new DOMException('Aborted', 'AbortError')); });
        }}), {headers: {'Content-Type': 'text/event-stream'}}));
      };
    })();""")
    page.goto('http://local-ui.test/?session=saved')
    page.wait_for_function('typeof window.emitRejectedRunEvent === "function"')
    return entry


@pytest.mark.parametrize('delivery', ['queued', 'idle', 'active'])
def test_codex_selection_rejection_keeps_the_entry_and_the_original_stream(ui, delivery):
    page, state = ui
    entry = _codex_selection_rejection_session(page, state, between_turns=delivery == 'idle')
    page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
    page.locator('#prompt').fill('Keep this captured Fast message')
    state['codex_selection_error'] = True
    if delivery == 'queued':
        page.get_by_role('button', name='Queue for later', exact=True).click()
        page.get_by_role('combobox', name='Speed', exact=True).select_option('default')
        models = json.loads(json.dumps(entry['models']))
        models[0]['service_tiers'] = []
        page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': 'shared', 'models': models}))
        page.get_by_role('button', name='Refresh models', exact=True).click()
        playwright.expect(page.locator('#codex-model-status')).to_contain_text('Models refreshed')
        page.evaluate('window.emitRejectedRunEvent({type: "result", is_error: false})')
    else:
        page.locator('#send').click()
    playwright.expect(page.locator('#queue-area')).to_contain_text('Keep this captured Fast message')
    playwright.expect(page.locator('#queue-area')).to_contain_text('The captured Fast setting is no longer available.')
    if delivery == 'active':
        playwright.expect(page.locator('#stop')).to_be_visible()
    else:
        playwright.expect(page.locator('#stop')).to_be_hidden()
    assert page.evaluate('window.rejectedStreamAborts') == 0
    assert page.evaluate('sessionStorage.getItem("claude-web.active-run")') == 'codex-rejected'
    assert not any(path == '/api/chat' for path, _ in state['posts'])
    sends = [fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected']
    assert len(sends) == 1 and sends[0]['service_tier'] == 'priority'
    page.evaluate('window.emitRejectedRunEvent({type: "partial_text", text: "The original stream is still attached."})')
    playwright.expect(page.locator('#transcript')).to_contain_text('The original stream is still attached.')
    state['codex_selection_error'] = False
    state['send_ok'] = True
    page.get_by_role('combobox', name='Speed', exact=True).select_option('default')
    page.locator('#prompt').fill('Use Standard on the original run')
    with page.expect_response(lambda response: '/api/chat/send/codex-rejected' in response.url and response.status == 202):
        page.locator('#send').click()
    sends = [fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected']
    assert len(sends) == 2 and sends[1]['service_tier'] == 'default'
    assert sends[0]['queue_id'] != sends[1]['queue_id']
    assert not any(path == '/api/chat' for path, _ in state['posts'])
    assert page.evaluate('window.rejectedStreamAborts') == 0
    playwright.expect(page.locator('#queue-area')).to_contain_text('Keep this captured Fast message')


def _reject_codex_queue_head(page, state):
    entry = _codex_selection_rejection_session(page, state, between_turns=False)
    page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
    page.locator('#prompt').fill('First queued Fast message')
    page.get_by_role('button', name='Queue for later', exact=True).click()
    page.get_by_role('combobox', name='Speed', exact=True).select_option('default')
    page.locator('#prompt').fill('Second queued Standard message')
    page.get_by_role('button', name='Queue for later', exact=True).click()
    models = json.loads(json.dumps(entry['models']))
    models[0]['service_tiers'] = []
    page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': 'shared', 'models': models}))
    page.get_by_role('button', name='Refresh models', exact=True).click()
    playwright.expect(page.locator('#codex-model-status')).to_contain_text('Models refreshed')
    state['codex_selection_error'] = True
    page.evaluate('window.emitRejectedRunEvent({type: "result", is_error: false})')
    playwright.expect(page.locator('#queue-area .queue-error')).to_contain_text('The captured Fast setting is no longer available.')
    playwright.expect(page.locator('#stop')).to_be_hidden()
    assert page.evaluate('window.rejectedRunSends') == 1
    return entry


@pytest.mark.parametrize('active_when_cancelled', [False, True])
def test_cancelling_rejected_codex_queue_head_resumes_the_next_input(ui, active_when_cancelled):
    page, state = ui
    _reject_codex_queue_head(page, state)
    state['codex_selection_error'] = False
    state['send_ok'] = True
    if active_when_cancelled:
        page.evaluate('window.emitRejectedRunEvent({type: "unprompted_turn", title: "Claude carried on by itself", text: "", events: []})')
        playwright.expect(page.locator('#stop')).to_be_visible()
    cancel = page.get_by_role('button', name='Cancel queued message: First queued Fast message', exact=True)
    if active_when_cancelled:
        cancel.click()
        assert page.evaluate('window.rejectedRunSends') == 1
        with page.expect_response('**/api/chat/send/codex-rejected'):
            page.evaluate('window.emitRejectedRunEvent({type: "result", is_error: false})')
    else:
        # No new submit or SSE result: cancellation itself must resume the idle queue.
        with page.expect_response('**/api/chat/send/codex-rejected'):
            cancel.click()
    playwright.expect(page.locator('#queue-area')).not_to_contain_text('First queued Fast message')
    playwright.expect(page.locator('#queue-area')).to_contain_text('Second queued Standard message (sending')
    sends = [fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected']
    assert len(sends) == 2
    assert [(sent['message'], sent['service_tier']) for sent in sends] == [
        ('First queued Fast message', 'priority'), ('Second queued Standard message', 'default')]
    assert page.evaluate('window.rejectedRunSends') == 2
    assert page.evaluate('window.rejectedStreamAborts') == 0
    assert page.evaluate('sessionStorage.getItem("claude-web.active-run")') == 'codex-rejected'
    assert not any(path == '/api/chat' for path, _ in state['posts'])


@pytest.mark.parametrize('delivery', ['queued', 'idle', 'active'])
def test_rejected_codex_queue_head_is_not_retried_by_later_results(ui, delivery):
    page, state = ui
    if delivery == 'queued':
        _reject_codex_queue_head(page, state)
    else:
        _codex_selection_rejection_session(page, state, between_turns=delivery == 'idle')
        state['codex_selection_error'] = True
        page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
        page.locator('#prompt').fill('Rejected direct Fast message')
        page.locator('#send').click()
        playwright.expect(page.locator('#queue-area .queue-error')).to_have_count(1)
    # Even if the backend would accept a retry, unrelated turn results must
    # leave both the rejected tuple and its persistent explanation alone.
    state['codex_selection_error'] = False
    state['send_ok'] = True
    for number in range(2):
        page.evaluate('number => { window.emitRejectedRunEvent({type: "result", is_error: false}); window.emitRejectedRunEvent({type: "partial_text", text: "Later result " + number}); }', number)
        playwright.expect(page.locator('#transcript')).to_contain_text(f'Later result {number}')
        assert page.evaluate('window.rejectedRunSends') == 1
        playwright.expect(page.locator('#queue-area .queue-error')).to_contain_text('The captured Fast setting is no longer available.')
    assert page.evaluate('window.rejectedStreamAborts') == 0
    assert not any(path == '/api/chat' for path, _ in state['posts'])


@pytest.mark.parametrize('result_before_ack', [False, True])
def test_explicit_codex_queue_retry_keeps_the_original_settings_and_fifo(ui, result_before_ack):
    page, state = ui
    catalog = _reject_codex_queue_head(page, state)
    original_send = next(fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected')
    page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': 'shared', 'models': catalog['models']}))
    page.get_by_role('button', name='Refresh models', exact=True).click()
    playwright.expect(page.locator('#codex-model-status')).to_contain_text('Models refreshed')
    assert page.evaluate('window.rejectedRunSends') == 1
    state['hold_send'] = True
    retry = page.get_by_role('button', name='Retry queued message: First queued Fast message', exact=True)
    with page.expect_request('**/api/chat/send/codex-rejected'):
        retry.click()
    playwright.expect(page.locator('#queue-area')).to_contain_text('First queued Fast message (sending')
    assert len(state['held_sends']) == 1
    sends = [fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected']
    for key in ['message', 'queue_id', 'model', 'effort', 'service_tier', 'account_slot']:
        assert sends[1][key] == original_send[key]
    assert sends[1]['service_tier'] == 'priority'

    def finish_retried_turn():
        page.evaluate('qid => { window.emitRejectedRunEvent({type: "user_prompt", text: "First queued Fast message", queue_id: qid}); window.emitRejectedRunEvent({type: "result", is_error: false}); window.emitRejectedRunEvent({type: "partial_text", text: "Retried turn finished"}); }', original_send['queue_id'])
        playwright.expect(page.locator('#transcript')).to_contain_text('Retried turn finished')

    if result_before_ack:
        finish_retried_turn()
        playwright.expect(page.locator('#stop')).to_be_hidden()
        assert page.evaluate('window.rejectedRunSends') == 2
    else:
        state['held_sends'][0].fulfill(status=202, json={'ok': True})
        playwright.expect(page.locator('#queue-area .queue-error')).to_have_count(0)
    state['hold_send'] = False
    state['codex_selection_error'] = False
    state['send_ok'] = True
    with page.expect_response(lambda response: response.url.endswith('/api/chat/send/codex-rejected')
                              and 'Second queued Standard message' in (response.request.post_data or '')):
        if result_before_ack:
            # The acknowledgement itself must resume the queue. No new submit
            # or SSE event is available to wake the waiting Standard message.
            state['held_sends'][0].fulfill(status=202, json={'ok': True})
        else:
            finish_retried_turn()
    sends = [fields for path, fields in state['posts'] if path == '/api/chat/send/codex-rejected']
    assert len(sends) == 3 and sends[2]['message'] == 'Second queued Standard message'
    assert sends[2]['service_tier'] == 'default'
    assert page.evaluate('window.rejectedRunSends') == 3
    assert page.evaluate('window.rejectedStreamAborts') == 0
    assert page.evaluate('sessionStorage.getItem("claude-web.active-run")') == 'codex-rejected'
    assert not any(path == '/api/chat' for path, _ in state['posts'])


@pytest.mark.parametrize('accepted_first', [False, True])
def test_overlapping_codex_validation_rejection_does_not_hide_an_accepted_turn(ui, accepted_first):
    page, state = ui
    _codex_selection_rejection_session(page, state, between_turns=True)
    state['hold_send'] = True
    page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
    page.locator('#prompt').fill('Unavailable Fast attempt')
    with page.expect_request('**/api/chat/send/codex-rejected'):
        page.locator('#send').click()
    page.get_by_role('combobox', name='Speed', exact=True).select_option('default')
    page.locator('#prompt').fill('Valid Standard attempt')
    with page.expect_request('**/api/chat/send/codex-rejected'):
        page.locator('#send').click()
    page.wait_for_timeout(20)
    assert len(state['held_sends']) == 2
    rejected, accepted = state['held_sends']

    def reject():
        rejected.fulfill(status=400, json={'ok': False, 'error': 'codex_selection_unavailable', 'detail': 'Fast disappeared.'})
        playwright.expect(page.locator('#queue-area')).to_contain_text('Fast disappeared.')

    if accepted_first:
        accepted.fulfill(status=202, json={'ok': True})
        page.wait_for_timeout(20)
        reject()
    else:
        reject()
        accepted.fulfill(status=202, json={'ok': True})
    playwright.expect(page.locator('#stop')).to_be_visible()
    assert page.evaluate('window.rejectedStreamAborts') == 0
    assert not any(path == '/api/chat' for path, _ in state['posts'])


def test_two_rejected_codex_sends_restore_the_idle_run_ui(ui):
    page, state = ui
    _codex_selection_rejection_session(page, state, between_turns=True)
    state['hold_send'] = True
    page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
    for text in ['First rejected Fast attempt', 'Second rejected Fast attempt']:
        page.locator('#prompt').fill(text)
        with page.expect_request('**/api/chat/send/codex-rejected'):
            page.locator('#send').click()
    page.wait_for_timeout(20)
    assert len(state['held_sends']) == 2
    for route in reversed(state['held_sends']):
        route.fulfill(status=400, json={'ok': False, 'error': 'codex_selection_unavailable', 'detail': 'Fast disappeared.'})
    playwright.expect(page.locator('#queue-area .queue-error')).to_have_count(2)
    playwright.expect(page.locator('#stop')).to_be_hidden()
    assert page.evaluate('window.rejectedStreamAborts') == 0


def test_codex_validation_error_does_not_override_a_new_server_turn(ui):
    page, state = ui
    _codex_selection_rejection_session(page, state, between_turns=True)
    state['hold_send'] = True
    page.get_by_role('combobox', name='Speed', exact=True).select_option('priority')
    page.locator('#prompt').fill('Unavailable queued selection')
    with page.expect_request('**/api/chat/send/codex-rejected'):
        page.locator('#send').click()
    page.evaluate('window.emitRejectedRunEvent({type: "unprompted_turn", title: "Claude carried on by itself", text: "", events: []})')
    playwright.expect(page.locator('#transcript')).to_contain_text('Claude carried on by itself')
    assert len(state['held_sends']) == 1
    state['held_sends'][0].fulfill(status=400, json={'ok': False, 'error': 'codex_selection_unavailable', 'detail': 'Fast disappeared.'})
    playwright.expect(page.locator('#queue-area')).to_contain_text('Fast disappeared.')
    playwright.expect(page.locator('#stop')).to_be_visible()
    assert page.evaluate('window.rejectedStreamAborts') == 0


@pytest.mark.parametrize('event_index', [10, 11])
def test_unchecked_codex_picker_event_keeps_effort_through_refresh_and_send(ui, event_index):
    page, state = ui
    entry = codex_catalog(state)
    verified_models = json.loads(json.dumps(entry['models']))
    entry['models'][0].update(efforts=['low'], service_tiers=[])
    info = {'active': True, 'buffered_events': 10, 'next_idx': 10, 'between_turns': False, 'provider': 'codex',
            'run_id': 'codex-reconnect', 'session_id': 'saved', 'account_slot': 'shared',
            'model': 'gpt-6.2-sol', 'effort': 'low', 'service_tier': 'default'}
    _codex_reconnect(page, info)
    page.route('**/api/providers?**', lambda route: route.fulfill(status=502, json={'detail': 'Catalog unavailable'}))
    page.goto('http://local-ui.test/')
    page.wait_for_function('typeof window.emitResumeEvent === "function"', timeout=5000)
    event = {'type': 'model_changed', '_idx': event_index, 'model': 'gpt-6.2-sol', 'effort': 'ultra', 'service_tier': 'priority'}
    page.evaluate('event => { window.emitResumeEvent(event); window.emitResumeEvent({type: "partial_text", _idx: event._idx + 1, text: "New picker event received"}); }', event)
    playwright.expect(page.locator('#transcript')).to_contain_text('New picker event received')
    playwright.expect(page.get_by_role('combobox', name='Effort level', exact=True)).to_have_value('ultra')
    playwright.expect(page.get_by_role('combobox', name='Speed', exact=True)).to_have_value('priority')
    playwright.expect(page.locator('#send')).to_be_disabled()
    page.route('**/api/codex/models/refresh', lambda route: route.fulfill(json={'account_slot': 'shared', 'models': verified_models}))
    page.get_by_role('button', name='Refresh models', exact=True).click()
    playwright.expect(page.locator('#send')).to_be_enabled()
    state['send_ok'] = True
    page.locator('#prompt').fill('Use the newer picker choice')
    with page.expect_response('**/api/chat/send/codex-reconnect'):
        page.locator('#send').click()
    sent = next(fields for path, fields in state['posts'] if path == '/api/chat/send/codex-reconnect')
    for key in ['model', 'effort', 'service_tier']:
        assert sent[key] == event[key]
    assert not any(path == '/api/chat' for path, _ in state['posts'])
