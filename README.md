# Claude Switch

A [Herdr](https://herdr.dev) mod and a small command-line tool for switching **your own** Claude subscriptions on a Linux machine, such as a dev server you run agents on. When the main account nears its limit, it can move to a backup account automatically. It moves back as soon as the main account recovers, or only after the backup is used up, and you can also schedule a switch daily or for one date. Running agents carry on, and each one picks up the new account with its next message.

![Claude Switch](preview.png)

## What the panel shows

For each machine that has `~/.local/bin/claude-switch`:

- Each saved account with its plan, priority, e-mail and 5h / 7d use, including accounts nobody is using right now. The active account is highlighted, and every other account has a **Use** button.
- Under each account, **limit auto / 70 % … 95 %** sets the account's own threshold; click to step through. **in rotation / paused** decides whether auto may switch to it.
- A warning a few days before an account's login ends ("Login ends in 3 days: run claude-switch login NAME there"), and a red one once it has ended or was revoked.
- A warning with **Protect** and **Restart idle ones** buttons when sessions are running that would stop on a switch (see below). Switching stays off until those sessions are protected.
- The auto-switch state, your schedules (× removes one), and the last event.
- A toast when the machine switched or a switch was blocked.

## Settings

The panel's settings are in Herdr's **Settings › Look**, in your layout's card:

- **Claude: switch accounts automatically** turns the auto timer on or off on every machine.
- **Claude: switch at** sets the threshold (80–95 %).
- **Claude: go back when main is** sets the hysteresis (5–20 points lower).
- **Claude: after switching to a backup** sets the return scheme: **Back when main recovers** (as soon as the main account is under its threshold − hysteresis, usually right after its window resets) or **Use up the backup first** (stay until the backup reaches its own threshold, then go back).
- **Claude: wait between switches** sets the cooldown (2–15 min).
- **Claude: back to main every day at** adds a daily switch back to the highest-priority account, or is Off.

Herdr lists a mod's settings only as options of the layout, so copy [`layout-options.json`](layout-options.json) into the `options` object of your own layout. The panel sends the choices to each machine with `claude-switch apply`, at once and on every refresh. When you change these values with the CLI, the next refresh puts the Settings values back. Schedules you add with the CLI stay. Without those options, the panel shows a **Turn on / Turn off** button for the timer, and the CLI decides everything else.

## How it works

```
claude-switch login backup        # Claude Code's own sign-in, in a scratch profile; the name is yours
claude-switch add main            # save the login you are using now
claude-switch priority main 100   # higher priority = the account to come back to
claude-switch protect             # let running sessions follow a switch (see below)
claude-switch use backup          # switch now
claude-switch auto --dry-run      # what auto would do now
claude-switch timer on            # systemd user timer: auto every 2 minutes
claude-switch schedule add 07:00 main Mon,Tue,Wed,Thu,Fri
claude-switch schedule add 2026-12-21T07:00 main   # once, then removed
claude-switch threshold backup 80 # this account's own threshold; `off` = the global one
claude-switch disable backup      # out of rotation (manual `use` still works); `enable` brings it back
claude-switch rename backup spare # schedules follow
claude-switch poll [--force]      # read every account's usage now
claude-switch config threshold 90 # also: hysteresis 10, cooldown_min 5 (return_mode via apply)
claude-switch status [--json]
claude-switch apply '{"auto":true,"threshold":90,"hysteresis":10,"cooldown_min":5,"return_mode":"drain","return_at":"07:00"}'
```

Account names are letters, digits, `_` and `-`, up to 32 characters.

- **A switch** replaces two things: `claudeAiOauth` in `~/.claude/.credentials.json` and `oauthAccount` in `~/.claude.json`. Every other field stays, including MCP server logins in the same file. Before writing, it saves the outgoing login back into its slot, because Claude Code rotates refresh tokens and an old copy would stop working. Any failure rolls the change back.
- **Locks**: the switch takes Claude Code's own lock directories (`~/.claude/.oauth_refresh.lock`, `~/.claude.lock`, `~/.claude.json.lock`), so it never lands in the middle of a token refresh. If Claude Code holds a lock for more than 9 s, the switch is refused; it never takes over a held lock.
- **Running sessions**: Claude Code on Linux re-reads the credential file, so a running session uses the new account from its next message. Recent versions stop a session whose account changed with "This session belongs to another account", unless the session started with `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`. `protect` adds that variable to the `env` block of `~/.claude/settings.json`, after a backup. It reaches only sessions started afterwards. `restart-idle` restarts the unprotected sessions Herdr shows as idle or done: it sends `/exit` and starts `claude` again with the session's own arguments, which already include `--resume <id>`. It leaves sessions that are working alone, and so are sessions with background work, because Claude Code asks before exiting those. Until every session is protected, `use` and `auto` refuse to switch, unless you pass `--force`.
- **Auto rule**, checked by the timer every 2 minutes:
  1. A schedule that fell due since the last check wins, daily or one-off.
  2. Nothing happens within the cooldown after a switch (5 min).
  3. When the active account's fullest window reaches its threshold (its own, else the global 90 %), or its login has ended, it moves to the best other account: not paused, still signed in, under its own threshold. Higher priority wins, then an account whose usage is known, then the least used.
  4. With **Back when main recovers**, when the highest-priority account is not active and is under its threshold − hysteresis (80 %), it moves back to it. With **Use up the backup first**, only rule 3 moves it back. An account whose usage is unknown is never returned to.
- **Usage of every account**: for the active account, the statusline cache of [Fleet Limits](https://github.com/kskrzypkowski/herdr-fleet-limits) (Claude Code's own `rate_limits`, free and fresh), when its hook is installed. For every saved account, the usage endpoint that Claude Code's `/usage` reads (`api.anthropic.com/api/oauth/usage`), called with that account's own login at most every 15 minutes, from the timer or `poll`. It backs off on errors and honours `Retry-After`. The newer reading wins. The endpoint is not documented, so it may change; then those accounts show "usage http-…" and auto treats them as unknown.
- **Access tokens of idle accounts**: an access token lasts a few hours. When a saved account that is not active needs a reading and its access token has expired, the tool renews it at Claude Code's token endpoint with that slot's refresh token. The answer replaces the refresh token, which works only once, so the slot is written before anything else, and the slot is read again under the lock before any switch. The active login is never renewed here: Claude Code does that itself.
- **Logins end**: the login itself (`refreshTokenExpiresAt`, about 30 days after sign-in) is not extended by renewing access tokens. Every account needs `claude-switch login NAME` again before that date. The panel warns 5 days ahead, and auto stops using an account whose login has ended or was revoked.

## Safety

- Sign-in happens only through Claude Code's own `claude auth login`, run with `CLAUDE_CONFIG_DIR` pointing at a temporary folder that is deleted afterwards.
- Tokens go only to Anthropic: a slot's access token to the usage endpoint, its refresh token to the token endpoint (with Claude Code's public client id). Requests do not follow redirects. Tokens are never printed or logged, and `events.jsonl` and `usage.json` hold no tokens.
- Saved logins are files in `~/.local/share/claude-switch/slots/`, mode `0600` in a `0700` folder, readable only by your user, like Claude Code's own credential file. `status --json`, which the panel reads, contains no credentials.
- It refuses to overwrite a login that is not saved in any slot, to save one account under two names, and to remove the active account.
- macOS keeps the login in the Keychain, which this tool does not touch: switching works on Linux only. The panel still lists every machine that has the tool.
- Use it only for subscriptions that are yours, and read Anthropic's [usage policy and consumer terms](https://www.anthropic.com/legal/consumer-terms) for your plan. Rotating between accounts to get past usage limits may go against them. That decision is yours.

## Install

```sh
cp -R mods/claude-switch ~/.config/herdr-app/mods/
herdr-app check ~/.config/herdr-app/mods/claude-switch
```

Add a block for it to your own layout, for example under Fleet Limits, and the options from `layout-options.json` to the layout's `options` (see Settings above):

```json
{ "id": "claude-switch", "type": "block", "content": { "mod": "claude-switch" }, "size": { "px": 220 } }
```

On each Linux machine where you want to switch (Python 3.8+, `systemctl --user` for the timer, and `hc` for `restart-idle`):

```sh
install -m 755 mods/claude-switch/claude-switch.py ~/.local/bin/claude-switch
claude-switch add main && claude-switch priority main 100
claude-switch login backup     # open the link in a private window and sign in with the other account
claude-switch protect
```

If you want the timer to keep running after you log out of the machine, turn on lingering with `loginctl enable-linger`.

## Tests

```sh
python3 mods/claude-switch/test_claude_switch.py   # Linux; runs in a throwaway HOME
```

The tests run with a fake HTTP layer. They cover: switching (MCP logins kept, rotated token saved, lock respected, unsaved login protected), `status` never containing a token, `protect`, `apply`, renewing an idle slot (the new refresh token is saved before the usage call, and the active login is not touched), backoff on 429, a revoked login cleared by a new sign-in, the expiry warning, `rename`, one-off schedules, and the auto rule (own thresholds, paused and signed-out accounts, known before unknown, both return schemes, cooldown, hysteresis).

## Credits

Modelled on [**claude-swap**](https://github.com/realiti4/claude-swap) (`cswap`) by realiti4 (MIT): slots per account, auto-switching with a threshold, cooldown and a priority account to return to, `--once`-style timer runs, the `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG` setting, and Claude Code's lock protocol as documented in its `claude_locks.py`. The usage endpoint, the token endpoint and the fact that refreshing never extends the login come from its `oauth.py`. No code is copied. This is a smaller rewrite. It refuses where cswap would take over a stale lock, never renews the active login, and adds a Herdr panel, the return schemes and restarts of idle sessions.

## License

MIT, see [LICENSE](LICENSE).
