"""doctor without the GPU, the LLM or the phone: those are faked."""

import contextlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from doctor import config, llm, nightly, notify, rca, sources, store, watch

# The fixture below replaces llm.session for every test; keep the real one.
REAL_SESSION = llm.session


@pytest.fixture(autouse=True)
def quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    sent = []
    monkeypatch.setattr(notify, "send", lambda title, message, **kwargs: sent.append((title, message)))
    monkeypatch.setattr(llm, "session", lambda what, wait: contextlib.nullcontext())
    return sent


OOM_LINE = ("2026-12-03T14:44:52-08:00 myhost kernel: oom-kill:constraint=CONSTRAINT_NONE,"
            "task_memcg=/user.slice/user-1000.slice/user@1000.service/app.slice/print-studio.service,task=uvicorn")


def test_crash_lines_are_recognised():
    assert sources.crash_kind("systemd[1914]: print-studio.service: A process of this unit has been killed by the OOM killer.") == "oom"
    assert sources.crash_kind("kernel: amdgpu 0000:03:00.0: [drm] device wedged, but recovered through reset") == "gpu"
    assert sources.crash_kind("systemd[1914]: print-studio.service: Failed with result 'signal'.") == "failed"


def test_an_exit_with_an_error_code_and_a_traceback_are_recognised():
    assert sources.crash_kind("systemd[1914]: web-app.service: Failed with result 'exit-code'.") == "exit"
    assert sources.crash_kind("print-studio.service: Traceback (most recent call last):") == "error"
    assert sources.crash_kind("uvicorn: GET /api/gpu 200 OK") is None


def test_an_exit_code_of_an_unwatched_service_opens_nothing(monkeypatch):
    monkeypatch.setattr(config, "WATCHED", {"print-studio"})
    collector = watch.Collector()

    collector.add(1000, "systemd[1914]: backup.service: Failed with result 'exit-code'.")

    assert collector.open == {}


def test_a_traceback_then_an_exit_becomes_one_exit_incident(monkeypatch, tmp_path, quiet):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(1000, "2026-12-07T10:00:00 print-studio.service: Traceback (most recent call last):")
    collector.add(1001, "systemd[1914]: print-studio.service: Main process exited, code=exited, status=1/FAILURE")
    collector.add(1002, "systemd[1914]: print-studio.service: Failed with result 'exit-code'.")
    collector.settle()

    names = queued(tmp_path)
    assert len(names) == 1
    incident = json.loads((tmp_path / "data" / "queue" / names[0]).read_text())
    assert incident["kind"] == "exit"
    assert quiet[0][0] == "Crash: print-studio"


def test_an_error_the_app_survived_is_reported_as_an_error(monkeypatch, tmp_path, quiet):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(1000, "2026-12-07T10:00:00 print-studio.service: Traceback (most recent call last):")
    collector.add(1001, "2026-12-07T10:00:00 print-studio.service: RuntimeError: HIP out of memory")
    collector.settle()

    incident = json.loads((tmp_path / "data" / "queue" / queued(tmp_path)[0]).read_text())
    assert incident["kind"] == "error"
    assert quiet[0][0] == "Error: print-studio"


def test_the_service_is_found_in_systemd_and_kernel_lines():
    assert sources.service_of("systemd[1914]: print-studio.service: Main process exited") == "print-studio"
    assert sources.service_of(OOM_LINE) == "print-studio"


@pytest.fixture(autouse=True)
def watch_everything(monkeypatch):
    """Most tests use made-up services; the watch-list tests set their own list."""
    monkeypatch.setattr(config, "WATCHED", {"*"})


class NoTimer:
    def __init__(self, seconds, function, args=()):
        pass

    def start(self):
        pass


def queued(tmp_path):
    folder = tmp_path / "data" / "queue"
    return sorted(path.name for path in folder.glob("*.json")) if folder.exists() else []


