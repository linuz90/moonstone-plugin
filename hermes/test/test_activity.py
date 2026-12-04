import hashlib
import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# Reuse the suite's recipient and independent sealed-message opener.
if __package__:
    from .test_notifications import plugin, recipient
else:
    from test_notifications import plugin, recipient
from moonstone_test_plugin.activity import Activities, activities_registration, activity_registration, step_kind
from moonstone_test_plugin.delivery import Devices, Delivery, registration

TRACKING = "7b34eddb-598a-41e0-946e-fd7d0090a124"
SESSION = "agent:default:ios-native-test"
STEP_FIELDS = ("step", "steps", "stepAt")


def follow(**fields):
    return dict(trackingID=TRACKING, sessionKey=SESSION, mode="long", backgrounded=True, eligible=False, **fields)


class Timers:
    def __init__(self):
        self.now, self.timers = 1000, []

    def timer(self, delay, callback):
        owner = self
        class Timer:
            daemon = False
            canceled = False
            def start(self):
                self.due, self.callback = owner.now + delay, callback
                owner.timers.append(self)
            def cancel(self):
                self.canceled = True
        return Timer()

    def tick(self, seconds=0):
        self.now += seconds
        for timer in list(self.timers):
            if not timer.canceled and timer.due <= self.now:
                timer.cancel()
                timer.callback()

    def pending(self):
        return [timer for timer in self.timers if not timer.canceled]


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.devices = Devices(self.home.name)
        _, self.device = recipient()
        self.device["activities"] = [follow()]
        self.devices.change(device=self.device)
        self.clock, self.events = Timers(), []
        def submit(device, event, step_only=False):
            self.events.append(event)
        # Most tests keep the time rule alone (20 s, no settle, no window); the long-mode test sets the rest.
        self.activities = Activities(self.devices, SimpleNamespace(submit_activity=submit), now=lambda: self.clock.now, timer=self.clock.timer,
                                     threshold=20, settle=0, window=float("inf"))
        self.activities.observing = True
        self.activities.sync()

    def tearDown(self):
        self.activities.close()
        self.assertEqual(self.clock.pending(), [])
        self.home.cleanup()

    def assert_step(self, kind, count, at):
        self.assertEqual(tuple(self.events[-1].get(key) for key in STEP_FIELDS), (kind, count, at))

    def test_step_kinds_match_the_shared_vectors(self):
        vectors = Path(__file__).resolve().parents[2] / "test-vectors" / "step-kinds.json"
        for name, kind in json.loads(vectors.read_text())["cases"].items():
            with self.subTest(name=name):
                self.assertEqual(step_kind(name), kind)

    def test_steps_start_only_after_qualification_and_ignore_other_turns(self):
        self.activities.tool(SESSION, "run", "exec", "before-run")
        self.activities.start(SESSION, "run")
        self.clock.tick(1)
        self.activities.tool(SESSION, "old-run", "edit", "stale")
        self.activities.tool("agent:default:other", "run", "edit", "unrelated")
        self.activities.tool(SESSION, "run", "read_file", "read")
        self.clock.tick(1)
        self.activities.tool(SESSION, "run", "write_file", "read")
        self.activities.tool(SESSION, "run", "message", "message")
        self.assertEqual(self.events, [])
        self.clock.tick(18)
        self.assertEqual([event["event"] for event in self.events], ["start"])
        self.assert_step("read", 1, 1001)
        self.activities.end(SESSION, "run", "replied")
        self.activities.tool(SESSION, "run", "terminal", "after-end")
        self.clock.tick(10)
        self.assertEqual([event["event"] for event in self.events], ["start", "end"])
        self.assertTrue(set(STEP_FIELDS).isdisjoint(self.events[-1]))

    def test_compressed_session_counts_steps_only_for_the_same_turn_and_task(self):
        self.activities.start(SESSION, "run", task_id="task")
        segment = "agent:default:compressed"
        self.activities.tool(segment, "run", "exec", "one", task_id="unrelated")
        self.activities.tool(segment, "another-run", "edit", "two", task_id="task")
        self.activities.tool(segment, "run", "read", "three", task_id="task")
        self.clock.tick(20)
        self.assert_step("read", 1, 1000)
        self.activities.end(segment, "run", "replied")
        self.activities.tool(segment, "run", "terminal", "four", task_id="task")
        self.clock.tick(10)
        self.assertEqual([event["event"] for event in self.events], ["start", "end"])

    def test_step_updates_send_only_the_latest_state_every_ten_seconds(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.activities.tool(SESSION, "run", "terminal", "one")
        self.clock.tick(3)
        self.activities.tool(SESSION, "run", "web_search", "two")
        self.clock.tick(6)
        self.activities.tool(SESSION, "run", "browser_click", "three")
        self.assertEqual(len(self.events), 1)
        self.clock.tick(1)
        self.assertEqual([event["event"] for event in self.events], ["start", "update"])
        self.assert_step("browse", 3, 1029)
        self.clock.tick(10)
        self.activities.tool(SESSION, "run", "message", "four")
        self.activities.tool(SESSION, "run", "terminal", "one")
        self.assertEqual(len(self.events), 2)
        self.activities.tool(SESSION, "run", "todo", None)
        self.assertEqual(len(self.events), 3)
        self.assert_step("plan", 4, 1040)

    def test_phase_update_flushes_pending_step_and_restarts_the_wait(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.activities.tool(SESSION, "run", "terminal", "one")
        self.clock.tick(2)
        self.activities.human(SESSION, "approval")
        self.assertEqual(self.events[-1]["phase"], "needsYou")
        self.assert_step("command", 1, 1020)
        self.activities.tool(SESSION, "run", "web_fetch", "two")
        self.clock.tick(8)
        self.assertEqual(len(self.events), 2)
        self.clock.tick(2)
        self.assertEqual(self.events[-1]["phase"], "needsYou")
        self.assertEqual(self.events[-1]["needsYou"], 1)
        self.assert_step("browse", 2, 1022)
        self.activities.tool(SESSION, "run", "edit", "three")
        self.activities.human(SESSION, "approval", resolved=True)
        self.assertEqual(self.events[-1]["phase"], "working")
        self.assert_step("edit", 3, 1032)
        self.activities.tool(SESSION, "run", "terminal", "four")
        self.activities.end(SESSION, "run", "replied")
        self.clock.tick(10)
        self.assertEqual(len(self.events), 5)
        self.assertEqual(self.events[-1]["event"], "end")
        self.assertTrue(set(STEP_FIELDS).isdisjoint(self.events[-1]))

    def test_a_waiting_row_counts_down_to_the_soonest_request_given_up_on(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.activities.human(SESSION, "question", wait=90)
        self.assertEqual((self.events[-1]["phase"], self.events[-1]["needsYouUntil"]), ("needsYou", 1110))
        self.clock.tick(10.5)
        self.activities.human(SESSION, "second", wait=30)
        self.assertEqual(self.events[-1]["needsYouUntil"], 1061, "the soonest, in whole seconds rounded up")
        self.activities.human(SESSION, "approval")
        self.assertEqual(self.events[-1]["needsYouUntil"], 1061, "a request with no deadline leaves the others'")
        self.activities.human("", "second", resolved=True)
        self.assertEqual(self.events[-1]["needsYouUntil"], 1110)
        self.activities.human("", "question", resolved=True)
        self.assertEqual(self.events[-1]["needsYou"], 1)
        self.assertNotIn("needsYouUntil", self.events[-1])
        self.activities.human("", "approval", resolved=True)
        self.assertEqual(self.events[-1]["phase"], "working")
        self.assertNotIn("needsYouUntil", self.events[-1])
        self.assertEqual(self.activities.deadlines, {})

    def test_clarify_wait_reads_hermes_timeout_and_waits_for_good_as_none(self):
        for seconds, expected in ((90, 90), (0, None), (-1, None), ("90", None)):
            with self.subTest(seconds=seconds), patch.dict(sys.modules, {"approval.clarify_gateway": SimpleNamespace(get_clarify_timeout=lambda: seconds)}):
                self.assertEqual(plugin.clarify_wait(), expected)
        # v0.23.5 and older keep it under tools/.
        with patch.dict(sys.modules, {"approval.clarify_gateway": None, "tools.clarify_gateway": SimpleNamespace(get_clarify_timeout=lambda: 3600)}):
            self.assertEqual(plugin.clarify_wait(), 3600)
        with patch.dict(sys.modules, {"approval.clarify_gateway": None, "tools.clarify_gateway": None}):
            self.assertIsNone(plugin.clarify_wait())

    def test_step_count_caps_while_latest_kind_and_time_keep_changing(self):
        self.activities.start(SESSION, "run")
        for index in range(1000):
            self.activities.tool(SESSION, "run", "exec", str(index))
        self.clock.tick(1)
        self.activities.tool(SESSION, "run", "grep", "last")
        self.clock.tick(1)
        self.activities.tool(SESSION, "run", "edit", "999")
        self.clock.tick(18)
        self.assert_step("search", 999, 1001)

    def test_replacing_a_row_and_unloading_cancel_its_pending_step_updates(self):
        self.activities.start(SESSION, "run")
        self.clock.tick(20)
        self.activities.tool(SESSION, "run", "exec", "one")
        self.device["activities"][0]["trackingID"] = "8b34eddb-598a-41e0-946e-fd7d0090a124"
        self.devices.change(device=self.device)
        self.activities.sync()
        self.activities.tool(SESSION, "run", "edit", "two")
        self.clock.tick(10)
        replacement = self.device["activities"][0]["trackingID"]
        self.assertEqual([(event["trackingID"], event["event"]) for event in self.events],
                         [(TRACKING, "start"), (TRACKING, "end"), (replacement, "start"), (replacement, "update")])
        self.assert_step("edit", 2, 1020)
        self.activities.tool(SESSION, "run", "ls", "three")
        self.activities.close()
        self.clock.tick(10)
        self.assertEqual(len(self.events), 4)

    def test_strict_registration_persistence(self):
        self.assertEqual(Devices(self.home.name).all()[0]["activities"], [follow()])
        for bad in (dict(follow(), backgrounded="yes"), dict(follow(), trackingID="bad"), dict(follow(), extra="private"), dict(follow(), currentRun=None), dict(follow(), currentRun={"id": "x", "startedAt": float("nan")})):
            with self.assertRaises(ValueError):
                activity_registration(bad)
        self.assertIsNone(activity_registration(None))
        self.assertIsNone(activities_registration(None))
        follows = [{**follow(), "trackingID": f"{i}b34eddb-598a-41e0-946e-fd7d0090a124"} for i in range(5)]
        self.assertEqual(activities_registration(follows[:4]), follows[:4])
        self.devices.change(device={**self.device, "activities": follows[:4]})
        self.assertEqual(Devices(self.home.name).all()[0]["activities"], follows[:4])
        for bad in (follow(), "invalid", follows, [follow(), follow()],
                    [follow(), {**follow(), "trackingID": TRACKING.upper()}],
                    [follow(), None], [follow(), {**follows[1], "mode": "sometimes"}]):
            with self.subTest(activities=bad), self.assertRaises(ValueError):
                self.devices.change(device={**self.device, "activities": bad})
            self.assertEqual(self.devices.all()[0]["activities"], follows[:4])
        for empty in (None, []):
            self.assertNotIn("activities", registration({**self.device, "activities": empty}))
        self.assertNotIn("activities", registration({key: value for key, value in self.device.items() if key != "activities"}))

    def test_one_device_follows_several_chats_independently(self):
        first = self.device["activities"][0]
        second = {**first, "trackingID": "8b34eddb-598a-41e0-946e-fd7d0090a124", "sessionKey": "agent:other:ios-native-two"}
        self.device["activities"] = [first, second]
        self.devices.change(device=self.device)
        self.activities.start(first["sessionKey"], "one")
        self.activities.start(second["sessionKey"], "two")
        self.clock.tick(25)
        self.assertEqual([(event["trackingID"], event["event"]) for event in self.events],
                         [(first["trackingID"], "start"), (second["trackingID"], "start")])
        self.activities.human(second["sessionKey"], "question:1")
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["phase"]), (second["trackingID"], "needsYou"))
        self.activities.end(first["sessionKey"], "one", "replied")
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["phase"]), (first["trackingID"], "replied"))
        self.device["activities"] = [first]
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["phase"]), (second["trackingID"], "stopped"))
        count = len(self.events)
        self.activities.start(second["sessionKey"], "three")
        self.clock.tick(30)
        self.assertEqual(len(self.events), count)
        self.activities.start(first["sessionKey"], "four")
        self.clock.tick(25)
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["event"]), (first["trackingID"], "start"))
        self.devices.change(remove=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["phase"], "stopped")
        self.assertEqual(self.activities.targets, {})

    def test_session_replacement_rejects_stale_timer_and_device_removal_ends_all_rows(self):
        first = self.device["activities"][0]
        second = {**first, "trackingID": "8b34eddb-598a-41e0-946e-fd7d0090a124", "sessionKey": "agent:other:ios-native-two"}
        self.device["activities"] = [first, second]
        self.devices.change(device=self.device)
        self.activities.start(first["sessionKey"], "one")
        stale = next(timer for timer in self.clock.pending() if timer is not self.activities.refresh)
        self.activities.start(second["sessionKey"], "two")
        self.clock.tick(25)
        replacement = {**first, "sessionKey": "agent:other:ios-native-replacement"}
        self.device["activities"] = [replacement, second]
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["phase"]), (first["trackingID"], "stopped"))
        count = len(self.events)
        stale.callback()
        self.activities.human(first["sessionKey"], "old-session")
        self.assertEqual(len(self.events), count)
        self.activities.start(replacement["sessionKey"], "replacement")
        self.clock.tick(25)
        self.assertEqual((self.events[-1]["trackingID"], self.events[-1]["event"]), (first["trackingID"], "start"))
        count = len(self.events)
        self.devices.change(remove=self.device)
        self.activities.sync()
        self.assertEqual({(event["trackingID"], event["phase"]) for event in self.events[count:]},
                         {(first["trackingID"], "stopped"), (second["trackingID"], "stopped")})
        self.assertEqual(len(self.events[count:]), 2)
        self.assertEqual(self.activities.targets, {})

    def test_quick_unrelated_foreground_and_registration_after_background(self):
        self.activities.start("agent:default:cron:other", "unrelated")
        self.clock.tick(30)
        self.assertEqual(self.events, [])
        self.activities.start(SESSION, "quick")
        self.activities.end(SESSION, "quick", "replied")
        self.clock.tick(30)
        self.assertEqual(self.events, [])
        self.device["activities"][0]["backgrounded"] = False
        self.devices.change(device=self.device)
        self.activities.start(SESSION, "long")
        self.clock.tick(30)
        self.assertEqual(self.events, [])
        self.device["activities"][0]["backgrounded"] = True
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["event"], "start")
        self.assertEqual(self.events[-1]["runID"], hashlib.sha256(b"long").hexdigest())
        self.activities.end(SESSION, "long", "replied")
        self.assertEqual(self.events[-1]["phase"], "replied")
        self.assertEqual([timer for timer in self.clock.pending() if timer is not self.activities.refresh], [])

    def test_prefollow_wait_seeds_needs_you_survives_replacement_and_resolves(self):
        self.device.pop("activities")
        self.devices.change(device=self.device)
        self.activities.sync()
        self.activities.human(SESSION, "before-follow")
        self.device["activities"] = [{**follow(), "mode": "manual", "backgrounded": False,
                                    "currentRun": {"id": "native", "startedAt": self.clock.now}}]
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["phase"], "needsYou")
        self.assertEqual(self.events[-1]["needsYou"], 1)
        self.device["activities"][0]["trackingID"] = "8b34eddb-598a-41e0-946e-fd7d0090a124"
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["phase"], "needsYou")
        self.activities.human("", "before-follow", resolved=True)
        self.assertEqual(self.events[-1]["phase"], "working")

    def test_prefollow_wait_clears_on_terminal_and_expires_without_a_target(self):
        self.device.pop("activities")
        self.devices.change(device=self.device)
        self.activities.sync()
        self.activities.human(SESSION, "ended-before-follow")
        self.activities.end(SESSION, "native", "stopped")
        self.activities.human(SESSION, "expires-before-follow")
        self.clock.tick(8 * 3600 + 1)
        self.device["activities"] = [{**follow(), "mode": "manual", "currentRun": {"id": "fresh", "startedAt": self.clock.now}}]
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["phase"], "working")
        self.assertEqual(self.events[-1]["needsYou"], 0)

    def test_terminal_matches_unique_native_turn_across_compression(self):
        self.device["activities"][0].update(mode="manual", currentRun={"id": "stable-turn", "startedAt": self.clock.now})
        self.devices.change(device=self.device)
        self.activities.start(SESSION, "stable-turn")
        self.assertEqual(self.events[-1]["event"], "start")
        self.activities.end("agent:default:new-compression-segment", "stable-turn", "replied")
        self.assertEqual(self.events[-1]["event"], "end")
        self.assertEqual(self.events[-1]["phase"], "replied")

    def test_terminal_never_guesses_an_ambiguous_native_turn(self):
        self.device["activities"][0].update(mode="manual", currentRun={"id": "ambiguous", "startedAt": self.clock.now})
        self.devices.change(device=self.device)
        self.activities.start(SESSION, "ambiguous")
        self.activities.start("agent:default:unrelated", "ambiguous")
        count = len(self.events)
        self.activities.end("agent:default:new-segment", "ambiguous", "replied")
        self.assertEqual(len(self.events), count)

    def test_disabled_target_cancels_pending_start(self):
        self.activities.start(SESSION, "disabled")
        stale = next(timer for timer in self.clock.pending() if timer is not self.activities.refresh)
        self.device.pop("activities")
        self.devices.change(device=self.device)
        self.activities.sync()
        stale.callback()
        self.clock.tick(30)
        self.assertEqual(self.events, [])

    def test_shared_registration_refresh_and_dashboard_host_does_not_duplicate(self):
        self.device["activities"][0]["backgrounded"] = False
        self.devices.change(device=self.device)
        self.activities.start(SESSION, "run")
        self.clock.tick(30)
        self.assertEqual(self.events, [])
        self.device["activities"][0].update(backgrounded=True, eligible=True)
        # A separate dashboard host updates the file, without a callback in this process.
        Devices(self.home.name).change(device=self.device)
        dashboard = Activities(self.devices, self.activities.delivery, now=lambda: self.clock.now, timer=self.clock.timer)
        dashboard.sync()
        self.assertEqual(self.events, [])
        self.clock.tick(1)
        self.assertEqual(self.events[-1]["event"], "start")
        self.assertEqual(dashboard.targets, {})
        dashboard.close()

    def test_manual_only_seeded_run_wait_counts_resume_and_abort(self):
        self.device["activities"][0].update(mode="manual", backgrounded=False, currentRun={"id": "native", "startedAt": 1000})
        self.devices.change(device=self.device)
        self.activities.sync()
        self.assertEqual(self.events[-1]["event"], "start")
        self.activities.human(SESSION, "a")
        self.activities.human(SESSION, "q")
        self.assertEqual(self.events[-1]["needsYou"], 2)
        self.activities.human("", "a", resolved=True)
        self.assertEqual(self.events[-1]["needsYou"], 1)
        self.activities.human("", "q", resolved=True)
        self.assertEqual(self.events[-1]["phase"], "working")
        self.activities.end(SESSION, "native", "stopped")
        count = len(self.events)
        self.activities.start(SESSION, "native")
        self.activities.start(SESSION, "next")
        self.clock.tick(30)
        self.assertEqual(len(self.events), count)

    def background(self, backgrounded):
        self.device["activities"][0]["backgrounded"] = backgrounded
        self.devices.change(device=self.device)
        self.activities.sync()

    def test_long_mode_needs_a_long_run_still_working_after_leaving(self):
        self.activities.threshold, self.activities.settle, self.activities.window = 60, 15, 120
        self.background(False)
        self.activities.start(SESSION, "ordinary")
        self.clock.tick(50)
        self.background(True)
        self.clock.tick(5)
        self.assertEqual(self.events, [], "a turn already past the threshold waits for the person to have been away a while")
        self.activities.end(SESSION, "ordinary", "replied")
        self.activities.start(SESSION, "long")
        self.clock.tick(59)
        self.assertEqual(self.events, [], "a minute of work makes a run long")
        self.clock.tick(1)
        self.assertEqual(self.events[-1]["event"], "start")
        self.activities.end(SESSION, "long", "replied")
        self.clock.tick(600)
        # A follow replaced while the phone stays away keeps the time it left.
        self.device["activities"][0]["trackingID"] = "8b34eddb-598a-41e0-946e-fd7d0090a124"
        self.background(True)
        self.activities.start(SESSION, "from-another-device")
        self.clock.tick(120)
        self.assertEqual(self.events[-1]["phase"], "replied", "a turn begun long after the person left isn't theirs")
        self.background(False)
        self.background(True)
        self.clock.tick(15)
        self.assertEqual(self.events[-1]["event"], "start", "seen in the app, it is theirs")
        self.activities.end(SESSION, "from-another-device", "replied")

    def test_long_follow_waits_for_the_next_native_turn_after_a_stale_registration(self):
        self.activities.threshold, self.activities.settle, self.activities.window = 60, 15, 120
        # Hermes gives the dashboard stream and the plugin's lifecycle hooks different IDs.
        self.device["activities"][0]["currentRun"] = {"id": "previous-stream", "startedAt": self.clock.now}
        self.background(False)
        self.activities.start(SESSION, "previous-native")
        self.clock.tick(40)
        self.activities.end(SESSION, "previous-native", "replied")

        # The device leaves before the next native start reaches the plugin. Its registration
        # still carries the finished turn's stream identity and start time.
        self.clock.tick(165)
        self.background(True)
        self.clock.tick(15)
        self.assertEqual(self.events, [], "the previous turn must not start a Live Activity")

        second_start = self.clock.now
        self.activities.start(SESSION, "second-native")
        self.clock.tick(30)
        self.activities.human(SESSION, "question")
        self.clock.tick(29)
        self.assertEqual(self.events, [])
        self.clock.tick(1)
        self.assertEqual(
            [(event["event"], event["runID"], event["startedAt"], event["phase"]) for event in self.events],
            [("start", hashlib.sha256(b"second-native").hexdigest(), second_start, "needsYou")],
        )

    def test_manual_seed_does_not_start_automatic_activity_on_another_device(self):
        _, manual_device = recipient()
        manual_device.update(id="manual-device", forwarder="http://127.0.0.1:1/v1/forward/manual-device")
        manual_id = "8b34eddb-598a-41e0-946e-fd7d0090a124"
        manual_device["activities"] = [
            {**follow(currentRun={"id": "run", "startedAt": self.clock.now}),
             "trackingID": manual_id, "mode": "manual", "backgrounded": False}
        ]
        self.devices.change(device=manual_device)
        self.activities.sync()
        self.clock.tick(30)
        self.assertEqual([event["trackingID"] for event in self.events], [manual_id])

        self.activities.start(SESSION, "run")
        self.assertEqual([event["trackingID"] for event in self.events], [manual_id, TRACKING])

    def test_time_qualification_replacement_stale_timer_and_cap(self):
        self.activities.start(SESSION, "run")
        self.device["activities"][0]["eligible"] = True
        self.devices.change(device=self.device)
        self.activities.sync()
        self.clock.tick(19)
        self.assertEqual(self.events, [], "Hermes ignores early-eligibility hints and waits twenty seconds")
        self.clock.tick(1)
        self.assertEqual(self.events[-1]["event"], "start")
        stale = self.clock.pending()[0]
        self.device["activities"][0]["trackingID"] = "8b34eddb-598a-41e0-946e-fd7d0090a124"
        self.device["activities"][0]["currentRun"] = {"id": "next", "startedAt": self.clock.now}
        self.devices.change(device=self.device)
        self.activities.sync()
        self.activities.start(SESSION, "next")
        stale.callback()
        self.clock.tick(20)
        self.assertEqual(self.events[-1]["event"], "start")
        self.clock.tick(8 * 3600)
        self.assertEqual(self.events[-1]["phase"], "stillWorking")
        self.assertEqual([timer for timer in self.clock.pending() if timer is not self.activities.refresh], [])


