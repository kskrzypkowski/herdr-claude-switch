"""python3 test_claude_switch.py (Linux): claude-switch in a throwaway HOME, never the real one."""
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HOME = Path(tempfile.mkdtemp(prefix="claude-switch-test-"))
os.environ["HOME"] = str(HOME)
os.environ["XDG_CACHE_HOME"] = str(HOME / ".cache")
spec = importlib.util.spec_from_file_location("cs", Path(__file__).with_name("claude-switch.py"))
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)
assert cs.HOME == HOME, "the module must use the throwaway HOME"
cs.LOCK_WAIT_S = 0.5


def login(uuid, token):
    cs.write_json(cs.CREDS, {"mcpOAuth": {"server": "keep-me"}, "claudeAiOauth": {"accountUuid": uuid, "accessToken": token}})
    cfg = cs.read_json(cs.GLOBAL_CONFIG, {}) or {}
    cs.write_json(cs.GLOBAL_CONFIG, {**cfg, "projects": {"x": 1}, "oauthAccount": {"accountUuid": uuid, "emailAddress": f"{uuid}@x"}})


def quiet(fn, *a, **k):
    with redirect_stdout(io.StringIO()) as out:
        r = fn(*a, **k)
    return r, out.getvalue()


class Switch(unittest.TestCase):
    def setUp(self):
        import shutil
        for p in HOME.iterdir():
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        (HOME / ".claude").mkdir()
        cs.write_json(cs.SETTINGS, {"model": "opus"})
        login("A", "secret-A1")
        quiet(cs.cmd_add, "main", priority=100)
        quiet(cs.cmd_add, "backup", {"accountUuid": "B", "accessToken": "secret-B1"}, {"accountUuid": "B", "emailAddress": "B@x"}, 0)

    def test_switch_keeps_mcp_and_backs_up_rotated_token(self):
        login("A", "secret-A2")  # Claude Code rotated A's token since it was saved
        quiet(cs.cmd_use, "backup")
        creds = cs.read_json(cs.CREDS)
        self.assertEqual(creds["claudeAiOauth"]["accessToken"], "secret-B1")
        self.assertEqual(creds["mcpOAuth"], {"server": "keep-me"})
        cfg = cs.read_json(cs.GLOBAL_CONFIG)
        self.assertEqual(cfg["oauthAccount"]["accountUuid"], "B")
        self.assertEqual(cfg["projects"], {"x": 1})
        self.assertEqual(cs.read_json(cs.slot_path("main"))["credential"]["accessToken"], "secret-A2")
        self.assertEqual(oct(cs.CREDS.stat().st_mode & 0o777), "0o600")
        quiet(cs.cmd_use, "main")
        self.assertEqual(cs.read_json(cs.CREDS)["claudeAiOauth"]["accessToken"], "secret-A2")

    def test_refuses_while_claude_holds_its_lock(self):
        os.mkdir(HOME / ".claude/.oauth_refresh.lock")
        try:
            with self.assertRaises(cs.Refused):
                quiet(cs.cmd_use, "backup")
        finally:
            os.rmdir(HOME / ".claude/.oauth_refresh.lock")
        self.assertEqual(cs.live_id(), "A")
        self.assertFalse((HOME / ".claude.lock").exists(), "locks taken before the refusal are released")

    def test_refuses_to_drop_an_unsaved_login(self):
        login("C", "secret-C")
        with self.assertRaises(cs.Refused):
            quiet(cs.cmd_use, "backup")
        self.assertEqual(cs.live_id(), "C")

    def test_one_account_one_slot(self):
        with self.assertRaises(cs.Refused):
            quiet(cs.cmd_add, "again")

    def test_status_never_shows_a_token(self):
        _, out = quiet(cs.cmd_status, True)
        self.assertNotIn("secret", out)
        self.assertEqual(json.loads(out)["active"], "main")

    def test_protect_sets_env_and_keeps_settings(self):
        quiet(cs.cmd_protect)
        s = cs.read_json(cs.SETTINGS)
        self.assertEqual(s["env"][cs.PROTECT_ENV], "1")
        self.assertEqual(s["model"], "opus")

    def test_apply_sets_values_and_one_herdr_schedule(self):
        cs.write_json(cs.CONFIG, {"schedules": [{"at": "12:00", "use": "backup"}]})
        spec = json.dumps({"threshold": 85, "hysteresis": 15, "cooldown_min": 2, "return_at": "07:00"})
        self.assertEqual(cs.cmd_apply(spec), ["settings"])
        self.assertEqual(cs.cmd_apply(spec), [], "a second apply changes nothing")
        cfg = cs.config()
        self.assertEqual((cfg["threshold"], cfg["hysteresis"], cfg["cooldown_min"]), (85, 15, 2))
        self.assertEqual(cfg["schedules"], [{"at": "12:00", "use": "backup"}, {"at": "07:00", "use": "main", "by": "herdr"}])
        cs.cmd_apply(json.dumps({"return_at": "off"}))
        self.assertEqual(cs.config()["schedules"], [{"at": "12:00", "use": "backup"}])


class Decide(unittest.TestCase):
    cfg = {**cs.DEFAULTS}
    main = {"name": "main", "priority": 100, "account": {"accountUuid": "A"}}
    backup = {"name": "backup", "priority": 0, "account": {"accountUuid": "B"}}
    now = time.time()

    def run_(self, active, use, last_switch=0, cfg=None):
        return cs.decide(cfg or self.cfg, [self.main, self.backup], active, last_switch, self.now - 120, self.now, lambda i: use[i])

    def test_hot_main_goes_to_backup(self):
        self.assertEqual(self.run_(self.main, {"A": 92, "B": 10})[0], "backup")

    def test_stays_when_backup_is_hot_too(self):
        self.assertIsNone(self.run_(self.main, {"A": 95, "B": 93})[0])

    def test_back_to_main_once_it_recovers(self):
        self.assertEqual(self.run_(self.backup, {"A": 0, "B": 40})[0], "main")

    def test_hysteresis_keeps_backup_near_the_line(self):
        self.assertIsNone(self.run_(self.backup, {"A": 85, "B": 40})[0])

    def test_cooldown(self):
        self.assertIsNone(self.run_(self.main, {"A": 99, "B": 0}, last_switch=self.now - 60)[0])

    def test_schedule_wins(self):
        at = time.strftime("%H:%M", time.localtime(self.now - 60))
        cfg = {**self.cfg, "schedules": [{"at": at, "use": "main"}]}
        self.assertEqual(self.run_(self.backup, {"A": 95, "B": 10}, cfg=cfg), ("main", f"schedule {at}"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