def test_one_crash_becomes_one_queued_incident(monkeypatch, tmp_path, quiet):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(1000, OOM_LINE)
    collector.add(1001, "systemd[1914]: print-studio.service: Failed with result 'oom-kill'.")
    collector.add(1002, "systemd[1914]: print-studio.service: Scheduled restart job")
    collector.settle()

    names = queued(tmp_path)
    assert len(names) == 1
    incident = json.loads((tmp_path / "data" / "queue" / names[0]).read_text())
    assert incident["kind"] == "oom"
    assert incident["service"] == "print-studio"
    assert len(incident["lines"]) == 3
    assert quiet[0][0] == "Crash: print-studio"


def test_a_repeat_inside_the_cooldown_is_skipped(monkeypatch, tmp_path, quiet):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(1000, OOM_LINE)
    collector.settle()
    collector.add(2000, OOM_LINE)
    collector.settle()

    assert len(queued(tmp_path)) == 1
    assert len(quiet) == 1


def test_the_cooldown_survives_a_restart_of_the_watcher(monkeypatch, tmp_path):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    first = watch.Collector()
    first.add(1000, OOM_LINE)
    first.settle()

    second = watch.Collector()
    second.add(1500, OOM_LINE)
    second.settle()

    assert len(queued(tmp_path)) == 1


def test_doctor_does_not_report_itself():
    collector = watch.Collector()

    collector.add(1000, "systemd[1914]: doctor-watch.service: Failed with result 'signal'.")

    assert collector.open == {}


def test_two_services_crashing_together_get_two_reports(monkeypatch, tmp_path):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(1000, "user@1000.service: plant-dashboard.service: Failed with result 'resources'.")
    collector.add(1001, "user@1000.service: crashtest.service: Failed with result 'signal'.")
    collector.add(1002, "user@1000.service: plant-dashboard.service: Scheduled restart job")
    collector.settle()

    assert len(queued(tmp_path)) == 2


def test_journal_entries_become_readable_lines():
    user = {"__REALTIME_TIMESTAMP": "1796337892000000", "_SYSTEMD_USER_UNIT": "print-studio.service",
            "MESSAGE": "[engine] loading text_to_image"}
    kernel = {"__REALTIME_TIMESTAMP": "1796337892000000", "_TRANSPORT": "kernel",
              "MESSAGE": [79, 117, 116]}

    assert watch.journal_line(user)[1].endswith("print-studio.service: [engine] loading text_to_image")
    assert watch.journal_line(kernel)[1].endswith("kernel: Out")


def test_docker_crashes_but_not_normal_stops():
    def event(action, code="0"):
        return {"Action": action, "time": 1000, "Actor": {"Attributes": {"name": "my-db", "exitCode": code}}}

    assert "killed by the OOM killer" in watch.docker_event_line(event("oom"))[1]
    assert "exit code 1" in watch.docker_event_line(event("die", "1"))[1]
    assert watch.docker_event_line(event("die", "0")) is None
    assert watch.docker_event_line(event("die", "143")) is None
    assert watch.docker_event_line(event("exec_die", "1")) is None


def test_a_docker_crash_is_named_after_its_container(monkeypatch, tmp_path):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()
    event = {"Action": "die", "time": 1000, "Actor": {"Attributes": {"name": "my-db", "exitCode": "1"}}}

    collector.add(*watch.docker_event_line(event))
    collector.settle()

    assert queued(tmp_path) == [time.strftime("%Y%m%d-%H%M%S", time.localtime(1000)) + "-container-my-db.json"]


def queue_one(tmp_path):
    incident = {"id": "i1", "kind": "oom", "service": "x", "first_seen": 1000, "lines": [], "attempts": 0}
    watch.write_queued(incident)
    return watch.queued_files()[0]


