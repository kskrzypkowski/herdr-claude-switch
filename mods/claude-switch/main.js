// Claude accounts on the machines that have claude-switch (~/.local/bin/claude-switch): which one
// Claude Code uses, each account's 5h / 7d use, a Use button per account, the auto-switch timer,
// schedules, and a warning with a fix when running sessions would stop on a switch.
// All work happens in claude-switch on that machine; this panel only runs its commands with
// exec({on}) and reads `claude-switch status --json`, which never contains a credential.

import { View, div } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { machines, exec, theme, notify, checking, window, layoutOptions, run } from "herdr";

const EVERY = 30000;
const BIN = '"$HOME/.local/bin/claude-switch"';
const HIGH = 80;
const MID = 50;

const plan = (a) => {
  const type = (a.type ?? "").replace(/^claude_/, "");
  const tier = /max_(\d+x)/.exec(a.tier ?? "")?.[1];
  return [type ? type[0].toUpperCase() + type.slice(1) : "", type !== "team" ? tier : null].filter(Boolean).join(" ");
};
const days = (ts) => {
  const d = Math.round((ts * 1000 - Date.now()) / 86400000);
  return d <= 0 ? "today" : d === 1 ? "tomorrow" : `in ${d} days`;
};
const when = (ts) => {
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
};

// Settings › Look (the layout's options, see README) as `claude-switch apply` input; null when the
// layout declares none, and then the CLI and the panel's own buttons decide.
const wanted = () => {
  const o = layoutOptions();
  if (o.claude_switch_auto === undefined) return null;
  return {
    auto: o.claude_switch_auto === true,
    threshold: Number(o.claude_switch_threshold ?? 90),
    hysteresis: Number(o.claude_switch_back ?? 10),
    cooldown_min: Number(o.claude_switch_cooldown ?? 5),
    return_at: o.claude_switch_return ?? "off",
    return_mode: o.claude_switch_return_mode ?? "recovered",
  };
};
const applied = (s, w) => s.timer === w.auto && s.config.threshold === w.threshold && s.config.hysteresis === w.hysteresis
  && s.config.cooldown_min === w.cooldown_min && s.config.return_mode === w.return_mode
  && (s.config.schedules.find((x) => x.by === "herdr")?.at ?? "off") === (s.accounts.length ? w.return_at : "off");

export default class ClaudeSwitch extends View {
  init(_props, cx) {
    this.hosts = {}; // machine name ("" = here) → status
    this.errors = {};
    this.busy = null;
    this.seen = 0; // newest event already shown; 0 until the first look, which only records history
    if (checking()) return;
    this.refresh(cx);
    cx.timer.every(EVERY, (cx) => window()?.visible !== false && this.refresh(cx));
  }

  run(m, args) {
    return exec("sh", ["-c", `${BIN} ${args}`], { on: m || null, timeout: 120000 });
  }

  refresh(cx) {
    cx.spawn(async (cx) => {
      await Promise.all(machines().filter((m) => m.layout !== "unavailable").map(async (m) => {
        const k = m.name ?? "";
        try {
          const r = await this.run(k, "status --json");
          if (r.code === 127 || /not found/.test(r.stderr)) { delete this.hosts[k]; return; } // not installed there
          if (r.code !== 0) throw new Error(r.stderr.trim() || `exit ${r.code}`);
          this.hosts[k] = JSON.parse(r.stdout);
          delete this.errors[k];
          const w = wanted();
          if (w && !applied(this.hosts[k], w)) {
            const a = await this.run(k, `apply '${JSON.stringify(w)}'`);
            if (a.code !== 0) throw new Error(a.stderr.trim() || `apply: exit ${a.code}`);
            this.hosts[k] = JSON.parse((await this.run(k, "status --json")).stdout);
          }
          this.toastNew(k, this.hosts[k].events);
        } catch (e) {
          this.errors[k] = String(e?.message ?? e);
        }
      }));
      cx.notify();
    });
  }

  // A toast for each switch the machine made since this panel last looked.
  toastNew(m, events) {
    const fresh = events.filter((e) => e.at > this.seen && (e.event === "switched" || e.event === "blocked"));
    for (const e of fresh) {
      if (this.seen === 0) break; // first look: history, not news
      notify(e.event === "switched"
        ? { title: `Claude switched to ${e.to}`, body: `${m || "This computer"} · ${e.reason}`, level: "info" }
        : { title: `Claude switch to ${e.to} blocked`, body: e.error, level: "warning" });
    }
    const last = Math.max(this.seen, ...events.map((e) => e.at));
    this.seen = last;
  }

