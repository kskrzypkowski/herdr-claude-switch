#!/usr/bin/env python3
"""claude-switch: switch the Claude Code login on a Linux machine between your own accounts.

Modelled on realiti4/claude-swap (MIT), smaller and stricter:

- Accounts are signed in only through Claude Code's own `claude auth login`, run in a scratch
  CLAUDE_CONFIG_DIR. Tokens are never printed or logged, and go only to Anthropic: the usage
  endpoint (each saved account's 5h / 7d) and the token endpoint (a new access token for an idle
  saved account). The active login is left to Claude Code.
- A switch replaces only `claudeAiOauth` in ~/.claude/.credentials.json (MCP logins in the same
  file stay) and `oauthAccount` in ~/.claude.json, under Claude Code's own lock directories, after
  backing up the outgoing login. Any failure rolls back.
- Running sessions re-read the credential file on their next message. Claude Code stops a session
  whose account changed unless CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 was set when it started, so a
  switch refuses while such unprotected sessions run (see `protect`).
- Usage: the fleet-limits statusline cache (~/.cache/herdr-limits/claude-<account>.json) for the
  active account, the usage endpoint for the others, whichever reading is newer.

Commands: status [--json] | add NAME | login NAME | use NAME [--force] [--dry-run] | poll [--force] |
threshold NAME N|off | disable NAME | enable NAME | rename OLD NEW |
auto [--dry-run] | protect | restart-idle | priority NAME N | config KEY VALUE |
schedule add HH:MM NAME [DAYS] | schedule rm INDEX | apply JSON | timer on|off | remove NAME
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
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
USAGE = DATA / "usage.json"
CONFIG = HOME / ".config/claude-switch/config.json"
LIMITS = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "herdr-limits"
PROTECT_ENV = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
DEFAULTS = {"threshold": 90, "hysteresis": 10, "cooldown_min": 5, "return_mode": "recovered", "schedules": []}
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
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", name or ""):
        raise Refused(f"bad account name {name!r}: letters, digits, _ and -, up to 32")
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
        store = read_json(USAGE, {}) or {}
        if store.pop(account.get("accountUuid"), None) is not None:  # a new sign-in clears "sign in again"
            write_json(USAGE, store)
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
        target = read_json(slot_path(name)) or target  # `poll` may have renewed it since the read above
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


# ---------- usage of every account ----------
# Claude Code's statusline gives the active account's numbers for free (fleet-limits cache).
# Saved accounts nobody is using are read from the usage endpoint Claude Code's /usage reads,
# with each slot's own login, at most every POLL_EVERY_S. An expired access token of an idle slot
# is renewed with its refresh token first; the active login is never refreshed here (Claude Code
# does that under its own lock). This does not extend the login itself: refreshTokenExpiresAt is
# fixed at sign-in, so every account needs `login` again before that date.

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code's public OAuth client id
OAUTH_BETA = "oauth-2025-04-20"
USER_AGENT = "claude-switch/1.0"
POLL_EVERY_S = 15 * 60  # the endpoint has an hourly request budget for non-Claude-Code clients
BACKOFF_MAX_S = 3600
EXPIRY_WARN_DAYS = 5


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a bearer token never follows a redirect elsewhere
        return None


def http(url, body=None, headers=None, timeout=10):
    """(status, JSON or None, Retry-After seconds or None); status 0 for network errors."""
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST",
        headers={"User-Agent": USER_AGENT, **({} if body is None else {"Content-Type": "application/json"}), **(headers or {})})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            payload = None
        ra = (e.headers or {}).get("Retry-After") if e.headers else None
        return e.code, payload, int(ra) if ra and str(ra).isdigit() else None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None, None


def epoch(iso):
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def login_expires(slot):
    ms = (slot.get("credential") or {}).get("refreshTokenExpiresAt")
    return int(ms / 1000) if isinstance(ms, (int, float)) and ms > 0 else None


def refresh_slot(slot):
    """Renew an idle slot's access token. The refresh token works once and the answer carries its
    successor, so the slot is written before anything else, or rescued to a file if that fails."""
    cred = slot["credential"]
    if not cred.get("refreshToken"):
        return None, "relogin"
    status, data, _ = http(TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": cred["refreshToken"], "client_id": CLIENT_ID})
    if status == 200 and isinstance(data, dict) and data.get("access_token"):
        new = {**cred, "accessToken": data["access_token"],
               "expiresAt": int(time.time() * 1000) + int(data.get("expires_in") or 3600) * 1000}
        if data.get("refresh_token"):
            new["refreshToken"] = data["refresh_token"]
        if data.get("scope"):
            new["scopes"] = data["scope"].split()
        slot = {**slot, "credential": new}
        try:
            write_json(slot_path(slot["name"]), slot)
        except BaseException:
            write_json(DATA / f"rescued-{slot['name']}-{int(time.time())}.json", slot)
            raise
        event("refreshed", name=slot["name"])
        return slot, None
    err = data.get("error") if isinstance(data, dict) else None
    return None, "relogin" if err == "invalid_grant" else f"refresh-{status or 'network'}"


def cmd_poll(force=False):
    """Read the usage of saved accounts whose last reading is old, honouring backoff."""
    store = read_json(USAGE, {}) or {}
    now = time.time()
    lid = live_id()
    for s in slots():
        aid = s["account"]["accountUuid"]
        u = store.get(aid, {})
        if u.get("retry_at", 0) > now or (not force and now - u.get("fetched_at", 0) < POLL_EVERY_S):
            continue
        exp = login_expires(s)
        if exp and exp <= now:
            store[aid] = {**u, "error": "login-expired", "relogin": True}
            continue
        if aid == lid:
            cached = read_json(LIMITS / f"claude-{aid}.json", {}) or {}
            if not force and now - (cached.get("updated_at") or 0) < POLL_EVERY_S:
                continue  # the statusline is fresher and free
            cred = live()[0] or {}
            if (cred.get("expiresAt") or 0) / 1000 <= now + 60:
                continue  # Claude Code renews its own token on its next request
            token = cred.get("accessToken")
        else:
            if (s["credential"].get("expiresAt") or 0) / 1000 <= now + 60:
                with lock_dir(DATA / ".lock", wait=30):
                    s = read_json(slot_path(s["name"])) or s  # a switch may have saved a newer copy
                    if live_id() == aid:
                        continue
                    if (s["credential"].get("expiresAt") or 0) / 1000 <= now + 60:
                        s, err = refresh_slot(s)
                        if err:
                            n = u.get("failures", 0) + 1
                            store[aid] = {**u, "error": err, "relogin": err == "relogin", "failures": n,
                                          "retry_at": int(now + min(300 * 2 ** (n - 1), BACKOFF_MAX_S))}
                            continue
            token = s["credential"].get("accessToken")
        status, data, retry = http(USAGE_URL, headers={"Authorization": f"Bearer {token}", "anthropic-beta": OAUTH_BETA})
        if status == 200 and isinstance(data, dict):
            ws = {k: {"pct": float(w["utilization"]), "resets_at": epoch(w.get("resets_at"))}
                  for k in ("five_hour", "seven_day") if isinstance(w := data.get(k), dict) and w.get("utilization") is not None}
            store[aid] = {"fetched_at": int(now), "windows": ws}
        else:
            n = u.get("failures", 0) + 1
            store[aid] = {**u, "error": f"http-{status}" if status else "network", "failures": n,
                          "relogin": status == 401 and u.get("relogin", False),
                          "retry_at": int(now + min(max(retry or 0, 300 * 2 ** (n - 1)), BACKOFF_MAX_S))}
    write_json(USAGE, store)
    return store


def usage(account_id):
    """Freshest windows of one account, statusline or endpoint; windows past their reset are 0."""
    now = time.time()
    cache = read_json(LIMITS / f"claude-{account_id}.json", {}) or {}
    polled = (read_json(USAGE, {}) or {}).get(account_id, {})
    readings = []
    if cache.get("rate_limits"):
        readings.append((cache.get("updated_at") or 0, "statusline", {
            k: {"pct": w.get("used_percentage", 0), "resets_at": w.get("resets_at")}
            for k, w in cache["rate_limits"].items() if k in ("five_hour", "seven_day") and w}))
    if polled.get("windows") is not None:
        readings.append((polled.get("fetched_at") or 0, "api", polled["windows"]))
    at, source, ws = max(readings, key=lambda r: r[0]) if readings else (None, None, {})
    ws = {k: {**w, "pct": 0 if w.get("resets_at") and w["resets_at"] <= now else w["pct"]} for k, w in ws.items()}
    return {"windows": ws, "updated_at": at, "source": source, "usage_error": polled.get("error"),
            "relogin": bool(polled.get("relogin"))}


def fullest(account_id):
    """Fullest window %, or None when nothing is known about the account."""
    ws = usage(account_id)["windows"]
    return max((w["pct"] for w in ws.values()), default=None) if ws else None


def dead(slot, now=None):
    exp = login_expires(slot)
    return (exp is not None and exp <= (now or time.time())) or usage(slot["account"]["accountUuid"])["relogin"]


def due_schedules(cfg, last, now):
    """Schedules whose time fell in (last, now]: daily ones ("at", optional "days") at most a day
    back, one-off ones ("on": "YYYY-MM-DDTHH:MM", local time) once."""
    out = []
    start = max(last, now - 86400)
    for s in cfg.get("schedules", []):
        if "on" in s:
            if last < datetime.fromisoformat(s["on"]).timestamp() <= now:
                out.append(s)
            continue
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


def decide(cfg, accounts, active, last_switch, last_tick, now, used, is_dead=lambda a: False):
    """The auto rule, apart from I/O: returns (account name, reason) or (None, why not).
    accounts: slots by priority; used(id) -> fullest window % or None; is_dead(slot) -> login gone.
    1. a due schedule; 2. cooldown; 3. the active account at its threshold (or its login gone):
    the best account under its own threshold, by priority, then known before unknown, then least
    used; disabled and dead accounts never; 4. return_mode "recovered": back to the first account
    by priority once it is under its threshold - hysteresis. "drain" stays until 3."""
    if not accounts or active is None:
        return None, "no active saved account"
    pct = lambda a: used(a["account"]["accountUuid"])
    line = lambda a: a.get("threshold") or cfg["threshold"]
    hot = lambda a: (pct(a) or 0) >= line(a)
    by_name = {a["name"]: a for a in accounts}
    for s in due_schedules(cfg, last_tick, now):
        t = by_name.get(s["use"])
        if t and t["name"] != active["name"] and not hot(t) and not is_dead(t):
            return s["use"], f"schedule {s.get('on') or s['at']}"
    # a used-up account cannot answer at all, so the cooldown does not hold it
    if now - (last_switch or 0) < cfg["cooldown_min"] * 60 and (pct(active) or 0) < 100:
        return None, "cooldown"
    if hot(active) or is_dead(active):
        pool = [a for a in accounts if a["name"] != active["name"] and not a.get("disabled") and not is_dead(a) and not hot(a)]
        if pool:
            best = min(pool, key=lambda a: (-a.get("priority", 0), pct(a) is None, pct(a) or 0))
            return best["name"], ("login expired" if is_dead(active) else f"{active['name']} at {pct(active):.0f}%")
        return None, "every other account is over its threshold, disabled or signed out"
    if cfg.get("return_mode", "recovered") == "recovered":
        primary = next((a for a in accounts if not a.get("disabled") and not is_dead(a)), None)
        if primary and primary["name"] != active["name"] and primary.get("priority", 0) > active.get("priority", 0) \
                and pct(primary) is not None and pct(primary) < line(primary) - cfg["hysteresis"]:
            return primary["name"], f"back to {primary['name']}"
    return None, "nothing to do"


# Claude Code's answer when a window is used up, written to the session transcript:
# {"type":"assistant","isApiErrorMessage":true,"error":"rate_limit",... "You've hit your 5-hour limit · resets 4:20am"}
PROJECTS = CLAUDE_HOME / "projects"
RESUME_MSG = ("The Claude usage limit stopped you. claude-switch has moved this machine to another "
              "account, so continue where you left off.")


def limit_hit(line):
    """When a transcript line is Claude Code's usage-limit error: its time, else None."""
    if '"isApiErrorMessage":true' not in line or "hit your" not in line:
        return None
    try:
        e = json.loads(line)
    except ValueError:
        return None
    return epoch(e.get("timestamp")) if e.get("error") == "rate_limit" else None