def test_a_finished_investigation_leaves_the_queue(monkeypatch, tmp_path):
    path = queue_one(tmp_path)
    monkeypatch.setattr(watch.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0))

    watch.investigate_one(path)

    assert watch.queued_files() == []
    assert (tmp_path / "data" / "queue" / "done" / "i1.json").exists()


def test_a_failing_investigation_is_retried_then_given_up(monkeypatch, tmp_path, quiet):
    path = queue_one(tmp_path)
    monkeypatch.setattr(watch.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1))

    watch.investigate_one(path)
    watch.investigate_one(path)
    assert watch.queued_files() == [path]

    watch.investigate_one(path)
    assert watch.queued_files() == []
    assert (tmp_path / "data" / "queue" / "failed" / "i1.json").exists()
    assert quiet[-1][0] == "Crash report failed"


class FakeJournal:
    def __init__(self, entries):
        self.stdout = [json.dumps(entry) for entry in entries]


class Stop(Exception):
    pass


def test_the_saved_place_stays_before_a_crash_until_it_is_queued(monkeypatch, tmp_path):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    monkeypatch.setattr(watch, "SAVE_POSITION_SECONDS", 0)
    entries = [
        {"__CURSOR": "c1", "__REALTIME_TIMESTAMP": "1000000000", "MESSAGE": "all fine"},
        {"__CURSOR": "c2", "__REALTIME_TIMESTAMP": "1001000000", "_TRANSPORT": "kernel",
         "MESSAGE": "Out of memory: Killed process 1 (uvicorn)"},
        {"__CURSOR": "c3", "__REALTIME_TIMESTAMP": "1002000000", "MESSAGE": "more"},
    ]
    monkeypatch.setattr(watch.subprocess, "Popen", lambda *args, **kwargs: FakeJournal(entries))
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: (_ for _ in ()).throw(Stop()))
    collector = watch.Collector()
    position = watch.Position()

    with pytest.raises(Stop):
        watch.read_journal(collector, position)

    # The machine could reboot now: the replay must start before the crash line.
    assert store.read_state()["journal_cursor"] == "c1"


def test_a_very_old_saved_place_is_not_replayed(tmp_path):
    store.write_state(journal_cursor="old", position_saved_at=time.time() - 30 * 86400)

    assert watch.Position().cursor is None


def test_a_report_the_llm_could_not_make_is_retried(monkeypatch):
    monkeypatch.setattr(rca, "evidence_for", lambda incident: "logs")

    def unreachable(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(llm, "ask", unreachable)

    assert rca.investigate({"id": "i2", "kind": "oom", "service": None, "first_seen": 1000, "lines": []}) is False


def test_json_is_found_inside_chatter():
    assert llm.find_json('Sure! {"a": 1} hope that helps') == {"a": 1}
    assert llm.find_json("no json here") == {}


def test_long_messages_are_cut_for_ntfy():
    text = "x" * 10_000

    assert len(notify.shorten(text).encode()) < 4096


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "app"
    path.mkdir()
    (path / "engine.py").write_text("NEEDED_GB = 16\n")
    for command in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start"]):
        subprocess.run(["git", "-C", str(path), *command], check=True)
    return str(path)


def fake_fix(monkeypatch, find="NEEDED_GB = 16"):
    reply = {"edits": [{"file": "engine.py", "find": find, "replace": "NEEDED_GB = 6"}],
             "explanation": "load less", "risk": "none"}
    monkeypatch.setattr(llm, "ask", lambda prompt, text, **kwargs: reply)


def branches(repo):
    return subprocess.run(["git", "-C", repo, "branch", "--list", "doctor/*"], capture_output=True, text=True).stdout


def test_a_fix_that_passes_its_tests_waits_on_a_branch(repo, monkeypatch):
    fake_fix(monkeypatch)
    monkeypatch.setattr(config, "RUN_TESTS", True)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "doctor")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "doctor@localhost")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "doctor")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "doctor@localhost")
    app = {"repo": repo, "test": "true"}

    status, details = rca.draft_fix("x1", app, {"files_to_change": ["engine.py"], "title": "less RAM"})

    assert status == "fix ready on branch doctor/x1"
    assert "doctor/x1" in branches(repo)
    assert "NEEDED_GB = 6" in details
    # The working copy the app runs from is never touched.
    assert open(f"{repo}/engine.py").read() == "NEEDED_GB = 16\n"