class HookTests(unittest.TestCase):
    def test_actual_register_hooks_observe_turn_and_never_return_tool_directives(self):
        with tempfile.TemporaryDirectory() as home:
            hooks, unload = {}, []
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None,
                                  register_hook=lambda name, callback: hooks.setdefault(name, []).append(callback),
                                  register_platform_handler=lambda *_: None, register_platform=lambda *_, **kw: None, register_tool=lambda **_: None, on_unload=unload.append,
                                  register_cli_command=lambda *_: None)
            constants = SimpleNamespace(get_hermes_home=lambda: home, get_default_hermes_root=lambda **_: home)
            with patch.dict(sys.modules, {"hermes_constants": constants, "gateway.platforms.send_targets": SimpleNamespace(StandaloneSendPolicy=lambda **kwargs: kwargs)}), patch.object(Delivery, "_activity_post", return_value=True) as post, patch.object(Delivery, "send", return_value=200) as ordinary:
                plugin.register(ctx)
                service = plugin._notifications
                def invoke(name, **kwargs):
                    return [callback(**kwargs) for callback in hooks[name]]

                _, device = recipient()
                device["activities"] = [{**follow(), "mode": "manual"}]
                service.devices.change(device=device)
                for turn, terminal, expected in (("silent", {"completed": True}, "replied"), ("abort", {"interrupted": True}, "stopped"), ("error", {"failed": True}, "failed")):
                    device["activities"][0]["currentRun"] = {"id": turn, "startedAt": __import__("time").time()}
                    service.devices.change(device=device)
                    self.assertEqual(invoke("pre_llm_call", session_id="ios-native-test", turn_id=turn), [None])
                    self.assertIn(service.cron.before_tool, hooks["pre_tool_call"])
                    self.assertEqual(invoke("pre_tool_call", session_id="ios-native-test", turn_id=turn,
                                            tool_name="terminal", tool_call_id="one", args={"command": "echo safe"}), [None, None])
                    service.delivery.pending.join()
                    self.assertEqual(post.call_args.args[1]["event"], "start")
                    invoke("on_human_input_request", kind="approval", session_id="new-compression-segment", session_key="ios-native-test", request_id="approval", prompt="private command")
                    service.delivery.pending.join()
                    self.assertEqual(post.call_args.args[1]["phase"], "needsYou")
                    self.assertEqual(post.call_args.args[1]["step"], "command")
                    self.assertEqual(post.call_args.args[1]["steps"], 1)
                    self.assertEqual([c.args[1]["kind"] for c in ordinary.call_args_list], ["approval"], "the row's Needs you doesn't replace the alert")
                    invoke("on_human_input_resolved", session_id="ios-native-test", request_id="approval")
                    service.delivery.pending.join()
                    self.assertEqual(post.call_args.args[1]["phase"], "working")
                    invoke("on_session_end", session_id="new-compression-segment" if turn == "silent" else "ios-native-test", turn_id=turn, **terminal)
                    service.delivery.pending.join()
                    self.assertEqual(post.call_args.args[1]["phase"], expected)
                    ordinary.reset_mock()
                device["activities"][0]["currentRun"] = {"id": "fallback", "startedAt": __import__("time").time()}
                service.devices.change(device=device)
                invoke("pre_llm_call", session_id="ios-native-test", turn_id="fallback")
                service.delivery.pending.join()
                post.return_value = False
                invoke("on_human_input_request", kind="clarify", session_id="ios-native-test", request_id="failed", prompt="private")
                service.delivery.pending.join()
                self.assertEqual(ordinary.call_count, 1, "failed Needs you forwarding keeps ordinary alert")
                for call in post.call_args_list:
                    self.assertNotIn("private", json.dumps(call.args[1]))
                service.devices.change(remove=device)
                service.activities.sync()
                invoke("pre_llm_call", session_id="ios-native-test", turn_id="before-registration")
                invoke("on_human_input_request", kind="clarify", session_id="ios-native-test", request_id="before-registration", prompt="Synthetic")
                service.delivery.pending.join()
                device["activities"][0].update(mode="manual", currentRun={"id": "before-registration", "startedAt": __import__("time").time()})
                post.return_value = True
                service.devices.change(device=device)
                service.activities.sync()
                service.delivery.pending.join()
                self.assertEqual(post.call_args.args[1]["event"], "start")
                self.assertEqual(post.call_args.args[1]["phase"], "needsYou")
                invoke("on_human_input_resolved", session_id="ios-native-test", request_id="before-registration")
                service.delivery.pending.join()
                self.assertEqual(post.call_args.args[1]["phase"], "working")
                unload[0]()
                service.delivery.worker.join(2)

    def test_an_ask_alerts_while_its_chats_row_shows_needs_you(self):
        # The row is no notification, and the relay taking its update doesn't mean the card shows (DEV-282).
        with tempfile.TemporaryDirectory() as home:
            hooks, unload = {}, []
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None,
                                  register_hook=lambda name, callback: hooks.__setitem__(name, callback),
                                  register_platform_handler=lambda *_: None, register_platform=lambda *_, **kw: None, register_tool=lambda **_: None, on_unload=unload.append,
                                  register_cli_command=lambda *_: None)
            constants = SimpleNamespace(get_hermes_home=lambda: home, get_default_hermes_root=lambda **_: home)
            with patch.dict(sys.modules, {"hermes_constants": constants, "gateway.platforms.send_targets": SimpleNamespace(StandaloneSendPolicy=lambda **kwargs: kwargs)}), patch.object(Delivery, "_activity_post", return_value=True) as post, patch.object(Delivery, "send", return_value=200) as sent:
                plugin.register(ctx)
                service = plugin._notifications
                _, device = recipient()
                device["activities"] = [{**follow(), "mode": "manual", "currentRun": {"id": "turn", "startedAt": __import__("time").time()}}]
                service.devices.change(device=device)
                hooks["pre_llm_call"](session_id="ios-native-test", turn_id="turn")
                service.delivery.pending.join()
                hooks["on_human_input_request"](kind="approval", session_id="ios-native-test", request_id="approval", prompt="rm -rf build")
                service.delivery.pending.join()
                self.assertEqual(post.call_args.args[1]["phase"], "needsYou")
                hooks["on_human_input_request"](kind="clarify", session_id="ios-native-test", request_id="question", prompt="Which?")
                service.delivery.pending.join()
                self.assertEqual(post.call_args.args[1]["needsYou"], 2)
                self.assertEqual([(c.args[0]["id"], c.args[1]["kind"]) for c in sent.call_args_list],
                                 [(device["id"], "approval"), (device["id"], "question")])
                unload[0]()
                service.delivery.worker.join(2)

    def test_only_a_question_asked_in_the_app_carries_its_deadline(self):
        # A messaging channel asks a batch one card at a time, each with its own wait.
        with tempfile.TemporaryDirectory() as home:
            hooks, unload = {}, []
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None,
                                  register_hook=lambda name, callback: hooks.__setitem__(name, callback),
                                  register_platform_handler=lambda *_: None, register_platform=lambda *_, **kw: None, register_tool=lambda **_: None, on_unload=unload.append,
                                  register_cli_command=lambda *_: None)
            constants = SimpleNamespace(get_hermes_home=lambda: home, get_default_hermes_root=lambda **_: home)
            with patch.dict(sys.modules, {"hermes_constants": constants, "gateway.platforms.send_targets": SimpleNamespace(StandaloneSendPolicy=lambda **kwargs: kwargs)}), patch.object(Delivery, "_activity_post", return_value=True) as post, patch.object(Delivery, "send", return_value=200), patch.object(plugin, "clarify_wait", return_value=90):
                plugin.register(ctx)
                service = plugin._notifications
                _, device = recipient()
                device["activities"] = [{**follow(), "mode": "manual", "currentRun": {"id": "turn", "startedAt": time.time()}}]
                service.devices.change(device=device)
                hooks["pre_llm_call"](session_id="ios-native-test", turn_id="turn")
                hooks["on_human_input_request"](kind="clarify", session_id="ios-native-test", request_id="telegram", prompt="Which?", platform="telegram")
                service.delivery.pending.join()
                self.assertEqual(post.call_args.args[1]["phase"], "needsYou")
                self.assertNotIn("needsYouUntil", post.call_args.args[1])
                hooks["on_human_input_request"](kind="clarify", session_id="ios-native-test", request_id="app", prompt="Which?")
                service.delivery.pending.join()
                self.assertAlmostEqual(post.call_args.args[1]["needsYouUntil"], time.time() + 90, delta=3)
                unload[0]()
                service.delivery.worker.join(2)

    def test_a_sudo_prompt_never_counts_as_needing_you(self):
        with tempfile.TemporaryDirectory() as home:
            hooks, unload = {}, []
            ctx = SimpleNamespace(profile_name="default", current_cron_execution=lambda: None,
                                  register_hook=lambda name, callback: hooks.__setitem__(name, callback),
                                  register_platform_handler=lambda *_: None, register_platform=lambda *_, **kw: None, register_tool=lambda **_: None, on_unload=unload.append,
                                  register_cli_command=lambda *_: None)
            constants = SimpleNamespace(get_hermes_home=lambda: home, get_default_hermes_root=lambda **_: home)
            with patch.dict(sys.modules, {"hermes_constants": constants, "gateway.platforms.send_targets": SimpleNamespace(StandaloneSendPolicy=lambda **kwargs: kwargs)}), patch.object(Delivery, "_activity_post", return_value=True) as post, patch.object(Delivery, "send", return_value=200):
                plugin.register(ctx)
                service = plugin._notifications
                _, device = recipient()
                device["activities"] = [{**follow(), "mode": "manual", "currentRun": {"id": "turn", "startedAt": __import__("time").time()}}]
                service.devices.change(device=device)
                hooks["pre_llm_call"](session_id="ios-native-test", turn_id="turn")
                service.delivery.pending.join()
                self.assertEqual([(c.args[1]["event"], c.args[1]["phase"]) for c in post.call_args_list], [("start", "working")])
                hooks["on_human_input_request"](kind="sudo", session_id="ios-native-test", request_id="sudo", prompt="sudo true")
                service.delivery.pending.join()
                self.assertEqual([(c.args[1]["event"], c.args[1]["phase"]) for c in post.call_args_list], [("start", "working")])
                hooks["on_human_input_request"](kind="approval", session_id="ios-native-test", request_id="approval", prompt="rm -rf build")
                service.delivery.pending.join()
                self.assertEqual((post.call_args.args[1]["phase"], post.call_args.args[1]["needsYou"]), ("needsYou", 1))
                unload[0]()
                service.delivery.worker.join(2)

    def test_activity_retries_are_bounded_and_410_preserves_ordinary_registration(self):
        with tempfile.TemporaryDirectory() as home:
            devices = Devices(home)
            _, device = recipient()
            devices.change(device=device)
            delivery = Delivery(devices)
            event = {"v": 1, "trackingID": TRACKING, "runID": "a" * 64, "seq": 5, "event": "end", "startedAt": 1000, "phase": "stopped", "needsYou": 0, "endedAt": 1020}
            responses = [urllib.error.HTTPError(device["forwarder"], code, "test", {}, None) for code in (502, 502, 410)]
            with patch.object(delivery.http, "open", side_effect=responses) as request:
                self.assertFalse(delivery._activity_post(device, event))
                self.assertEqual(request.call_count, 3)
                self.assertEqual(len({call.args[0].data for call in request.call_args_list}), 1)
                self.assertTrue(all("/v1/activity/" in call.args[0].full_url for call in request.call_args_list))
            self.assertEqual(devices.all(), [device])
            delivery.close()
            delivery.worker.join(2)

    def test_step_updates_keep_their_order_and_never_take_an_alerts_room(self):
        _, device = recipient()
        delivery = Delivery(None)
        self.addCleanup(delivery.worker.join, 2)
        self.addCleanup(delivery.close)
        posted, busy, release = [], threading.Event(), threading.Event()
        def post(_device, event, step_only=False):
            busy.set()
            release.wait(2)
            posted.append((event["seq"], step_only))
            return True
        phase = {"v": 1, "trackingID": TRACKING, "runID": "a" * 64, "event": "update", "startedAt": 1000, "phase": "needsYou", "needsYou": 1}
        step = dict(phase, phase="working", needsYou=0, step="command", steps=2, stepAt=1010)
        with patch.object(delivery, "_activity_post", side_effect=post):
            delivery.submit_activity(device, dict(phase, seq=1))
            self.assertTrue(busy.wait(2))
            # The relay is slow to answer: steps join while there's room, alerts always.
            for seq in range(2, 40):
                delivery.submit_activity(device, dict(step, seq=seq), step_only=True)
            self.assertEqual(delivery.pending.qsize(), 16)
            delivery.submit_activity(device, dict(phase, seq=40))
            release.set()
            deadline = time.time() + 2
            while len(posted) < 18 and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual([seq for seq, _ in posted], [1, *range(2, 18), 40], "in order, as the relay drops older sequences")
        self.assertEqual([only for _, only in posted][1:3], [True, True])

    def test_a_step_update_goes_once_with_a_short_wait(self):
        _, device = recipient()
        delivery = Delivery(None)
        self.addCleanup(delivery.worker.join, 2)
        self.addCleanup(delivery.close)
        event = {"v": 1, "trackingID": TRACKING, "runID": "a" * 64, "seq": 5, "event": "update", "startedAt": 1000,
                 "phase": "working", "needsYou": 0, "step": "read", "steps": 2, "stepAt": 1010}
        with patch.object(delivery.http, "open", side_effect=urllib.error.HTTPError(device["forwarder"], 502, "test", {}, None)) as request:
            self.assertFalse(delivery._activity_post(device, event, step_only=True))
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.kwargs["timeout"], 2)

    def test_activity_400_retries_the_same_sequence_without_newer_fields(self):
        _, device = recipient()
        delivery = Delivery(None)
        self.addCleanup(delivery.worker.join, 2)
        self.addCleanup(delivery.close)
        legacy_event = {"v": 1, "trackingID": TRACKING, "runID": "a" * 64, "seq": 5,
                        "event": "update", "startedAt": 1000, "phase": "working", "needsYou": 0}
        event = dict(legacy_event, step="command", steps=9, stepAt=1020, needsYouUntil=1090)
        with patch.object(delivery.http, "open") as request:
            request.return_value.__enter__.return_value = SimpleNamespace(status=200)
            for failures in ((400,), (502, 400)):
                with self.subTest(failures=failures):
                    request.reset_mock()
                    request.side_effect = [urllib.error.HTTPError(device["forwarder"], code, "test", {}, None)
                                           for code in failures] + [request.return_value]
                    self.assertTrue(delivery._activity_post(device, event))
                    self.assertEqual([json.loads(call.args[0].data) for call in request.call_args_list],
                                     [event] * len(failures) + [legacy_event])
            request.reset_mock()
            request.side_effect = urllib.error.HTTPError(device["forwarder"], 400, "test", {}, None)
            self.assertFalse(delivery._activity_post(device, legacy_event))
            self.assertEqual(request.call_count, 1)
