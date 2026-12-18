#!/usr/bin/env python3
"""claude-switch: switch the Claude Code login on a Linux machine between your own accounts.

Modelled on realiti4/claude-swap (MIT), smaller and stricter:

- Accounts are signed in only through Claude Code's own `claude auth login`, run in a scratch
  CLAUDE_CONFIG_DIR. This tool speaks no OAuth, calls no Anthropic endpoint and never prints,
  logs or sends a token.
- A switch replaces only `claudeAiOauth` in ~/.claude/.credentials.json (MCP logins in the same
  file stay) and `oauthAccount` in ~/.claude.json, under Claude Code's own lock directories, after
  backing up the outgoing login. Any failure rolls back.
- Running sessions re-read the credential file on their next message. Claude Code stops a session
  whose account changed unless CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 was set when it started, so a
  switch refuses while such unprotected sessions run (see `protect`).
- Usage comes from the fleet-limits statusline cache (~/.cache/herdr-limits/claude-<account>.json),
  which is Claude Code's own statusline `rate_limits`.

Commands: status [--json] | add NAME | login NAME | use NAME [--force] [--dry-run] |
auto [--dry-run] | protect | restart-idle | priority NAME N | config KEY VALUE |
schedule add HH:MM NAME [DAYS] | schedule rm INDEX | apply JSON | timer on|off | remove NAME
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path.home()
CLAUDE_HOME = HOME / ".claude"
CREDS = CLAUDE_HOME / ".credentials.json"
GLOBAL_CONFIG = HOME / ".claude.json"
SETTINGS = CLAUDE_HOME / "settings.json"
DATA = HOME / ".local/share/claude-switch"
SLOTS = DATA / "slots"
STATE = DATA / "state.json"
EVENTS = DATA / "events.jsonl"
CONFIG = HOME / ".config/claude-switch/config.json"
LIMITS = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "herdr-limits"
PROTECT_ENV = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
DEFAULTS = {"threshold": 90, "hysteresis": 10, "cooldown_min": 5, "schedules": []}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
LOCK_WAIT_S = 9


class Refused(Exception):
    pass


# ---------- files ----------

def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path, data, mode=0o600):
    """Atomic write in the same folder, keeping secrets private from the first byte."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def config():
    return {**DEFAULTS, **read_json(CONFIG, {})}


def state():
    return read_json(STATE, {})


def save_state(**changes):
    write_json(STATE, {**state(), **changes})


def event(kind, **fields):
    EVENTS.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(EVENTS, "a") as f:
        f.write(json.dumps({"at": int(time.time()), "event": kind, **fields}) + "\n")


def slot_path(name):
    if not name or "/" in name or name.startswith("."):
        raise Refused(f"bad account name: {name!r}")
    return SLOTS / f"{name}.json"


def slots():
    return sorted((read_json(p) for p in SLOTS.glob("*.json")), key=lambda s: -s.get("priority", 0)) if SLOTS.exists() else []


def public(slot):
    """A slot without its credential: what status and the Herdr panel may see."""
    a = slot.get("account") or {}
    return {"name": slot["name"], "priority": slot.get("priority", 0), "id": a.get("accountUuid"),
            "email": a.get("emailAddress"), "type": a.get("organizationType"),
            "tier": a.get("userRateLimitTier") or a.get("organizationRateLimitTier")}


# ---------- Claude Code's locks ----------