def test_a_fix_that_fails_its_tests_leaves_no_branch(repo, monkeypatch):
    fake_fix(monkeypatch)
    monkeypatch.setattr(config, "RUN_TESTS", True)
    app = {"repo": repo, "test": "false"}

    status, _ = rca.draft_fix("x2", app, {"files_to_change": ["engine.py"]})

    assert status == "fix drafted but its tests failed"
    assert branches(repo) == ""


def test_an_edit_that_does_not_match_is_dropped(repo, monkeypatch):
    fake_fix(monkeypatch, find="NOT IN THE FILE")

    status, _ = rca.draft_fix("x3", {"repo": repo, "test": "true"}, {"files_to_change": ["engine.py"]})

    assert status == "no fix drafted"
    assert branches(repo) == ""


def test_a_file_outside_the_repo_is_never_read(repo, monkeypatch):
    fake_fix(monkeypatch)

    status, _ = rca.draft_fix("x4", {"repo": repo, "test": "true"}, {"files_to_change": ["../../etc/passwd"]})

    assert status == "no fix drafted"


def test_tests_on_a_drafted_fix_are_off_by_default(repo, monkeypatch):
    fake_fix(monkeypatch)
    git_identity(monkeypatch)
    assert config.RUN_TESTS is False

    # "false" would fail if it ran; with the switch off it must not run at all.
    status, details = rca.draft_fix("x5", {"repo": repo, "test": "false"}, {"files_to_change": ["engine.py"]})

    assert status == "fix ready on branch doctor/x5"
    assert "tests not run" in details


def test_the_model_cannot_edit_a_file_it_was_not_shown(repo, monkeypatch, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("NEEDED_GB = 16\n")
    (Path(repo) / "other.py").write_text("NEEDED_GB = 16\n")
    for name in ("../outside.txt", str(outside), "other.py"):
        reply = {"edits": [{"file": name, "find": "NEEDED_GB = 16", "replace": "owned"}]}
        monkeypatch.setattr(llm, "ask", lambda prompt, text, reply=reply, **kwargs: reply)

        status, details = rca.draft_fix("x6", {"repo": repo, "test": ""}, {"files_to_change": ["engine.py"]})

        assert status == "no fix drafted", name
        assert "was not given" in details
    assert outside.read_text() == "NEEDED_GB = 16\n"
    assert branches(repo) == ""


def test_odd_model_answers_do_not_crash_the_analysis(repo, monkeypatch):
    reply = {"edits": "change engine.py"}
    monkeypatch.setattr(llm, "ask", lambda prompt, text, **kwargs: reply)

    status, _ = rca.draft_fix("x7", {"repo": repo, "test": ""}, {"files_to_change": "engine.py"})

    assert status == "no fix drafted"
    assert rca.as_list("engine.py") == ["engine.py"]
    assert rca.as_list(None) == []
    assert rca.as_list(["a.py", "", 3]) == ["a.py", "3"]


def git_identity(monkeypatch):
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "doctor")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "doctor@localhost")


def test_a_quiet_day_has_no_review(monkeypatch, quiet):
    monkeypatch.setattr(sources, "requests_since", lambda since: [])
    monkeypatch.setattr(sources, "warnings", lambda since, until=None: [])
    monkeypatch.setattr(llm, "ask", lambda *args, **kwargs: pytest.fail("the LLM must not run"))

    nightly.run()

    assert quiet == []


