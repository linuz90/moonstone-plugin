"""Hermes observers and authenticated registration for Moonstone sealed notifications."""

import asyncio
import importlib
import json
import logging
import sys
import threading

from .delivery import MAX_REGISTRATION, Delivery, Devices
from .activity import Activities
from .cron import CronDelivery, adapter as cron_adapter
from . import guide

LOG = logging.getLogger("moonstone.notifications")
VERSION = "0.10.3"
PROTOCOL = 2  # Bumped whenever a device needs something new from this plugin. PROTOCOL.md.

# Match the Hermes relay's allowlist. See README.md, "What could break between Hermes releases".
MESSAGING_PLATFORMS = frozenset((
    "telegram", "discord", "whatsapp", "whatsapp_cloud", "slack", "signal", "mattermost",
    "matrix", "email", "sms", "dingtalk", "feishu", "wecom", "weixin", "bluebubbles", "qqbot", "yuanbao",
))

# Hermes puts a platform's hint in the system prompt of each chat on it, and of each scheduled job
# delivering to it. Without one, a Moonstone chat was told nothing about files, and its agent offered to
# send a ZIP through Telegram. Moonstone shows each MEDIA: line in a reply as the file, as Hermes Desktop does.
PLATFORM_HINT = (
    "You are chatting with the person in Moonstone, a native iPhone, iPad and Mac app. Markdown supports tables, "
    "task lists, code, Mermaid diagrams, and math in \\(...\\) or $$...$$. Deliver files by writing "
    "MEDIA:/absolute/path/to/file on a line of its own, any file type: pictures and videos show in the chat, "
    "everything else becomes a file the person can open, save and share. A file sent this way reaches them "
    "here, so no other channel is needed."
)


def reply_kind(session, platform=""):
    if platform == "moonstone" or session.startswith("ios-native-"):
        return "reply"
    if (session == "main" or session.endswith(":heartbeat")
            or session.startswith(("cron:", "subagent:", "cron_"))):
        return None
    return "refresh"



def clarify_wait():
    """How long Hermes waits on a question before going ahead without an answer, read as Hermes
    reads it for the wait about to start, or None when it waits for good or can't be read. The
    hook carries no deadline, so the card's countdown comes from here: see "What could break
    between Hermes releases" in README.md."""
    for module in ("approval.clarify_gateway", "tools.clarify_gateway"):
        try:
            seconds = importlib.import_module(module).get_clarify_timeout()
        except Exception:
            continue
        return seconds if type(seconds) in (int, float) and 0 < seconds < 8 * 3600 else None
    return None

