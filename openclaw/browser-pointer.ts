// Drags in the agent's browser, for a person who took it over in Moonstone: a slider or puzzle
// CAPTCHA, a slider, drag and drop. OpenClaw's own input for that person (`browser.request`
// `POST /operator/input`) takes clicks, keys and text, and no drag, so this presses, moves and
// releases the mouse in the tab itself, over the DevTools port of the gateway's own Chrome, as
// OpenClaw's clicks reach it. Only while someone holds the browser's control, which pauses the
// agent's input; the app sends drags only while it's the one holding it. See README.md.
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";

export type PointerEvent = { type: "down" | "move" | "up"; x: number; y: number; t: number };
/** Reads the browser through this gateway's own `browser.request`: several on one connection, each
 * asked once the one before it answered. */
type Gateway = { browser: (requests: Array<{ method: string; path: string; query?: Record<string, string> }>) => Promise<any[]> };
/** Opens a DevTools socket: Node's own WebSocket, a fake in tests. */
type Connect = (url: string) => WebSocket;

/** A drag's press with no word from the app this long is let go: the app sends a move at least
 * every few seconds while a finger holds still. */
const IDLE_MS = 15_000;
/** At most this long between two events: the path's own timing, a stall cut short. */
const MAX_GAP_MS = 250;
/** Behind the finger by more than this, events go at twice its pace until the page catches up. */
const LATE_MS = 40;
/** A drag reads again this often whether someone still holds control and the tab still passes the
 * gateway's rules: control can lapse, or the page navigate somewhere the rules refuse, mid-drag. */
const RECHECK_MS = 2_000;

/** What the app may ask for: a CDP target id, a profile name, the gesture the events belong to
 * (its own id, so one gesture's late moves or release never touch another's press), and the
 * events: a press only first, a release only last. */
export function parsePointer(params: any): { targetId: string; profile?: string; gesture: string; events: PointerEvent[] } | undefined {
  const { targetId, profile, gesture } = params ?? {};
  if (typeof targetId !== "string" || !/^[A-Fa-f0-9]{16,64}$/u.test(targetId)) return undefined;
  if (profile !== undefined && (typeof profile !== "string" || !/^[\w-]{1,64}$/u.test(profile))) return undefined;
  if (typeof gesture !== "string" || !/^[\w-]{1,64}$/u.test(gesture)) return undefined;
  if (!Array.isArray(params.events) || params.events.length === 0 || params.events.length > 200) return undefined;
  const events: PointerEvent[] = [];
  for (const [index, event] of params.events.entries()) {
    const { type, x, y, t } = event ?? {};
    if (!["down", "move", "up"].includes(type)) return undefined;
    if ((type === "down" && index > 0) || (type === "up" && index < params.events.length - 1)) return undefined;
    // The page's CSS pixels, as the gateway's own clicks take them.
    if (![x, y].every((n) => typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 16_384)) return undefined;
    if (typeof t !== "number" || !Number.isFinite(t) || t < 0 || (events.length > 0 && t < events.at(-1)!.t)) return undefined;
    events.push({ type, x, y, t });
  }
  return { targetId, profile, gesture, events };
}

/** The tab's DevTools socket, only on this machine and only for the tab asked for: OpenClaw's own
 * tab list names it, so nothing the app sends can point this anywhere else. Not a tab whose page
 * the gateway's browser rules refused (`urlUnavailableReason`), which its own input won't drive. */
export function tabSocket(tabs: any, targetId: string): string | undefined {
  const tab = Array.isArray(tabs?.tabs) ? tabs.tabs.find((row: any) => row?.targetId === targetId) : undefined;
  if (typeof tab?.wsUrl !== "string" || tab.urlUnavailableReason) return undefined;
  let url: URL;
  try {
    url = new URL(tab.wsUrl);
  } catch {
    return undefined;
  }
  const local = ["127.0.0.1", "localhost", "[::1]"].includes(url.hostname);
  return url.protocol === "ws:" && local && !url.username && !url.password && url.search === "" &&
    url.pathname === `/devtools/page/${targetId}` ? url.href : undefined;
}

/** Someone holds the browser, and the tab's socket, as the gateway sees them now: the tab first
 * and control last, so a control let go of while the tab list loads isn't read as held. Who holds
 * it can't be read: the gateway answers that for the connection asking, which is the plugin's
 * own (ADR 0030); the app stops sending within seconds of losing it. */
