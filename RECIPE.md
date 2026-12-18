# Claude Switch

A "Claude accounts" block that switches the Claude Code login between your saved accounts on each machine that has `~/.local/bin/claude-switch`. It also turns automatic switching on or off. The block only runs that tool through `exec({on})` and reads `claude-switch status --json`.

![Claude Switch](preview.png)

## What you see

- **Header**: "Claude accounts" (11.5px medium, `dim`). On the right, "working…" while a command runs, and a red `!` with a tooltip when a machine failed.
- **Per machine** (sorted by name, "This computer" for the local one): a 10.5px `dim` title, then one row per saved account, highest priority first.
  - A 7px dot (`accent` when active, else `border`), the name (12px semibold), "Max 5x · p100" (10.5px `dim`), the e-mail (10.5px `muted`, truncated), and 5h / 7d mini bars (36px, 4px tall; `ansi2`, `working` from 50 %, `blocked` from 80 %).
  - Under the bars, 10.5px `dim` links that turn `foreground` on hover: "limit auto" (cycles auto/70/80/85/90/95, runs `threshold NAME N|off`) and "in rotation"/"paused" (runs `disable`/`enable`). A paused row is at 55 % opacity. "usage http-429" when the last reading failed.
  - "Login ends in 3 days: run claude-switch login NAME there" (`working`) 5 days before `login_expires_at`; "Signed out: …" (`blocked`) once it ended or the refresh token was refused.
  - The active row has a `selected` background. Every other row has a primary **Use** button (`solid` background), which runs `claude-switch use <name>`.
- **"The current login is not saved…"** in `blocked` when Claude Code uses an account that has no slot.
- **Unprotected sessions**: an amber (`working`) line, "N session(s) started before protection would stop on a switch. Switching is off until they restart.", with **Protect** (shown only before `protect` has run) and **Restart idle ones** buttons. While it shows, the **Use** buttons are dimmed and disabled.
- **Auto line**: "Auto on · switch at 90%, back under 80% · back to main at 07:00", with a **Settings** button that opens Settings › Look. When the layout declares no `claude_switch_*` options, a **Turn on / Turn off** button for the systemd timer is shown instead.
- **Schedules** added with the CLI: "07:00 Mon,Tue → main" or "2026-12-21 07:00 once → main", each with a × that removes it. The daily return from Settings is not listed here.
- **Last event**: "15:21 switched → backup (main at 92%)" in 10.5px `dim`.
- The list scrolls when the block is short.

## Settings

They are options of the layout (Settings › Look): `claude_switch_auto` (switch), `claude_switch_threshold` (80/85/90/95), `claude_switch_back` (5/10/15/20), `claude_switch_return_mode` (recovered/drain), `claude_switch_cooldown` (2/5/10/15) and `claude_switch_return` (off/06:00…10:00); see `layout-options.json`. The panel reads `layoutOptions()`. When a machine's status differs, it runs `claude-switch apply '<json>'` there. It does this on every refresh, and at once when the options change.

## How it behaves

- It refreshes every 30 s while the window is visible, and after every command. It runs `"$HOME/.local/bin/claude-switch" status --json` with `exec("sh", ["-c", …], { on: machine })` on each available machine. A machine where the command is missing (exit 127) is left out.
- Buttons run `use NAME`, `protect`, `restart-idle`, `timer on|off` and `schedule rm N`. A non-zero exit shows an error toast with the tool's message; output from a successful command shows an info toast.
- New `switched` and `blocked` events since the last refresh show a toast. The first refresh after the panel loads only records history.
- The switching, locking and auto rule live in `claude-switch.py`; its README explains them.
