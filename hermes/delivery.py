"""Private device file and bounded, off-hook forwarding. No Hermes or Moonstone imports."""

import contextlib
import fcntl
import json
import logging
import os
from pathlib import Path
import queue
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives.asymmetric import ec
from .seal import decode, encode, seal
from .activity import NEWER_FIELDS, activities_registration

LOG = logging.getLogger("moonstone.notifications")


def forwarder_origin():
    """The one host this plugin posts to, so a registration can't aim your Hermes elsewhere.
    Set MOONSTONE_FORWARDER_ORIGIN only to test against a forwarder of your own."""
    return os.environ.get("MOONSTONE_FORWARDER_ORIGIN", "https://openclaw-client-relay.linuz90.workers.dev")


MAX_MUTED = 256
MAX_FOLLOWED = 256
# The queue's 64 places are for alerts and phase changes: a step-only update joins only while
# fewer than this many wait.
STEP_ROOM = 16
# Room for both full lists of 512-character session keys, even when JSON escapes non-ASCII keys.
MAX_REGISTRATION = 4 * 1024 * 1024


def muted_registration(value):
    """A device's muted chats: session key to when the mute ends, epoch ms, 0 for until unmuted."""
    if value is None:
        return None
    if not isinstance(value, dict) or len(value) > MAX_MUTED:
        raise ValueError("Invalid muted chats")
    for key, until in value.items():
        if (not isinstance(key, str) or not key.startswith("agent:") or len(key) > 512
                or type(until) not in (int, float) or until != until or until < 0 or until == float("inf")):
            raise ValueError("Invalid muted chats")
    return dict(value) or None


def followed_registration(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_FOLLOWED or any(
        not isinstance(key, str) or not key.startswith("agent:") or len(key) > 512 for key in value
    ):
        raise ValueError("Invalid followed chats")
    return list(value) or None


GUEST = re.compile(r"^agent:[^:]+:((?:ios-native-|dashboard:).*)-guest-of-([^:]+)$")


def host_key(session_key):
    """The chat a guest's session speaks in: a guest's reply is muted with its chat."""
    match = GUEST.match(session_key or "")
    return f"agent:{match.group(2)}:{match.group(1)}" if match else None


def for_device(alert, device, now=None):
    """Skip an unfollowed channel's request if the device opted out. Refresh a muted chat's reply."""
    if (alert.get("askedIn") and "test" not in alert and device.get("otherChannels") is False
            and alert.get("sessionKey") not in device.get("followed", ())):
        return None
    muted = device.get("muted")
    if alert.get("kind") != "reply" or not muted or "test" in alert:
        return alert
    until = muted.get(alert.get("sessionKey"))
    if until is None and host_key(alert.get("sessionKey")):
        until = muted.get(host_key(alert.get("sessionKey")))
    if until is None or (until != 0 and until <= (time.time() * 1000 if now is None else now)):
        return alert
    return {"v": 2, "kind": "refresh", "sessionKey": alert["sessionKey"], "agentId": alert.get("agentId")}


def registration(value):
    if not isinstance(value, dict) or type(value.get("v")) is not int or value["v"] != 2:
        raise ValueError("Unsupported registration")
    for key, limit in (("id", 256), ("name", 256), ("forwarder", 2048), ("token", 2048),
                       ("p256dh", 87), ("auth", 22)):
        item = value.get(key)
        if not isinstance(item, str) or not item or len(item) > limit or any(ord(c) < 32 for c in item):
            raise ValueError("Invalid registration field")
    if type(value.get("text")) is not bool:
        raise ValueError("Expected text preference")
    if value["forwarder"] != f'{forwarder_origin()}/v1/forward/{urllib.parse.quote(value["id"], safe="")}':
        raise ValueError("Forwarder must be this device's route on the pinned host")
    value["token"].encode("ascii")
    public, auth = decode(value["p256dh"]), decode(value["auth"])
    if len(public) != 65 or public[0] != 4 or len(auth) != 16:
        raise ValueError("Invalid recipient keys")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public)
    activities = activities_registration(value.get("activities"))
    muted = muted_registration(value.get("muted"))
    followed = followed_registration(value.get("followed"))
    if "otherChannels" in value and type(value["otherChannels"]) is not bool:
        raise ValueError("Expected other channels preference")
    return {**{key: value[key] for key in ("v", "id", "name", "forwarder", "token", "p256dh", "auth", "text")},
            **({"activities": activities} if activities else {}), **({"muted": muted} if muted else {}),
            **({"otherChannels": value["otherChannels"]} if "otherChannels" in value else {}),
            **({"followed": followed} if followed else {})}


