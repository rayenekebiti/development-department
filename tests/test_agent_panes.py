import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
SCRIPT = ROOT / "hooks" / "agent_panes.py"
DELAY = 2.0


def wait_for(check, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def entry(kind, content, **extra):
    return {"type": kind, "message": {"content": content}, **extra}


BLOCK = entry("user", "Stop hook feedback:\nrun the tests", isMeta=True)


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class TmuxCase(unittest.TestCase):
    """Every test gets its own tmux server on a socket inside its temporary directory."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="panes-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # The private server sits where a bare `tmux` looks under TMUX_TMPDIR, so no test reaches a real one.
        sockets = self.tmp / f"tmux-{os.getuid()}"
        sockets.mkdir(mode=0o700)
        self.socket = str(sockets / "default")
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        (self.tmp / "run").mkdir(mode=0o700)
        self.env.update(TMUX_TMPDIR=str(self.tmp), HOME=str(self.tmp / "home"),
                        XDG_RUNTIME_DIR=str(self.tmp / "run"))
        self.tmux("-f", "/dev/null", "new-session", "-d", "-x", "200", "-y", "50", "sleep", "600")
        self.addCleanup(self.tmux, "kill-server")
        self.lead = self.tmux("display", "-p", "#{pane_id}")
        self.env.update(TMUX=f"{self.socket},1,0", TMUX_PANE=self.lead,
                        AGENT_PANES_DELAY=str(DELAY), AGENT_PANES_IDLE="60")
        self.session = self.tmp / "sess.jsonl"

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.socket, *args], env=self.env, check=True,
                              capture_output=True, text=True, timeout=10).stdout.strip()

    def transcript(self, agent_id):
        return self.tmp / "sess" / "subagents" / f"agent-{agent_id}.jsonl"

    def append(self, agent_id, *entries):
        path = self.transcript(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def payload(self, event, agent_id, agent_type="feature-builder"):
        data = {"hook_event_name": event, "session_id": "sess", "transcript_path": str(self.session),
                "cwd": str(self.tmp), "agent_id": agent_id, "agent_type": agent_type}
        if event == "SubagentStop":
            data["agent_transcript_path"] = str(self.transcript(agent_id))
        return json.dumps(data)

    def popen(self, stdin, env=None):
        p = subprocess.Popen([sys.executable, "-I", str(SCRIPT), "hook"], env=env or self.env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdin.write(stdin)
        p.stdin.close()
        p.stdin = None
        return p

    def finish(self, p):
        out, err = p.communicate(timeout=5)  # also proves no child keeps the hook's pipes open
        self.assertEqual((p.returncode, out, err), (0, "", ""))

    def hook(self, event, agent_id, agent_type="feature-builder"):
        self.finish(self.popen(self.payload(event, agent_id, agent_type)))

    def panes(self):
        """{agent_id: pane_id} for agent panes."""
        rows = self.tmux("list-panes", "-a", "-F", "#{@agent_id} #{pane_id}").split("\n")
        return dict(r.split(" ") for r in rows if not r.startswith(" ") and " " in r)

    def screen(self, agent_id):
        pane = self.panes().get(agent_id)
        return self.tmux("capture-pane", "-p", "-J", "-t", pane) if pane else ""

    def display(self, pane, fmt):
        return self.tmux("display", "-p", "-t", pane, fmt)

    def test_start_opens_titled_view_only_pane_without_stealing_focus(self):
        self.hook("SubagentStart", "a1")
        pane = self.panes()["a1"]
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        self.assertEqual(self.display(pane, "#{pane_title}"), "feature-builder")
        self.assertEqual(self.display(pane, "#{pane_input_off}"), "1")
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        # the transcript does not exist at SubagentStart and appears later
        self.append("a1", entry("assistant", [{"type": "text", "text": "hello from agent"},
                                              {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}}]))
        self.assertTrue(wait_for(lambda: "hello from agent" in self.screen("a1")), self.screen("a1"))
        self.assertIn("> Bash: ls -la", self.screen("a1"))

    def test_stop_closes_pane_after_the_delay(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        began = time.time()
        self.hook("SubagentStop", "a1")
        self.assertLess(time.time() - began, DELAY)
        self.assertTrue(wait_for(lambda: "finished" in self.screen("a1")))
        self.assertTrue(wait_for(lambda: "a1" not in self.panes()))
        self.assertGreaterEqual(time.time() - began, DELAY)

    def test_blocked_stop_keeps_the_pane_until_the_real_finish(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        self.hook("SubagentStop", "a1")
        pane = self.panes()["a1"]
        self.append("a1", BLOCK)
        time.sleep(DELAY + 1)
        self.assertEqual(self.panes(), {"a1": pane})
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_block_arriving_after_the_pane_closed_reopens_it(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))
        self.append("a1", BLOCK)
        self.assertTrue(wait_for(lambda: "a1" in self.panes()))
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        time.sleep(DELAY + 1)
        self.assertIn("a1", self.panes())
        self.hook("SubagentStop", "a1")
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_parallel_agents_of_one_type_get_their_own_panes(self):
        procs = [self.popen(self.payload("SubagentStart", a)) for a in ("a1", "a2", "a3")]
        for p in procs:
            self.finish(p)
        self.assertEqual(sorted(self.panes()), ["a1", "a2", "a3"])
        self.assertGreaterEqual(int(self.display(self.lead, "#{pane_width}")), 110)
        self.assertEqual(self.display(self.lead, "#{pane_height}"), "49")  # full height under the title
        self.assertEqual(self.display(self.lead, "#{pane_active}"), "1")
        heights = [int(self.display(p, "#{pane_height}")) for p in self.panes().values()]
        self.assertLessEqual(max(heights) - min(heights), 2, heights)
        self.hook("SubagentStop", "a2")
        self.assertTrue(wait_for(lambda: sorted(self.panes()) == ["a1", "a3"]))

    def test_pane_does_not_linger_when_the_stop_event_is_missed(self):
        self.env["AGENT_PANES_IDLE"] = "1"
        self.hook("SubagentStart", "a1")
        self.assertIn("a1", self.panes())
        self.assertTrue(wait_for(lambda: not self.panes()))

    def test_outside_tmux_does_nothing(self):
        for missing in ("TMUX", "TMUX_PANE"):
            env = {k: v for k, v in self.env.items() if k != missing}
            self.finish(self.popen(self.payload("SubagentStart", "a1"), env))
            self.assertEqual(self.panes(), {}, missing)

    def test_api_error_or_interrupt_without_a_stop_event_closes_the_pane(self):
        ends = {"a1": entry("assistant", [{"type": "text", "text": "API Error: 429"}], isApiErrorMessage=True),
                "a2": entry("user", [{"type": "text", "text": "[Request interrupted by user]"}]),
                "a3": entry("user", "[Request interrupted by user for tool use]")}
        for agent_id, last in ends.items():
            self.hook("SubagentStart", agent_id)
            began = time.time()
            self.append(agent_id, last)
            self.assertTrue(wait_for(lambda: agent_id not in self.panes()), agent_id)
            self.assertGreaterEqual(time.time() - began, DELAY)

    def test_activity_after_an_api_error_cancels_the_close(self):
        self.hook("SubagentStart", "a1")
        self.append("a1", entry("assistant", [{"type": "text", "text": "API Error"}], isApiErrorMessage=True))
        self.assertTrue(wait_for(lambda: "closing in" in self.screen("a1")))
        self.append("a1", entry("assistant", [{"type": "text", "text": "back again"}]))
        time.sleep(DELAY + 1)
        self.assertIn("back again", self.screen("a1"))

    def test_reviving_the_agent_after_an_api_error_cancels_the_close(self):
        self.hook("SubagentStart", "a1")
        pane = self.panes()["a1"]
        self.append("a1", entry("assistant", [{"type": "text", "text": "API Error"}], isApiErrorMessage=True))
        self.assertTrue(wait_for(lambda: "closing in" in self.screen("a1")))
        self.hook("SubagentStart", "a1")
        time.sleep(DELAY + 1)
        self.assertEqual(self.panes(), {"a1": pane})

    def test_lock_file_lives_in_a_per_user_directory(self):
        name = "agent-panes.lock"
        self.hook("SubagentStart", "a1")
        self.assertTrue((self.tmp / "run" / name).exists())
        del self.env["XDG_RUNTIME_DIR"]
        self.hook("SubagentStart", "a2")
        self.assertTrue((self.tmp / "home" / ".claude" / name).exists())
        self.assertIn("a2", self.panes())

    def test_invalid_delay_and_idle_fall_back_to_the_defaults(self):
        for agent_id, bad in (("a1", "nan"), ("a2", "inf"), ("a3", "-1"), ("a4", "1; kill-server")):
            self.env.update(AGENT_PANES_DELAY=bad, AGENT_PANES_IDLE=bad)
            self.hook("SubagentStart", agent_id)
            command = self.display(self.panes()[agent_id], "#{pane_start_command}")
            self.assertRegex(command.replace('"', ""), r" 10\.0 1800\.0$", bad)

    def test_watch_exits_when_the_lead_pane_or_server_is_gone(self):
        self.append("a1", entry("assistant", [{"type": "text", "text": "done"}]))
        for lead, socket in (("%99", self.socket), (self.lead, str(self.tmp / "no-server"))):
            run = subprocess.run([sys.executable, "-I", str(SCRIPT), "watch", str(self.transcript("a1")), "0",
                                  "a1", lead, "t"], env={**self.env, "TMUX": f"{socket},1,0"}, timeout=5)
            self.assertEqual(run.returncode, 0)

    def test_split_is_retried_when_the_chosen_pane_just_closed(self):
        self.hook("SubagentStart", "a1")
        real = shutil.which("tmux")
        shim = self.tmp / "bin" / "tmux"
        shim.parent.mkdir()
        # Before the first split, kill the pane it targets (the last argument before "--").
        shim.write_text(f"""#!/bin/sh
if [ "$1" = split-window ] && [ ! -e {self.tmp}/raced ]; then
    : > {self.tmp}/raced
    for a; do [ "$a" = -- ] && break; target=$a; done
    {real} kill-pane -t "$target"
fi
exec {real} "$@"
""")
        shim.chmod(0o755)
        self.env["PATH"] = f"{shim.parent}:{self.env['PATH']}"
        self.hook("SubagentStart", "a2")
        self.assertEqual(sorted(self.panes()), ["a2"])

    def test_bad_input_never_fails_or_opens_anything(self):
        for stdin in ("", "not json", "[]", "{}", self.payload("SubagentStart", "../../etc/x"),
                      self.payload("SubagentStart", "a;b"), self.payload("SubagentStart", 7)):
            self.finish(self.popen(stdin))
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}"), self.lead)

    def test_hostile_agent_type_is_not_executed_by_tmux(self):
        marker = self.tmp / "pwned"
        self.hook("SubagentStart", "a1", f"#(touch {marker});$(touch {marker})\x1b]0;x\x07")
        title = self.display(self.panes()["a1"], "#{pane_title}")
        self.assertNotIn("#", title)
        time.sleep(0.5)
        self.assertFalse(marker.exists())


class RenderCase(unittest.TestCase):
    def test_strips_escape_sequences_and_control_characters(self):
        from agent_panes import clean
        dirty = "a\x1b[31mred\x1b[0m\x1b]52;c;ZXZpbA==\x07b\x1bPq\x1b\\c\x9b2Jd\r\x00\x08‮e\n\tf"
        self.assertEqual(clean(dirty), "aredbcde\n f")

    def test_redacts_obvious_secrets(self):
        from agent_panes import clean, render
        fake = "Zq9" * 12  # keys are assembled here so that secret scanners ignore this file
        secrets = ["sk_" + "live_" + fake, "rk_" + "live_" + fake, "gh" + "p_" + fake, "github_" + "pat_" + fake,
                   "xox" + "b-1-" + fake, "AK" + "IA" + "ABCD" * 4, "AI" + "za" + fake, "ya" + "29." + fake]
        for secret in secrets:
            self.assertEqual(clean(f"use {secret} now"), "use [redacted] now")
        self.assertEqual(clean("gh" + "p_\x1b[0m" + fake), "[redacted]")
        value = "hunter" + "2value"
        for text in (f"Authorization: Bearer {value}", f'{{"Authorization": "Bearer {value}"}}',
                     f"Authorization: token {value}", f"password={value}", f"DB_PASSWORD: '{value}'",
                     f'{{"api_key": "{value}"}}', f'{{\\"client_secret\\": \\"{value}\\"}}',
                     f"GITHUB_TOKEN={value} make", f"--token {value}", f"?api-key={value}&x=1"):
            out = clean(text)
            self.assertNotIn(value, out, text)
            self.assertIn("[redacted]", out, text)
        for name, args in (("Bash", {"command": "x" * 130 + f" password={value}"}),
                           ("Http", {"headers": {"Authorization": f"Bearer {value}"}})):
            line = json.dumps(entry("assistant", [{"type": "tool_use", "name": name, "input": args}]))
            self.assertNotIn(value[:6], render(line)[0])
        plain = "the token count and password field are checked"
        self.assertEqual(clean(plain), plain)

    def test_secret_patterns_stay_fast_on_long_input(self):
        from agent_panes import clean
        for text in ("-" * 100000, "token" * 32000):
            began = time.time()
            clean(text)
            self.assertLess(time.time() - began, 1, text[:10])

    def test_keeps_counters_and_ordinary_words(self):
        from agent_panes import clean
        for text in ("max_tokens: 4096", '{"max_tokens": 4096}', "input_tokens=12", "TOKEN_LIMIT=5",
                     "task_live_mode"):
            self.assertEqual(clean(text), text)
        value = "Zq9" * 12
        for text in (f"ANTHROPIC_API_KEY={value}", f"access_token={value}", f"max_tokens={value}",
                     "access_token=" + "12ab", "password=" + "1234", "token=" + "123456"):
            self.assertTrue(clean(text).endswith("=[redacted]"), text)

    def test_activity_arriving_just_before_the_early_close_is_not_killed(self):
        import agent_panes
        error = json.dumps(entry("assistant", [], isApiErrorMessage=True))
        back = json.dumps(entry("assistant", []))
        # first read, re-check before the kill, next read
        reads = iter([([error], 1), ([back], 2), ([back], 2)])
        with mock.patch.dict(os.environ, TMUX_PANE="%1"), mock.patch.object(sys, "stdout"), \
                mock.patch.object(agent_panes, "tmux", return_value="") as tmux, \
                mock.patch.object(agent_panes, "new_lines", lambda *_: next(reads, ([], 2))), \
                mock.patch.object(agent_panes, "alive", side_effect=[True, True, False]) as alive:
            agent_panes.view("/nonexistent", "%0", "t", "0", "60")
        self.assertEqual(alive.call_count, 3)  # kept watching instead of closing
        kills =[c.args for c in tmux.call_args_list if "kill-pane" in " ".join(c.args)]
        self.assertEqual(kills, [("kill-pane", "-t", "%1")])  # only the one for the gone lead

    def test_renders_readable_lines_only(self):
        from agent_panes import render
        line = json.dumps(entry("assistant", [
            {"type": "thinking", "thinking": "secret"},
            {"type": "text", "text": "hi\x1b[2J"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b\nc" + "x" * 500}}]))
        text, tool = render(line)
        self.assertEqual(text, "hi")
        self.assertTrue(tool.startswith("> Read: /a/b c"), tool)
        self.assertLess(len(tool), 200)
        self.assertEqual(render(json.dumps(entry("user", [{"type": "tool_result", "content": "x"}]))), [])
        self.assertEqual(render("{broken"), [])
        self.assertEqual(render("[1]"), [])


class InstallCase(unittest.TestCase):
    def test_install_adds_both_entries_once_and_keeps_existing_ones(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        settings = home / ".claude" / "settings.json"
        settings.parent.mkdir()
        mine = {"hooks": [{"type": "command", "command": "my-own-hook"}]}
        settings.write_text(json.dumps({"model": "x", "hooks": {"SubagentStart": [mine], "SubagentStop": [mine]}}))

        def install():
            run = subprocess.run([str(ROOT / "install.sh"), "--no-plugins"], capture_output=True, text=True,
                                 env={**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            return settings.read_text()

        first = install()
        data = json.loads(first)
        command = 'python3 -I "$HOME"/.claude/hooks/team/agent_panes.py hook'
        ours = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}  # no matcher: every agent
        snippet = json.loads((ROOT / "settings" / "settings-snippet.json").read_text())["hooks"]
        start_guard = snippet["SubagentStart"][1]
        self.assertIn("test_integrity_guard.py", start_guard["hooks"][0]["command"])
        gate = snippet["SubagentStop"][0]
        self.assertIn("evidence_gate.py", gate["hooks"][0]["command"])
        self.assertEqual(data["hooks"]["SubagentStart"], [mine, ours, start_guard])
        self.assertEqual(data["hooks"]["SubagentStop"], [mine, gate, ours])
        self.assertEqual(data["model"], "x")
        self.assertEqual((home / ".claude" / "hooks" / "team" / "agent_panes.py").read_bytes(), SCRIPT.read_bytes())
        self.assertEqual(install(), first)


if __name__ == "__main__":
    unittest.main()
