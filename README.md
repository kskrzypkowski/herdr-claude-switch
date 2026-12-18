# Claude Switch

A [Herdr](https://herdr.dev) mod and a small command-line tool for switching **your own** Claude subscriptions on a Linux machine, such as a dev server you run agents on. When the main account nears its limit, it can move to a backup account automatically. When the main account's window resets, it moves back, and you can also schedule a switch at a set time. Running agents carry on, and each one picks up the new account with its next message.

![Claude Switch](preview.png)

## What the panel shows

For each machine that has `~/.local/bin/claude-switch`:

- Each saved account with its plan, priority, e-mail and 5h / 7d use. The active account is highlighted, and every other account has a **Use** button.
- A warning with **Protect** and **Restart idle ones** buttons when sessions are running that would stop on a switch (see below). Switching stays off until those sessions are protected.
- The auto-switch state, your schedules (× removes one), and the last event.
- A toast when the machine switched or a switch was blocked.

## Settings

The panel's settings are in Herdr's **Settings › Look**, in your layout's card:

- **Claude: switch accounts automatically** turns the auto timer on or off on every machine.
- **Claude: switch at** sets the threshold (80–95 %).
- **Claude: go back when main is** sets the hysteresis (5–20 points lower).
- **Claude: wait between switches** sets the cooldown (2–15 min).
- **Claude: back to main every day at** adds a daily switch back to the highest-priority account, or is Off.

Herdr lists a mod's settings only as options of the layout, so copy [`layout-options.json`](layout-options.json) into the `options` object of your own layout. The panel sends the choices to each machine with `claude-switch apply`, at once and on every refresh. When you change these values with the CLI, the next refresh puts the Settings values back. Schedules you add with the CLI stay. Without those options, the panel shows a **Turn on / Turn off** button for the timer, and the CLI decides everything else.

## How it works

```
claude-switch login backup        # Claude Code's own sign-in, in a scratch profile
claude-switch add main            # save the login you are using now
claude-switch priority main 100   # higher priority = the account to come back to
claude-switch protect             # let running sessions follow a switch (see below)
claude-switch use backup          # switch now
claude-switch auto --dry-run      # what auto would do now
claude-switch timer on            # systemd user timer: auto every 2 minutes
claude-switch schedule add 07:00 main Mon,Tue,Wed,Thu,Fri
claude-switch config threshold 90 # also: hysteresis 10, cooldown_min 5
claude-switch status [--json]
claude-switch apply '{"auto":true,"threshold":90,"hysteresis":10,"cooldown_min":5,"return_at":"07:00"}'
```

- **A switch** replaces two things: `claudeAiOauth` in `~/.claude/.credentials.json` and `oauthAccount` in `~/.claude.json`. Every other field stays, including MCP server logins in the same file. Before writing, it saves the outgoing login back into its slot, because Claude Code rotates refresh tokens and an old copy would stop working. Any failure rolls the change back.
- **Locks**: the switch takes Claude Code's own lock directories (`~/.claude/.oauth_refresh.lock`, `~/.claude.lock`, `~/.claude.json.lock`), so it never lands in the middle of a token refresh. If Claude Code holds a lock for more than 9 s, the switch is refused; it never takes over a held lock.
- **Running sessions**: Claude Code on Linux re-reads the credential file, so a running session uses the new account from its next message. Recent versions stop a session whose account changed with "This session belongs to another account", unless the session started with `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`. `protect` adds that variable to the `env` block of `~/.claude/settings.json`, after a backup. It reaches only sessions started afterwards. `restart-idle` restarts the unprotected sessions Herdr shows as idle or done: it sends `/exit` and starts `claude` again with the session's own arguments, which already include `--resume <id>`. It leaves sessions that are working alone, and so are sessions with background work, because Claude Code asks before exiting those. Until every session is protected, `use` and `auto` refuse to switch, unless you pass `--force`.
- **Auto rule**, checked by the timer every 2 minutes:
  1. A schedule that fell due since the last check wins.
  2. Nothing happens within the cooldown after a switch (5 min).
  3. When the active account's fullest window is at the threshold or above (90 %), it moves to the account under the threshold with the highest priority.
  4. When the highest-priority account is not active and is under threshold − hysteresis (80 %), it moves back to it.
- **Usage** comes from the cache of [Fleet Limits](https://github.com/kskrzypkowski/herdr-fleet-limits): Claude Code's own statusline `rate_limits`, saved per account. Install that mod's statusline hook on the machine. Without it, auto only follows your schedules.

## Safety

- Sign-in happens only through Claude Code's own `claude auth login`, run with `CLAUDE_CONFIG_DIR` pointing at a temporary folder that is deleted afterwards. The tool speaks no OAuth and calls no Anthropic endpoint, so it never polls an undocumented usage API. It never prints, logs or sends a token.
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

The tests cover: a switch keeps MCP logins and saves the rotated token, it refuses while Claude Code holds its lock, it refuses to drop an unsaved login, `status` never contains a token, `protect` keeps your settings, and `apply` is idempotent and leaves hand-made schedules alone. They also cover the auto rule (threshold, hysteresis, cooldown, schedules).

## Credits

Modelled on [**claude-swap**](https://github.com/realiti4/claude-swap) (`cswap`) by realiti4 (MIT): slots per account, auto-switching with a threshold, cooldown and a priority account to return to, `--once`-style timer runs, the `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG` setting, and Claude Code's lock protocol as documented in its `claude_locks.py`. No code is copied. This is a smaller rewrite that leaves out the usage endpoint and token refreshing, refuses where cswap would steal a stale lock, and adds a Herdr panel and restarts of idle sessions.

## License

MIT, see [LICENSE](LICENSE).