async function look(gateway: Gateway | undefined, targetId: string, profile: string | undefined) {
  if (!gateway) throw new Refusal("UNAVAILABLE", "the plugin isn't running");
  const query = profile ? { profile } : undefined;
  const [tabs, control] = await gateway.browser([{ method: "GET", path: "/tabs", query }, { method: "GET", path: "/control", query }]);
  return { controlled: control?.controlled === true, url: tabSocket(tabs, targetId) };
}

class Refusal extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

/** One drag on one tab: its DevTools socket, the button it holds, and the events in order. */
class Drag {
  private socket: WebSocket | undefined;
  private opening: Promise<WebSocket> | undefined;
  private id = 0;
  /** Each event's answer, with the socket it went out on: a socket that closes fails only its own. */
  private replies = new Map<number, { socket: WebSocket; done: (ok: boolean) => void }>();
  /** Set as the press goes out, before Chrome answers: an answer that never comes still leaves a
   * button to let go of. */
  private pressed = false;
  private last: { x: number; y: number } | undefined;
  /** When the previous event went in, and its time on the app's clock. */
  private previous: { at: number; t: number } | undefined;
  /** How far behind the finger the page is: how late the previous event went in, against the
   * press's own pace. */
  private late = 0;
  private checkedAt = Date.now();
  private idle: ReturnType<typeof setTimeout> | undefined;
  /** Ended (released, idle, the plugin stopping): nothing more goes out but the release. */
  private ended = false;
  private ending: Promise<void> | undefined;
  /** The caller's standing for the batch under way (`send`), checked before each press or move. */
  private fence: (() => void) | undefined;
  chain: Promise<unknown> = Promise.resolve();

  /** The gesture this drag is, from its press. */
  readonly gesture: string;
  private readonly url: string;
  private readonly connect: Connect;
  /** Whether the drag may go on: someone holds control and the tab passes the gateway's rules. */
  private readonly allowed: () => Promise<boolean>;
  private readonly onEnd: () => void;

  constructor(gesture: string, url: string, connect: Connect, allowed: () => Promise<boolean>, onEnd: () => void) {
    this.gesture = gesture;
    this.url = url;
    this.connect = connect;
    this.allowed = allowed;
    this.onEnd = onEnd;
  }

  private open(): Promise<WebSocket> {
    if (this.socket?.readyState === 1) return Promise.resolve(this.socket);
    this.opening ??= new Promise<WebSocket>((resolve, reject) => {
      const socket = this.connect(this.url);
      const timer = setTimeout(() => { socket.close(); reject(new Error("DevTools didn't answer")); }, 5_000);
      socket.onopen = () => { clearTimeout(timer); this.socket = socket; resolve(socket); };
      socket.onerror = () => { clearTimeout(timer); reject(new Error("DevTools refused the connection")); };
      socket.onmessage = (message) => {
        try {
          const reply = JSON.parse(String(message.data));
          this.replies.get(reply.id)?.done(!reply.error);
          this.replies.delete(reply.id);
        } catch {}
      };
      socket.onclose = () => {
        for (const [id, reply] of this.replies) {
          if (reply.socket !== socket) continue;
          this.replies.delete(id);
          reply.done(false);
        }
        if (this.socket === socket) this.socket = undefined;
      };
    }).finally(() => { this.opening = undefined; });
    return this.opening;
  }

