// Generic public lifecycle state only. Session keys and native IDs never leave this process.
import { createHash } from "node:crypto";
import { forwarderOrigin, type Device } from "./devices.ts";
import { stepKind, type StepKind } from "./steps.ts";

export type ActivityFollow = { trackingID: string; sessionKey: string; mode: "long" | "manual"; backgrounded: boolean; eligible: boolean; currentRun?: { id: string; startedAt: number } };
export type ActivityEvent = { v: 1; trackingID: string; runID: string; seq: number; event: "start" | "update" | "end"; startedAt: number; phase: "working" | "needsYou" | "replied" | "failed" | "stopped" | "stillWorking"; needsYou: number; endedAt?: number; step?: StepKind; steps?: number; stepAt?: number };
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu;
export function parseActivity(value: any): ActivityFollow | undefined | false {
  if (value == null) return undefined;
  if (typeof value !== "object" || Array.isArray(value) || Object.keys(value).some(k => !["trackingID", "sessionKey", "mode", "backgrounded", "eligible", "currentRun"].includes(k))) return false;
  if (!uuid.test(value.trackingID) || typeof value.sessionKey !== "string" || !value.sessionKey || value.sessionKey.length > 1024 || /[\u0000-\u001f]/u.test(value.sessionKey) || !["long", "manual"].includes(value.mode) || typeof value.backgrounded !== "boolean" || typeof value.eligible !== "boolean") return false;
  const run = value.currentRun;
  if (run !== undefined && (!run || typeof run !== "object" || Array.isArray(run) || Object.keys(run).some(k => !["id", "startedAt"].includes(k)) || typeof run.id !== "string" || !run.id || run.id.length > 1024 || !Number.isFinite(run.startedAt) || run.startedAt <= 0 || run.startedAt > Date.now() / 1000 + 300)) return false;
  return { ...value, trackingID: value.trackingID.toLowerCase(), ...(run ? { currentRun: { ...run } } : {}) };
}
/** The chats a device follows, at most four, each its own row on the device's one card. */
export const maxFollows = 4;
export function parseActivities(value: any): ActivityFollow[] | undefined | false {
  if (value == null) return undefined;
  if (!Array.isArray(value) || value.length > maxFollows) return false;
  const follows = value.map(parseActivity);
  if (follows.some(follow => !follow)) return false;
  const valid = follows as ActivityFollow[];
  return new Set(valid.map(follow => follow.trackingID)).size === valid.length ? valid : false;
}
/** A chat's row. `id` names the row on the wire; `native` is the turn it follows now, and `turns`
 * every turn it has covered. A turn that ends with the chat's helpers still working, or yielded to
 * them, leaves the row `held`, and the chat's next turn (the helpers' announce) carries it on under
 * the same `id`. */
/** `seenAt`: when this plugin first knew of the row's run, on its own clock (`startedAt` can be the
 * phone's). `helped`: this plugin saw one of its helpers start or end. */
/** `step`, `steps`, `stepAt`: the kind of its latest tool call, how many it has started, and when
 * the latest did; `calls` the call ids already counted, as a call can show in two event streams. */
type Run = { id: string; native: string; turns: Set<string>; startedAt: number; seenAt: number; eligible: boolean; pending: Set<string>; ended: boolean; held: boolean; helped?: boolean; grace?: ReturnType<typeof setTimeout>; step?: StepKind; steps?: number; stepAt?: number; calls?: Set<string> };
/** `eligibleRun`: the run the app's `eligible` hint was sent with; it says nothing about the chat's
 * later runs. */
/** `sentAt`: when the row's last event went out; `stepTimer` holds a step change until `stepGap` has passed since. */
type Target = { key: string; device: Device; follow: ActivityFollow; run?: Run; eligibleRun?: Run; announced: boolean; timer?: ReturnType<typeof setTimeout>; cap?: ReturnType<typeof setTimeout>; stepTimer?: ReturnType<typeof setTimeout>; sentAt?: number; queue: Promise<unknown> };
type Clock = { now: () => number; later: typeof setTimeout; cancel: typeof clearTimeout; threshold: number; settle: number; quick: number; window: number; cap: number; grace: number; stepGap: number };
/** Long mode, by time alone: a run shows once it has worked `threshold` seconds and still works
 * `settle` seconds after the person left, so an ordinary turn that ends soon after gets only its
 * reply's notification. A run starting more than `window` seconds after they left (a turn begun on
 * another device, a later delivery) isn't one they left running. A run already known to be long
 * (a helper, a plan) skips `threshold` and shows once it still works `quick` seconds after they
 * left, so one that ends as they leave gets no card. `grace`: how long a held row waits, after
 * its chat's last helper ends, for the announce turn. `stepGap`: the least time between a row's
 * events for a change of step alone, so a busy run keeps its card moving without spending the
 * relay's per-device budget (60 a minute, every row together). */
