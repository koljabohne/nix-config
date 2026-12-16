#!/usr/bin/env python3
"""Regression tests for the agent-quota and agent-run (delegate) MCP servers.

Hermetic: every test runs the real script as an MCP stdio server with HOME and
XDG_STATE_HOME pointing at a temp dir. Run: python3 scripts/tests/test_agent_mcp.py
"""

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
QUOTA = os.path.join(HERE, "..", "agent-quota")
RUN = os.path.join(HERE, "..", "agent-run")


class Server:
    def __init__(self, script, home, env_extra=None):
        env = dict(os.environ, HOME=home, XDG_STATE_HOME=os.path.join(home, "state"))
        if env_extra:
            env.update(env_extra)
        self.p = subprocess.Popen([sys.executable, script, "--mcp"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
        assert "result" in self.recv(5)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()

    def recv(self, timeout):
        r, _, _ = select.select([self.p.stdout], [], [], timeout)
        if not r:
            return None
        line = self.p.stdout.readline()
        return json.loads(line) if line else None

    def call(self, rid, name, args=None):
        self.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                   "params": {"name": name, "arguments": args or {}}})

    def close(self):
        self.p.kill()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


class QuotaTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()

    def test_null_fields_in_agy_cache_do_not_break_get_quota(self):
        # The agy statusline writes "current_usage": null when idle.
        write(os.path.join(self.home, ".gemini/antigravity-cli/quota_cache.json"),
              {"model": {"id": "g"}, "context_window": {"current_usage": None, "used_percentage": 0}})
        write(os.path.join(self.home, ".claude/quota_cache.json"),
              {"rate_limits": {"five_hour": {"used_percentage": 40}}})
        s = Server(QUOTA, self.home)
        try:
            s.call(1, "get_quota")
            r = s.recv(10)
            self.assertIn("result", r, r)
            data = json.loads(r["result"]["content"][0]["text"])
            self.assertEqual(data["claude"]["quota"]["five_hour_remaining_pct"], 60)
            self.assertEqual(data["antigravity"]["prompt_cache"]["cached_tokens"], 0)
        finally:
            s.close()

    def test_one_broken_provider_does_not_hide_the_others(self):
        write(os.path.join(self.home, ".gemini/antigravity-cli/quota_cache.json"),
              {"quota": {"gemini-5h": {"remaining_fraction": "garbage"}}})
        write(os.path.join(self.home, ".claude/quota_cache.json"),
              {"rate_limits": {"five_hour": {"used_percentage": 40}}})
        s = Server(QUOTA, self.home)
        try:
            s.call(1, "get_quota")
            r = s.recv(10)
            self.assertIn("result", r, r)
            data = json.loads(r["result"]["content"][0]["text"])
            self.assertEqual(data["claude"]["quota"]["five_hour_remaining_pct"], 60)
            self.assertIn("error", data["antigravity"])
        finally:
            s.close()

    def _make_fake_agy(self, script_body):
        bin_dir = os.path.join(self.home, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        path = os.path.join(bin_dir, "agy")
        with open(path, "w") as f:
            f.write(script_body)
        os.chmod(path, 0o755)
        return {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}

    def test_expired_agy_reset_time_falls_back_to_100_when_live_usage_unavailable(self):
        cache_path = os.path.join(self.home, ".gemini/antigravity-cli/quota_cache.json")
        write(cache_path, {
            "model": {"display_name": "Gemini 4 Neon (High)"},
            "quota": {
                "gemini-5h": {
                    "remaining_fraction": 0,
                    "reset_time": "2020-01-01T00:00:00Z",
                    "reset_in_seconds": 3600,
                },
                "gemini-weekly": {
                    "remaining_fraction": 0.42,
                    "reset_time": "2099-01-01T00:00:00Z",
                    "reset_in_seconds": 7200,
                },
            },
        })
        env = self._make_fake_agy("#!/bin/sh\nexit 1\n")
        s = Server(QUOTA, self.home, env_extra=env)
        try:
            s.call(1, "get_quota", {"agent": "antigravity"})
            data = json.loads(s.recv(10)["result"]["content"][0]["text"])
            q = data["antigravity"]["quota"]
            self.assertEqual(q["five_hour_remaining_pct"], 100.0)
            self.assertEqual(q["weekly_remaining_pct"], 42.0)
        finally:
            s.close()

        # Also verify delegate_providers no longer reports agy as exhausted.
        d = Server(RUN, self.home, env_extra=env)
        try:
            d.call(1, "delegate_providers")
            provs = {p["provider"]: p for p in json.loads(d.recv(10)["result"]["content"][0]["text"])}
            self.assertEqual(provs["agy"]["five_hour_remaining_pct"], 100.0)
            self.assertIsNone(provs["agy"]["exhausted"])
        finally:
            d.close()

    def test_stale_agy_cache_refreshes_live_and_caches_result(self):
        cache_path = os.path.join(self.home, ".gemini/antigravity-cli/quota_cache.json")
        write(cache_path, {
            "model": {"display_name": "Gemini 4 Neon (High)"},
            "quota": {
                "gemini-5h": {"remaining_fraction": 0, "reset_time": "2020-01-01T00:00:00Z"},
                "gemini-weekly": {"remaining_fraction": 0.118, "reset_time": "2020-01-01T00:00:00Z"},
            },
        })
        old = time.time() - 3600
        os.utime(cache_path, (old, old))
        count_file = os.path.join(self.home, "agy_calls.txt")
        fake_resp = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-5h", "remaining_fraction": 0.98, "reset_time": "2099-01-01T05:00:00Z"},
                    {"id": "gemini-weekly", "remaining_fraction": 0.82, "reset_time": "2099-01-07T00:00:00Z"},
                ],
            }]}},
        })
        env = self._make_fake_agy(
            f"#!/bin/sh\necho call >> '{count_file}'\nprintf '%s\\n' '{fake_resp}'\n"
        )
        s = Server(QUOTA, self.home, env_extra=env)
        try:
            for rid in (1, 2):
                s.call(rid, "get_quota", {"agent": "antigravity"})
                data = json.loads(s.recv(10)["result"]["content"][0]["text"])
                q = data["antigravity"]["quota"]
                self.assertEqual(q["five_hour_remaining_pct"], 98.0)
                self.assertEqual(q["weekly_remaining_pct"], 82.0)
        finally:
            s.close()
        with open(count_file) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_agy_live_usage_works_without_quota_cache_when_logged_in(self):
        agy_dir = os.path.join(self.home, ".gemini/antigravity-cli")
        write(os.path.join(agy_dir, "settings.json"), {"model": "Gemini 4 Neon (High)"})
        with open(os.path.join(agy_dir, "antigravity-oauth-token"), "w") as f:
            f.write("token")
        fake_resp = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-5h", "remaining_fraction": 0.95, "reset_time": "2099-01-01T05:00:00Z"},
                    {"id": "gemini-weekly", "remaining_fraction": 0.77, "reset_time": "2099-01-07T00:00:00Z"},
                ],
            }]}},
        })
        env = self._make_fake_agy(f"#!/bin/sh\nprintf '%s\\n' '{fake_resp}'\n")
        s = Server(QUOTA, self.home, env_extra=env)
        try:
            s.call(1, "get_quota", {"agent": "antigravity"})
            data = json.loads(s.recv(10)["result"]["content"][0]["text"])
            self.assertEqual(data["antigravity"]["model"], "Gemini 4 Neon (High)")
            self.assertEqual(data["antigravity"]["quota"]["five_hour_remaining_pct"], 95.0)
            self.assertEqual(data["antigravity"]["quota"]["weekly_remaining_pct"], 77.0)
        finally:
            s.close()


class DelegateTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.sleeper = subprocess.Popen(["sleep", "60"])
        # A job that stays "running" for the whole test.
        jid = "20990101-000000-aaaaaa"
        d = os.path.join(self.home, "state/agent-run/jobs", jid)
        write(os.path.join(d, "meta.json"), {
            "id": jid, "provider": "codex", "cwd": self.home, "state": "running", "created_at": time.time(),
            "started_at": time.time(), "pid": self.sleeper.pid, "runner_pid": self.sleeper.pid,
            "task_preview": "t"})
        open(os.path.join(d, ".meta.lock"), "w").close()
        self.jid = jid
        self.s = Server(RUN, self.home)

    def tearDown(self):
        self.s.close()
        self.sleeper.kill()
        self.sleeper.wait()

    def test_wait_does_not_block_other_requests(self):
        self.s.call(1, "delegate_wait", {"job_id": self.jid, "wait_s": 20})
        time.sleep(0.2)
        t = time.time()
        self.s.call(2, "delegate_list")
        r = self.s.recv(5)
        self.assertIsNotNone(r, "delegate_list blocked behind delegate_wait")
        self.assertEqual(r["id"], 2)
        self.assertLess(time.time() - t, 3)

    def test_cancelled_request_gets_no_response(self):
        # Claude Code drops the whole connection on a response to an id it already gave up on.
        self.s.call(1, "delegate_wait", {"job_id": self.jid, "wait_s": 3})
        time.sleep(0.2)
        self.s.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.s.send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        got = []
        deadline = time.time() + 6
        while time.time() < deadline:
            r = self.s.recv(deadline - time.time())
            if r is None:
                break
            got.append(r["id"])
        self.assertEqual(got, [2])

    def test_missing_job_id_gives_a_clear_error(self):
        self.s.call(1, "delegate_wait", {})
        r = self.s.recv(5)
        self.assertTrue(r["result"].get("isError"))
        self.assertIn("job_id", r["result"]["content"][0]["text"])
        self.assertIn("required", r["result"]["content"][0]["text"])


FAKE_AGY_429 = """#!/bin/sh
echo 'error: Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h14m51s.' >&2
echo 'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429)","status":"RESOURCE_EXHAUSTED","error_code":429}' >&2
exec sleep 40   # the real agy keeps retrying for minutes
"""


class QuotaErrorTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        bin_dir = os.path.join(self.home, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "agy"), "w") as f:
            f.write(FAKE_AGY_429)
        os.chmod(os.path.join(bin_dir, "agy"), 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = bin_dir + os.pathsep + self.old_path
        self.s = Server(RUN, self.home)

    def tearDown(self):
        self.s.close()
        os.environ["PATH"] = self.old_path

    def start(self, rid):
        self.s.call(rid, "delegate_start", {"provider": "agy", "task": "x", "dir": self.home})
        r = self.s.recv(10)
        return r["result"]

    def test_quota_error_ends_the_job_fast_and_blocks_the_next_start(self):
        job = json.loads(self.start(1)["content"][0]["text"])
        self.s.call(2, "delegate_wait", {"job_id": job["id"], "wait_s": 30})
        t = time.time()
        r = json.loads(self.s.recv(35)["result"]["content"][0]["text"])
        self.assertEqual(r["state"], "quota_exhausted", r)
        self.assertLess(time.time() - t, 15)
        again = self.start(3)
        self.assertTrue(again.get("isError"), again)
        self.assertIn("quota exhausted", again["content"][0]["text"])


FAKE_CODEX = r'''#!/usr/bin/env python3
"""Fake `codex exec`: reports FAKE_USED % of the 5h window used, then works until stopped."""
import json, os, signal, sys, time
argv = sys.argv[1:]
home = os.environ["HOME"]
out = argv[argv.index("-o") + 1] if "-o" in argv else None
if "resume" in argv:
    with open(os.path.join(home, "resume_calls.json"), "a") as f:
        f.write(json.dumps(argv) + "\n")
    with open(out, "w") as f:
        f.write("HANDOFF: step 1 done, step 2 open")
    sys.exit(0)
tid = "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee"
print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
d = os.path.join(home, ".codex/sessions/2099/01/01")
os.makedirs(d, exist_ok=True)
used = float(os.environ.get("FAKE_USED", "50"))
with open(os.path.join(d, f"rollout-2099-01-01T00-00-00-{tid}.jsonl"), "w") as f:
    for o in (
        {"type": "session_meta", "payload": {"id": tid, "cwd": os.getcwd(), "source": "exec"}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": "working on step 2"}]}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {}, "rate_limits": {
            "primary": {"used_percent": used, "resets_at": time.time() + 3600},
            "secondary": {"used_percent": 10.0, "resets_at": time.time() + 86400},
            "credits": {"has_credits": True}}}},
    ):
        f.write(json.dumps(o) + "\n")
if used < 90:
    with open(out, "w") as f:
        f.write("normal result")
    sys.exit(0)
signal.signal(signal.SIGINT, lambda *a: sys.exit(130))
time.sleep(40)
'''


class CodexQuotaGuardTest(unittest.TestCase):
    """A codex job near its subscription limit must stop before it spends credits."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        bin_dir = os.path.join(self.home, "bin")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "codex"), "w") as f:
            f.write(FAKE_CODEX)
        os.chmod(os.path.join(bin_dir, "codex"), 0o755)
        self.old_env = dict(os.environ)
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
        os.environ.pop("CODEX_HOME", None)

    def tearDown(self):
        self.s.close()
        os.environ.clear()
        os.environ.update(self.old_env)

    def run_job(self, used):
        os.environ["FAKE_USED"] = str(used)
        self.s = Server(RUN, self.home)
        self.s.call(1, "delegate_start", {"provider": "codex", "task": "x", "dir": self.home})
        job = json.loads(self.s.recv(10)["result"]["content"][0]["text"])
        self.s.call(2, "delegate_wait", {"job_id": job["id"], "wait_s": 30})
        t = time.time()
        res = json.loads(self.s.recv(35)["result"]["content"][0]["text"])
        return res, time.time() - t

    def resume_calls(self):
        try:
            with open(os.path.join(self.home, "resume_calls.json")) as f:
                return [json.loads(l) for l in f]
        except FileNotFoundError:
            return []

    def test_normal_run_is_untouched(self):
        res, _ = self.run_job(50)
        self.assertEqual(res["state"], "completed", res)
        self.assertEqual(res["result"], "normal result")
        self.assertEqual(self.resume_calls(), [])

    def test_near_limit_interrupts_and_asks_for_a_read_only_handoff(self):
        res, took = self.run_job(97)
        self.assertEqual(res["state"], "handoff", res)
        self.assertIn("HANDOFF: step 1 done", res["result"])
        self.assertLess(took, 20)
        (call,) = self.resume_calls()
        self.assertIn("0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee", call)
        self.assertIn('sandbox_mode="read-only"', call)
        self.s.call(3, "delegate_start", {"provider": "codex", "task": "x", "dir": self.home})
        again = self.s.recv(10)["result"]
        self.assertTrue(again.get("isError"), again)

    def test_at_limit_stops_without_another_model_turn(self):
        res, took = self.run_job(100)
        self.assertEqual(res["state"], "quota_exhausted", res)
        self.assertIn("working on step 2", res["result"])  # last agent message, recovered locally
        self.assertLess(took, 20)
        self.assertEqual(self.resume_calls(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