@contextmanager
def lock_dir(path, wait=LOCK_WAIT_S):
    """Claude Code's proper-lockfile protocol: the lock is a directory, mkdir is the mutex.
    A held lock is waited for and never taken over: on timeout the switch is refused."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.mkdir(path)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise Refused(f"{path} is held (Claude Code is refreshing or writing); try again")
            time.sleep(0.3)
    try:
        yield
    finally:
        try:
            os.rmdir(path)
        except FileNotFoundError:
            pass


@contextmanager
def all_locks():
    # Same order as claude-swap: our own, Claude Code's credential locks, its config lock.
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    CLAUDE_HOME.mkdir(parents=True, exist_ok=True)
    with lock_dir(DATA / ".lock", wait=30), lock_dir(CLAUDE_HOME / ".oauth_refresh.lock"), \
            lock_dir(HOME / ".claude.lock"), lock_dir(HOME / ".claude.json.lock"):
        yield


# ---------- live login ----------

def live():
    """(claudeAiOauth, oauthAccount) Claude Code is using now; either may be None."""
    return (read_json(CREDS, {}) or {}).get("claudeAiOauth"), (read_json(GLOBAL_CONFIG, {}) or {}).get("oauthAccount")


def live_id():
    cred, account = live()
    return (cred or {}).get("accountUuid") or (account or {}).get("accountUuid")


def active_slot():
    lid = live_id()
    return next((s for s in slots() if (s.get("account") or {}).get("accountUuid") == lid), None) if lid else None


def write_live(cred, account):
    creds = read_json(CREDS, {}) or {}
    creds["claudeAiOauth"] = cred  # MCP logins and anything else in the file stay
    write_json(CREDS, creds)
    cfg = read_json(GLOBAL_CONFIG)
    if cfg is None:
        raise Refused(f"{GLOBAL_CONFIG} is missing or unreadable")
    cfg["oauthAccount"] = account
    write_json(GLOBAL_CONFIG, cfg)


# ---------- running sessions ----------

def sessions():
    """Claude Code processes on this machine using this login, and whether each is protected
    from the account dialog (the env var in its environment, or started after `protect`)."""
    out = []
    proc = Path("/proc")
    if not proc.exists():
        return out
    env_set = PROTECT_ENV in ((read_json(SETTINGS, {}) or {}).get("env") or {})
    since = state().get("protected_since") or 0
    now = time.time()
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
            if os.path.basename(argv[0].decode()) != "claude":
                continue
            env = dict(kv.split("=", 1) for kv in (p / "environ").read_bytes().decode(errors="replace").split("\0") if "=" in kv)
            if env.get("CLAUDE_CONFIG_DIR") or env.get("HOME") != str(HOME):
                continue
            age = int(subprocess.run(["ps", "-o", "etimes=", "-p", p.name], capture_output=True, text=True).stdout.strip() or 0)
            protected = env.get(PROTECT_ENV) == "1" or (env_set and now - age > since)
            out.append({"pid": int(p.name), "cwd": os.readlink(p / "cwd"), "started": int(now - age), "protected": protected})
        except (OSError, ValueError, UnicodeDecodeError):
            continue
    return out


# ---------- commands ----------

def cmd_add(name, cred=None, account=None, priority=None):
    """Save a login into a slot: the live one, or one `login` brought back."""
    with all_locks():
        if cred is None:
            cred, account = live()
        if not cred or not account:
            raise Refused("no Claude login to save: sign in with `claude` first")
        for s in slots():
            if s["name"] != name and (s.get("account") or {}).get("accountUuid") == account.get("accountUuid"):
                raise Refused(f"this account is already saved as {s['name']!r}")
        old = read_json(slot_path(name), {}) or {}
        if old and (old.get("account") or {}).get("accountUuid") != account.get("accountUuid"):
            raise Refused(f"{name!r} holds another account; pick another name or `remove` it first")
        write_json(slot_path(name), {"name": name, "priority": priority if priority is not None else old.get("priority", 0),
                                     "account": account, "credential": cred, "saved_at": int(time.time())})
    event("added", name=name)
    print(f"saved {name}")


def cmd_login(name, priority=None):
    """Claude Code's own sign-in, in a scratch profile, so the live login is not touched."""
    scratch = Path(tempfile.mkdtemp(prefix="claude-switch-login-"))
    try:
        print("Signing in with Claude Code's own login. Use a private browser window for the other account.")
        r = subprocess.run(["claude", "auth", "login"], env={**os.environ, "CLAUDE_CONFIG_DIR": str(scratch)})
        if r.returncode != 0:
            raise Refused("claude auth login did not finish")
        cred = (read_json(scratch / ".credentials.json", {}) or {}).get("claudeAiOauth")
        account = (read_json(scratch / ".claude.json", {}) or {}).get("oauthAccount")
        if not cred or not account:
            raise Refused("the sign-in left no Claude subscription login (an API key is not supported)")
        cmd_add(name, cred, account, priority)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def cmd_use(name, force=False, dry_run=False, reason="manual"):
    if sys.platform == "darwin":
        raise Refused("macOS keeps the login in the Keychain; claude-switch switches file logins (Linux) only")
    target = read_json(slot_path(name))
    if not target:
        raise Refused(f"no saved account {name!r}")
    tid = target["account"]["accountUuid"]
    if live_id() == tid:
        print(f"{name} is already active")
        return False
    if not force:
        unprotected = [s for s in sessions() if not s["protected"]]
        if unprotected:
            where = ", ".join(sorted({s["cwd"] for s in unprotected}))
            raise Refused(f"{len(unprotected)} Claude session(s) started without {PROTECT_ENV}=1 would stop on a "
                          f"switch ({where}). Run `claude-switch protect`, restart them when idle, or pass --force.")
    if dry_run:
        print(f"would switch to {name}")
        return False
    with all_locks():
        cred, account = live()
        outgoing = active_slot()
        # Back up the outgoing login first: Claude Code rotates refresh tokens, so the slot copy
        # must be the newest one or that account would need a new sign-in later.
        if outgoing and cred:
            write_json(slot_path(outgoing["name"]), {**outgoing, "credential": cred, "account": account or outgoing["account"],
                                                     "saved_at": int(time.time())})
        elif cred:
            raise Refused("the current login is not saved; `claude-switch add NAME` it first so it is not lost")
        try:
            write_live(target["credential"], target["account"])
        except BaseException:
            if cred:
                write_live(cred, account)
            raise
    save_state(last_switch=int(time.time()), active=name)
    event("switched", to=name, frm=outgoing and outgoing["name"], reason=reason)
    print(f"switched to {name}")
    return True


