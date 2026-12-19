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
cs.http = lambda *a, **k: (0, None, None)  # never reach Anthropic from a test


class FakeHttp:
    """Answers by URL and records (url, body, headers) of every call."""
    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, url, body=None, headers=None, timeout=10):
        self.calls.append((url, body, headers))
        return self.answers["token" if url == cs.TOKEN_URL else "usage"]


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

    def tearDown(self):
        cs.http = lambda *a, **k: (0, None, None)

    def test_poll_renews_idle_slot_and_saves_rotated_token_first(self):
        exp = int(time.time() * 1000) + 20 * 86400 * 1000
        cs.set_slot("backup", credential={"accountUuid": "B", "accessToken": "secret-old", "refreshToken": "secret-r1",
                                          "expiresAt": 0, "refreshTokenExpiresAt": exp})
        cs.write_json(cs.LIMITS / "claude-A.json", {"updated_at": int(time.time()), "rate_limits": {}})
        fake = FakeHttp(token=(200, {"access_token": "secret-new", "refresh_token": "secret-r2", "expires_in": 3600}, None),
                        usage=(200, {"five_hour": {"utilization": 40.0, "resets_at": "2099-01-01T00:00:00Z"},
                                     "seven_day": {"utilization": 12.5, "resets_at": None}}, None))
        cs.http = fake
        quiet(cs.cmd_poll)
        slot = cs.read_json(cs.slot_path("backup"))["credential"]
        self.assertEqual((slot["accessToken"], slot["refreshToken"], slot["refreshTokenExpiresAt"]), ("secret-new", "secret-r2", exp))
        self.assertEqual(fake.calls[0][1]["refresh_token"], "secret-r1")
        self.assertEqual(fake.calls[1][2]["Authorization"], "Bearer secret-new")
        self.assertEqual(len(fake.calls), 2, "the active account with a fresh statusline is not polled, nor refreshed")
        self.assertEqual(cs.usage("B")["windows"]["five_hour"]["pct"], 40.0)
        self.assertEqual(cs.fullest("B"), 40.0)

    def test_poll_backs_off_on_429_and_marks_dead_login(self):
        cs.set_slot("backup", credential={"accountUuid": "B", "accessToken": "secret", "refreshToken": "secret-r",
                                          "expiresAt": int(time.time() * 1000) + 3600_000})
        cs.http = FakeHttp(usage=(429, None, 1200))
        quiet(cs.cmd_poll, True)
        u = cs.read_json(cs.USAGE)["B"]
        self.assertEqual(u["error"], "http-429")
        self.assertGreaterEqual(u["retry_at"], time.time() + 1100)
        cs.http = FakeHttp(usage=(200, {}, None))
        quiet(cs.cmd_poll, True)
        self.assertEqual([c for c in cs.http.calls if c[2]["Authorization"] == "Bearer secret"], [], "no request before Retry-After")
        cs.set_slot("backup", credential={"accountUuid": "B", "refreshToken": "secret-r", "expiresAt": 0})
        cs.write_json(cs.USAGE, {})
        cs.http = FakeHttp(token=(400, {"error": "invalid_grant"}, None), usage=(0, None, None))
        quiet(cs.cmd_poll, True)
        self.assertTrue(cs.dead(cs.read_json(cs.slot_path("backup"))))
        quiet(cs.cmd_add, "backup", {"accountUuid": "B", "accessToken": "secret-B2"}, {"accountUuid": "B"}, 0)
        self.assertFalse(cs.dead(cs.read_json(cs.slot_path("backup"))), "a new sign-in clears it")

    def test_status_warns_before_the_login_ends(self):
        cs.set_slot("backup", credential={"accountUuid": "B", "refreshTokenExpiresAt": int(time.time() + 3 * 86400) * 1000})
        _, out = quiet(cs.cmd_status, True)
        rows = {a["name"]: a for a in json.loads(out)["accounts"]}
        self.assertTrue(rows["backup"]["login_warn"])
        self.assertFalse(rows["main"]["login_warn"])
        self.assertNotIn("secret", out)

    def test_rename_moves_slot_and_schedules(self):
        quiet(cs.cmd_schedule, ["add", "07:00", "backup"])
        quiet(cs.cmd_rename, "backup", "spare")
        self.assertIsNone(cs.read_json(cs.slot_path("backup")))
        self.assertEqual(cs.read_json(cs.slot_path("spare"))["account"]["accountUuid"], "B")
        self.assertEqual(cs.config()["schedules"][0]["use"], "spare")
        for bad in ("a b", "x;y", "$(id)", "../x", ""):
            with self.assertRaises(cs.Refused):
                cs.slot_path(bad)

    def test_one_off_schedule_fires_once(self):
        at = time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() + 120))
        quiet(cs.cmd_schedule, ["add", at, "backup"])
        cs.save_state(last_tick=int(time.time()))
        used, real_use, real_time, real_poll, real_resume = [], cs.cmd_use, cs.time.time, cs.cmd_poll, cs.resume_stopped
        cs.cmd_use = lambda name, **k: used.append(name)
        cs.cmd_poll = cs.resume_stopped = lambda *a, **k: None  # no network, no Herdr
        try:
            cs.time.time = lambda: real_time() + 180
            quiet(cs.cmd_auto)
            quiet(cs.cmd_auto)
        finally:
            cs.cmd_use, cs.time.time, cs.cmd_poll, cs.resume_stopped = real_use, real_time, real_poll, real_resume
        self.assertEqual(used, ["backup"])
        self.assertEqual(cs.config()["schedules"], [])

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

    spare = {"name": "spare", "priority": 0, "account": {"accountUuid": "C"}}

    def run_(self, active, use, last_switch=0, cfg=None, accounts=None, is_dead=lambda a: False):
        return cs.decide(cfg or self.cfg, accounts or [self.main, self.backup], active, last_switch, self.now - 120, self.now,
                         lambda i: use.get(i), is_dead)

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
        self.assertEqual(self.run_(self.backup, {"A": 50, "B": 10}, cfg=cfg), ("main", f"schedule {at}"))


    def test_own_threshold(self):
        main = {**self.main, "threshold": 70}
        self.assertEqual(self.run_(main, {"A": 75, "B": 10}, accounts=[main, self.backup])[0], "backup")

    def test_disabled_and_dead_accounts_are_skipped(self):
        off = {**self.backup, "disabled": True}
        accounts = [self.main, off, self.spare]
        self.assertEqual(self.run_(self.main, {"A": 95, "B": 0, "C": 50}, accounts=accounts)[0], "spare")
        self.assertIsNone(self.run_(self.main, {"A": 95, "B": 0, "C": 50}, accounts=accounts,
                                    is_dead=lambda a: a["name"] == "spare")[0])

    def test_dead_active_login_moves_on(self):
        self.assertEqual(self.run_(self.main, {"A": 10, "B": 10}, is_dead=lambda a: a["name"] == "main"),
                         ("backup", "login expired"))

    def test_known_usage_before_unknown(self):
        accounts = [self.main, self.backup, self.spare]
        self.assertEqual(self.run_(self.main, {"A": 95, "C": 30}, accounts=accounts)[0], "spare")

    def test_drain_stays_on_backup_until_it_runs_out(self):
        cfg = {**self.cfg, "return_mode": "drain"}
        self.assertIsNone(self.run_(self.backup, {"A": 0, "B": 40}, cfg=cfg)[0])
        self.assertEqual(self.run_(self.backup, {"A": 0, "B": 91}, cfg=cfg)[0], "main")

    def test_unknown_main_usage_does_not_pull_back(self):
        self.assertIsNone(self.run_(self.backup, {"B": 40})[0])

    def test_used_up_account_skips_the_cooldown(self):
        self.assertEqual(self.run_(self.main, {"A": 100, "B": 0}, last_switch=self.now - 60)[0], "backup")

    def test_threshold_100_uses_the_account_up(self):
        cfg = {**cs.DEFAULTS, "threshold": 100}
        self.assertIsNone(self.run_(self.main, {"A": 99, "B": 0}, cfg=cfg)[0])
        self.assertEqual(self.run_(self.main, {"A": 100, "B": 0}, cfg=cfg)[0], "backup")

    def test_schedule_skips_a_used_up_account(self):
        at = time.strftime("%H:%M", time.localtime(self.now - 60))
        cfg = {**cs.DEFAULTS, "schedules": [{"at": at, "use": "main"}]}
        self.assertIsNone(self.run_(self.backup, {"A": 96, "B": 40}, cfg=cfg)[0])


