"""register() against a real Hermes PluginManager (pattern: hermes-agent
tests/hermes_cli/test_plugin_api_compat.py). Skipped when Hermes isn't importable."""

import json
import os
import shutil
from pathlib import Path

import pytest

hermes_plugins = pytest.importorskip("hermes_cli.plugins")
yaml = pytest.importorskip("hermes_yaml")

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(PLUGIN, home / "plugins" / "hyperactive", ignore=shutil.ignore_patterns("__pycache__"))
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": ["hyperactive"]}}))
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    manager = hermes_plugins.PluginManager()
    manager.discover_and_load()
    plugin = manager._plugins["hyperactive"]
    assert plugin.error is None and plugin.enabled
    return manager, plugin


def test_registrations_match_manifest(loaded):
    _manager, plugin = loaded
    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text())
    assert sorted(plugin.tools_registered) == sorted(manifest["provides_tools"])
    assert sorted(set(plugin.hooks_registered)) == sorted(manifest["provides_hooks"])
    assert "ha" in plugin.commands_registered


def test_plain_reply_answers_the_only_waiting_card(loaded):
    manager, plugin = loaded
    store = plugin.module.store
    conn = plugin.module._db()
    try:
        store.add_card(conn, "Pay the $40 domain renewal?", "pay", options=["pay", "skip"], stakes="money")
        conn.execute("UPDATE cards SET asked_at=?", (store.iso(store.now()),))
        conn.commit()
    finally:
        conn.close()

    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", session_id="s", user_message="hello",
                                            conversation_history=[], is_first_turn=True, model="m",
                                            platform="cli") if r]
    assert "card 1 awaits an answer" in ctx["context"]

    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", session_id="s", user_message="Skip.",
                                            conversation_history=[], is_first_turn=False, model="m",
                                            platform="cli") if r]
    assert "answers card 1" in ctx["context"] and ": skip." in ctx["context"]
    out = plugin.module._command(None, plugin.module._make_handlers(None), "why")
    assert out == "hyperactive hasn't messaged you yet."
    assert "card 1" not in plugin.module._command(None, plugin.module._make_handlers(None), "status")


def test_reaction_answers_recent_card(loaded):
    manager, plugin = loaded
    store = plugin.module.store
    conn = plugin.module._db()
    try:
        store.add_card(conn, "Move gym to 7am?", "yes")
        conn.execute("UPDATE cards SET asked_at=?", (store.iso(store.now()),))
        conn.commit()
    finally:
        conn.close()
    manager.invoke_hook("gateway_platform_event", platform="telegram", event_type="reaction",
                        payload={"emojis": ["👍"], "chat_id": "1", "message_id": "2", "thread_id": None})
    conn = plugin.module._db()
    try:
        card = store.get_card(conn, 1)
    finally:
        conn.close()
    assert (card["answer"], card["answered_by"]) == ("yes", "reaction")


def test_targeted_reply_picks_one_of_several_cards(loaded):
    manager, plugin = loaded
    store = plugin.module.store
    conn = plugin.module._db()
    try:
        store.add_card(conn, "Move gym to 7am?", "yes")
        store.add_card(conn, "Pay the $40 domain renewal?", "pay", options=["pay", "skip"], stakes="money")
        conn.execute("UPDATE cards SET asked_at=?", (store.iso(store.now()),))
        conn.commit()
    finally:
        conn.close()
    hook = dict(session_id="s", conversation_history=[], is_first_turn=False, model="m", platform="cli")
    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", user_message="yes", **hook) if r]
    assert "answers card" not in ctx["context"]  # ambiguous: two cards wait, the model decides
    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", user_message="card 2: skip", **hook) if r]
    assert "answers card 2" in ctx["context"]


def test_a_bare_yes_goes_to_a_waiting_approval_not_to_a_card(loaded, monkeypatch):
    manager, plugin = loaded
    store = plugin.module.store
    conn = plugin.module._db()
    try:
        store.add_card(conn, "Move gym to 7am?", "yes")
        conn.execute("UPDATE cards SET asked_at=?", (store.iso(store.now()),))
        conn.commit()
    finally:
        conn.close()
    hook = dict(session_id="s", conversation_history=[], is_first_turn=False, model="m", platform="cli")
    import tools.approval as approval
    import tools.approval_context as approval_context
    monkeypatch.setattr(approval_context, "get_current_session_key", lambda *a, **k: "agent:main:relay:dm:x")
    monkeypatch.setattr(approval, "has_blocking_approval", lambda key: True)
    results = [r for r in manager.invoke_hook("pre_llm_call", user_message="yes", **hook) if r]
    assert not any("answers card" in r["context"] for r in results)  # the approval owns the yes; the card stays open
    monkeypatch.setattr(approval, "has_blocking_approval", lambda key: False)
    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", user_message="yes", **hook) if r]
    assert "answers card 1" in ctx["context"]  # nothing waiting: the card takes it as before


