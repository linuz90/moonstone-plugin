import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

# The suite loads the plugin as a package of its own (`test_notifications`).
if __package__:
    from . import test_notifications  # noqa: F401
else:
    import test_notifications  # noqa: F401
from moonstone_test_plugin import calls


class Answer:
    def __init__(self, status, value):
        self.status = status
        self.value = value

    def json(self):
        return self.value


class ProviderNotSignedIn(RuntimeError):
    pass


class Requests:
    """Hermes's `credentialed_provider_request`, answering from a script and keeping what it was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def __call__(self, provider, method, url, json=None):
        self.asked.append((provider, method, url, json))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class StartTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        Path(self.home, "SOUL.md").write_text("Warm and brief.", encoding="utf-8")

    def test_chatgpt_mints_on_hermes_sign_in_with_the_agent_persona(self):
        request = Requests(Answer(200, {"value": "ek_1", "expires_at": 1}))
        started = calls.start({"agent": "Nova", "voice": "cedar", "vadThreshold": 0.6}, self.home, request)
        [(provider, method, url, body)] = request.asked
        self.assertEqual((provider, method, url), ("openai-codex", "POST", "https://api.openai.com/v1/realtime/client_secrets"))
        session = body["session"]
        self.assertEqual((session["model"], session["audio"]["output"]["voice"]), ("gpt-realtime-2.1", "cedar"))
        self.assertEqual(session["audio"]["input"]["turn_detection"]["threshold"], 0.6)
        self.assertEqual([tool["name"] for tool in session["tools"]], ["openclaw_agent_consult", "openclaw_agent_control"])
        self.assertIn("You are the voice of Nova", session["instructions"])
        self.assertIn("Warm and brief.", session["instructions"])
        self.assertEqual((started["transport"], started["clientSecret"], started["offerUrl"]),
                         ("webrtc", "ek_1", "https://api.openai.com/v1/realtime/calls"))
        self.assertTrue(started["voiceSessionId"].startswith("hermes-call-"))

    def test_an_unknown_voice_or_threshold_takes_the_default(self):
        request = Requests(Answer(200, {"value": "ek_1"}))
        started = calls.start({"voice": "nope", "vadThreshold": True}, self.home, request)
        session = request.asked[0][3]["session"]
        self.assertEqual((started["voice"], session["audio"]["input"]["turn_detection"]["threshold"]), ("marin", 0.7))

    def test_no_chatgpt_sign_in_or_one_turned_down_is_409_without_openais_words(self):
        for answer in (ProviderNotSignedIn("token"), Answer(401, {"error": {"message": "Incorrect API key sk-...abcd"}})):
            with self.assertRaises(calls.CallError) as raised:
                calls.start({}, self.home, Requests(answer))
            self.assertEqual(raised.exception.status, 409)
            self.assertNotIn("abcd", raised.exception.message)

    def test_a_refusal_says_its_status_and_code_but_never_the_providers_words(self):
        answer = Answer(429, {"error": {"message": "Too many calls for sk-secret", "code": "rate_limit_exceeded"}, "echo": "body"})
        with self.assertRaises(calls.CallError) as raised:
            calls.start({}, self.home, Requests(answer))
        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(raised.exception.message, "OpenAI refused the call (429, rate_limit_exceeded)")
        with self.assertRaises(calls.CallError) as raised:
            calls.start({}, self.home, Requests(Answer(400, {"error": {"code": "bad code: sk-secret"}})))
        self.assertEqual(raised.exception.message, "OpenAI refused the call (400)")

    def test_a_failure_never_carries_the_exceptions_text(self):
        with self.assertRaises(calls.CallError) as raised:
            calls.start({}, self.home, Requests(OSError("Bearer abc")))
        self.assertNotIn("abc", raised.exception.message)

    def test_grok_mints_through_hermes_signed_requests(self):
        request = Requests(Answer(200, {"value": "xai_1"}))
        started = calls.start({"plan": "grok", "agent": "Juno", "voice": "rex"}, self.home, request, private_token=None)
        self.assertEqual(request.asked, [("xai-oauth", "POST", "https://api.x.ai/v1/realtime/client_secrets",
                                          {"expires_after": {"seconds": 300}})])
        self.assertEqual((started["transport"], started["url"], started["voice"]),
                         ("websocket", "wss://api.x.ai/v1/realtime?model=grok-voice-latest", "rex"))
        session = started["session"]
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(session["audio"]["input"]["transcription"], {"model": "grok-transcribe"})
        self.assertEqual((session["turn_detection"]["prefix_padding_ms"], session["turn_detection"]["silence_duration_ms"]), (333, 500))
        self.assertIn("Juno", session["instructions"])

    def test_grok_falls_back_to_hermes_resolver_where_the_helper_signs_only_chatgpt(self):
        asked = []

        def private(url, body):
            asked.append((url, body))
            return Answer(200, {"value": "xai_2"})
        started = calls.start({"plan": "grok"}, self.home, Requests(ValueError("No signed-in requests for provider 'xai-oauth'")), private)
        self.assertEqual(asked, [("https://api.x.ai/v1/realtime/client_secrets", {"expires_after": {"seconds": 300}})])
        self.assertEqual(started["clientSecret"], "xai_2")

    def test_grok_without_either_route_says_so(self):
        with self.assertRaises(calls.CallError) as raised:
            calls.start({"plan": "grok"}, self.home, Requests(ValueError("unsupported")), None)
        self.assertEqual(raised.exception.status, 501)

    def test_grok_not_signed_in_or_turned_down_is_409(self):
        for answer in (ProviderNotSignedIn("x"), Answer(401, {})):
            with self.assertRaises(calls.CallError) as raised:
                calls.start({"plan": "grok"}, self.home, Requests(answer))
            self.assertEqual(raised.exception.status, 409)

    def test_status_names_the_voices(self):
        self.assertEqual(calls.status()["grokVoices"], ["eve", "ara", "rex", "sal", "leo"])


class RecordsTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.records = calls.Records(self.home)

    def line(self, entry, text="Hi", person=True, **more):
        return {"session": "s1", "call": "c1", "entry": entry, "person": person, "text": text, "at": 10.0, **more}

    def test_lines_and_consults_come_back_in_order_once_each(self):
        self.assertTrue(self.records.add(self.line("e1")))
        self.assertTrue(self.records.add(self.line("e2", "On it.", person=False)))
        self.assertFalse(self.records.add(self.line("e1", "Again")))
        self.assertTrue(self.records.add({"session": "s1", "call": "c1", "row": 42, "text": "Check the build", "request": "ca"}))
        self.assertFalse(self.records.add({"session": "s1", "call": "c1", "row": 42, "text": "Check the build", "request": "ca"}))
        # Two requests Hermes merged into one row, the same words included.
        self.assertTrue(self.records.add({"session": "s1", "call": "c1", "row": 42, "text": "Check the build", "request": "cb"}))
        record = self.records.read("s1")
        self.assertEqual([(l["entry"], l["person"], l["text"]) for l in record["lines"]], [("e1", True, "Hi"), ("e2", False, "On it.")])
        self.assertEqual(record["consults"], [{"call": "c1", "row": 42, "text": "Check the build", "request": "ca"},
                                              {"call": "c1", "row": 42, "text": "Check the build", "request": "cb"}])
        self.assertEqual(record["answered"], [])
        self.assertEqual(self.records.read("other"), {"lines": [], "consults": [], "answered": []})

    def test_an_answer_the_voice_was_given_is_filed_once_by_its_row(self):
        self.assertTrue(self.records.add({"session": "s1", "call": "c1", "answered": 42}))
        # Given again, on a later call (a pickup): still the one row.
        self.assertFalse(self.records.add({"session": "s1", "call": "c2", "answered": 42}))
        self.assertTrue(self.records.add({"session": "s1", "call": "c1", "answered": 43}))
        record = self.records.read("s1")
        self.assertEqual(record["answered"], [{"call": "c1", "row": 42}, {"call": "c1", "row": 43}])
        self.assertEqual((record["lines"], record["consults"]), ([], []))

    def test_files_are_private_and_named_by_hash(self):
        self.records.add(self.line("e1", session="../../escape"))
        [file] = [f for f in Path(self.home, "moonstone-calls").iterdir() if f.suffix == ".json"]
        self.assertNotIn("escape", file.name)
        self.assertEqual(stat.S_IMODE(os.stat(file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(file.parent).st_mode), 0o700)

    def test_bad_input_is_refused(self):
        for value in ({"call": "c1", "row": 1}, {"session": "s1", "row": 1}, {"session": "s1", "call": "c1", "row": True},
                      {"session": "s1", "call": "c1", "row": -1}, {"session": "s1", "call": "c1", "row": 1, "text": 5},
                      {"session": "s1", "call": "c1", "row": 1, "request": "r" * 200},
                      {"session": "s1", "call": "c1", "answered": 0}, {"session": "s1", "call": "c1", "answered": "42"},
                      {"session": "s1", "call": "c1", "answered": False}, {"session": "s1", "answered": 1},
                      {"session": "s1", "call": "c1", "answered": 10**400}, {"session": "s1", "call": "c1", "row": 2**53 + 1},
                      self.line("e1", text="  "), self.line("e1", person="yes"),
                      self.line("x" * 200), {"session": "s" * 200, "call": "c1", "row": 1}):
            with self.assertRaises(ValueError):
                self.records.add(value)
        with self.assertRaises(ValueError):
            self.records.read("")

    def test_a_time_json_cant_hold_is_replaced_and_the_record_stays_readable(self):
        for i, at in enumerate((float("inf"), float("nan"), 10 ** 400)):
            self.assertTrue(self.records.add(self.line(f"e{i}", at=at)))
        record = self.records.read("s1")
        self.assertEqual(len(record["lines"]), 3)
        self.assertTrue(all(0 < l["at"] < 1e11 for l in record["lines"]))
        json.dumps(record, allow_nan=False)

    def test_a_row_a_device_cant_read_whole_is_left_out_of_the_read(self):
        self.records.add({"session": "s1", "call": "c1", "answered": 42})
        file = next(f for f in Path(self.home, "moonstone-calls").iterdir() if f.suffix == ".json")
        record = json.loads(file.read_text())
        record["answered"].append({"call": "c1", "row": 10 ** 400})
        file.write_text(json.dumps(record))
        self.assertEqual(self.records.read("s1")["answered"], [{"call": "c1", "row": 42}])

    def test_a_long_line_is_cut_and_the_oldest_lines_go_past_the_limit(self):
        self.records.add(self.line("long", "x" * 9000))
        self.assertEqual(len(self.records.read("s1")["lines"][0]["text"]), calls.MAX_TEXT)
        file = next(f for f in Path(self.home, "moonstone-calls").iterdir() if f.suffix == ".json")
        record = json.loads(file.read_text())
        record["lines"] = [dict(record["lines"][0], entry=f"e{i}") for i in range(calls.MAX_LINES)]
        file.write_text(json.dumps(record))
        self.records.add(self.line("newest"))
        lines = self.records.read("s1")["lines"]
        self.assertEqual((len(lines), lines[0]["entry"], lines[-1]["entry"]), (calls.MAX_LINES, "e1", "newest"))


if __name__ == "__main__":
    unittest.main()