def test_a_busy_day_is_reviewed_and_kept_for_saturday(monkeypatch, quiet):
    job = {"app": "Print Studio", "when": "Wed 07:30", "kind": "auto", "words": "gold coins",
           "status": "failed", "error": "The server restarted while this ran."}
    monkeypatch.setattr(sources, "requests_since", lambda since: [job, job])
    monkeypatch.setattr(sources, "warnings", lambda since, until=None: [])
    monkeypatch.setattr(sources, "memory", lambda: "")
    reply = {"headline": "Coins failed twice", "message": "Gold coins failed twice.",
             "proposals": [{"title": "Retry killed jobs", "urgency": "critical", "kind": "automate"}]}
    monkeypatch.setattr(llm, "ask", lambda *args, **kwargs: reply)

    nightly.run()

    assert quiet == [("Nightly: Coins failed twice", "Gold coins failed twice.")]
    assert "Retry killed jobs" in store.recent("nightly", 1)[1][1]


def test_the_second_pass_reads_the_code_that_was_running(repo, monkeypatch):
    seen = []

    def fake_ask(prompt, text, **kwargs):
        seen.append(text)
        return {"root_cause": "loads to the CPU first"}

    monkeypatch.setattr(llm, "ask", fake_ask)
    first = {"root_cause": "ran out of memory", "suspect_files": ["engine.py", "../outside.py"]}

    second = rca.with_code(first, "the logs", {"repo": repo})

    assert second["root_cause"] == "loads to the CPU first"
    assert "NEEDED_GB = 16" in seen[0]
    assert "outside.py ==" not in seen[0]


def test_models_left_by_a_killed_doctor_run_are_unloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GPU_LOCK_FILE", str(tmp_path / "gpu.lock"))
    (tmp_path / "gpu.lock").write_text(json.dumps({"app": "doctor", "pid": 999999999}))
    monkeypatch.setattr(llm, "loaded_models", lambda: [config.LLM_RCA_MODEL, "someone-elses-model"])
    unloaded = []
    monkeypatch.setattr(llm, "unload_if_we_loaded_it", lambda before: unloaded.append(before))

    with REAL_SESSION("test", 0):
        pass

    # Only the other model counts as "loaded before"; ours gets unloaded.
    assert unloaded == [["someone-elses-model"]]
    assert (tmp_path / "gpu.lock").read_text() == ""


def test_the_crashed_service_brings_its_architecture_or_readme(tmp_path, monkeypatch):
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "README.md").write_text("readme")
    monkeypatch.setattr(sources, "service_folder", lambda service: str(folder))
    assert sources.service_docs("app")[1] == "readme"

    (folder / "ARCHITECTURE.md").write_text("architecture")
    assert sources.service_docs("app")[1] == "architecture"


def test_service_docs_finds_the_app_doc_above_a_helper_folder(tmp_path, monkeypatch):
    app = tmp_path / "app"
    helper = app / "comfyui"
    helper.mkdir(parents=True)
    (app / "ARCHITECTURE.md").write_text("how the app works")
    (helper / "README.md").write_text("the helper's own readme")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sources, "service_folder", lambda service: str(helper))

    name, text = sources.service_docs("app-helper")

    assert name == str(app / "ARCHITECTURE.md")
    assert text == "how the app works"


def test_only_watched_services_open_incidents(monkeypatch):
    monkeypatch.setattr(config, "WATCHED", {"print-studio", "kernel"})
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()

    collector.add(time.time(), "2026-12-03T10:00:00 plant-dashboard.service: Failed with result 'resources'.")
    collector.add(time.time(), "2026-12-03T10:00:01 docker: container my-db died with exit code 1")
    assert collector.open == {}

    collector.add(time.time(), "2026-12-03T10:00:02 print-studio.service: Failed with result 'signal'.")
    collector.add(time.time(), "2026-12-03T10:00:03 kernel: amdgpu: ring gfx_0.0.0 timeout")
    assert set(collector.open) == {"print-studio"}