def test_job_specs_pulse_and_brief():
    import importlib.util, sys
    spec = importlib.util.spec_from_file_location("hyperactive_under_test", PLUGIN / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    cfg = {"every": "every 5 minutes", "deliver": "telegram", "brief_at": "07:30"}
    pulse_job, wake_job, brief_job = mod._job_specs(cfg)
    assert pulse_job["no_agent"] is True and pulse_job["script"] == "hyperactive_pulse.py"
    assert wake_job == {"name": "hyperactive-wake", "schedule": "every 5 minutes", "script": "hyperactive_wake.py",
                        "no_agent": False, "prompt": mod.WAKE_PROMPT, "skills": ["hyperactive:wake"],
                        "deliver": "telegram"}
    assert brief_job == {"name": "hyperactive-brief", "schedule": "30 7 * * *", "script": "hyperactive_brief.py",
                         "no_agent": False, "prompt": mod.BRIEF_PROMPT, "skills": ["hyperactive:brief"],
                         "deliver": "telegram"}
    assert [j["name"] for j in mod._job_specs({**cfg, "brief_at": ""})] == ["hyperactive-pulse", "hyperactive-wake"]
    with pytest.raises(ValueError):
        mod._job_specs({**cfg, "brief_at": "7.30am"})
    assert mod._schedule_key("every 5 minutes") == mod._schedule_key("every 5m")


def test_card_result_states_the_configured_timing(loaded):
    # Seen with Sonnet on a 1m card_timeout: it told the user "about an hour" from the tool description.
    _manager, plugin = loaded
    low = plugin.module._card_timing("low", "1m")
    assert "re-asked 1m" in low and "applied" in low
    money = plugin.module._card_timing("money", "")
    assert "re-asked 1h" in money and "never decided" in money and "applied" not in money


# --- v2 -----------------------------------------------------------------------------------------

def test_memories_reach_the_turn_and_refresh_when_they_change(loaded):
    manager, plugin = loaded
    mod = plugin.module
    conn = mod._db()
    try:
        mod.memory.remember(conn, "Prefers short answers", "preference", 8)
    finally:
        conn.close()
    hook = dict(conversation_history=[], model="m", platform="cli")
    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", user_message="hi", session_id="a", is_first_turn=True,
                                            **hook) if r]
    assert "What you remember about the user" in ctx["context"] and "Prefers short answers" in ctx["context"]
    later = [r for r in manager.invoke_hook("pre_llm_call", user_message="and?", session_id="a",
                                            is_first_turn=False, **hook) if r]
    assert later == []  # same set: not repeated every turn
    out = json.loads(manager._plugins["hyperactive"].module._tool(
        mod._make_handlers(None)["ha_remember"])({"text": "Sister is called Ana", "importance": 7}))
    assert out["success"]
    [ctx] = [r for r in manager.invoke_hook("pre_llm_call", user_message="ok", session_id="a", is_first_turn=False,
                                            **hook) if r]
    assert "Sister is called Ana" in ctx["context"]


def test_hands_hook_runs_through_hermes(loaded):
    manager, plugin = loaded
    mod = plugin.module
    conn = mod._db()
    try:
        mod.hands.add_device(conn, "laptop", "sam@laptop.local")
    finally:
        conn.close()
    [d] = [r for r in manager.invoke_hook("pre_tool_call", tool_name="ha_device_shell",
                                          args={"device": "laptop", "command": "uptime"}, task_id="t") if r]
    assert d == {"action": "approve", "message": "hyperactive wants to run `uptime` on laptop",
                 "rule_key": d["rule_key"]}
    assert [r for r in manager.invoke_hook("pre_tool_call", tool_name="terminal", args={"command": "ls"},
                                           task_id="t") if r] == []
    manager.invoke_hook("post_tool_call", tool_name="ha_device_shell", args={"device": "laptop", "command": "uptime"},
                        result="{}", task_id="t", status="blocked", error_message="BLOCKED")
    conn = mod._db()
    try:
        assert mod.hands.recent_actions(conn, "laptop")[0]["decision"] == "not approved"
    finally:
        conn.close()


def test_device_levels_only_from_the_user(loaded, monkeypatch):
    _manager, plugin = loaded
    mod = plugin.module
    run = lambda line: mod._command(None, mod._make_handlers(None), line)  # noqa: E731
    conn = mod._db()
    try:
        mod.hands.add_device(conn, "laptop", "sam@laptop.local")
    finally:
        conn.close()
    assert "actions ask, looks ask" in run("device")
    assert run("device level laptop on") == "laptop: actions on, looks ask."  # /ha in chat: the user typed it
    monkeypatch.setattr(mod, "_IN_CLI", True)  # `hermes hyperactive ...` with no terminal (e.g. the model's shell)
    assert run("device read-level laptop on").startswith("Not changed")
    assert run("device level laptop off") == "laptop: actions off, looks ask."  # lowering is always fine
    assert "-> refused (off)" not in run("device log")
    assert not any(t["name"].startswith("ha_device_level") for t in mod.hands_tools.SCHEMAS)