def cmd_protect():
    """Set CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 for sessions started from now on."""
    settings = read_json(SETTINGS)
    if settings is None:
        raise Refused(f"{SETTINGS} is missing or not valid JSON")
    if (settings.get("env") or {}).get(PROTECT_ENV) != "1":
        shutil.copy2(SETTINGS, SETTINGS.with_name(f"settings.json.bak-claude-switch-{int(time.time())}"))
        settings.setdefault("env", {})[PROTECT_ENV] = "1"
        write_json(SETTINGS, settings, mode=SETTINGS.stat().st_mode & 0o777)
        save_state(protected_since=int(time.time()))
        event("protected")
    left = [s for s in sessions() if not s["protected"]]
    print(f"protected; {len(left)} session(s) started earlier need a restart: " + ", ".join(s["cwd"] for s in left) if left else "protected")


def cmd_restart_idle():
    """Restart unprotected Claude sessions that Herdr shows as idle or done, with their own
    arguments, so they start protected. Sessions that are working, or that have background work
    (Claude Code then asks before exiting), are left alone."""
    terms = json.loads(subprocess.run(["hc", "ls", "--json"], capture_output=True, text=True, check=True).stdout)["terminals"]
    for s in [s for s in sessions() if not s["protected"]]:
        t = next((t for t in terms if t.get("cwd") == s["cwd"] and t.get("agent") == "claude-code"), None)
        if not t:
            print(f"{s['cwd']}: not a Herdr agent, restart it yourself")
            continue
        if t["status"] not in ("idle", "done"):
            print(f"{t['address']}: {t['status']}, left alone")
            continue
        args = Path(f"/proc/{s['pid']}/cmdline").read_bytes().split(b"\0")[1:]
        args = [a.decode() for a in args if a]
        subprocess.run(["hc", "send", t["address"], "/exit"], capture_output=True)
        for _ in range(60):
            time.sleep(0.5)
            if not Path(f"/proc/{s['pid']}").exists():
                break
            screen = subprocess.run(["hc", "read", t["address"], "--lines", "20"], capture_output=True, text=True).stdout
            if "Background work is running" in screen:
                subprocess.run(["hc", "keys", t["address"], "esc"], capture_output=True)
                print(f"{t['address']}: has background work, left running")
                break
        else:
            print(f"{t['address']}: did not exit")
            continue
        if Path(f"/proc/{s['pid']}").exists():
            continue
        time.sleep(1)
        subprocess.run(["hc", "send", "--force", t["address"], " ".join(["claude", *map(shlex.quote, args)])], capture_output=True)
        event("restarted", terminal=t["address"], cwd=s["cwd"])
        print(f"{t['address']}: restarted")


def usage(account_id):
    """Windows of one account from the statusline cache, reset windows as 0."""
    data = read_json(LIMITS / f"claude-{account_id}.json", {}) or {}
    now = time.time()
    out = {}
    for key, w in (data.get("rate_limits") or {}).items():
        if key in ("five_hour", "seven_day") and w:
            past = w.get("resets_at") is not None and w["resets_at"] <= now
            out[key] = {"pct": 0 if past else w.get("used_percentage", 0), "resets_at": w.get("resets_at")}
    return {"windows": out, "updated_at": data.get("updated_at")}


def fullest(account_id):
    ws = usage(account_id)["windows"]
    return max((w["pct"] for w in ws.values()), default=0)


def due_schedules(cfg, last, now):
    """Schedules whose time fell in (last, now]; at most a day back."""
    out = []
    start = max(last, now - 86400)
    for s in cfg.get("schedules", []):
        h, m = map(int, s["at"].split(":"))
        days = s.get("days") or DAYS
        day = datetime.fromtimestamp(start).replace(hour=h, minute=m, second=0, microsecond=0)
        for _ in range(3):
            t = day.timestamp()
            if start < t <= now and DAYS[day.weekday()] in days:
                out.append(s)
                break
            day += timedelta(days=1)
    return out