def tail_lines(path, size=65536):
    with open(path, "rb") as f:
        f.seek(0, 2)
        n = f.tell()
        f.seek(max(0, n - size))
        return f.read().decode(errors="replace").splitlines()[1 if n > size else 0:]


def limit_hit_since(t):
    """Has any Claude Code session on this machine (subagents too) hit the usage limit after t?
    Readings lag, so at a 100 % threshold this is what notices the account is used up."""
    for p in PROJECTS.rglob("*.jsonl") if PROJECTS.is_dir() else []:
        try:
            if p.stat().st_mtime > t and any((limit_hit(l) or 0) > t for l in tail_lines(p)):
                return True
        except OSError:
            continue
    return False


def stopped_by_limit(cwd):
    """(uuid, time) of the limit error that ended the newest session in cwd, when it is the last
    message there; None when the session went on or the user wrote since.
    shortcut: two sessions in one folder -> only the newest is looked at."""
    d = PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", cwd)
    files = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime) if d.is_dir() else []
    for line in reversed(tail_lines(files[-1]) if files else []):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") in ("user", "assistant"):
            return (e.get("uuid"), limit_hit(line)) if limit_hit(line) else None
    return None


def resume_stopped(last_switch):
    """Ask idle Herdr Claude agents that the limit stopped before the last switch to go on.
    Each error is answered once; `hc send` refuses a terminal whose prompt has text in it."""
    try:
        terms = json.loads(subprocess.run(["hc", "ls", "--json"], capture_output=True, text=True, check=True).stdout)["terminals"]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        return
    done = state().get("resumed") or []
    for t in terms:
        if t.get("agent") != "claude-code" or t.get("status") not in ("idle", "done") or not t.get("cwd"):
            continue
        hit = stopped_by_limit(t["cwd"])
        if not hit or hit[0] in done or hit[1] >= (last_switch or 0):
            continue
        if subprocess.run(["hc", "send", t["address"], RESUME_MSG], capture_output=True).returncode == 0:
            done.append(hit[0])
            event("resumed", terminal=t["address"], cwd=t["cwd"])
            print(f"{t['address']}: resumed")
    save_state(resumed=done[-50:])


