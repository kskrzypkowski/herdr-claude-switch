<p align="center">
  <img src="docs/banner.png" alt="Claude Switch: switch your own Claude subscriptions on a server, without stopping agents" width="100%">
</p>

<p align="center">
  <a href="https://herdr.dev/mods"><img alt="Herdr mod" src="https://img.shields.io/badge/Herdr-mod-82aaeb?style=flat-square"></a>
  <img alt="Linux" src="https://img.shields.io/badge/switches%20on-Linux-555?style=flat-square">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-3776ab?style=flat-square">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-2ea44f?style=flat-square">
  <a href="LICENSE"><img alt="MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
</p>

You run coding agents on a dev server and have two (or more) Claude subscriptions. When the main one hits its 5-hour or weekly limit, **Claude Switch** moves Claude Code to a backup account. When the main account resets, it moves back. Running agents carry on, and each one uses the new account from its next message.

It has two parts: a small, dependency-free CLI on the server, `claude-switch`, and a [Herdr](https://herdr.dev) panel that shows every account and lets you switch with one click.

## Features

| | |
|---|---|
| ⚡ **Switch without restarts** | Running Claude Code sessions follow the switch from their next message. Unprotected sessions are detected and restarted only when idle. |
| 🔁 **Automatic, both ways** | Switches away at your threshold. Comes back as soon as the main account recovers, or after the backup is used up. You choose. |
| 📊 **Usage of every account** | 5-hour and weekly use of each saved account, not just the one in use, so auto never jumps to an account that is already spent. |
| 🎚️ **Per-account rules** | An account's own threshold, priority, and a pause switch that keeps auto away from it. |
| 💯 **Use it to 100 %** | At a 100 % threshold the switch follows the first "You've hit your limit" answer, and the agents it stopped are told to go on, on the new account. |
| ⏰ **Schedules** | A daily return to main (for example 06:00) and one-off switches on a date. Never to an account that is used up or signed out. |
| 🔔 **Login expiry alerts** | Each login ends about 30 days after sign-in. The panel warns 5 days ahead. |
| 🛡️ **Careful with your login** | Claude Code's own locks, the outgoing login is saved first, rollback on failure, no tokens in logs or status. |
| 🧩 **Settings in Herdr** | Everything above is also in Herdr's Settings › Look. |

## Screenshots

<table>
  <tr>
    <td valign="top" width="38%"><img src="docs/panel.png" alt="Claude accounts panel"><br><sub>Both accounts with their 5h / 7d use. <b>Use</b> switches; <b>limit</b> and <b>in rotation</b> set per-account rules.</sub></td>
    <td valign="top"><img src="docs/settings.png" alt="Settings in Herdr"><br><sub>Herdr's Settings › Look: auto switching, threshold, how to come back, cooldown, daily return.</sub></td>
  </tr>
</table>

## How auto switching works

```mermaid
stateDiagram-v2
    direction LR
    [*] --> main
    main --> backup: main reaches its limit
    backup --> main: "Back when main recovers" - main has room again
    backup --> main: "Use up the backup first" - backup reaches its limit
    backup --> main: a schedule (daily or one date)
```

A systemd user timer runs `claude-switch auto` every 2 minutes:

1. A schedule that fell due since the last check wins, daily or one-off, unless its account is over its threshold or signed out.
2. Nothing happens within the cooldown after a switch (5 min), unless the active account is used up.
3. When the active account's fullest window reaches its threshold (its own, else the global 90 %), or its login has ended, it moves to the best other account: not paused, still signed in, under its own threshold. Higher priority wins, then an account whose usage is known, then the least used.
4. With **Back when main recovers**, when the highest-priority account is not active and is under its threshold − hysteresis (80 %), it moves back to it, usually within 2 minutes of its reset. With **Use up the backup first**, only rule 3 moves it back. An account whose usage is unknown is never returned to.

**Used up**: usage readings lag a little, so the timer also reads the tail of recent Claude Code transcripts on the machine. A "You've hit your … limit" answer since the last switch counts as 100 %. After a switch, an idle Herdr agent whose last message is that answer gets one message asking it to continue. Agents with text in their prompt are left alone. That makes a threshold of 100 % practical: each account is used to the end, and work stops for at most one timer tick.

`claude-switch auto --dry-run` tells you what it would do right now.

## Quick start

**1. Herdr panel** (on the computer running Herdr):

```sh
git clone https://github.com/kskrzypkowski/herdr-claude-switch
cp -R herdr-claude-switch/mods/claude-switch ~/.config/herdr-app/mods/
herdr-app check ~/.config/herdr-app/mods/claude-switch
```

Add the block to your own layout (Herdr's shipped layouts are read-only: `herdr-app do layout.clone '{"name":"main","as":"my-layout"}'`). Also add the options from [`layout-options.json`](layout-options.json) to the layout's `options` object, so the settings show up in Settings › Look:

```json
{ "id": "claude-switch", "type": "block", "content": { "mod": "claude-switch" }, "size": { "px": 240 } }
```

**2. The CLI** (on each Linux machine where agents run; needs Python 3.8+, plus `systemctl --user` for the timer and `hc` for restarts):

```sh
install -m 755 herdr-claude-switch/mods/claude-switch/claude-switch.py ~/.local/bin/claude-switch
claude-switch add main && claude-switch priority main 100   # the login you use now
claude-switch login backup                                   # sign in the other account; any name you like
claude-switch protect                                        # let new sessions follow a switch
```

`login` runs Claude Code's own sign-in. Open the link in a private browser window and sign in with the other account. To keep the timer running after you log out of the machine, run `loginctl enable-linger`.

**3. Recommended:** install the statusline hook from [Fleet Limits](https://github.com/kskrzypkowski/herdr-fleet-limits). The active account's numbers then come straight from Claude Code after every answer.

## CLI

```text
$ claude-switch status
* main       p100  you@example.com   five_hour:42% seven_day:61%
  backup     p0    you@work.example  five_hour:12% seven_day:23%
auto timer: on, threshold 95%, return recovered
```

```sh
claude-switch use backup                 # switch now (refuses while unprotected sessions run; --force)
claude-switch auto --dry-run             # what auto would do now
claude-switch timer on|off               # the systemd timer
claude-switch schedule add 06:00 main Mon,Tue,Wed,Thu,Fri
claude-switch schedule add 2026-12-21T07:00 main   # once, then removed
claude-switch threshold backup 80        # this account's own threshold; `off` = the global one
claude-switch disable backup             # out of rotation (manual `use` still works); `enable`
claude-switch rename backup spare        # schedules follow
claude-switch poll --force               # read every account's usage now
claude-switch restart-idle               # restart unprotected sessions that are idle
claude-switch config threshold 90        # also hysteresis, cooldown_min
claude-switch status --json              # what the panel reads; never contains a token
```

Account names are letters, digits, `_` and `-`, up to 32 characters. When the layout has the options, **Settings in Herdr win**: the panel applies them with `claude-switch apply` on every refresh. Schedules you add with the CLI stay.

<details>
<summary><b>What a switch does, exactly</b></summary>

- **A switch** replaces two things: `claudeAiOauth` in `~/.claude/.credentials.json` and `oauthAccount` in `~/.claude.json`. Every other field stays, including MCP server logins in the same file. Before writing, it saves the outgoing login back into its slot, because Claude Code rotates refresh tokens and an old copy would stop working. Any failure rolls the change back.
- **Locks**: the switch takes Claude Code's own lock directories (`~/.claude/.oauth_refresh.lock`, `~/.claude.lock`, `~/.claude.json.lock`), so it never lands in the middle of a token refresh. If Claude Code holds a lock for more than 9 s, the switch is refused; it never takes over a held lock.
- **Running sessions**: Claude Code on Linux re-reads the credential file, so a running session uses the new account from its next message. Recent versions stop a session whose account changed with "This session belongs to another account", unless the session started with `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`. `protect` adds that variable to the `env` block of `~/.claude/settings.json`, after a backup. It reaches only sessions started afterwards. `restart-idle` restarts the unprotected sessions Herdr shows as idle or done: it sends `/exit` and starts `claude` again with the session's own arguments, which already include `--resume <id>`. It leaves sessions that are working alone, and so are sessions with background work, because Claude Code asks before exiting those. Until every session is protected, `use` and `auto` refuse to switch, unless you pass `--force`.

</details>

<details>
<summary><b>Where the usage numbers come from</b></summary>

- **Active account**: the statusline cache of [Fleet Limits](https://github.com/kskrzypkowski/herdr-fleet-limits), which is Claude Code's own `rate_limits`, free and fresh, when its hook is installed.
- **Every saved account**: the usage endpoint that Claude Code's `/usage` reads (`api.anthropic.com/api/oauth/usage`), called with that account's own login at most every 15 minutes, from the timer or `poll`. It backs off on errors and honours `Retry-After`. The newer reading wins. The endpoint is not documented, so it may change. Then those accounts show "usage http-…", and auto treats them as unknown.
- **Access tokens of idle accounts**: an access token lasts a few hours. When a saved account that is not active needs a reading and its access token has expired, the tool renews it at Claude Code's token endpoint with that slot's refresh token. The answer replaces the refresh token, which works only once, so the slot is written before anything else, and the slot is read again under the lock before any switch. The active login is never renewed here: Claude Code does that itself.
- **Logins end**: renewing access tokens does not extend the login itself (`refreshTokenExpiresAt`, about 30 days after sign-in). Every account needs `claude-switch login NAME` again before that date. The panel warns 5 days ahead, and auto stops using an account whose login has ended or was revoked.

</details>

## Safety

- Sign-in happens only through Claude Code's own `claude auth login`, run with `CLAUDE_CONFIG_DIR` pointing at a temporary folder that is deleted afterwards.
- Tokens go only to Anthropic: a slot's access token to the usage endpoint, its refresh token to the token endpoint (with Claude Code's public client id). Requests do not follow redirects. Tokens are never printed or logged, and `events.jsonl` and `usage.json` hold no tokens.
- Saved logins are files in `~/.local/share/claude-switch/slots/`, mode `0600` in a `0700` folder, readable only by your user, like Claude Code's own credential file.
- It refuses to overwrite a login that is not saved in any slot, to save one account under two names, and to remove the active account.
- macOS keeps the login in the Keychain, which this tool does not touch, so switching works on Linux only. The panel still lists every machine that has the tool.
- Use it only for subscriptions that are yours, and read Anthropic's [usage policy and consumer terms](https://www.anthropic.com/legal/consumer-terms) for your plan. Rotating between accounts to get past usage limits may go against them. That decision is yours.

## Tests

```sh
python3 mods/claude-switch/test_claude_switch.py   # Linux; a throwaway HOME and a fake HTTP layer
```

30 tests cover:
- switching: MCP logins are kept, the rotated token is saved, Claude Code's lock is respected, an unsaved login is protected;
- `status` never contains a token;
- `protect` and `apply`;
- renewing an idle slot: the new refresh token is saved before the usage call, and the active login is not touched;
- backoff on 429, and a revoked login cleared by a new sign-in;
- the expiry warning, `rename` and one-off schedules;
- the auto rule: own thresholds, paused and signed-out accounts, known usage before unknown, both return schemes, cooldown and hysteresis, a 100 % threshold, schedules that skip a used-up account;
- the limit answer in a transcript: seen only after the last switch, other API errors ignored, and an agent counts as stopped only while that answer is its last message.

## Credits

Modelled on [**claude-swap**](https://github.com/realiti4/claude-swap) (`cswap`) by realiti4 (MIT). From it come the ideas of slots per account, auto-switching with a threshold, cooldown and a priority account to return to, timer runs, and the `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG` setting. Its `claude_locks.py` documents Claude Code's lock protocol. Its `oauth.py` documents the usage and token endpoints, and the fact that refreshing never extends the login. No code is copied. This is a smaller rewrite. It refuses where cswap would take over a stale lock and never renews the active login. It adds a Herdr panel, the return schemes and restarts of idle sessions.

Companion mod: [**Fleet Limits**](https://github.com/kskrzypkowski/herdr-fleet-limits), with Claude and Codex limits for every machine in the Herdr sidebar.

## License

MIT, see [LICENSE](LICENSE).