def decide(cfg, accounts, active, last_switch, last_tick, now, used):
    """The auto rule, apart from I/O: returns (account name, reason) or (None, why not).
    accounts: slots by priority; used(id) -> fullest window %."""
    if not accounts or active is None:
        return None, "no active saved account"
    by_name = {a["name"]: a for a in accounts}
    for s in due_schedules(cfg, last_tick, now):
        if s["use"] in by_name and s["use"] != active["name"]:
            return s["use"], f"schedule {s['at']}"
    if now - (last_switch or 0) < cfg["cooldown_min"] * 60:
        return None, "cooldown"
    pid = lambda a: a["account"]["accountUuid"]
    line = cfg["threshold"]
    if used(pid(active)) >= line:
        others = [a for a in accounts if a["name"] != active["name"] and used(pid(a)) < line]
        if others:
            best = sorted(others, key=lambda a: (-a.get("priority", 0), used(pid(a))))[0]
            return best["name"], f"{active['name']} at {used(pid(active)):.0f}%"
        return None, "every account is over the threshold"
    primary = accounts[0]
    if primary["name"] != active["name"] and primary.get("priority", 0) > active.get("priority", 0) \
            and used(pid(primary)) < line - cfg["hysteresis"]:
        return primary["name"], f"back to {primary['name']}"
    return None, "nothing to do"


def cmd_auto(dry_run=False):
    cfg, st, now = config(), state(), time.time()
    accounts = slots()
    target, why = decide(cfg, accounts, active_slot(), st.get("last_switch"), st.get("last_tick") or now, now, fullest)
    if not dry_run:
        save_state(last_tick=int(now))
    if target is None:
        print(why)
        return 2
    if dry_run:
        print(f"would switch to {target}: {why}")
        return 0
    try:
        cmd_use(target, reason=why)
        return 0
    except Refused as e:
        event("blocked", to=target, reason=why, error=str(e))
        print(f"blocked: {e}")
        return 3


def cmd_status(as_json):
    act = active_slot()
    cfg = config()
    out = {
        "active": act and act["name"],
        "live_saved": act is not None or live_id() is None,
        "accounts": [{**public(s), "active": s is act or (act and s["name"] == act["name"]), **usage(public(s)["id"])} for s in slots()],
        "protected": PROTECT_ENV in ((read_json(SETTINGS, {}) or {}).get("env") or {}),
        "unprotected": [s for s in sessions() if not s["protected"]],
        "timer": timer_active(),
        "config": cfg,
        "events": [json.loads(l) for l in (EVENTS.read_text().splitlines()[-10:] if EVENTS.exists() else [])],
    }
    if as_json:
        print(json.dumps(out))
        return
    for a in out["accounts"]:
        ws = " ".join(f"{k}:{v['pct']:.0f}%" for k, v in a["windows"].items()) or "no data"
        print(f"{'*' if a['active'] else ' '} {a['name']:<10} p{a['priority']:<4} {a['email'] or ''}  {ws}")
    if not out["live_saved"]:
        print("! the current login is not saved: run `claude-switch add NAME`")
    if out["unprotected"]:
        print(f"! {len(out['unprotected'])} unprotected session(s): switching would stop them")
    print(f"auto timer: {'on' if out['timer'] else 'off'}, threshold {cfg['threshold']}%")


UNIT = """[Unit]
Description=claude-switch auto check

[Service]
Type=oneshot
ExecStart={python} {script} auto
"""
TIMER = """[Unit]
Description=claude-switch auto check every 2 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
"""


def cmd_timer(on):
    units = HOME / ".config/systemd/user"
    if on:
        units.mkdir(parents=True, exist_ok=True)
        (units / "claude-switch-auto.service").write_text(UNIT.format(python=sys.executable, script=Path(__file__).resolve()))
        (units / "claude-switch-auto.timer").write_text(TIMER)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", "claude-switch-auto.timer"], check=True)
        save_state(last_tick=int(time.time()))
    else:
        subprocess.run(["systemctl", "--user", "disable", "--now", "claude-switch-auto.timer"], check=False)
    event("timer", on=on)
    print(f"auto timer {'on' if on else 'off'}")


def timer_active():
    return shutil.which("systemctl") is not None and subprocess.run(
        ["systemctl", "--user", "is-active", "claude-switch-auto.timer"], capture_output=True, text=True).stdout.strip() == "active"