def cmd_auto(dry_run=False):
    if not dry_run:
        try:
            cmd_poll()
        except Exception as e:  # no network must not stop schedules
            event("poll-failed", error=type(e).__name__)
    cfg, st, now = config(), state(), time.time()
    last = st.get("last_tick") or now
    act = active_slot()
    used = fullest
    if act and limit_hit_since(max(st.get("last_switch") or 0, now - 3600)):
        used = lambda aid: 100.0 if aid == act["account"]["accountUuid"] else fullest(aid)
    target, why = decide(cfg, slots(), act, st.get("last_switch"), last, now, used, dead)
    if dry_run:
        print(f"would switch to {target}: {why}" if target else why)
        return 0 if target else 2
    save_state(last_tick=int(now))
    code = 2
    if target is None:
        print(why)
    else:
        try:
            cmd_use(target, reason=why)
            code = 0
        except Refused as e:
            event("blocked", to=target, reason=why, error=str(e))
            print(f"blocked: {e}")
            return 3  # one-off schedules stay for the next try
    try:
        resume_stopped(state().get("last_switch"))
    except Exception as e:  # a failed nudge must not stop the timer
        event("resume-failed", error=type(e).__name__)
    raw = read_json(CONFIG, {}) or {}
    keep = [s for s in raw.get("schedules", []) if "on" not in s or datetime.fromisoformat(s["on"]).timestamp() > now]
    if len(keep) != len(raw.get("schedules", [])):
        write_json(CONFIG, {**raw, "schedules": keep}, mode=0o644)
    return code