def same(a, b):
    """One registration on the forwarder, its route and the token it answers for, whatever its
    notification preferences say: those can change each time the app comes and goes."""
    return a["id"] == b["id"] and a["token"] == b["token"]


class Devices:
    def __init__(self, home, sequence_home=None):
        self.file = Path(home) / "moonstone.json"
        # One recipient is registered in several profiles. Their sequences must never collide.
        self.sequence = Path(sequence_home or home) / "moonstone.sequence"
        self.health = Path(home) / "moonstone.deliveries"

    @contextlib.contextmanager
    def locked(self, file=None):
        # CLI registration and the gateway's worker are separate processes.
        fd = os.open(str(file or self.file) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def next_seq(self):
        """The number sealed into every message: a device opens each number once and never one far
        behind the newest, so nobody who keeps a sealed body can show it again. It runs on the clock
        so a lost file costs nothing, and on the file so a clock set back can't repeat a number."""
        with self.locked(self.sequence.parent / "moonstone.json"):
            try:
                last = int(self.sequence.read_text(encoding="ascii"))
            except (OSError, ValueError):
                last = 0
            value = max(int(time.time() * 1000), last + 1)
            fd, temp = tempfile.mkstemp(prefix=".moonstone-", dir=self.sequence.parent)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as out:
                    out.write(str(value))
                os.replace(temp, self.sequence)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
            return value

    def _read(self):
        if not self.file.exists():
            return []
        if self.file.is_symlink():
            raise ValueError("Device file cannot be a symlink")
        return json.loads(self.file.read_text(encoding="utf-8"))

    def _devices(self):
        # A record this version can't read (a newer plugin's, before a rollback) costs only its
        # own device, which the app registers again on its next visit.
        devices = []
        for item in self._read():
            try:
                devices.append(registration(item))
            except (ValueError, TypeError):
                pass
        return devices

    def all(self):
        with self.locked():
            return self._devices()

    def _deliveries(self):
        try:
            value = json.loads(self.health.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def deliveries(self):
        # Dashboard sibling-profile routes run in a plugin host, apart from the turn's worker.
        with self.locked():
            ids = {d["id"] for d in self._devices()}
            return {key: value for key, value in self._deliveries().items() if key in ids}

    def note_delivery(self, device, value):
        with self.locked():
            records = self._devices()
            if not any(same(device, d) for d in records):
                return  # A late answer belongs to a removed or replaced registration.
            ids = {d["id"] for d in records}
            values = {key: item for key, item in self._deliveries().items() if key in ids}
            if values.get(device["id"], {}).get("seq", 0) >= value["seq"]:
                return
            values[device["id"]] = value
            self._save_health(values)

    def _save_health(self, values):
        fd, temp = tempfile.mkstemp(prefix=".moonstone-", dir=self.health.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(values, out, separators=(",", ":"))
            os.replace(temp, self.health)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def change(self, device=None, remove=None):
        with self.locked():
            records = self._devices()
            if device is not None:
                device = registration(device)
                if not any(same(device, d) for d in records):
                    health = self._deliveries()
                    if health.pop(device["id"], None) is not None:
                        self._save_health(health)
                records = [d for d in records if d["id"] != device["id"]] + [device]
            if remove is not None:
                # A late 410 must not erase a freshly re-registered device with the same id.
                records = [d for d in records if not same(d, remove)]
            fd, temp = tempfile.mkstemp(prefix=".moonstone-", dir=self.file.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(records, out, ensure_ascii=False, separators=(",", ":"))
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp, self.file)  # mkstemp is always 0600.
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never send a forward token to another URL.


class Delivery:
    def __init__(self, devices):
        self.devices = devices
        self.pending = queue.Queue(maxsize=64)
        self.stopping = threading.Event()
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        # Cloudflare, in front of the forwarder, refuses urllib's default User-Agent
        # ("Python-urllib/3.x") with a 403 (error 1010) before the forwarder sees the request.
        self.http.addheaders = [("User-Agent", "Moonstone-Plugin-Hermes")]
        self.worker = threading.Thread(target=self._work, name="moonstone-push", daemon=True)
        self.worker.start()

    def submit(self, alert):
        if self.stopping.is_set():
            return
        try:
            self.pending.put_nowait(alert)
        except queue.Full:
            LOG.warning("Moonstone push queue full; dropped notification")

    def submit_activity(self, device, event, step_only=False):
        if self.stopping.is_set():
            return
        # An update that changes only the step is made moot by the row's next one: it never takes room
        # an alert or a phase change needs. It still queues in order, since the relay drops an event
        # older than the last it took.
        if step_only and self.pending.qsize() >= STEP_ROOM:
            return
        try:
            self.pending.put_nowait((device, event, step_only))
        except queue.Full:
            LOG.warning("Moonstone push queue full; dropped activity")

    def _activity_post(self, device, event, step_only=False):
        # A step alone goes once, with a short wait: everything after it waits on this worker.
        body = json.dumps(event, separators=(",", ":")).encode()
        has_newer = any(field in event for field in NEWER_FIELDS)
        route = f'{forwarder_origin()}/v1/activity/{urllib.parse.quote(device["id"], safe="")}'
        attempts_left = 1 if step_only else 3 if event["event"] == "end" else 2
        while attempts_left:
            attempts_left -= 1
            request = urllib.request.Request(route, data=body, headers={
                "Authorization": "Bearer " + device["token"], "Content-Type": "application/json"})
            try:
                with self.http.open(request, timeout=2 if step_only else 5) as response:
                    code = response.status
            except urllib.error.HTTPError as error:
                code = error.code
                error.close()
            except (OSError, ValueError):
                continue
            if code == 502:
                continue
            if code == 400 and has_newer:
                # Older relays reject unknown fields. Retry the same sequence without the newer ones.
                body = json.dumps({key: value for key, value in event.items() if key not in NEWER_FIELDS},
                                  separators=(",", ":")).encode()
                has_newer = False
                attempts_left += 1  # The compatibility retry has its own attempt.
                continue
            # Live Activity failures never retire the ordinary device registration.
            return code == 200
        return False

    def _work(self):
        while not self.stopping.is_set() or not self.pending.empty():
            try:
                alert = self.pending.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if isinstance(alert, tuple):
                    device, event, step_only = alert
                    try:
                        self._activity_post(device, event, step_only)
                    except Exception:
                        LOG.warning("Moonstone activity push failed")
                    continue
                # A Live Activity row showing an ask's chat never stands in for its alert: the row's
                # Needs you is no notification, and the relay taking it doesn't mean the card shows.
                for device in self.devices.all():
                    try:
                        outgoing = for_device(alert, device)
                        if outgoing is not None:
                            self.send(device, outgoing)
                    except Exception:
                        LOG.warning("Moonstone push failed")  # Exception text can contain secrets.
            except Exception:
                LOG.warning("Moonstone device file unavailable")
            finally:
                self.pending.task_done()

    def close(self):
        # Best effort only: no durable outbox, and unload never waits on the network.
        self.stopping.set()

    @property
    def deliveries(self):
        # Only the latest alert counts; iOS may drop silent refreshes freely.
        return self.devices.deliveries()

    def note(self, device, alert, seq, code):
        if alert["kind"] != "refresh":
            self.devices.note_delivery(device, {"seq": seq, "status": code, "at": int(time.time() * 1000)})

    def send(self, device, alert):
        seq = self.devices.next_seq()
        payload = {**alert, "seq": seq}
        payload.pop("askedIn", None)  # Only the gateway uses the channel to decide who gets it.
        try:
            code = self._post(device, payload)
        except Exception:
            self.note(device, alert, seq, 0)
            raise
        self.note(device, alert, seq, code)
        return code

    def _post(self, device, alert):
        body = json.dumps({"kind": "silent" if alert["kind"] == "refresh" else "alert",
                           "sealed": encode(seal(alert, device))}, separators=(",", ":")).encode()
        for attempt in range(2):
            request = urllib.request.Request(device["forwarder"], data=body, headers={
                "Authorization": "Bearer " + device["token"], "Content-Type": "application/json"})
            try:
                with self.http.open(request, timeout=5) as response:
                    code = response.status
            except urllib.error.HTTPError as error:
                code = error.code
                error.close()
            except OSError:
                # No answer at all (a timeout, a dropped connection): one more try, as after a 502.
                # Same body and seq, so the device opens it once even if both arrive.
                if attempt == 0:
                    continue
                raise
            # 404 stays: that's a forwarder without this route, which says nothing about the device.
            if code in (401, 410):
                self.devices.change(remove=device)
            elif code in (400, 413):
                LOG.warning("Moonstone forwarder rejected malformed push (%d)", code)
            elif code == 502 and attempt == 0:
                continue
            elif code not in (200, 202):
                LOG.warning("Moonstone forwarder dropped push (%d)", code)
            return code  # 429 is dropped; no retry, so no Retry-After wait is needed.
