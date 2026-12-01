// The devices this gateway alerts: their public keys and where to send, in one file only the
// gateway's user can read. Nothing here can open a sealed message.
import { chmodSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { parseActivities, type ActivityFollow } from "./activity.ts";

export type Device = {
  v: 2;
  id: string;
  name?: string;
  /** The forwarder's URL for this device. */
  forwarder: string;
  token: string;
  p256dh: string;
  auth: string;
  /** False: this device asked for alerts without message text. */
  text?: boolean;
  /** The chats this device follows on its Lock Screen (PROTOCOL.md, Live Activities). */
  activities?: ActivityFollow[];
  /** The chats this device muted: session key to when the mute ends, epoch ms, 0 for until unmuted
   * (PROTOCOL.md, Muted chats). */
  muted?: Record<string, number>;
  /** False limits channel requests to the sessions this device follows (PROTOCOL.md). */
  otherChannels?: boolean;
  followed?: string[];
  /** The gateway's id for the app that registered this device, as its presence entries carry it,
   * and the person it was signed in as: taken from that connection, never from what it sent, so a
   * reply can tell this device's own use from its person's other devices (PROTOCOL.md, In use
   * elsewhere). */
  gatewayDevice?: string;
  person?: string;
};

/** At most this many muted chats per device. */
export const maxMuted = 256;
const maxFollowed = 256;

/** A device's muted chats, checked: undefined when it sent none, false when it isn't a mute list. */
export function parseMuted(value: any): Record<string, number> | undefined | false {
  if (value == null) return undefined;
  if (typeof value !== "object" || Array.isArray(value)) return false;
  const entries = Object.entries(value);
  if (entries.length > maxMuted) return false;
  for (const [key, until] of entries) {
    if (!key.startsWith("agent:") || key.length > 512 || typeof until !== "number" || !Number.isFinite(until) || until < 0) return false;
  }
  return entries.length ? Object.fromEntries(entries) as Record<string, number> : undefined;
}

function parseFollowed(value: unknown): string[] | undefined | false {
  if (value == null) return undefined;
  if (!Array.isArray(value) || value.length > maxFollowed) return false;
  for (const key of value) {
    if (typeof key !== "string" || !key.startsWith("agent:") || Array.from(key).length > 512) return false;
  }
  return value.length ? value : undefined;
}

const base64url = /^[A-Za-z0-9_-]+$/u;

/** The one host this plugin ever posts to. A client that can register a device can't point it
 * anywhere else, so it can't make your gateway send a request of its choosing. Set
 * MOONSTONE_FORWARDER_ORIGIN only to test against a forwarder of your own. */
export const forwarderOrigin = () => process.env.MOONSTONE_FORWARDER_ORIGIN ?? "https://openclaw-client-relay.linuz90.workers.dev";

/** A device can get every approval and question, so adding one takes the right to see them. */
export const canRegister = (scopes: string[] = []) =>
  scopes.includes("operator.admin") || (scopes.includes("operator.approvals") && scopes.includes("operator.questions"));

/** What a client sent, checked, or null. */
export function parseDevice(input: any): Device | null {
  if (!input || typeof input !== "object") return null;
  const { id, name, forwarder, token, p256dh, auth, text, otherChannels } = input;
  const activities = parseActivities(input.activities);
  if (activities === false) return null;
  const muted = parseMuted(input.muted);
  if (muted === false) return null;
  const followed = parseFollowed(input.followed);
  if (followed === false || (otherChannels !== undefined && typeof otherChannels !== "boolean")) return null;
  if (typeof id !== "string" || !base64url.test(id) || typeof token !== "string" || !token) return null;
  if (typeof p256dh !== "string" || !base64url.test(p256dh) || Buffer.from(p256dh, "base64url").length !== 65) return null;
  if (typeof auth !== "string" || !base64url.test(auth) || Buffer.from(auth, "base64url").length !== 16) return null;
  let url: URL;
  try {
    url = new URL(forwarder);
  } catch {
    return null;
  }
  if (url.origin !== forwarderOrigin() || url.pathname !== `/v1/forward/${id}` || url.search || url.hash) return null;
  const gatewayDevice = shortText(input.gatewayDevice), person = shortText(input.person);
  return {
    v: 2, id, name: typeof name === "string" ? name.slice(0, 80) : undefined, forwarder, token, p256dh, auth, text: text !== false,
    ...(activities?.length ? { activities } : {}), ...(muted ? { muted } : {}),
    ...(otherChannels !== undefined ? { otherChannels } : {}), ...(followed ? { followed } : {}),
    ...(gatewayDevice ? { gatewayDevice } : {}), ...(person ? { person } : {}),
  };
}

const shortText = (value: unknown) => typeof value === "string" && value && value.length <= 256 ? value : undefined;

export class DeviceFile {
  private readonly path: string;

  constructor(path: string) {
    this.path = path;
  }

  list(): Device[] {
    try {
      const values = JSON.parse(readFileSync(this.path, "utf8"));
      return Array.isArray(values) ? values.map(parseDevice).filter((device): device is Device => device !== null) : [];
    } catch {
      return [];
    }
  }

  /** Written beside it and renamed over it, so a crash mid-write leaves the old list, not none. */
  private write(devices: Device[]) {
    mkdirSync(dirname(this.path), { recursive: true });
    const temporary = `${this.path}.tmp`;
    writeFileSync(temporary, JSON.stringify(devices, null, 2), { mode: 0o600 });
    chmodSync(temporary, 0o600);
    renameSync(temporary, this.path);
  }

  add(device: Device) {
    this.write([...this.list().filter((d) => d.id !== device.id), device]);
  }

  /** `token`: only while the device is still registered with it. */
  remove(id: string, token?: string): boolean {
    const devices = this.list();
    const kept = devices.filter((d) => d.id !== id || (token !== undefined && d.token !== token));
    this.write(kept);
    return kept.length !== devices.length;
  }
}

/** The number sealed into every message: a device opens each number once and never one far behind
 * the newest, so nobody who keeps a sealed body can show it again. It runs on the clock so a lost
 * file costs nothing, and on the file so a clock set back can't repeat a number. */
export class Sequence {
  private readonly path: string;
  private last = 0;

  constructor(path: string) {
    this.path = path;
    try {
      this.last = Number(readFileSync(path, "utf8")) || 0;
    } catch {}
  }

  next(now = Date.now()): number {
    this.last = Math.max(now, this.last + 1);
    mkdirSync(dirname(this.path), { recursive: true });
    const temporary = `${this.path}.tmp`;
    writeFileSync(temporary, String(this.last), { mode: 0o600 });
    renameSync(temporary, this.path);
    return this.last;
  }
}