class Notifications:
    version = VERSION
    max_registration = MAX_REGISTRATION

    def __init__(self, ctx, devices):
        self.ctx = ctx
        self.devices = devices
        self.delivery = Delivery(devices)
        self.activities = Activities(devices, self.delivery)
        if devices is not None:
            self.activities.sync()
        self.replies = {}
        self.lock = threading.Lock()
        self.profile = ctx.profile_name or "default"
        self.active = True

    def close(self):
        self.active = False
        if hasattr(self, "cron"):
            self.cron.close()
        self.activities.close()
        self.delivery.close()

    def route(self, kind, session, **fields):
        if not isinstance(session, str) or not session:
            return
        alert = {"v": 2, "kind": kind, "agentId": self.profile,
                 "sessionKey": f"agent:{self.profile}:{session}", **fields}
        self.delivery.submit(alert)

    def started(self, session_id="", turn_id=None, task_id="", **_):
        self.activities.start(f"agent:{self.profile}:{session_id}", turn_id, task_id)

    def tool_started(self, session_id="", turn_id="", tool_name="", tool_call_id="", task_id="", **_):
        if not session_id or not turn_id:
            return
        try:
            self.activities.tool(f"agent:{self.profile}:{session_id}", turn_id, tool_name, tool_call_id, task_id)
        except (OSError, ValueError):
            pass  # Activity storage failures must not affect a tool call.

    def resolved(self, request_id="", session_id="", **_):
        self.activities.human(f"agent:{self.profile}:{session_id}", request_id, resolved=True)

    def capture(self, session_id="", turn_id=None, assistant_response="", platform="", **_):
        if (isinstance(assistant_response, str) and isinstance(session_id, str)
                and reply_kind(session_id, platform) == "reply"):
            with self.lock:
                # Keep only text needed by the fixed-size record, never history or prompts.
                self.replies[(session_id, turn_id)] = assistant_response[:2048]
                while len(self.replies) > 128:
                    self.replies.pop(next(iter(self.replies)))

    def ended(self, session_id="", turn_id=None, completed=False, failed=False, interrupted=False, platform="", **_):
        self.activities.end(f"agent:{self.profile}:{session_id}", turn_id,
                            "stopped" if interrupted else "failed" if failed else "replied")
        with self.lock:
            body = self.replies.pop((session_id, turn_id), None)
        if not isinstance(session_id, str) or not session_id or interrupted or not (completed or failed):
            return
        cron = self.ctx.current_cron_execution()
        if cron is not None:
            if failed:
                self.route("task-failed", session_id, title="Scheduled task failed", jobId=cron.job_id)
            return
        kind = reply_kind(session_id, platform)
        if kind:
            fields = {"title": "New reply"} if kind == "reply" else {}
            if kind == "reply" and body:
                fields["body"] = body
            self.route(kind, session_id, **fields)

    def human(self, kind="", request_id="", session_id="", session_key="", prompt="", platform="", **_):
        if not request_id or kind not in ("approval", "clarify"):
            return
        source = {"askedIn": platform} if isinstance(platform, str) and platform in MESSAGING_PLATFORMS else {}
        # The alert is queued ahead of the row's update, so the update can't take its place in a
        # full queue, and a row that can't be told doesn't stop it.
        if kind == "approval":
            self.route("approval", session_id, title="Approval needed", body=prompt,
                       approvalId="hermes:" + request_id, **source)
        elif kind == "clarify":
            self.route("question", session_id, title="A question for you", body=prompt,
                       questionId="hermes:" + request_id, **source)
        # Hermes supplies the exact turn-bound routing key even when tool observability uses
        # a newer compression segment. Keep normal sealed routing unchanged.
        activity_session = session_key if isinstance(session_key, str) and session_key else session_id
        try:
            # A messaging channel asks a batch one card at a time, each with a wait of its own, so
            # one deadline for the call would run out early there.
            self.activities.human(f"agent:{self.profile}:{activity_session}", request_id,
                                  wait=clarify_wait() if kind == "clarify" and not source else None)
        except (OSError, ValueError):
            pass  # Registration storage failures must not affect a turn.

    def status(self):
        devices = self.devices.all()
        deliveries = self.delivery.deliveries
        return {"version": self.version, "protocol": PROTOCOL, "liveActivities": 2, "mutes": 1,
                "channelRequests": 1, "devices": [
                    {"id": d["id"], "name": d["name"], "text": d["text"], "delivery": deliveries.get(d["id"])}
                    for d in devices]}

    def wire(self, app, adapter):
        from aiohttp import web  # Already part of Hermes's API server.

        def guarded(handler):
            async def run(request):
                if not self.active:
                    return web.json_response({"error": "Plugin unloaded; restart required"}, status=503)
                # Custom routes have NO automatic auth gate. Use the server's profile-key check.
                denied = adapter._check_auth(request)
                if denied is not None:
                    return denied
                if not adapter._expected_api_key():
                    return web.json_response({"error": "API key required"}, status=401)
                return await handler(request)
            return run

        def device(request):
            return next((d for d in self.devices.all() if d["id"] == request.match_info["id"]), None)

        async def status(request):
            return web.json_response(await asyncio.to_thread(self.status))

        async def add(request):
            if request.content_length is not None and request.content_length > MAX_REGISTRATION:
                return web.json_response({"error": "Registration too large"}, status=413)
            raw = bytearray()
            async for chunk in request.content.iter_chunked(8192):
                raw.extend(chunk)
                if len(raw) > MAX_REGISTRATION:
                    return web.json_response({"error": "Registration too large"}, status=413)
            try:
                value = json.loads(raw)
                await asyncio.to_thread(self.devices.change, device=value)
                await asyncio.to_thread(self.activities.sync)
            except (ValueError, TypeError, KeyError, UnicodeError):
                return web.json_response({"error": "Invalid registration"}, status=400)
            except OSError:
                LOG.warning("Moonstone device file unavailable")
                return web.json_response({"error": "Device file unavailable"}, status=503)
            return web.json_response({"ok": True})

        async def remove(request):
            found = await asyncio.to_thread(device, request)
            if found is not None:
                await asyncio.to_thread(self.devices.change, remove=found)
                await asyncio.to_thread(self.activities.sync)
            return web.json_response({"removed": found is not None})

        async def test(request):
            found = await asyncio.to_thread(device, request)
            if found is None:
                return web.json_response({"error": "Unknown device"}, status=404)
            alert = {"v": 2, "kind": "reply", "title": "Moonstone notifications",
                     "body": "Sealed on your Hermes, opened on this device."}
            # The app's own nonce: a test passes on this alert, not on any alert that shows up.
            sent = await request.json() if request.can_read_body else {}
            if isinstance(sent, dict) and isinstance(sent.get("test"), str):
                alert["test"] = sent["test"][:64]
            try:
                code = await asyncio.to_thread(self.delivery.send, found, alert)
            except Exception:
                LOG.warning("Moonstone push failed")  # Exception text can contain secrets.
                code = 0
            return web.json_response({"status": code})

        # Hermes's earlier /p/{profile} catch-all shadows custom mirrored routes in v0.22.7.
        # These belong to the listener's own profile; use CLI for multiplexed siblings.
        try:
            app.router.add_get("/v1/moonstone/status", guarded(status))
            app.router.add_post("/v1/moonstone/devices", guarded(add))
            app.router.add_delete("/v1/moonstone/devices/{id}", guarded(remove))
            app.router.add_post("/v1/moonstone/devices/{id}/test", guarded(test))
        except RuntimeError:  # aiohttp's router is frozen once the server runs.
            LOG.warning("Moonstone plugin enabled while Hermes runs: restart Hermes to add its routes")


