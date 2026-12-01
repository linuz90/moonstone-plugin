import assert from "node:assert/strict";
import { test } from "node:test";
import type { OpenClawPluginApi } from "openclaw/plugin-sdk/plugin-entry";
import { parsePointer, registerBrowserPointer, tabSocket } from "../browser-pointer.ts";

const targetId = "60D38F80EDBF8BB29C17854AB17802EA";
const wsUrl = `ws://127.0.0.1:18800/devtools/page/${targetId}`;

test("pointer events are checked before anything reaches the browser", () => {
  const down = { type: "down", x: 10, y: 20, t: 0 };
  const up = { type: "up", x: 10, y: 20, t: 9 };
  assert.deepEqual(parsePointer({ targetId, gesture: "g1", events: [down, up] }), { targetId, profile: undefined, gesture: "g1", events: [down, up] });
  assert.equal(parsePointer({ targetId, events: [down] }), undefined);
  assert.equal(parsePointer({ targetId, gesture: "g1", events: [{ ...down, type: "move" }, down] }), undefined);
  assert.equal(parsePointer({ targetId, gesture: "g1", events: [up, { ...up, type: "move", t: 10 }] }), undefined);
  assert.equal(parsePointer({ targetId: "t2", events: [down] }), undefined);
  assert.equal(parsePointer({ targetId, profile: "../x", events: [down] }), undefined);
  assert.equal(parsePointer({ targetId, events: [] }), undefined);
  assert.equal(parsePointer({ targetId, events: Array(201).fill(down) }), undefined);
  assert.equal(parsePointer({ targetId, events: [{ ...down, type: "click" }] }), undefined);
  assert.equal(parsePointer({ targetId, events: [{ ...down, x: -1 }] }), undefined);
  assert.equal(parsePointer({ targetId, events: [{ ...down, y: Infinity }] }), undefined);
  assert.equal(parsePointer({ targetId, events: [{ ...down, t: 5 }, { ...down, type: "move", t: 4 }] }), undefined);
});

test("only the asked tab's DevTools socket on this machine is ever opened", () => {
  const tabs = (url: unknown, id = targetId) => ({ tabs: [{ targetId: "OTHER0000000000000000000000000000", wsUrl: "ws://127.0.0.1:18800/devtools/page/OTHER" }, { targetId: id, wsUrl: url }] });
  assert.equal(tabSocket(tabs(wsUrl), targetId), wsUrl);
  assert.equal(tabSocket(tabs(`ws://localhost:18800/devtools/page/${targetId}`), targetId), `ws://localhost:18800/devtools/page/${targetId}`);
  assert.equal(tabSocket(tabs(`ws://10.0.0.5:18800/devtools/page/${targetId}`), targetId), undefined);
  assert.equal(tabSocket(tabs(`wss://127.0.0.1:18800/devtools/page/${targetId}`), targetId), undefined);
  assert.equal(tabSocket(tabs("ws://127.0.0.1:18800/devtools/browser/abc"), targetId), undefined);
  assert.equal(tabSocket(tabs(`ws://127.0.0.1:18800/devtools/page/${targetId}?x=1`), targetId), undefined);
  assert.equal(tabSocket(tabs(wsUrl, "SOMEONEELSE0000000000000000000000"), targetId), undefined);
  assert.equal(tabSocket({}, targetId), undefined);
  // A page the gateway's browser rules refused, which OpenClaw lists with its socket all the same.
  assert.equal(tabSocket({ tabs: [{ targetId, wsUrl, urlUnavailableReason: "navigation-blocked" }] }, targetId), undefined);
});

/** A DevTools page socket that answers every command and records the mouse events. Its close
 * lands a moment after `close()`, as a real socket's does, with answers still arriving meanwhile. */