const clock: Clock = { now: () => Date.now() / 1000, later: setTimeout, cancel: clearTimeout, threshold: 60, settle: 15, quick: 5, window: 120, cap: 8 * 3600, grace: 60, stepGap: 10 };

export class Activities {
  private targets = new Map<string, Target>();
  private runs = new Map<string, Run>();
  private waits = new Map<string, { ids: Set<string>; timer: ReturnType<typeof setTimeout> }>();
  /** Helper sessions still working, by the session that spawned them, since the first started. */
  private helpers = new Map<string, { ids: Set<string>; since: number; timer: ReturnType<typeof setTimeout> }>();
  /** When each device was first heard away this time, by device id: a follow added or replaced while
   * it stays away doesn't start the count again. */
  private away = new Map<string, number>();
  private closed = false;
  private next: () => number;
  private post: (d: Device, e: ActivityEvent, stepOnly?: boolean) => Promise<boolean>;
  private time: Clock;
  constructor(next: () => number, post = forwardActivity, time: Clock = clock) { this.next = next; this.post = post; this.time = time; }

  /** Each followed chat is a target of its own; a chat the device no longer follows ends its row. */
  register(device: Device) {
    const follows = device.activities ?? [];
    if (!follows.some(follow => follow.backgrounded)) this.away.delete(device.id);
    else if (!this.away.has(device.id)) this.away.set(device.id, this.time.now());
    for (const target of [...this.targets.values()]) {
      if (target.device.id === device.id && !follows.some(f => f.trackingID === target.follow.trackingID && f.sessionKey === target.follow.sessionKey)) this.drop(target);
    }
    if (this.closed) return;
    for (const follow of follows) {
      const key = `${device.id}\n${follow.trackingID}`;
      const old = this.targets.get(key);
      if (old) {
        old.device = device;
        old.follow = follow;
        if (follow.currentRun && (!old.run || (old.run.ended && !old.run.turns.has(follow.currentRun.id) && follow.currentRun.startedAt >= old.run.startedAt))) {
          this.start(follow.sessionKey, follow.currentRun.id, follow.currentRun.startedAt);
        }
        old.eligibleRun = hinted(follow, old.run);
        this.qualify(old);
        continue;
      }
      const target: Target = { key, device, follow, announced: false, queue: Promise.resolve() };
      this.targets.set(key, target);
      let run = this.runs.get(follow.sessionKey);
      if (!run && follow.currentRun) {
        run = { ...follow.currentRun, native: follow.currentRun.id, turns: new Set([follow.currentRun.id]), seenAt: this.time.now(), eligible: false, pending: this.waits.get(follow.sessionKey)?.ids ?? new Set(), ended: false, held: false };
        this.runs.set(follow.sessionKey, run);
      }
      run ??= this.heldForHelpers(follow.sessionKey);
      target.run = run;
      target.eligibleRun = hinted(follow, run);
      this.qualify(target);
    }
  }
  remove(id: string) {
    this.away.delete(id);
    for (const target of [...this.targets.values()]) if (target.device.id === id) this.drop(target);
  }
  private drop(target: Target) {
    this.clear(target);
    if (target.announced) this.emit(target, "end", "stopped");
    this.targets.delete(target.key);
    const key = target.follow.sessionKey;
    if (![...this.targets.values()].some(t => t.follow.sessionKey === key)) {
      this.time.cancel(this.runs.get(key)?.grace);
      this.runs.delete(key);
    }
  }
  start(session: string, id: string, startedAt = this.time.now()) {
    if (!session || !id || this.closed || ![...this.targets.values()].some(t => t.follow.sessionKey === session)) return;
    if (this.resume(session, id)) return;
    let run = this.runs.get(session);
    if (run?.turns.has(id)) return;
    if (run) {
      this.forgetWaits(session);
      this.time.cancel(run.grace);
    }
    run = { id, native: id, turns: new Set([id]), startedAt, seenAt: this.time.now(), eligible: false, pending: this.waits.get(session)?.ids ?? new Set(), ended: false, held: false };
    this.runs.set(session, run);
    for (const target of this.targets.values()) if (target.follow.sessionKey === session) {
      this.clear(target);
      if (target.announced) this.emit(target, "end", "stopped");
      target.run = run;
      target.announced = false;
      this.qualify(target);
    }
  }
  /** A turn in a held chat carries its row on. OpenClaw's announce turn sends no lifecycle start,
   * so any of its lifecycle events does. */
  resume(session: string, id: string): boolean {
    const run = this.runs.get(session);
    // A row past its eight-hour cap is over: the chat's next turn starts a row of its own.
    if (!id || !run?.held || run.ended || run.turns.has(id) || this.time.now() - run.startedAt >= this.time.cap) return false;
    run.native = id;
    if (run.turns.size < 64) run.turns.add(id);
    run.held = false;
    this.time.cancel(run.grace);
    for (const target of this.targets.values()) if (target.run === run) this.qualify(target);
    return true;
  }
  progress(session: string, id: string) {
    const run = this.runs.get(session);
    if (!run || run.native !== id || run.ended) return;
    this.eligible(run);
  }
  /** A tool call starting in one of the chat's turns: the rows following it say what kind of work
   * it is, and count it. `call` is its id, counted once whichever stream names it. */
  tool(session: string, id: string, name: unknown, call?: unknown) {
    const run = this.runs.get(session), kind = stepKind(name);
    if (!run || run.ended || !run.turns.has(id) || !kind) return;
    if (typeof call === "string" && call) {
      run.calls ??= new Set();
      if (run.calls.has(call)) return;
      run.calls.add(call);
      if (run.calls.size > 256) run.calls.delete(run.calls.values().next().value!);
    }
    run.step = kind;
    run.steps = Math.min(999, (run.steps ?? 0) + 1);
    // Never before the run's start, which the relay refuses: a start the phone seeded runs on its clock.
    run.stepAt = Math.max(this.time.now(), run.startedAt);
    for (const target of this.targets.values()) if (target.run === run && target.announced) this.stepChanged(target);
  }
  /** A step alone goes out once `stepGap` has passed since the row's last event, as its latest state then. */
  private stepChanged(target: Target) {
    if (target.stepTimer) return;
    const run = target.run!;
    const wait = (target.sentAt ?? 0) + this.time.stepGap - this.time.now();
    const send = () => {
      target.stepTimer = undefined;
      if (this.targets.get(target.key) !== target || target.run !== run || !target.announced || run.ended) return;
      this.emit(target, "update", run.pending.size ? "needsYou" : "working", true);
    };
    if (wait <= 0) return send();
    target.stepTimer = this.time.later(send, wait * 1000);
    target.stepTimer.unref?.();
  }
  private eligible(run: Run) {
    run.eligible = true;
    for (const target of this.targets.values()) if (target.run === run) this.qualify(target);
  }
  /** A helper session spawned by `parent`, starting or ending. Its parent's row works while any remain. */
  helper(parent: string | undefined, id: string | undefined, running: boolean) {
    if (!parent || !id || this.closed) return;
    let helpers = this.helpers.get(parent);
    if (running) {
      if (!helpers) {
        if (this.helpers.size >= 256) this.forgetHelpers(this.helpers.keys().next().value!);
        const ids = new Set<string>();
        const timer = this.time.later(() => { if (this.helpers.get(parent)?.ids === ids) this.forgetHelpers(parent); }, this.time.cap * 1000);
        timer.unref?.();
        helpers = { ids, since: this.time.now(), timer };
        this.helpers.set(parent, helpers);
      }
      if (helpers.ids.size < 999) helpers.ids.add(id);
      const run = this.runs.get(parent);
      if (run && !run.ended) {
        run.helped = true;
        this.time.cancel(run.grace);
        this.eligible(run);
      }
      return;
    }
    if (!helpers?.ids.delete(id)) return;
    if (helpers.ids.size) return;
    this.forgetHelpers(parent);
    const run = this.runs.get(parent);
    if (!run || run.ended) return;
    // A run followed after its helper started never saw that start.
    run.helped = true;
    if (run.held) this.awaitAnnounce(parent, run);
  }
  /** The announce turn usually starts within seconds; a helper that announces nothing ends the row. */
  private awaitAnnounce(session: string, run: Run) {
    this.time.cancel(run.grace);
    run.grace = this.time.later(() => { if (this.runs.get(session) === run && run.held) this.finish(session, run, "replied"); }, this.time.grace * 1000);
    run.grace.unref?.();
  }
  /** A chat followed while only its helpers work, its turn ended before this follow (the app follows
   * a chat afresh each time it opens): a row held for them, as if that turn had just ended. */
  private heldForHelpers(session: string): Run | undefined {
    const helpers = this.helpers.get(session);
    if (!helpers?.ids.size) return undefined;
    const id = `helpers\n${session}\n${helpers.since}`;
    const run: Run = { id, native: id, turns: new Set([id]), startedAt: helpers.since, seenAt: helpers.since, eligible: true, pending: this.waits.get(session)?.ids ?? new Set(), ended: false, held: true };
    this.runs.set(session, run);
    return run;
  }
  /** A request waiting on the person, or answered: the rows following its chat say Needs you, or
   * work again. The row only reflects it: every request still alerts as ever (`send` in index.ts). */
  human(session: string | undefined, requestID: string, resolved = false) {
    if (this.closed || !requestID) return;
    const changed = new Set<string>();
    if (resolved) {
      for (const [key, waits] of this.waits) if (waits.ids.delete(requestID)) {
        changed.add(key);
        if (!waits.ids.size) this.forgetWaits(key);
      }
    } else if (session) {
      let waits = this.waits.get(session);
      if (!waits) {
        if (this.waits.size >= 256) this.forgetWaits(this.waits.keys().next().value!);
        const ids = new Set<string>();
        const timer = this.time.later(() => { if (this.waits.get(session)?.ids === ids) this.forgetWaits(session); }, this.time.cap * 1000);
        timer.unref?.();
        waits = { ids, timer };
        this.waits.set(session, waits);
      }
      waits.ids.add(requestID);
      if (waits.ids.size > 999) waits.ids.delete(waits.ids.values().next().value!);
      changed.add(session);
    }
    for (const key of changed) {
      const run = this.runs.get(key);
      if (run && !run.ended) run.pending = this.waits.get(key)?.ids ?? new Set();
    }
    for (const target of this.targets.values()) {
      const run = target.run;
      if (!run || run.ended || !changed.has(target.follow.sessionKey)) continue;
      if (!target.announced) this.qualify(target);
      else this.emit(target, "update", run.pending.size ? "needsYou" : "working");
    }
  }
  /** `yielded`: the turn handed off to its helpers, whose announce turn carries on. */
  end(session: string, id: string, phase: "replied" | "failed" | "stopped", yielded = false) {
    const run = this.runs.get(session);
    if (run?.native === id && !run.ended && phase === "replied" && (yielded || this.helpers.get(session)?.ids.size)) {
      run.held = true;
      // Its helpers all ended before it yielded: the same minute as if the last had ended just now.
      if (run.helped && !this.helpers.get(session)?.ids.size) this.awaitAnnounce(session, run);
      return;
    }
    if (!run || run.native === id) this.forgetWaits(session);
    if (!run || run.native !== id || run.ended) return;
    this.finish(session, run, phase);
  }
  private finish(session: string, run: Run, phase: "replied" | "failed" | "stopped") {
    this.forgetWaits(session);
    this.time.cancel(run.grace);
    run.ended = true;
    run.held = false;
    for (const target of this.targets.values()) if (target.run === run) {
      this.clear(target);
      if (target.announced) this.emit(target, "end", phase);
      target.announced = false;
    }
  }
  private qualify(target: Target) {
    const follow = target.follow, run = target.run;
    if (!run || run.ended || target.announced || this.closed) return;
    this.time.cancel(target.timer);
    // Held with no helper left, the chat waits on their announce turn: nothing works until it
    // starts (`resume`), and none may come.
    if (run.held && !this.helpers.get(follow.sessionKey)?.ids.size) return;
    if (this.time.now() - run.startedAt >= this.time.cap) return;
    const manual = follow.mode === "manual" && !!follow.currentRun && run.turns.has(follow.currentRun.id);
    if (follow.mode === "manual" && !manual) return;
    if (!manual && !follow.backgrounded) return;
    const awayAt = this.away.get(target.device.id) ?? this.time.now();
    if (!manual && run.seenAt > awayAt + this.time.window) return;
    // A helper, a spawn or the app's hint for this run says it's long already; time decides the rest.
    const early = run.eligible || (follow.eligible && target.eligibleRun === run);
    const away = this.time.now() - awayAt;
    const remaining = early ? this.time.quick - away : Math.max(this.time.threshold - (this.time.now() - run.startedAt), this.time.settle - away);
    if (!manual && remaining > 0) {
      target.timer = this.time.later(() => { if (this.targets.get(target.key) === target && target.run === run) this.qualify(target); }, remaining * 1000);
      target.timer.unref?.();
      return;
    }
    target.announced = true;
    this.emit(target, "start", run.pending.size ? "needsYou" : "working");
    target.cap = this.time.later(() => {
      if (this.targets.get(target.key) !== target || target.run !== run || !target.announced) return;
      this.emit(target, "end", "stillWorking");
      target.announced = false;
      this.clear(target);
    }, (this.time.cap - (this.time.now() - run.startedAt)) * 1000);
    target.cap.unref?.();
  }
  /** Every event of a row goes out in order, through its queue: the relay drops one older than the
   * last it took, so a later event overtaking an earlier one would lose it. `stepOnly`, an update
   * that changes only the step, goes as one quick try (`forwardActivity`), so a slow relay holds
   * the row's next Needs you or end behind it for seconds at most, and `stepGap` keeps one at most
   * waiting. */
  private emit(target: Target, event: ActivityEvent["event"], phase: ActivityEvent["phase"], stepOnly = false) {
    const run = target.run!, device = target.device;
    // Every event says what the row is doing now, so a step held back for `stepGap` is never needed after it.
    this.time.cancel(target.stepTimer);
    target.stepTimer = undefined;
    target.sentAt = this.time.now();
    const step = event !== "end" && run.step && run.steps && run.stepAt !== undefined ? { step: run.step, steps: run.steps, stepAt: run.stepAt } : {};
    const message: ActivityEvent = { v: 1, trackingID: target.follow.trackingID, runID: createHash("sha256").update(run.id).digest("hex"), seq: this.next(), event, startedAt: run.startedAt, phase, needsYou: phase === "needsYou" ? Math.min(999, run.pending.size) : 0, ...(event === "end" ? { endedAt: Math.max(this.time.now(), run.startedAt) } : {}), ...step };
    target.queue = target.queue.catch(() => {}).then(async () => {
      if (this.closed) return;
      await this.post(device, message, stepOnly).catch(() => false);
    });
  }
  private forgetWaits(session: string) {
    const waits = this.waits.get(session);
    if (!waits) return;
    this.time.cancel(waits.timer);
    waits.ids.clear();
    this.waits.delete(session);
  }
  private clear(target: Target) {
    this.time.cancel(target.timer);
    this.time.cancel(target.cap);
    this.time.cancel(target.stepTimer);
    target.stepTimer = undefined;
  }
  private forgetHelpers(session: string) {
    const helpers = this.helpers.get(session);
    if (!helpers) return;
    this.time.cancel(helpers.timer);
    this.helpers.delete(session);
  }
  close() {
    this.closed = true;
    this.away.clear();
    for (const target of this.targets.values()) this.clear(target);
    this.targets.clear();
    for (const run of this.runs.values()) this.time.cancel(run.grace);
    this.runs.clear();
    for (const key of this.waits.keys()) this.forgetWaits(key);
    for (const key of this.helpers.keys()) this.forgetHelpers(key);
  }
}