def register(ctx):
    from hermes_constants import get_hermes_home, get_default_hermes_root
    from gateway.platforms.send_targets import StandaloneSendPolicy

    home = get_hermes_home()
    devices = Devices(home, sequence_home=get_default_hermes_root(home=home))
    global _notifications
    notifications = _notifications = Notifications(ctx, devices)
    # on_session_start has no native turn ID in Hermes. pre_llm_call does, before the model runs.
    notifications.cron = CronDelivery(home, notifications.route)
    ctx.register_hook("pre_tool_call", notifications.cron.before_tool)
    ctx.register_hook("pre_tool_call", notifications.tool_started)
    guide.register(ctx, VERSION)
    ctx.register_platform("moonstone", "Moonstone", adapter_factory=lambda config: cron_adapter(notifications.cron, config),
                          check_fn=lambda: True, cron_deliver_env_var="MOONSTONE_HOME_CHANNEL",
                          standalone_sender_fn=notifications.cron.send,
                          standalone_send=StandaloneSendPolicy(media=True),
                          parse_target_ref_fn=lambda target: (target, None), platform_hint=PLATFORM_HINT)
    ctx.register_hook("pre_llm_call", notifications.started)
    ctx.register_hook("post_llm_call", notifications.capture)
    ctx.register_hook("on_session_end", notifications.ended)
    ctx.register_hook("on_human_input_request", notifications.human)
    ctx.register_hook("on_human_input_resolved", notifications.resolved)
    ctx.register_platform_handler("api_server", notifications.wire)
    ctx.on_unload(notifications.close)

    def setup(parser):
        parser.add_argument("action", choices=["add"])
        parser.add_argument("registration", nargs="?", help="Registration JSON; omit to read stdin")

    def command(args):
        try:
            raw = args.registration if args.registration is not None else sys.stdin.read(MAX_REGISTRATION + 1)
            if len(raw.encode()) > MAX_REGISTRATION:
                raise ValueError("Too large")
            devices.change(device=json.loads(raw))
            notifications.activities.sync()
        except (ValueError, TypeError, KeyError, OSError, UnicodeError):
            print("Invalid registration or unavailable device file", file=sys.stderr)
            raise SystemExit(1) from None
        print("Moonstone device registered")

    ctx.register_cli_command("moonstone", "Register a Moonstone device", setup, command)