function fakeDevTools({ silent, dropOnce, heldOnce }: { silent?: string; dropOnce?: string; heldOnce?: string } = {}) {
  const once = new Set<string>();
  const first = (kind: string, type: string | undefined) => type !== undefined && !once.has(kind) && (once.add(kind), true);
  let held: (() => void) | undefined;
  const sent: any[] = [];
  const opened: string[] = [];
  const connect = (url: string) => {
    opened.push(url);
    const socket: any = {
      readyState: 0,
      send(data: string) {
        const message = JSON.parse(data);
        sent.push(message.params);
        const answer = () => socket.onmessage?.({ data: JSON.stringify({ id: message.id, result: {} }) });
        const { type } = message.params;
        // `silent`: the first such event Chrome never answers. `dropOnce`: the socket drops as the
        // first such event goes. `heldOnce`: the first such event's answer waits for `answerHeld`.
        if (type === silent && first("silent", silent)) return;
        if (type === dropOnce && first("drop", dropOnce)) return queueMicrotask(() => socket.close());
        if (type === heldOnce && first("held", heldOnce)) return void (held = answer);
        queueMicrotask(answer);
      },
      close() {
        if (socket.readyState >= 2) return;
        socket.readyState = 2;
        setImmediate(() => { socket.readyState = 3; socket.onclose?.(); });
      },
    };
    queueMicrotask(() => { socket.readyState = 1; socket.onopen?.(); });
    return socket as WebSocket;
  };
  return { sent, opened, connect, answerHeld: () => held?.() };
}

function register(gateway: (method: string, path: string) => any, connect: (url: string) => WebSocket) {
  type Register = OpenClawPluginApi["registerGatewayMethod"];
  let handler: Parameters<Register>[1];
  const pointer = registerBrowserPointer({
    registerGatewayMethod(name, registered, options) {
      assert.equal(name, "moonstone.browser.pointer");
      assert.deepEqual(options, { scope: "operator.admin" });
      handler = registered;
    },
  }, () => ({
    async browser(requests) {
      // In order, as the plugin's own reads go.
      const answers = [];
      for (const { method, path } of requests) answers.push(await gateway(method, path));
      return answers;
    },
  }), connect);
  const call = (params: unknown, scopes = ["operator.admin"]) => new Promise<unknown[]>((resolve) => {
    void handler({ client: { connect: { scopes } }, params, respond: (...args: unknown[]) => resolve(args) } as Parameters<typeof handler>[0]);
  });
  return { call, pointer };
}

test("a drag presses, moves and releases in the tab, only while someone holds the browser", async () => {
  const devtools = fakeDevTools();
  let controlled = false;
  const { call } = register((method, path) => {
    assert.equal(method, "GET");
    if (path === "/control") return { controlled, byYou: false };
    return { tabs: [{ targetId, wsUrl }] };
  }, devtools.connect);

  const events = [{ type: "down", x: 10, y: 20, t: 0 }, { type: "move", x: 30, y: 21, t: 16 }, { type: "up", x: 60, y: 22, t: 32 }];
  assert.deepEqual(await call({ targetId, gesture: "g1", events }, ["operator.write"]), [false, undefined, { code: "FORBIDDEN", message: "needs operator.admin" }]);
  assert.deepEqual(await call({ targetId, gesture: "g1", events }), [false, undefined, { code: "FORBIDDEN", message: "take control of the browser first" }]);
  assert.deepEqual(devtools.opened, []);

  controlled = true;
  assert.deepEqual(await call({ targetId: "AB".repeat(16), gesture: "g1", events }), [false, undefined, { code: "INVALID_REQUEST", message: "tab not found" }]);
  assert.deepEqual(await call({ targetId, gesture: "g1", events }), [true, { sent: 3 }]);
  assert.deepEqual(devtools.opened, [wsUrl]);
  assert.deepEqual(devtools.sent.map(({ type, x, y, button, buttons }) => [type, x, y, button, buttons]), [
    ["mouseMoved", 10, 20, "none", 0],
    ["mousePressed", 10, 20, "left", 1],
    ["mouseMoved", 30, 21, "left", 1],
    ["mouseReleased", 60, 22, "left", 0],
  ]);
});

test("a drag split across calls keeps one press, and a press left held is let go when the plugin stops", async () => {
  const devtools = fakeDevTools();
  let looked = 0;
  const { call, pointer } = register((_method, path) => {
    looked++;
    return path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] };
  }, devtools.connect);

  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "down", x: 5, y: 5, t: 0 }] }), [true, { sent: 1 }]);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "move", x: 9, y: 5, t: 10 }] }), [true, { sent: 1 }]);
  // One socket and one lookup for the whole drag.
  assert.deepEqual(devtools.opened, [wsUrl]);
  assert.equal(looked, 2);
  await pointer.close();
  assert.deepEqual(devtools.sent.at(-1), { type: "mouseReleased", x: 9, y: 5, button: "left", buttons: 0, clickCount: 1 });
});