def cmd_apply(spec):
    """Apply the Herdr Settings choices in one go: {"threshold", "hysteresis", "cooldown_min",
    "auto": bool, "return_at": "HH:MM" | "off"}. return_at is one daily schedule back to the
    highest-priority account, marked "by": "herdr"; schedules added by hand stay. Silent when
    nothing changes, so the panel can call it on every refresh."""
    want = json.loads(spec)
    cfg = read_json(CONFIG, {}) or {}
    before = json.dumps(cfg, sort_keys=True)
    for key in ("threshold", "hysteresis", "cooldown_min"):
        if key in want:
            cfg[key] = float(want[key])
    if "return_at" in want:
        sch = [s for s in cfg.get("schedules", []) if s.get("by") != "herdr"]
        accounts = slots()
        if want["return_at"] != "off" and accounts:
            datetime.strptime(want["return_at"], "%H:%M")
            sch.append({"at": want["return_at"], "use": accounts[0]["name"], "by": "herdr"})
        cfg["schedules"] = sch
    changed = []
    if json.dumps(cfg, sort_keys=True) != before:
        write_json(CONFIG, cfg, mode=0o644)
        event("settings", **{k: v for k, v in want.items() if k != "auto"})
        changed.append("settings")
    if "auto" in want and bool(want["auto"]) != timer_active():
        cmd_timer(bool(want["auto"]))
        changed.append("timer")
    return changed


def cmd_config(key, value):
    cfg = read_json(CONFIG, {}) or {}
    if key not in ("threshold", "hysteresis", "cooldown_min"):
        raise Refused("config keys: threshold, hysteresis, cooldown_min")
    cfg[key] = float(value)
    write_json(CONFIG, cfg, mode=0o644)
    print(f"{key} = {cfg[key]:g}")


def cmd_schedule(args):
    cfg = read_json(CONFIG, {}) or {}
    sch = cfg.setdefault("schedules", [])
    if args[:1] == ["add"] and len(args) >= 3:
        at, name = args[1], args[2]
        datetime.strptime(at, "%H:%M")
        days = args[3].split(",") if len(args) > 3 else None
        if days and not set(days) <= set(DAYS):
            raise Refused(f"days are {','.join(DAYS)}")
        if not read_json(slot_path(name)):
            raise Refused(f"no saved account {name!r}")
        sch.append({"at": at, "use": name, **({"days": days} if days else {})})
    elif args[:1] == ["rm"] and len(args) == 2:
        sch.pop(int(args[1]))
    else:
        raise Refused("schedule add HH:MM NAME [Mon,Tue,...] | schedule rm INDEX")
    write_json(CONFIG, cfg, mode=0o644)
    for i, s in enumerate(sch):
        print(f"{i}: {s['at']} {','.join(s.get('days') or ['daily'])} -> {s['use']}")


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    flags = {a for a in rest if a.startswith("--")}
    pos = [a for a in rest if not a.startswith("--")]
    try:
        if cmd == "status":
            cmd_status("--json" in flags)
        elif cmd == "add" and pos:
            cmd_add(pos[0])
        elif cmd == "login" and pos:
            cmd_login(pos[0])
        elif cmd == "use" and pos:
            cmd_use(pos[0], force="--force" in flags, dry_run="--dry-run" in flags)
        elif cmd == "auto":
            return cmd_auto(dry_run="--dry-run" in flags)
        elif cmd == "protect":
            cmd_protect()
        elif cmd == "restart-idle":
            cmd_restart_idle()
        elif cmd == "priority" and len(pos) == 2:
            s = read_json(slot_path(pos[0]))
            if not s:
                raise Refused(f"no saved account {pos[0]!r}")
            with all_locks():
                write_json(slot_path(pos[0]), {**s, "priority": int(pos[1])})
            print(f"{pos[0]} priority {int(pos[1])}")
        elif cmd == "apply" and len(pos) == 1:
            cmd_apply(pos[0])
        elif cmd == "config" and len(pos) == 2:
            cmd_config(*pos)
        elif cmd == "schedule":
            cmd_schedule(pos)
        elif cmd == "timer" and pos[:1] in (["on"], ["off"]):
            cmd_timer(pos[0] == "on")
        elif cmd == "remove" and pos:
            s = active_slot()
            if s and s["name"] == pos[0]:
                raise Refused("that account is active; switch away first")
            slot_path(pos[0]).unlink()
            print(f"removed {pos[0]}")
        else:
            print(__doc__)
            return 1
    except Refused as e:
        print(f"claude-switch: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