  act(cx, m, args, label) {
    this.busy = label;
    cx.notify();
    cx.spawn(async (cx) => {
      const r = await this.run(m, args).catch((e) => ({ code: 1, stderr: String(e?.message ?? e), stdout: "" }));
      this.busy = null;
      if (r.code !== 0) notify({ title: "claude-switch", body: (r.stderr || r.stdout).trim(), level: "error" });
      else if (r.stdout.trim()) notify({ title: "claude-switch", body: r.stdout.trim(), level: "info" });
      this.refresh(cx);
    });
  }

  render(cx) {
    const t = theme();
    const w = JSON.stringify(wanted()); // a change in Settings is applied now, not at the next tick
    if (this.lastWanted !== undefined && w !== this.lastWanted && !checking()) this.refresh(cx);
    this.lastWanted = w;
    const tone = (p) => (p >= HIGH ? t.blocked : p >= MID ? t.working : t.ansi2);
    const button = (id, label, onClick, { primary = false, disabled = false } = {}) => div().id(id)
      .px(8).h(20).flex_none().flex().items_center().rounded(5).text_size(11)
      .when(primary, (e) => e.bg(t.solid).text_color(t.solid_foreground))
      .when(!primary, (e) => e.border(1).border_color(t.border).text_color(t.muted))
      .when(disabled || this.busy != null, (e) => e.opacity(0.4))
      .when(!disabled && this.busy == null, (e) => e.cursor_pointer().hover((s) => s.bg(t.hover)).on_click(onClick))
      .child(label);

    const windows = (a) => h_flex().gap(8).children(Object.entries(a.windows).map(([k, w]) => h_flex().gap(4).items_center()
      .child(div().text_size(10.5).text_color(t.dim).child(k === "five_hour" ? "5h" : "7d"))
      .child(div().w(36).h(4).rounded(2).bg(t.border).child(div().h_full().w(Math.max(w.pct > 0 ? 3 : 0, (36 * Math.min(100, w.pct)) / 100)).rounded(2).bg(tone(w.pct))))
      .child(div().text_size(10.5).text_color(t.muted).child(`${Math.floor(w.pct)}%`))));

    // One click steps through the account's own limit (auto = the Settings value) and rotation.
    const link = (id, label, onClick, tip) => div().id(id).text_size(10.5).text_color(t.dim).cursor_pointer()
      .hover((x) => x.text_color(t.foreground)).when(Boolean(tip), (e) => e.tooltip(tip))
      .when(this.busy == null, (e) => e.on_click(onClick)).child(label);
    const controls = (m, a) => {
      const steps = [null, 70, 80, 85, 90, 95, 100];
      const next = steps[(steps.indexOf(a.threshold ?? null) + 1) % steps.length];
      return h_flex().gap(10)
        .child(link(`cs-th-${m}-${a.name}`, `limit ${a.threshold ? `${a.threshold}%` : "auto"}`,
          (_e, cx) => this.act(cx, m, `threshold ${a.name} ${next ?? "off"}`, "threshold"), "Switch away at this use; auto follows Settings"))
        .child(link(`cs-rot-${m}-${a.name}`, a.disabled ? "paused" : "in rotation",
          (_e, cx) => this.act(cx, m, `${a.disabled ? "enable" : "disable"} ${a.name}`, "rotation"),
          a.disabled ? "Auto never switches to it; click to bring it back" : "Click to keep auto from switching to it"))
        .when(Boolean(a.usage_error) && !a.relogin, (e) => e.child(div().text_size(10.5).text_color(t.dim)
          .child(`usage ${a.usage_error}`)));
    };

    const host = ([m, s]) => {
      const blocked = s.unprotected.length > 0;
      return v_flex().gap(4)
        .child(div().px(8).pt(6).text_size(10.5).font_medium().text_color(t.dim).child(m || "This computer"))
        .children(s.accounts.map((a) => h_flex().id(`cs-${m}-${a.name}`).px(8).py(4).gap(8).items_center().rounded(8)
          .when(a.disabled, (e) => e.opacity(0.55))
          .when(a.active, (e) => e.bg(t.selected))
          .child(div().size(7).rounded_full().flex_none().bg(a.active ? t.accent : t.border))
          .child(v_flex().flex_1().min_w(0)
            .child(h_flex().gap(6).items_center()
              .child(div().text_size(12).font_semibold().text_color(t.foreground).child(a.name))
              .child(div().text_size(10.5).text_color(t.dim).child(`${plan(a)} · p${a.priority}`)))
            .child(div().truncate().text_size(10.5).text_color(t.muted).child(a.email ?? ""))
            .child(windows(a))
            .child(controls(m, a))
            .when(a.relogin || a.login_warn, (e) => e.child(div().text_size(10.5).text_color(a.relogin ? t.blocked : t.working)
              .child(`${a.relogin ? "Signed out" : `Login ends ${days(a.login_expires_at)}`}: run claude-switch login ${a.name} there`))))
          .when(!a.active, (e) => e.child(button(`cs-use-${m}-${a.name}`, "Use", (_e, cx) => this.act(cx, m, `use ${a.name}`, a.name),
            { primary: true, disabled: blocked })))))
        .when(!s.live_saved, (e) => e.child(div().px(8).text_size(11).text_color(t.blocked)
          .child("The current login is not saved. Run claude-switch add NAME there.")))
        .when(blocked, (e) => e.child(v_flex().px(8).gap(4)
          .child(div().text_size(11).text_color(t.working).child(
            `${s.unprotected.length} session(s) started before protection would stop on a switch. Switching is off until they restart.`))
          .child(h_flex().gap(6)
            .when(!s.protected, (e) => e.child(button(`cs-protect-${m}`, "Protect", (_e, cx) => this.act(cx, m, "protect", "protect"))))
            .child(button(`cs-restart-${m}`, "Restart idle ones", (_e, cx) => this.act(cx, m, "restart-idle", "restart"))))))
        .child(h_flex().px(8).pt(2).gap(8).items_center()
          .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted)
            .child(`Auto ${s.timer ? "on" : "off"} · switch at ${s.config.threshold}%, `
              + (s.config.return_mode === "drain" ? "back when the other runs out" : `back under ${s.config.threshold - s.config.hysteresis}%`)
              + (s.config.schedules.some((x) => x.by === "herdr") ? ` · back to ${s.accounts[0]?.name} at ${s.config.schedules.find((x) => x.by === "herdr").at}` : "")))
          .child(wanted()
            ? button(`cs-settings-${m}`, "Settings", () => run("app.settings", { section: "look" }))
            : button(`cs-timer-${m}`, s.timer ? "Turn off" : "Turn on", (_e, cx) => this.act(cx, m, `timer ${s.timer ? "off" : "on"}`, "timer"))))
        .children(s.config.schedules.map((sc, i) => [sc, i]).filter(([sc]) => sc.by !== "herdr").map(([sc, i]) => h_flex().px(8).gap(6).items_center()
          .child(div().flex_1().text_size(11).text_color(t.muted).child(sc.on ? `${sc.on.replace("T", " ")} once → ${sc.use}` : `${sc.at} ${(sc.days ?? ["daily"]).join(",")} → ${sc.use}`))
          .child(div().id(`cs-sch-${m}-${i}`).text_size(11).text_color(t.dim).cursor_pointer().hover((s) => s.text_color(t.foreground))
            .on_click((_e, cx) => this.act(cx, m, `schedule rm ${i}`, "schedule")).child("×"))))
        .when(s.events.length > 0, (e) => {
          const last = s.events[s.events.length - 1];
          return e.child(div().px(8).truncate().text_size(10.5).text_color(t.dim)
            .child(`${when(last.at)} ${last.event}${last.to ? ` → ${last.to}` : ""}${last.reason ? ` (${last.reason})` : ""}`));
        });
    };

    const hosts = Object.entries(this.hosts).sort(([a], [b]) => a.localeCompare(b));
    const problems = Object.entries(this.errors).map(([m, e]) => `${m || "This computer"}: ${e}`).join("\n");
    return v_flex().size_full().min_h(0).bg(t.chrome).border_t(1).border_color(t.border)
      .child(h_flex().px(16).h(36).pt(10).flex_none().items_center().justify_between()
        .child(div().text_size(11.5).font_medium().text_color(t.dim).child("Claude accounts"))
        .child(h_flex().gap(8).items_center()
          .when(this.busy != null, (e) => e.child(div().text_size(10.5).text_color(t.dim).child("working…")))
          .when(Boolean(problems), (e) => e.child(div().id("cs-error").text_size(11).font_semibold().text_color(t.blocked).tooltip(problems).child("!")))))
      .child(v_flex().id("cs-list").flex_1().min_h(0).overflow_y_scrollbar().px(8).pb(8).gap(6)
        .when(hosts.length === 0, (e) => e.child(div().px(8).text_size(11.5).text_color(t.dim)
          .child("No machine has claude-switch. Install it as ~/.local/bin/claude-switch.")))
        .children(hosts.map(host)));
  }
}