  /** Sends one mouse event and resolves once the page took it. Chrome takes a session's input in
   * order, and answers a pressed move only after its page has handled it (about 80 ms on the
   * dev gateway's headless Chrome), so a drag's moves go out at the finger's pace without
   * waiting for each answer (`send`), which would leave the page seconds behind. */
  private async mouse(type: string, x: number, y: number, held: boolean) {
    const release = type === "mouseReleased";
    // Ended: only the release goes out, and nothing else opens a socket that end() already closed.
    if (!release && this.ended) throw new Refusal("UNAVAILABLE", "the drag ended");
    const socket = await this.open();
    if (!release) {
      // Ended while the socket opened. And the caller's standing, right before the write, since it
      // can go during any await before it.
      if (this.ended) throw new Refusal("UNAVAILABLE", "the drag ended");
      try {
        this.fence?.();
      } catch {
        throw new Refusal("FORBIDDEN", "the connection that asked is gone");
      }
    }
    const id = ++this.id;
    const ok = await new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => { this.replies.delete(id); resolve(false); }, 5_000);
      this.replies.set(id, { socket, done: (answer) => { clearTimeout(timer); resolve(answer); } });
      if (type === "mousePressed") {
        this.pressed = true;
        this.last = { x, y };
      }
      socket.send(JSON.stringify({
        id,
        method: "Input.dispatchMouseEvent",
        // A click count of one, as a real mouse's: Chrome clicks on the release when the press had
        // one (whatever the release says), so a slow click or a press and hold still clicks.
        params: { type, x, y, button: type === "mouseMoved" && !held ? "none" : "left", buttons: held ? 1 : 0, clickCount: 1 },
      }));
    });
    if (!ok) throw new Error("The page didn't take the mouse");
  }

  /** A press is held or on its way: set as a batch with a press is queued, so a second call
   * sees it before the first's press goes out. Cleared by the release or the end. */
  pressClaimed = false

  /** Each event at the pace the finger made it, as a person's drag reaches the page. Events
   * arrive in batches a round trip apart, and the first waits for the tab's lookup: behind the
   * finger, they go at twice its pace until the page catches up, so the page never trails it by
   * more than a moment, nor jumps to where it is. */
  /** `fence` throws once the caller's own standing on the gateway is gone (the SDK's
   * `assertHandlerCurrent`): checked before every event, as control is every `RECHECK_MS`. A
   * release is always let through. */
  async send(events: PointerEvent[], fence?: () => void): Promise<number> {
    clearTimeout(this.idle);
    this.fence = fence;
    let sent = 0;
    /** Moves sent and not yet answered, checked before this batch answers. */
    const moving: Promise<void>[] = [];
    try {
      for (const event of events) {
        if (this.ended) throw new Refusal("UNAVAILABLE", "the drag ended");
        if (event.type !== "up") {
          if (Date.now() - this.checkedAt > RECHECK_MS) {
            if (!(await this.allowed().catch(() => false))) {
              await this.end();
              throw new Refusal("FORBIDDEN", "take control of the browser first");
            }
            this.checkedAt = Date.now();
          }
        }
        if (this.previous) {
          const natural = event.t - this.previous.t;
          const gap = Math.min(MAX_GAP_MS, natural);
          const since = Date.now() - this.previous.at;
          // On time, the rest of the gap; late, half of it, which earns back the other half.
          const wait = this.late > LATE_MS ? gap / 2 - since : gap - since;
          if (wait > 0) await new Promise((done) => setTimeout(done, wait));
          if (this.ended) throw new Refusal("UNAVAILABLE", "the drag ended");
          this.late = Math.max(0, this.late + (Date.now() - this.previous.at) - natural);
        }
        if (event.type === "down") {
          // Over it first, as a mouse arrives, then pressed.
          await this.mouse("mouseMoved", event.x, event.y, false);
          await this.mouse("mousePressed", event.x, event.y, true);
        } else if (event.type === "move") {
          const move = this.mouse("mouseMoved", event.x, event.y, this.pressed);
          move.catch(() => {});
          moving.push(move);
        } else {
          await this.mouse("mouseReleased", event.x, event.y, false);
          this.pressed = false;
          this.pressClaimed = false;
        }
        this.last = { x: event.x, y: event.y };
        this.previous = { at: Date.now(), t: event.t };
        sent++;
      }
      await Promise.all(moving);
    } finally {
      if (this.ended) {
        // end() lets go and closes.
      } else if (this.pressed) {
        this.idle = setTimeout(() => void this.end(), IDLE_MS);
        this.idle.unref?.();
      } else {
        this.finish();
      }
    }
    return sent;
  }

  /** Stops what's under way, lets go of a button still held (over a new socket if the old one
   * died), then closes. Safe to call from anywhere, more than once. */
  end(): Promise<void> {
    // One end for every caller, so the plugin's stop waits for a release already on its way.
    this.ending ??= (async () => {
      this.ended = true;
      clearTimeout(this.idle);
      // A socket still opening would open after the close below, and stay.
      await this.opening?.catch(() => {});
      if (this.pressed && this.last) {
        const { x, y } = this.last;
        // Once more over a fresh socket if the first one dropped or never answered: Chrome keeps
        // the button down for a session that went away mid-press.
        await this.mouse("mouseReleased", x, y, false).catch(() => {
          this.closeSocket();
          return this.mouse("mouseReleased", x, y, false);
        }).catch(() => {});
      }
      this.pressed = false;
      this.pressClaimed = false;
      this.finish();
    })();
    return this.ending;
  }

  private finish() {
    this.ended = true;
    clearTimeout(this.idle);
    this.closeSocket();
    this.onEnd();
  }

  private closeSocket() {
    this.socket?.close();
    this.socket = undefined;
  }
}

/** `gateway` reads the browser through this gateway's own `browser.request`, once the plugin's
 * service has started; undefined before. */