def test_setup_creates_three_jobs_and_shims(loaded):
    _manager, plugin = loaded
    mod = plugin.module
    calls = []

    class Ctx:
        def get_config(self, key, default=None):
            return {"deliver": "local"}.get(key, default)

        def dispatch_tool(self, name, args):
            calls.append(args)
            if args["action"] == "list":
                return json.dumps({"jobs": []})
            return json.dumps({"success": True, "job_id": f"j{len(calls)}"})

    out = mod.ensure_pulse(Ctx())
    made = [c for c in calls if c["action"] == "create"]
    assert [c["name"] for c in made] == ["hyperactive-pulse", "hyperactive-wake", "hyperactive-brief"]
    wake = made[1]
    assert wake["no_agent"] is False and wake["skills"] == ["hyperactive:wake"] and wake["schedule"] == "every 5m"
    scripts = Path(os.environ["HERMES_HOME"]) / "scripts"
    assert sorted(p.name for p in scripts.iterdir()) == ["hyperactive_brief.py", "hyperactive_pulse.py",
                                                       "hyperactive_wake.py"]
    assert "'wake'" in (scripts / "hyperactive_wake.py").read_text()
    assert out["wake"]["created"] and out["brief"]["created"]
    saved = json.loads((mod._data_dir() / "pulse.json").read_text())
    assert saved["review_at"] == "21:00" and saved["weekly_review_day"] == "sun"


def test_cli_fallback_is_skipped_in_a_cron_session(loaded, monkeypatch):
    # In a cron run the self-heal must not change cron jobs through the `hermes cron` CLI.
    _manager, plugin = loaded
    mod = plugin.module
    cli = []
    monkeypatch.setattr(mod, "_hermes_cli", lambda *a: cli.append(a) or
                        mod.subprocess.CompletedProcess(a, 0, "", ""))

    class Ctx:
        def get_config(self, key, default=None):
            return {"deliver": "local"}.get(key, default)

        def dispatch_tool(self, name, args):
            return json.dumps({"error": f"Unknown tool: {name}"})

    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    assert mod._in_cron_session()
    assert "skipped" in mod.ensure_pulse(Ctx())
    assert "cron run" in mod.remove_pulse(Ctx())
    assert cli == []
    monkeypatch.delenv("HERMES_CRON_SESSION")
    assert not mod._in_cron_session()
    mod.ensure_pulse(Ctx())  # outside a session (`hermes hyperactive ...`) the CLI is still the way
    assert cli and cli[0][:2] == ("cron", "list")


def test_system_prompt_has_the_guide_and_devices(loaded):
    _manager, plugin = loaded
    mod = plugin.module
    conn = mod._db()
    try:
        mod.hands.add_device(conn, "tower", "sam@tower")
    finally:
        conn.close()
    text = mod._system_prompt_section(None)
    assert text.startswith("## hyperactive: how to work with this user")
    assert "- tower (not checked yet): actions ask, looks ask" in text
    assert len(text) < 4000


def test_no_reference_product_names_or_personal_data_in_the_plugin():
    banned = ("mid" + "na", "jet" + "son", "just" + "in06", "huiyun")
    for path in PLUGIN.rglob("*"):
        if path.is_file() and path.suffix in (".py", ".md", ".yaml"):
            text = path.read_text().lower()
            assert not any(b in text for b in banned), path


def test_level_settings_accept_yaml_booleans(loaded):
    # `hermes config set plugins.entries.hyperactive.settings.local_jobs on` stores YAML true.
    _manager, plugin = loaded
    level = plugin.module._level
    assert [level(v) for v in (True, False, "on", " Ask ", "OFF", None, "yes", 3)] == \
        ["on", "off", "on", "ask", "off", "ask", "ask", "ask"]


def test_a_cron_session_never_dispatches_the_cron_tool(loaded, monkeypatch):
    # The real registry hands cronjob_manage to dispatch_tool inside a cron run even when the run's
    # toolsets leave it out (cron.allow_agent_scheduling off), so the guard must come before the call.
    import tools.cronjob_tools  # noqa: F401  registers cronjob_manage, as a gateway process does
    from tools.registry import registry
    _manager, plugin = loaded
    mod = plugin.module
    monkeypatch.setattr(mod, "_hermes_cli", lambda *a: pytest.fail(f"hermes CLI called: {a}"))
    calls = []

    class Ctx:
        def get_config(self, key, default=None):
            return {"deliver": "local"}.get(key, default)

        def dispatch_tool(self, name, args):
            calls.append((name, args))
            return registry.dispatch(name, args)

    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    assert "Unknown tool" not in registry.dispatch("cronjob_manage", {"action": "list"})
    assert "skipped" in mod.ensure_pulse(Ctx())
    assert "cron run" in mod.remove_pulse(Ctx())
    assert "not changed" in mod._command(Ctx(), mod._make_handlers(Ctx()), "setup")
    assert calls == []