def test_watch_everything_and_kernel_lines(monkeypatch):
    monkeypatch.setattr(config, "WATCHED", {"*"})
    assert config.watches("anything")
    assert config.watches(None)

    monkeypatch.setattr(config, "WATCHED", {"my-app"})
    assert not config.watches(None)
    assert sources.watched_units() == ["my-app.service"]


def test_services_command_rewrites_only_its_line(tmp_path, monkeypatch):
    from doctor import services

    env = tmp_path / ".env"
    env.write_text("NTFY_URL=https://example/topic\nDOCTOR_WATCH=print-studio\n")
    monkeypatch.setattr(services, "ENV_FILE", str(env))
    monkeypatch.setattr(services, "restart_watcher", lambda: None)
    monkeypatch.setattr(config, "WATCHED", {"print-studio"})

    services.main(["add", "my-app.service"])

    assert env.read_text() == "NTFY_URL=https://example/topic\nDOCTOR_WATCH=print-studio,my-app\n"


# ---------- health checks ----------

def health_checker(monkeypatch, answers, active=True):
    """A HealthChecker for one app whose answers come from a list (None = it answered)."""
    from doctor import health

    monkeypatch.setattr(config, "HEALTH_CHECKS", {"print-studio": "http://127.0.0.1:8000/"})
    monkeypatch.setattr(config, "HEALTH_FAILURES", 3)
    monkeypatch.setattr(health, "unit_is_active", lambda service: active)
    replies = iter(answers)
    monkeypatch.setattr(health, "problem_with", lambda url: next(replies))

    lines = []
    checker = health.HealthChecker(lambda when, line: lines.append(line), now=lambda: 1000)
    return checker, lines


def test_a_hung_app_is_reported_once_after_enough_misses(monkeypatch):
    checker, lines = health_checker(monkeypatch, ["timed out"] * 5)

    for _ in range(5):
        checker.check_once()

    assert len(lines) == 1
    assert sources.crash_kind(lines[0]) == "hang"
    assert sources.service_of(lines[0]) == "print-studio"


def test_one_slow_answer_is_not_a_hang(monkeypatch):
    checker, lines = health_checker(monkeypatch, ["timed out", "timed out", None, "timed out", "timed out"])

    for _ in range(5):
        checker.check_once()

    assert lines == []


def test_an_app_that_answers_again_is_announced(monkeypatch, quiet):
    checker, lines = health_checker(monkeypatch, ["refused", "refused", "refused", None])

    for _ in range(4):
        checker.check_once()

    assert len(lines) == 1
    assert quiet[-1][0] == "Answering again: print-studio"


def test_a_stopped_app_is_not_checked(monkeypatch):
    checker, lines = health_checker(monkeypatch, [], active=False)

    for _ in range(5):
        checker.check_once()

    assert lines == []


def test_a_health_line_becomes_a_hang_incident(monkeypatch, tmp_path, quiet):
    monkeypatch.setattr(watch.threading, "Timer", NoTimer)
    collector = watch.Collector()
    checker, _ = health_checker(monkeypatch, ["timed out"] * 3)
    checker.add_line = collector.add

    for _ in range(3):
        checker.check_once()
    collector.settle()

    incident = json.loads((tmp_path / "data" / "queue" / queued(tmp_path)[0]).read_text())
    assert incident["kind"] == "hang"
    assert incident["service"] == "print-studio"
    assert quiet[0][0] == "Not answering: print-studio"


def test_the_real_health_call_reads_a_live_server():
    import http.server
    import threading

    from doctor import health

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(500 if self.path == "/broken" else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        assert health.problem_with(f"http://127.0.0.1:{port}/missing") is None
        assert health.problem_with(f"http://127.0.0.1:{port}/broken") == "HTTP 500"
    finally:
        server.shutdown()
    assert health.problem_with(f"http://127.0.0.1:{port}/") is not None