def cmd_status(as_json):
    act = active_slot()
    cfg = config()
    now = time.time()
    accounts = []
    for s in slots():
        p = public(s)
        exp = login_expires(s)
        accounts.append({**p, "active": bool(act and s["name"] == act["name"]), "threshold": s.get("threshold"),
                         "disabled": bool(s.get("disabled")), "login_expires_at": exp,
                         "login_warn": exp is not None and exp - now < EXPIRY_WARN_DAYS * 86400, **usage(p["id"])})
    out = {
        "active": act and act["name"],
        "live_saved": act is not None or live_id() is None,
        "accounts": accounts,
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
        flags = [f"limit {a['threshold']:g}%" if a["threshold"] else "", "disabled" if a["disabled"] else "",
                 "sign in again" if a["relogin"] else "",
                 f"login ends {datetime.fromtimestamp(a['login_expires_at']):%Y-%m-%d}" if a["login_warn"] else ""]
        print(f"{'*' if a['active'] else ' '} {a['name']:<10} p{a['priority']:<4} {a['email'] or ''}  {ws}  {' '.join(f for f in flags if f)}")
    if not out["live_saved"]:
        print("! the current login is not saved: run `claude-switch add NAME`")
    if out["unprotected"]:
        print(f"! {len(out['unprotected'])} unprotected session(s): switching would stop them")
    print(f"auto timer: {'on' if out['timer'] else 'off'}, threshold {cfg['threshold']:g}%, return {cfg['return_mode']}")


def set_slot(name, **fields):
    with lock_dir(DATA / ".lock", wait=30):
        s = read_json(slot_path(name))
        if not s:
            raise Refused(f"no saved account {name!r}")
        write_json(slot_path(name), {**s, **fields})


UNIT = """[Unit]
Description=claude-switch auto check

[Service]
Type=oneshot
ExecStart={python} {script} auto
# 2 = nothing to do; 3 = a switch was blocked, which stays a visible failure
SuccessExitStatus=2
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
    if want.get("return_mode") in ("recovered", "drain"):
        cfg["return_mode"] = want["return_mode"]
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
    """schedule add HH:MM NAME [Mon,Tue,...]  daily (or on those days)
    schedule add YYYY-MM-DDTHH:MM NAME       once, then removed
    schedule rm INDEX | schedule list"""
    cfg = read_json(CONFIG, {}) or {}
    sch = cfg.setdefault("schedules", [])
    if args[:1] == ["add"] and len(args) >= 3:
        at, name = args[1], args[2]
        if not read_json(slot_path(name)):
            raise Refused(f"no saved account {name!r}")
        if "T" in at:
            if datetime.strptime(at, "%Y-%m-%dT%H:%M").timestamp() <= time.time():
                raise Refused("that time has passed")
            sch.append({"on": at, "use": name})
        else:
            datetime.strptime(at, "%H:%M")
            days = args[3].split(",") if len(args) > 3 else None
            if days and not set(days) <= set(DAYS):
                raise Refused(f"days are {','.join(DAYS)}")
            sch.append({"at": at, "use": name, **({"days": days} if days else {})})
    elif args[:1] == ["rm"] and len(args) == 2:
        sch.pop(int(args[1]))
    elif args[:1] != ["list"]:
        raise Refused(cmd_schedule.__doc__)
    write_json(CONFIG, cfg, mode=0o644)
    for i, s in enumerate(sch):
        when = s.get("on", "").replace("T", " ") + " once" if "on" in s else f"{s['at']} {','.join(s.get('days') or ['daily'])}"
        print(f"{i}: {when} -> {s['use']}{' (Herdr Settings)' if s.get('by') == 'herdr' else ''}")

def cmd_rename(old, new):
    """Give a saved account another name; schedules follow it."""
    with lock_dir(DATA / ".lock", wait=30):
        s = read_json(slot_path(old))
        if not s:
            raise Refused(f"no saved account {old!r}")
        if slot_path(new).exists():
            raise Refused(f"{new!r} is taken")
        write_json(slot_path(new), {**s, "name": new})
        slot_path(old).unlink()
    cfg = read_json(CONFIG, {}) or {}
    if any(x["use"] == old for x in cfg.get("schedules", [])):
        cfg["schedules"] = [{**x, "use": new} if x["use"] == old else x for x in cfg["schedules"]]
        write_json(CONFIG, cfg, mode=0o644)
    if state().get("active") == old:
        save_state(active=new)
    event("renamed", frm=old, to=new)
    print(f"{old} is now {new}")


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
            set_slot(pos[0], priority=int(pos[1]))
            print(f"{pos[0]} priority {int(pos[1])}")
        elif cmd == "poll":
            store = cmd_poll(force="--force" in flags)
            for s in slots():
                u = store.get(s["account"]["accountUuid"], {})
                ws = " ".join(f"{k}:{w['pct']:.0f}%" for k, w in (u.get("windows") or {}).items())
                print(f"{s['name']}: {ws or 'no reading'}{'  ' + u['error'] if u.get('error') else ''}")
        elif cmd == "threshold" and len(pos) == 2:
            set_slot(pos[0], threshold=None if pos[1] == "off" else float(pos[1]))
            print(f"{pos[0]} threshold {pos[1]}")
        elif cmd == "rename" and len(pos) == 2:
            cmd_rename(*pos)
        elif cmd in ("disable", "enable") and len(pos) == 1:
            set_slot(pos[0], disabled=cmd == "disable")
            print(f"{pos[0]} {'out of' if cmd == 'disable' else 'back in'} rotation")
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