export function registerBrowserPointer(api: Pick<OpenClawPluginApi, "registerGatewayMethod">, gateway: () => Gateway | undefined,
                                       connect: Connect = (url) => new WebSocket(url)) {
  /** The drag on each tab, by its target id (unique across the browser's profiles), and the one
   * being set up, so two calls never make two. */
  const drags = new Map<string, Drag>();
  const starting = new Map<string, Promise<Drag>>();
  let stopped = false;
  /** Moves on each stop, so a lookup begun before one never starts a drag after a restart. */
  let generation = 0;

  /** A new drag on the tab, once the gateway says someone holds control and names its socket. */
  async function start(targetId: string, profile: string | undefined, gesture: string): Promise<Drag> {
    const begun = generation;
    const found = await look(gateway(), targetId, profile);
    if (stopped || begun !== generation) throw new Refusal("UNAVAILABLE", "the plugin isn't running");
    if (!found.controlled) throw new Refusal("FORBIDDEN", "take control of the browser first");
    if (!found.url) throw new Refusal("INVALID_REQUEST", "tab not found");
    const url = found.url;
    const allowed = async () => {
      const now = await look(gateway(), targetId, profile);
      return now.controlled && now.url === url;
    };
    const drag: Drag = new Drag(gesture, url, connect, allowed, () => { if (drags.get(targetId) === drag) drags.delete(targetId); });
    drags.set(targetId, drag);
    return drag;
  }

  api.registerGatewayMethod("moonstone.browser.pointer", async ({ params, client, respond, assertHandlerCurrent, signal, hasCurrentClientAuthority }) => {
    if (!client?.connect?.scopes?.includes("operator.admin")) {
      return respond(false, undefined, { code: "FORBIDDEN", message: "needs operator.admin" });
    }
    const asked = parsePointer(params);
    if (!asked) return respond(false, undefined, { code: "INVALID_REQUEST", message: "invalid pointer events" });
    if (stopped) return respond(false, undefined, { code: "UNAVAILABLE", message: "the plugin isn't running" });
    const { targetId, profile, gesture } = asked;
    let drag: Drag | undefined;
    try {
      // No await unless one is being set up: a pause here would let a second call start another.
      // A start that fails fails every call waiting on it, so none goes on to start its own.
      let held = drags.get(targetId);
      const pendingStart = held ? undefined : starting.get(targetId);
      if (pendingStart) held = await pendingStart;
      const events = asked.events;
      const pressing = events[0].type === "down";
      // A second press on a press held is refused, and leaves the held one as it is.
      if (pressing && held?.pressClaimed) return respond(false, undefined, { code: "INVALID_REQUEST", message: "a press is already held" });
      if (held && held.gesture !== gesture) {
        // A late move or release of a gesture already let go of touches another's drag nothing.
        if (!pressing) return respond(true, { sent: 0 });
        held = undefined;
      }
      drag = held;
      if (!drag) {
        // Nothing held here: a move or release whose press is gone goes nowhere, and a new drag
        // starts at its press.
        if (!pressing) return respond(true, { sent: 0 });
        const pending = start(targetId, profile, gesture);
        starting.set(targetId, pending);
        try {
          drag = await pending;
        } finally {
          if (starting.get(targetId) === pending) starting.delete(targetId);
        }
      }
      const current = drag;
      if (events.some((event) => event.type === "down")) current.pressClaimed = true;
      // The plugin's registration, and the caller's own connection and authority, all still current.
      const fence = () => {
        assertHandlerCurrent?.();
        if (signal?.aborted || hasCurrentClientAuthority?.() === false) throw new Error("the caller is gone");
      };
      const run = current.chain.then(() => current.send(events, fence));
      current.chain = run.catch(() => {});
      respond(true, { sent: await run });
    } catch (error) {
      // Only the drag that failed: another call's may be under way.
      await drag?.end();
      const refusal = error instanceof Refusal ? error : new Refusal("UNAVAILABLE", error instanceof Error ? error.message : "the drag didn't go through");
      respond(false, undefined, { code: refusal.code, message: refusal.message });
    }
  }, { scope: "operator.admin" });

  return {
    /** The plugin's service starting (again): drags may start. */
    open() {
      stopped = false;
    },
    /** Lets go of every button held, as the plugin stops; drags still being set up never start. */
    async close() {
      stopped = true;
      generation++;
      starting.clear();
      await Promise.all([...drags.values()].map((drag) => drag.end()));
      drags.clear();
    },
  };
}