class LimitHit(unittest.TestCase):
    """Claude Code's usage-limit answer in a transcript, and agents it stopped."""
    cwd = "/home/me/dev/app.x"

    def line(self, at, uuid="u1", hit=True, kind="assistant"):
        e = {"type": kind, "uuid": uuid, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))}
        if hit:
            e.update(isApiErrorMessage=True, error="rate_limit",
                     message={"content": [{"type": "text", "text": "You've hit your 5-hour limit \u00b7 resets 4:20am"}]})
        return json.dumps(e, separators=(",", ":"), ensure_ascii=False)

    def setUp(self):
        self.dir = cs.PROJECTS / "-home-me-dev-app-x"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.now = int(time.time())

    def tearDown(self):
        import shutil
        shutil.rmtree(cs.PROJECTS, ignore_errors=True)

    def write(self, *lines):
        (self.dir / "s1.jsonl").write_text("\n".join(lines) + "\n")

    def test_seen_after_but_not_before(self):
        self.write(self.line(self.now - 100, hit=False, kind="user"), self.line(self.now - 50))
        self.assertTrue(cs.limit_hit_since(self.now - 60))
        self.assertFalse(cs.limit_hit_since(self.now - 40))

    def test_other_api_errors_do_not_count(self):
        self.write(self.line(self.now - 50).replace("hit your", "overloaded"))
        self.assertFalse(cs.limit_hit_since(self.now - 60))

    def test_stopped_only_while_the_error_is_last(self):
        self.write(self.line(self.now - 50), '{"type":"system","x":1}')
        self.assertEqual(cs.stopped_by_limit(self.cwd), ("u1", self.now - 50))
        self.write(self.line(self.now - 50), self.line(self.now - 10, "u2", hit=False, kind="user"))
        self.assertIsNone(cs.stopped_by_limit(self.cwd))


if __name__ == "__main__":
    unittest.main(verbosity=1)