test("a move or release with no press held starts nothing, and two calls at once make one drag", async () => {
  const devtools = fakeDevTools();
  let looked = 0;
  let answer!: () => void;
  const answered = new Promise<void>((done) => { answer = done; });
  const { call } = register(async (_method, path) => {
    looked++;
    await answered;
    return path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] };
  }, devtools.connect);

  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "move", x: 1, y: 1, t: 0 }, { type: "up", x: 1, y: 1, t: 5 }] }), [true, { sent: 0 }]);
  assert.equal(looked, 0);

  const first = call({ targetId, gesture: "g1", events: [{ type: "down", x: 5, y: 5, t: 0 }] });
  const second = call({ targetId, gesture: "g2", events: [{ type: "down", x: 5, y: 5, t: 0 }, { type: "move", x: 6, y: 5, t: 10 }] });
  answer();
  assert.deepEqual(await first, [true, { sent: 1 }]);
  // The second press waited on the same start, and finds the first's press held.
  assert.deepEqual(await second, [false, undefined, { code: "INVALID_REQUEST", message: "a press is already held" }]);
  assert.equal(looked, 2);
  assert.deepEqual(devtools.opened, [wsUrl]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved", "mousePressed"]);
});

test("a start the gateway refuses fails every call waiting on it, and starts nothing", async () => {
  const devtools = fakeDevTools();
  let looked = 0;
  let answer!: () => void;
  const answered = new Promise<void>((done) => { answer = done; });
  const { call } = register(async (_method, path) => {
    looked++;
    await answered;
    return path === "/control" ? { controlled: looked > 2, byYou: false } : { tabs: [{ targetId, wsUrl }] };
  }, devtools.connect);
  const calls = [0, 1, 2].map(() => call({ targetId, gesture: "g1", events: [{ type: "down", x: 5, y: 5, t: 0 }] }));
  answer();
  for (const result of await Promise.all(calls)) {
    assert.deepEqual(result, [false, undefined, { code: "FORBIDDEN", message: "take control of the browser first" }]);
  }
  assert.equal(looked, 2);
  assert.deepEqual(devtools.opened, []);
});

test("a press whose answer never came is still let go of when the plugin stops", async () => {
  const devtools = fakeDevTools({ silent: "mousePressed" });
  const { call, pointer } = register((_method, path) => path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  const pressing = call({ targetId, gesture: "g1", events: [{ type: "down", x: 7, y: 8, t: 0 }] });
  while (!devtools.sent.some(({ type }) => type === "mousePressed")) await new Promise((done) => setTimeout(done, 1));
  await pointer.close();
  assert.deepEqual(devtools.sent.map(({ type, x, y }) => [type, x, y]), [["mouseMoved", 7, 8], ["mousePressed", 7, 8], ["mouseReleased", 7, 8]]);
  assert.equal((await pressing)[0], false);
});

test("a drag whose control lapsed lets go and goes no further", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000 });
  const devtools = fakeDevTools();
  let controlled = true;
  const { call } = register((_method, path) => path === "/control" ? { controlled, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "down", x: 5, y: 5, t: 0 }] }), [true, { sent: 1 }]);
  controlled = false;
  t.mock.timers.tick(3_000);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "move", x: 9, y: 5, t: 3_000 }] }),
    [false, undefined, { code: "FORBIDDEN", message: "take control of the browser first" }]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved", "mousePressed", "mouseReleased"]);
});

test("a late move or release from a gesture already let go of never touches the next one's press", async () => {
  const devtools = fakeDevTools();
  const { call } = register((_method, path) => path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  assert.deepEqual(await call({ targetId, gesture: "g2", events: [{ type: "down", x: 5, y: 5, t: 0 }] }), [true, { sent: 1 }]);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "up", x: 1, y: 1, t: 0 }] }), [true, { sent: 0 }]);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "move", x: 2, y: 2, t: 0 }] }), [true, { sent: 0 }]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved", "mousePressed"]);
});