/** The run an `eligible` hint speaks for: the one it names, or with no run named (the app's turn
 * ended), a row held for the chat's helpers. A late registration naming an earlier run never hands
 * its hint to the run going now. */
function hinted(follow: ActivityFollow, run: Run | undefined): Run | undefined {
  if (!follow.eligible || !run) return undefined;
  return (follow.currentRun ? run.turns.has(follow.currentRun.id) : run.held) ? run : undefined;
}

/** `stepOnly`: an update that changes only the step, which the next step or phase change makes
 * moot: one try with a short wait, since the row's later events queue behind it. */
export async function forwardActivity(device: Device, event: ActivityEvent, stepOnly = false): Promise<boolean> {
  // Never derive this route from a registration's arbitrary URL, and never retire ordinary tokens.
  for (let attempt = 0; attempt < (stepOnly ? 1 : event.event === "end" ? 3 : 2); attempt++) {
    try {
      const response = await fetch(`${forwarderOrigin()}/v1/activity/${encodeURIComponent(device.id)}`, { method: "POST", headers: { authorization: `Bearer ${device.token}`, "content-type": "application/json" }, body: JSON.stringify(event), redirect: "error", signal: AbortSignal.timeout(stepOnly ? 3_000 : 10_000) });
      if (response.status === 502) continue;
      // A relay older than the step fields refuses them: the same event without them still moves the card.
      if (response.status === 400 && event.step !== undefined) {
        const { step: _step, steps: _steps, stepAt: _stepAt, ...plain } = event;
        event = plain;
        attempt--;
        continue;
      }
      return response.status === 200;
    } catch { /* A bounded retry reuses exactly the same sequence. No sensitive logging. */ }
  }
  return false;
}