test("a press stops at the write once the connection that asked is gone", async () => {
  const devtools = fakeDevTools();
  let current = true;
  type Register = OpenClawPluginApi["registerGatewayMethod"];
  let handler!: Parameters<Register>[1];
  registerBrowserPointer({ registerGatewayMethod(_name, registered) { handler = registered; } },
    () => ({ browser: async (requests) => requests.map(({ path }) => path === "/control" ? { controlled: true } : { tabs: [{ targetId, wsUrl }] }) }),
    devtools.connect);
  const result = new Promise<unknown[]>((resolve) => {
    void handler({
      client: { connect: { scopes: ["operator.admin"] } },
      params: { targetId, gesture: "g1", events: [{ type: "down", x: 3, y: 3, t: 0 }] },
      assertHandlerCurrent: () => { if (!current) throw new Error("gone"); current = false; },
      respond: (...args: unknown[]) => resolve(args),
    } as Parameters<typeof handler>[0]);
  });
  // The hover went out; the caller is gone by the press, which never goes.
  assert.deepEqual(await result, [false, undefined, { code: "FORBIDDEN", message: "the connection that asked is gone" }]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved"]);
});

test("a lookup begun before the plugin stopped never starts a drag after it starts again", async () => {
  const devtools = fakeDevTools();
  let answer!: () => void;
  const answered = new Promise<void>((done) => { answer = done; });
  const { call, pointer } = register(async (_method, path) => {
    await answered;
    return path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] };
  }, devtools.connect);
  const old = call({ targetId, gesture: "g1", events: [{ type: "down", x: 5, y: 5, t: 0 }] });
  await pointer.close();
  pointer.open();
  answer();
  assert.deepEqual(await old, [false, undefined, { code: "UNAVAILABLE", message: "the plugin isn't running" }]);
  assert.deepEqual(devtools.opened, []);
  assert.deepEqual(await call({ targetId, gesture: "g2", events: [{ type: "down", x: 5, y: 5, t: 0 }] }), [true, { sent: 1 }]);
});

test("a release whose socket dropped goes again over a fresh one", async () => {
  const devtools = fakeDevTools({ dropOnce: "mouseReleased" });
  const { call, pointer } = register((_method, path) => path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "down", x: 4, y: 4, t: 0 }] }), [true, { sent: 1 }]);
  await pointer.close();
  assert.deepEqual(devtools.opened, [wsUrl, wsUrl]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved", "mousePressed", "mouseReleased", "mouseReleased"]);
});

test("a release that went unanswered goes again over a fresh socket, which the old one's close leaves alone", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  // The first release is never answered; the retry's answer comes only after the old socket closed.
  const devtools = fakeDevTools({ silent: "mouseReleased", heldOnce: "mouseReleased" });
  const { call, pointer } = register((_method, path) => path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  assert.deepEqual(await call({ targetId, gesture: "g1", events: [{ type: "down", x: 4, y: 4, t: 0 }] }), [true, { sent: 1 }]);
  let closed = false;
  const closing = pointer.close().then(() => { closed = true; });
  const releases = () => devtools.sent.filter(({ type }) => type === "mouseReleased").length;
  while (releases() < 1) await new Promise(setImmediate);
  // Chrome never answered the release, over a socket that still reads as open.
  t.mock.timers.tick(5_000);
  while (releases() < 2) await new Promise(setImmediate);
  // The old socket's close lands with the retry still unanswered, and fails only its own.
  for (let i = 0; i < 3; i++) await new Promise(setImmediate);
  assert.equal(closed, false);
  devtools.answerHeld();
  await closing;
  assert.deepEqual(devtools.opened, [wsUrl, wsUrl]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved", "mousePressed", "mouseReleased", "mouseReleased"]);
});

test("a press whose hover answers after the plugin stopped opens no socket of its own", async () => {
  const devtools = fakeDevTools({ heldOnce: "mouseMoved" });
  const { call, pointer } = register((_method, path) => path === "/control" ? { controlled: true, byYou: false } : { tabs: [{ targetId, wsUrl }] },
    devtools.connect);
  const pressing = call({ targetId, gesture: "g1", events: [{ type: "down", x: 3, y: 3, t: 0 }] });
  while (devtools.sent.length === 0) await new Promise(setImmediate);
  // The plugin stops with the hover's answer on its way, which lands as the socket closes.
  await pointer.close();
  devtools.answerHeld();
  assert.deepEqual(await pressing, [false, undefined, { code: "UNAVAILABLE", message: "the drag ended" }]);
  assert.deepEqual(devtools.opened, [wsUrl]);
  assert.deepEqual(devtools.sent.map(({ type }) => type), ["mouseMoved"]);
});
