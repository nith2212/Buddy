import asyncio
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

import models
from brain import agent, llm

INVITE = {"X-Invite-Code": "test-invite"}


def register(api):
    body = api.post("/auth/anonymous", headers=INVITE).json()
    return body["user_id"], {"Authorization": f"Bearer {body['token']}"}


def make_task(api, h, **extra):
    return api.post("/tasks", json={"title": "write report", **extra}, headers=h).json()["id"]


READ_MARK = "You read one message from a user"


class FakeLLM:
    """
    Records every call. Read calls (the framework's "read their message") return the next of
    `reads` (the last one repeats); other JSON calls return a decide choice; the rest is prose.
    """

    def __init__(self, choice="surface_smallest_step", reply="Let's find one tiny first step on your report.",
                 fail=False, reads=None):
        self.calls, self.choice, self.reply, self.fail = [], choice, reply, fail
        self.reads = list(reads or [{"kind": "answer"}])

    async def __call__(self, messages, **kw):
        self.calls.append({"messages": messages, **kw})
        if self.fail:
            raise llm.LLMError("groq is down")
        if kw.get("json_mode"):
            if READ_MARK in messages[0]["content"]:
                return json.dumps(self.reads.pop(0) if len(self.reads) > 1 else self.reads[0])
            return json.dumps({"intervention": self.choice, "reason": "fits"})
        return self.reply

    @property
    def read_calls(self):
        return [c for c in self.calls if c.get("json_mode") and READ_MARK in c["messages"][0]["content"]]

    @property
    def decide_calls(self):
        return [c for c in self.calls if c.get("json_mode") and c not in self.read_calls]

    @property
    def write_calls(self):
        return [c for c in self.calls if not c.get("json_mode")]


@pytest.fixture
def fake_llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(llm, "complete", fake)
    return fake


def tap_emotion(api, h, task_id, value):
    api.post("/checkin/action", json={"task_id": task_id, "stage": "emotion", "value": value}, headers=h)


# ── /chat ───────────────────────────────────────────────────────────────────

@pytest.mark.usefixtures("generic_path")
def test_chat_happy_path_saves_turns_and_memory(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)

    r = api.post("/chat", json={"task_id": t, "message": "I can't get started"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reply"] == "Let's find one tiny first step on your report."
    assert body["intervention"] == "surface_smallest_step"

    msgs = db.query(models.Message).filter(models.Message.task_id == t).order_by(models.Message.id).all()
    assert [(m.role, m.content) for m in msgs] == [
        ("user", "I can't get started"), ("assistant", "Let's find one tiny first step on your report."),
    ]
    memory = {m.key: m.value for m in db.query(models.Memory).filter(models.Memory.user_id == user_id)}
    assert memory["buddy.last_intervention"] == "surface_smallest_step"
    assert memory["buddy.recent_interventions"] == "surface_smallest_step"


def test_emotion_tap_runs_that_states_framework(api, fake_llm):
    fake_llm.reply = "A long day on your report, so rest is fine. I'm here when you're ready."
    _, h = register(api)
    t = make_task(api, h)
    tap_emotion(api, h, t, "tired")  # -> fatigue

    body = api.post("/chat", json={"task_id": t, "message": "ugh, long day"}, headers=h).json()
    assert body["state"] == "fatigue" and body["intervention"] == "fatigue:rest"
    assert fake_llm.decide_calls == []  # the framework picks the stage: no decide call
    assert len(fake_llm.read_calls) == 1 and len(fake_llm.write_calls) == 1


@pytest.mark.usefixtures("generic_path")
def test_recently_used_interventions_are_excluded(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)
    db.add(models.Memory(user_id=user_id, key="buddy.recent_interventions",
                         value="name_the_pattern,surface_smallest_step"))
    db.commit()

    api.post("/chat", json={"task_id": t, "message": "hi"}, headers=h)
    decide_prompt = fake_llm.decide_calls[0]["messages"][-1]["content"]
    assert "id: surface_smallest_step" not in decide_prompt
    assert "id: name_the_pattern" not in decide_prompt
    assert "id: acknowledge_emotion" in decide_prompt


@pytest.mark.usefixtures("generic_path")
def test_invalid_decide_choice_falls_back_to_first_candidate(api, monkeypatch):
    _, h = register(api)
    t = make_task(api, h)
    monkeypatch.setattr(llm, "complete", FakeLLM(choice="made_up_intervention"))

    r = api.post("/chat", json={"task_id": t, "message": "hi"}, headers=h)
    assert r.status_code == 200
    assert r.json()["intervention"] in {"acknowledge_emotion", "celebrate_progress", "make_deadline_real",
                                        "name_the_pattern", "surface_smallest_step"}


@pytest.mark.usefixtures("generic_path")
def test_groq_failure_returns_fallback_and_still_saves(api, db, monkeypatch):
    user_id, h = register(api)
    t = make_task(api, h)
    monkeypatch.setattr(llm, "complete", FakeLLM(fail=True))

    r = api.post("/chat", json={"task_id": t, "message": "hello?"}, headers=h)
    assert r.status_code == 200
    assert r.json()["reply"] == agent.FALLBACK_REPLY["chat"]
    assert r.json()["intervention"] is None
    assert db.query(models.Message).filter(models.Message.task_id == t).count() == 2
    keys = {m.key for m in db.query(models.Memory).filter(models.Memory.user_id == user_id)}
    assert "buddy.last_intervention" not in keys  # a fallback isn't a real intervention


@pytest.mark.usefixtures("generic_path")
def test_missing_groq_key_falls_back_instead_of_500(api):
    # conftest blanks GROQ_API_KEY and nothing is patched here: the real client raises LLMError.
    _, h = register(api)
    t = make_task(api, h)
    r = api.post("/chat", json={"task_id": t, "message": "hi"}, headers=h)
    assert r.status_code == 200 and r.json()["reply"] == agent.FALLBACK_REPLY["chat"]


def test_chat_history_is_sent_back_to_the_model(api, monkeypatch):
    class Varying(FakeLLM):
        async def __call__(self, messages, **kw):
            out = await super().__call__(messages, **kw)
            if kw.get("json_mode"):
                return out
            return ["Let's start with the report outline.", "Pick the shortest section of the report to open.",
                    "What would the first line of the report say?"][len(self.write_calls) % 3 - 1]

    fake = Varying()
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    first = api.post("/chat", json={"task_id": t, "message": "first message"}, headers=h).json()["reply"]
    api.post("/chat", json={"task_id": t, "message": "second message"}, headers=h)
    sent = fake.write_calls[-1]["messages"]
    contents = [m["content"] for m in sent if m["role"] != "system"]
    assert contents == ["first message", first, "second message"]


@pytest.mark.parametrize("message", ["", "   ", "x" * 1001])
def test_chat_message_validation(api, fake_llm, message):
    _, h = register(api)
    t = make_task(api, h)
    assert api.post("/chat", json={"task_id": t, "message": message}, headers=h).status_code == 422


def test_chat_on_other_users_task_404s_and_calls_no_llm(api, fake_llm):
    _, a_h = register(api)
    _, b_h = register(api)
    b_task = make_task(api, b_h)
    assert api.post("/chat", json={"task_id": b_task, "message": "hi"}, headers=a_h).status_code == 404
    assert api.post("/initiate", json={"task_id": b_task}, headers=a_h).status_code == 404
    assert api.get(f"/chat/history?task_id={b_task}", headers=a_h).status_code == 404
    assert fake_llm.calls == []


@pytest.mark.parametrize("method,path,body", [
    ("post", "/chat", {"task_id": 1, "message": "hi"}),
    ("post", "/initiate", {"task_id": 1}),
    ("get", "/chat/history?task_id=1", None),
])
def test_chat_endpoints_require_auth(api, method, path, body):
    r = getattr(api, method)(path, **({"json": body} if body else {}))
    assert r.status_code == 401


# ── /initiate and history ───────────────────────────────────────────────────

def test_initiate_saves_only_buddys_turn(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    r = api.post("/initiate", json={"task_id": t}, headers=h)
    assert r.status_code == 200
    msgs = db.query(models.Message).filter(models.Message.task_id == t).all()
    assert [m.role for m in msgs] == ["assistant"]
    system_prompt = fake_llm.write_calls[0]["messages"][0]["content"]
    assert "You speak first" in system_prompt


def test_history_is_scoped_to_the_task(api, fake_llm):
    _, h = register(api)
    t1, t2 = make_task(api, h), make_task(api, h)
    api.post("/chat", json={"task_id": t1, "message": "about t1"}, headers=h)
    api.post("/chat", json={"task_id": t2, "message": "about t2"}, headers=h)
    history = api.get(f"/chat/history?task_id={t1}", headers=h).json()
    assert [turn["content"] for turn in history] == ["about t1", "Let's find one tiny first step on your report."]


# ── declined chat -> tailored closing notification ──────────────────────────

def test_declined_chat_gets_tailored_closing_in_one_llm_call(api, monkeypatch):
    _, h = register(api)
    t = make_task(api, h, due_date="2099-01-01T00:00:00Z")  # a due date: a check-in will come, so it may say so
    fake = FakeLLM(reply="Rest counts too. I'll check in tomorrow.")
    monkeypatch.setattr(llm, "complete", fake)

    tap_emotion(api, h, t, "too_much")  # -> overwhelm, two candidate interventions
    r = api.post("/checkin/action", json={"task_id": t, "stage": "chat_opt_in", "value": "no"}, headers=h)

    assert r.json()["next_stage"] == "done"
    assert r.json()["notification"]["body"] == "Rest counts too. I'll check in tomorrow."
    assert fake.decide_calls == [] and len(fake.write_calls) == 1  # fast path: one call only
    assert fake.write_calls[0]["timeout"] <= 10


def test_declined_chat_with_no_state_makes_no_llm_call(api, monkeypatch):
    _, h = register(api)
    t = make_task(api, h)
    fake = FakeLLM()
    monkeypatch.setattr(llm, "complete", fake)

    r = api.post("/checkin/action", json={"task_id": t, "stage": "chat_opt_in", "value": "no"}, headers=h)
    assert r.json()["notification"]["body"] == agent._closing_fallback(checkin_coming=False)  # no due date
    assert fake.calls == []


# ── llm.complete: retries, errors ───────────────────────────────────────────

class _Resp:
    def __init__(self, status, payload=None):
        self.status_code, self._payload, self.text = status, payload or {}, json.dumps(payload or {})

    def json(self):
        return self._payload


def _patch_post(monkeypatch, responses):
    calls = []

    async def fake_post(self, url, **kw):
        calls.append(kw)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    async def no_sleep(_):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(llm.asyncio, "sleep", no_sleep)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    return calls


OK = _Resp(200, {"choices": [{"message": {"content": "  hello  "}}]})


def test_llm_retries_rate_limit_then_succeeds(monkeypatch):
    calls = _patch_post(monkeypatch, [_Resp(429), httpx.ConnectError("boom"), OK])
    assert asyncio.run(llm.complete([{"role": "user", "content": "hi"}])) == "hello"
    assert len(calls) == 3
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"


def test_llm_does_not_retry_client_errors(monkeypatch):
    calls = _patch_post(monkeypatch, [_Resp(400), OK])
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.complete([{"role": "user", "content": "hi"}]))
    assert len(calls) == 1


def test_llm_gives_up_after_retries(monkeypatch):
    _patch_post(monkeypatch, [_Resp(503), _Resp(503), _Resp(503)])
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.complete([{"role": "user", "content": "hi"}], retries=2))


def test_llm_json_mode_sets_response_format(monkeypatch):
    calls = _patch_post(monkeypatch, [OK])
    asyncio.run(llm.complete([{"role": "user", "content": "json please"}], json_mode=True))
    assert calls[0]["json"]["response_format"] == {"type": "json_object"}


# ── Step B: tapped reasons on /chat ─────────────────────────────────────────

@pytest.mark.parametrize("reason,state", [
    ("tired", "fatigue"), ("too_much", "overwhelm"), ("unclear", "ambiguity"),
    ("afraid", "perfectionism"), ("bored", "low_interest"),
])
def test_bare_reason_tap_makes_buddy_speak_first_in_that_state(api, db, fake_llm, reason, state):
    user_id, h = register(api)
    t = make_task(api, h)

    r = api.post("/chat", json={"task_id": t, "reason": reason}, headers=h)
    assert r.status_code == 200 and r.json()["state"] == state

    roles = [m["role"] for m in api.get(f"/chat/history?task_id={t}", headers=h).json()]
    assert roles == ["assistant"]  # the tap is not saved as something the user typed
    log = db.query(models.EmotionLog).filter_by(user_id=user_id, task_id=t).one()
    assert log.emotion == reason


def test_reason_with_message_runs_a_normal_chat_turn(api, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    body = api.post("/chat", json={"task_id": t, "reason": "afraid", "message": "what if it's bad"}, headers=h).json()
    assert body["state"] == "perfectionism"
    roles = [m["role"] for m in api.get(f"/chat/history?task_id={t}", headers=h).json()]
    assert roles == ["user", "assistant"]


@pytest.mark.parametrize("body", [{}, {"reason": "furious"}, {"message": "   "}])
def test_chat_rejects_missing_or_unknown_reason(api, fake_llm, body):
    _, h = register(api)
    t = make_task(api, h)
    assert api.post("/chat", json={"task_id": t, **body}, headers=h).status_code == 422


def test_reason_tap_cannot_touch_another_users_task(api, db, fake_llm):
    _, a = register(api)
    b_id, b = register(api)
    t = make_task(api, a)
    assert api.post("/chat", json={"task_id": t, "reason": "afraid"}, headers=b).status_code == 404
    assert db.query(models.EmotionLog).filter_by(user_id=b_id).count() == 0


# ── Step C: root cause first ────────────────────────────────────────────────

def system_of(call):
    return call["messages"][0]["content"]


def reasoning_of(db, task_id):
    last = (db.query(models.Message).filter_by(task_id=task_id, role="assistant")
            .order_by(models.Message.id.desc()).first())
    return json.loads(last.reasoning)


def memory_of(db, user_id):
    return {m.key: m.value for m in db.query(models.Memory).filter_by(user_id=user_id)}


def start(api, h, t, reason):
    """Tap a reason: Buddy speaks first, on the framework's opening stage."""
    return api.post("/chat", json={"task_id": t, "reason": reason}, headers=h).json()


def say(api, h, t, message):
    return api.post("/chat", json={"task_id": t, "message": message}, headers=h).json()


def flow_of(db, t):
    return reasoning_of(db, t)["flow"]


def causes_of(db, user_id):
    return {k: v for k, v in memory_of(db, user_id).items() if k.startswith(("blocker.", "pattern."))}


def test_reason_tap_opens_on_the_frameworks_first_stage(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)
    body = start(api, h, t, "afraid")
    assert body["state"] == "perfectionism" and body["intervention"] == "perfectionism:open"
    assert fake_llm.decide_calls == [] and fake_llm.read_calls == []  # nothing to read yet
    system = " ".join(system_of(fake_llm.write_calls[0]).split())
    assert "ask what feels risky about this task" in system and "sweet, peppy, kind friend" in system
    assert "First move by cause" not in system and "core_buddy_philosophy" not in system  # old docs not sent
    assert causes_of(db, user_id) == {}


def test_the_reading_moves_the_stage_and_notes_their_words(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "answer", "fact": "others will judge it"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    assert say(api, h, t, "people will think it's messy")["intervention"] == "perfectionism:confirm"
    assert flow_of(db, t)["notes"] == {"worry": "others will judge it"}
    assert "- worry: others will judge it" in system_of(fake.write_calls[-1])
    assert causes_of(db, user_id) == {}  # an answer is not a confirmation



def test_buddy_knows_their_name_but_is_told_to_use_it_sparingly(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "answer"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    api.post("/me/onboarding", json={"name": "Nithya"}, headers=h)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    system = system_of(fake.write_calls[-1])
    assert 'Their name: "Nithya"' in system and "not in every reply" in system
    assert "profile.name" not in system   # never as a raw memory row


def test_confirming_saves_the_cause_once(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "answer"}, {"kind": "confirm", "cause": "afraid"}, {"kind": "confirm"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    say(api, h, t, "people will think it's messy")
    assert say(api, h, t, "yeah that's it")["intervention"] == "perfectionism:reframe"
    assert causes_of(db, user_id) == {f"blocker.task.{t}": "afraid", "pattern.blocker.afraid": "1"}
    assert say(api, h, t, "haha okay")["intervention"] == "perfectionism:release"
    assert causes_of(db, user_id)["pattern.blocker.afraid"] == "1"  # not counted twice



def test_deleting_the_task_uncounts_its_confirmed_cause(api, db, monkeypatch):
    # The turn that counted a cause says so, so deleting the task can take exactly that back out.
    fake = FakeLLM(reads=[{"kind": "answer"}, {"kind": "confirm", "cause": "afraid"}, {"kind": "confirm"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    say(api, h, t, "people will think it's messy")
    say(api, h, t, "yeah that's it")
    say(api, h, t, "haha okay")
    saved = [json.loads(m.reasoning).get("saved_cause") for m in db.query(models.Message).filter_by(task_id=t)
             if m.reasoning]
    assert saved.count("afraid") == 1 and len([c for c in saved if c]) == 1
    # Say two more were confirmed on other tasks, which stay.
    db.query(models.Memory).filter_by(user_id=user_id, key="pattern.blocker.afraid").one().value = "3"
    db.commit()

    assert api.delete(f"/tasks/{t}", headers=h).status_code == 204
    db.expire_all()
    assert causes_of(db, user_id) == {"pattern.blocker.afraid": "2"}

def test_their_own_plan_is_released_and_backed_as_said(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "own_plan", "fact": "polish the README first"}])
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    assert say(api, h, t, "nah I'd rather polish the README first")["intervention"] == "perfectionism:release"
    system = " ".join(system_of(fake.write_calls[-1]).split())
    assert "never shrink, change or add to it" in system and "their plan: polish the README first" in system
    assert "no question" in system


def test_idk_is_caught_without_a_model_call_and_narrows(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    say(api, h, t, "idk honestly")
    assert fake_llm.read_calls == []
    assert flow_of(db, t)["stage"] == "open" and flow_of(db, t)["modifier"] == "idk"
    assert "Don't ask the same question again" in system_of(fake_llm.write_calls[-1])


def test_unsure_stays_on_the_stage_and_says_it_differently(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "unsure"}])
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    say(api, h, t, "idk bro")  # -> narrow
    say(api, h, t, "yeah, maybe")
    assert flow_of(db, t)["stage"] == "narrow" and flow_of(db, t)["modifier"] == "unsure"
    assert "They half-agreed or hedged" in system_of(fake.write_calls[-1])


@pytest.mark.parametrize("bad", ["not json", json.dumps({"kind": "definitely"}), json.dumps(["yes"])])
def test_a_garbled_read_stays_on_the_stage_and_saves_nothing(api, db, monkeypatch, bad):
    class Garbled(FakeLLM):
        async def __call__(self, messages, **kw):
            out = await super().__call__(messages, **kw)
            return bad if kw.get("json_mode") else out

    monkeypatch.setattr(llm, "complete", Garbled())
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    r = api.post("/chat", json={"task_id": t, "message": "yes exactly"}, headers=h)
    assert r.status_code == 200 and r.json()["intervention"] == "perfectionism:open"
    assert flow_of(db, t)["modifier"] == "unclear" and causes_of(db, user_id) == {}


def test_a_failed_read_still_replies(api, db, monkeypatch):
    class ReadDown(FakeLLM):
        async def __call__(self, messages, **kw):
            if kw.get("json_mode"):
                raise llm.LLMError("rate limited")
            return await super().__call__(messages, **kw)

    monkeypatch.setattr(llm, "complete", ReadDown())
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    r = say(api, h, t, "yes exactly")
    assert r["reply"] != agent.FALLBACK_REPLY["chat"] and causes_of(db, user_id) == {}


def test_after_two_tries_on_a_stage_buddy_offers_the_choice(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    say(api, h, t, "dunno")
    assert flow_of(db, t)["stage"] == "open"
    say(api, h, t, "dunno")
    assert flow_of(db, t)["stage"] == "offer"


def test_offer_that_hands_out_a_step_is_replaced_by_the_fixed_offer(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    say(api, h, t, "dunno")
    body = say(api, h, t, "dunno")  # the fake writer hands out a step, not the choice
    assert body["reply"] == agent.OFFER_FALLBACK and reasoning_of(db, t)["checks"]["offer_template"] is True


def test_a_different_cause_switches_the_framework_and_is_saved(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "new_cause", "cause": "tired"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    body = say(api, h, t, "honestly I'm just exhausted today")
    assert body["state"] == "fatigue" and body["intervention"] == "fatigue:rest"
    assert causes_of(db, user_id)[f"blocker.task.{t}"] == "tired"
    assert "They since said what's really in the way: being tired" in system_of(fake.write_calls[-1])


def test_something_bigger_than_work_steps_back_and_stays_back(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    assert say(api, h, t, "it's not the task, I can't stop crying lately")["intervention"] == "perfectionism:step_back"
    assert fake_llm.read_calls == []  # caught by pattern, no waiting on a model
    assert "you're a task companion and not the right support" in system_of(fake_llm.write_calls[-1])
    assert say(api, h, t, "yeah")["intervention"] == "perfectionism:step_back"
    assert causes_of(db, user_id) == {}


def test_a_flavor_picks_the_branch(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "answer"}, {"kind": "confirm", "cause": "bored", "flavor": "pointless"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "bored")
    assert say(api, h, t, "client requirements")["intervention"] == "low_interest:narrow"
    assert say(api, h, t, "pointless")["intervention"] == "low_interest:purpose"
    assert causes_of(db, user_id)[f"blocker.task.{t}"] == "bored"


def test_still_talking_after_the_release_gets_a_followup(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "own_plan"}, {"kind": "answer"}])
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "too_much")
    say(api, h, t, "I'll open the repo")
    assert say(api, h, t, "but I still don't know how")["intervention"] == "overwhelm:followup"
    assert say(api, h, t, "thanks bye")["intervention"] == "overwhelm:release"


def test_a_bare_okay_to_a_question_is_read_not_released(api, db, fake_llm):
    fake_llm.reply = "What feels risky about the report?"
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")  # Buddy asked a question
    say(api, h, t, "okay")
    assert len(fake_llm.read_calls) == 1 and flow_of(db, t)["stage"] != "release"


def test_due_time_and_task_name_only_on_the_first_buddy_turn(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h, due_date=(datetime.now(timezone.utc) + timedelta(days=3)).isoformat())
    start(api, h, t, "afraid")
    say(api, h, t, "people will see it")
    first, last = system_of(fake_llm.write_calls[0]), system_of(fake_llm.write_calls[-1])
    assert "due in about 3 days" in first and "name the task naturally" in first
    assert "due in" not in last and "Don't restate the task's name" in last
    assert "no_task_reference" not in reasoning_of(db, t)["checks"]["soft"]


def test_a_new_tap_starts_a_new_session_that_remembers_last_time(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "answer", "fact": "a gallery app"}])
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    say(api, h, t, "a gallery app")
    start(api, h, t, "unclear")  # new tap = new session, back to the opener
    assert flow_of(db, t)["stage"] == "open" and flow_of(db, t)["notes"] == {}
    assert "Last time on this task: goal: a gallery app" in system_of(fake.write_calls[-1])
    sent = [m["content"] for m in fake.write_calls[-1]["messages"][1:]]
    assert "a gallery app" not in sent  # the old session's messages are not replayed


@pytest.mark.parametrize("message", ["Okie, thanks", "ok thanks!", "got it", "will do 👍", "Thank you so much"])
def test_short_acknowledgment_gets_affirm_and_release(api, db, fake_llm, message):
    _, h = register(api)
    t = make_task(api, h)
    body = api.post("/chat", json={"task_id": t, "message": message}, headers=h).json()
    assert body["intervention"] == "affirm_and_release"
    assert fake_llm.decide_calls == [] and fake_llm.read_calls == []  # no extra Groq calls
    assert reasoning_of(db, t)["phase"] == "release"
    assert "no step, no tip, no question" in " ".join(system_of(fake_llm.write_calls[0]).split())


@pytest.mark.parametrize("message", ["ok but how do I start?", "thanks, but I'm still stuck on the intro",
                                     "okay, I'll do it after dinner"])
def test_real_messages_are_not_mistaken_for_acknowledgments(api, db, fake_llm, message):
    _, h = register(api)
    t = make_task(api, h)
    api.post("/chat", json={"task_id": t, "message": message}, headers=h)
    assert reasoning_of(db, t)["phase"] != "release"


def test_polite_okay_after_ignored_checkins_is_not_released(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)
    db.query(models.Task).filter_by(id=t).update({"updated_at": datetime.now(timezone.utc) - timedelta(days=4)})
    for days in (3, 2):
        db.add(models.Event(user_id=user_id, task_id=t, type="checkin_sent", payload=None, source="system",
                            created_at=datetime.now(timezone.utc) - timedelta(days=days)))
    db.commit()
    body = api.post("/chat", json={"task_id": t, "message": "okay"}, headers=h).json()
    assert body["state"] == "avoidance" and body["intervention"] != "affirm_and_release"


def test_pattern_is_mentioned_only_after_three_confirmations(api, db, fake_llm):
    user_id, h = register(api)
    t = make_task(api, h)
    db.add(models.Memory(user_id=user_id, key="pattern.blocker.afraid", value="2", source="buddy"))
    db.commit()
    api.post("/chat", json={"task_id": t, "message": "hi"}, headers=h)
    assert "Pattern:" not in system_of(fake_llm.write_calls[-1])

    row = db.query(models.Memory).filter_by(user_id=user_id, key="pattern.blocker.afraid").one()
    row.value = "3"
    db.commit()
    api.post("/chat", json={"task_id": t, "message": "hi again"}, headers=h)
    system = system_of(fake_llm.write_calls[-1])
    assert "Pattern: fear that it won't be good enough has come up" in system
    assert "pattern.blocker.afraid" not in system and "blocker.task" not in system  # raw rows never shown


def test_one_users_pattern_never_reaches_another_users_prompt(api, db, fake_llm):
    a_id, a = register(api)
    _, b = register(api)
    db.add(models.Memory(user_id=a_id, key="pattern.blocker.afraid", value="9", source="buddy"))
    db.commit()
    t = make_task(api, b)
    api.post("/chat", json={"task_id": t, "message": "hi"}, headers=b)
    assert "Pattern:" not in system_of(fake_llm.write_calls[-1])


def test_confirmed_causes_are_wiped_by_delete_me(api, db, monkeypatch):
    user_id, h = register(api)
    t = make_task(api, h)
    monkeypatch.setattr(llm, "complete", FakeLLM(reads=[{"kind": "own_plan"}]))
    start(api, h, t, "unclear")
    say(api, h, t, "I'll set up expo")
    assert any(k.startswith("blocker.") for k in memory_of(db, user_id))

    assert api.delete("/me", headers=h).status_code == 204
    db.expire_all()
    assert memory_of(db, user_id) == {}


def test_no_database_connection_is_held_while_waiting_on_groq(api, monkeypatch):
    from db import engine
    _, h = register(api)
    t = make_task(api, h)
    held = []

    class Watcher(FakeLLM):
        async def __call__(self, messages, **kw):
            held.append(engine.pool.checkedout())
            return await super().__call__(messages, **kw)

    monkeypatch.setattr(llm, "complete", Watcher())
    api.post("/chat", json={"task_id": t, "reason": "afraid"}, headers=h)
    assert held and all(n == 0 for n in held)


def test_chat_text_is_never_logged(api, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    _, h = register(api)
    t = make_task(api, h)
    secret = "my-very-private-sentence-xyz"
    monkeypatch.setattr(llm, "complete", FakeLLM(fail=True))  # the fallback path logs too
    api.post("/chat", json={"task_id": t, "message": secret}, headers=h)
    monkeypatch.setattr(llm, "complete", FakeLLM(choice="nonsense"))  # unusable decide choice logs too
    api.post("/chat", json={"task_id": t, "message": secret}, headers=h)
    assert secret not in caplog.text


# ── a reply must not repeat the one before it ───────────────────────────────

def test_check_reply_flags_a_repeat_of_the_previous_reply():
    from brain.reply_check import check_reply
    prev = "Finishing echo is due in about 27 hours. Is it more that you're not sure which feature to tackle first?"
    same = check_reply(prev, max_sentences=3, max_questions=1, user_message=None, anchor_words={"echo"},
                       previous_reply=prev)
    assert "repeats_previous" in same.soft
    fresh = check_reply("Which of those features would you ship first if you had to pick one?", max_sentences=3,
                        max_questions=1, user_message=None, anchor_words=set(), previous_reply=prev)
    assert "repeats_previous" not in fresh.soft


def test_a_repeated_draft_gets_one_rewrite_with_the_reason(api, monkeypatch):
    class Repeats(FakeLLM):
        async def __call__(self, messages, **kw):
            out = await super().__call__(messages, **kw)
            if kw.get("json_mode") or any("already said this" in m["content"] for m in messages):
                return out if kw.get("json_mode") else "Which part of the report would you start with if you had to pick?"
            return "Writing the report is due soon. Which part feels biggest?"

    fake = Repeats()
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    api.post("/chat", json={"task_id": t, "message": "hi"}, headers=h)
    r = api.post("/chat", json={"task_id": t, "message": "not sure"}, headers=h).json()
    assert r["reply"] == "Which part of the report would you start with if you had to pick?"


def test_glued_sentences_get_a_space(api, monkeypatch):
    monkeypatch.setattr(llm, "complete", FakeLLM(reply="Open the report and write one line.Got it. Shout if you hit a snag."))
    _, h = register(api)
    t = make_task(api, h)
    reply = api.post("/chat", json={"task_id": t, "message": "ok so what now"}, headers=h).json()["reply"]
    assert "line. Got it." in reply


def test_reply_opening_the_same_way_is_flagged():
    from brain.reply_check import check_reply
    kw = dict(max_sentences=3, max_questions=1, user_message=None, anchor_words=set())
    prev = "You're working on finishing Buddy, and you're worried about tests."
    assert "repeats_opening" in check_reply("You're working on finishing Buddy, so open the doc.", previous_reply=prev, **kw).soft
    assert "repeats_opening" not in check_reply("Open the doc for Buddy and jot one line.", previous_reply=prev, **kw).soft


def test_offer_and_guess_shape_checks():
    from brain.reply_check import check_reply
    kw = dict(max_sentences=3, max_questions=1, user_message=None, anchor_words=set())
    assert "offer_shape" in check_reply("Open a blank file and write one line.", phase="offer", **kw).soft
    assert "offer_shape" not in check_reply(
        "You said it feels risky. Want a tiny first move, or do you already know what you'll do?", phase="offer", **kw).soft
    assert "guess_shape" in check_reply("What part feels most unclear to you?", phase="guess", **kw).soft
    assert "guess_shape" not in check_reply("Is it more that the layout feels huge?", phase="guess", **kw).soft


def test_opening_message_request_always_has_a_user_turn():
    # qwen on Groq returns 400 "No user query found" without one (eval 2026-11-04: every opener fell back)
    from brain import llm

    system = [{"role": "system", "content": "be Buddy"}]
    assert llm.with_user_turn(system) == [*system, llm.OPENER_TURN]
    convo = [*system, {"role": "user", "content": "hi"}]
    assert llm.with_user_turn(convo) == convo


# ── Echo E3: Buddy adapts once a pattern shows up 3+ times ───────────────────────

def seed_reactions(db, user_id, reactions):
    db.add(models.Memory(user_id=user_id, key="echo.week.2026-10-25", source="echo",
                         value=json.dumps({"reactions": reactions})))
    db.commit()


def test_own_plan_person_is_asked_for_theirs_first_and_can_still_ask_buddy(api, db, monkeypatch):
    # reframe declined -> the offer; they always bring their own plan, so Buddy asks for theirs first
    fake = FakeLLM(reads=[{"kind": "confirm", "cause": "afraid"}, {"kind": "reject"}, {"kind": "wants_move"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    seed_reactions(db, user_id, {"afraid.offer": {"own_plan": 3}})
    start(api, h, t, "afraid")
    say(api, h, t, "yeah exactly")                                     # -> reframe
    assert say(api, h, t, "nah")["intervention"] == "perfectionism:offer"
    assert flow_of(db, t)["adapt"] == "own_plan_first"
    assert "they usually have their own plan" in system_of(fake.write_calls[-1])
    # developer: if they'd rather have Buddy's move, Buddy suggests as usual
    assert say(api, h, t, "hmm you say")["intervention"] == "perfectionism:reframe"
    assert flow_of(db, t)["adapt"] is None


def test_move_first_person_skips_the_either_or(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "wants_move"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    seed_reactions(db, user_id, {"tired.offer": {"wanted_move": 3}})
    start(api, h, t, "tired")
    # fatigue: "I need to do something tonight" normally gets the offer; this person always wants Buddy's move
    assert say(api, h, t, "long day but I need to do something")["intervention"] == "fatigue:move"
    assert flow_of(db, t)["adapt"] == "move_first"


def test_a_declined_move_is_never_offered_straight_back(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "confirm", "cause": "afraid"}, {"kind": "reject"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    seed_reactions(db, user_id, {"afraid.offer": {"wanted_move": 3}})
    start(api, h, t, "afraid")
    say(api, h, t, "yeah exactly")                                     # -> reframe (the rough version)
    assert say(api, h, t, "nah")["intervention"] == "perfectionism:offer"   # not bounced back to reframe
    assert flow_of(db, t)["adapt"] is None


def test_what_helped_reaches_the_writer_as_the_one_context_line(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "confirm", "cause": "afraid"}])
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    seed_reactions(db, user_id, {"afraid.rough_version": {"helped": 3}})
    db.add(models.Memory(user_id=user_id, key="pattern.blocker.afraid", value="5"))
    db.commit()
    start(api, h, t, "afraid")
    say(api, h, t, "yeah exactly")
    system = system_of(fake.write_calls[-1])
    assert "a rough first version has helped them get going with this before" in system
    assert "Pattern:" not in system                                    # one line only: the hint wins
    assert flow_of(db, t)["adapt"] == "lean_on_helped"


# ── typed without tapping a reason: ask what's in the way first ──────────────────

def test_typing_without_a_tap_asks_for_the_reason_and_shows_the_chips(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "ugh I keep putting this off")
    assert body["intervention"] == "ask_reason" and body["ask_reason"] is True
    assert fake_llm.decide_calls == [] and fake_llm.read_calls == []        # one call: just the reply
    system = " ".join(system_of(fake_llm.write_calls[-1]).split())
    assert "what's getting in the way right now" in system and "No advice and no step yet" in system
    # tapping a chip now starts that reason's framework, as usual
    assert start(api, h, t, "too_much")["intervention"] == "overwhelm:open"


def test_typing_again_instead_of_tapping_gets_a_normal_reply_not_the_same_question(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    say(api, h, t, "ugh I keep putting this off")
    again = say(api, h, t, "I just don't feel like it")
    assert again["intervention"] != "ask_reason" and again["ask_reason"] is False


def test_thanks_and_finished_tasks_skip_the_question(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    assert say(api, h, t, "ok thanks")["intervention"] != "ask_reason"
    done = make_task(api, h)
    api.patch(f"/tasks/{done}", json={"status": "done"}, headers=h)
    assert say(api, h, done, "I finished it!")["intervention"] != "ask_reason"


def test_something_bigger_than_work_gets_the_step_back_not_the_chips(api, db, fake_llm):
    fake_llm.reply = "That sounds like more than a task thing. Please reach out to someone you trust or a local helpline."
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "honestly I feel hopeless about everything")
    assert body["intervention"] == "step_back" and body["ask_reason"] is False
    assert "Stop working on the task" in system_of(fake_llm.write_calls[-1])


def test_a_goodbye_without_a_tapped_reason_is_short_and_asks_nothing(api, db, fake_llm):
    fake_llm.reply = "Night, sleep well! How do you think it'll go tomorrow?"
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "Okieee, I'll update tomo!")
    assert body["intervention"] == "goodbye" and body["reply"] == "Night, sleep well!"  # only the question goes
    assert fake_llm.read_calls == [] and fake_llm.decide_calls == []
    assert "Let them go" in system_of(fake_llm.write_calls[-1])


def test_a_goodbye_after_a_step_back_is_light(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    assert say(api, h, t, "honestly I feel hopeless about everything")["intervention"] == "step_back"
    fake_llm.reply = "Rest up, take it easy."
    body = say(api, h, t, "Okie byee")
    system = system_of(fake_llm.write_calls[-1])
    assert body["intervention"] == "goodbye" and body["reply"] == "Rest up, take it easy."
    assert "Keep this goodbye light" in system
    assert "Stop working on the task" not in system  # not the step-back again


def test_ask_reason_falls_back_to_a_gentle_question_when_the_model_fails(api, db, monkeypatch):
    monkeypatch.setattr(llm, "complete", FakeLLM(fail=True))
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "ugh I keep putting this off")
    assert body["reply"] == agent.ASK_FALLBACK and body["ask_reason"] is True


# ── phone test, 2026-11-18: goodbyes inside a tapped reason ───────────────────────

def test_ill_update_tomo_gets_a_goodbye_not_a_question(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "own_plan", "fact": "two pomodoros today"}],
                   reply="Sounds good! Good luck with your two sprints today. How do you think the variables will go?")
    monkeypatch.setattr(llm, "complete", fake)
    user_id, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "unclear")
    say(api, h, t, "I'll do two pomodoros on variables today")
    reads = len(fake.read_calls)
    body = say(api, h, t, "Okieee, I'll update tomo!")
    assert len(fake.read_calls) == reads  # read by code, no model call
    assert body["reply"] == "Sounds good! Good luck with your two sprints today."
    assert flow_of(db, t)["stage"] == "release" and flow_of(db, t)["modifier"] == "signoff"
    assert "Let them go" in system_of(fake.write_calls[-1])

    fake.reply = "Yay, one sprint and some exercises done! Sleep well."
    body = say(api, h, t, "I did 1 sprint and finished some exercises. Now going to sleep!")
    assert body["reply"] == "Yay, one sprint and some exercises done! Sleep well."


def test_okie_bye_after_a_step_back_in_a_tapped_reason_is_light(api, db, monkeypatch):
    fake = FakeLLM(reads=[{"kind": "bigger"}], reply="That sounds like more than a task thing.")
    monkeypatch.setattr(llm, "complete", fake)
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "tired")
    say(api, h, t, "I'm on my period and I need someone to take care of me, I don't want to go out")
    assert flow_of(db, t)["stage"] == "step_back"
    fake.reply = "Will you lean on someone you trust today?"  # all question: a fixed light line instead
    body = say(api, h, t, "Okie byee")
    system = system_of(fake.write_calls[-1])
    assert (flow_of(db, t)["stage"], flow_of(db, t)["modifier"]) == ("step_back", "signoff")
    assert "Keep this goodbye light" in system and "Stop working on the task" not in system
    assert body["reply"] in agent.GOODBYE_LIGHT_LINES
    # still stepped back: a later task message doesn't restart the coaching
    fake.reply = "Rest up."
    say(api, h, t, "Hey I'm going to do this tomo, I'm very tired")
    assert flow_of(db, t)["stage"] == "step_back"


@pytest.mark.parametrize("reply,expected", [
    ("Sounds good, Nith! Good luck with your two sprints today. How do you think the variables will go?",
     "Sounds good, Nith! Good luck with your two sprints today."),
    ("Rest up! Want me to check in tomorrow? Sleep well.", "Rest up! Sleep well."),
    ("Night, sleep well!", "Night, sleep well!"),
])
def test_a_goodbye_keeps_its_own_words_and_loses_only_the_question(reply, expected):
    assert agent._goodbye_or_fallback(reply, stepped_back=False)[0] == expected


def test_an_all_question_goodbye_gets_a_fixed_line_that_never_repeats_the_last_one():
    for previous in agent.GOODBYE_LINES:
        for _ in range(20):
            line, _trimmed = agent._goodbye_or_fallback("How did it go?", False, previous)
            assert line in agent.GOODBYE_LINES and line != previous
    assert agent._goodbye_or_fallback("Ok?", True)[0] in agent.GOODBYE_LIGHT_LINES
    assert all("?" not in line for line in agent.GOODBYE_LINES + agent.GOODBYE_LIGHT_LINES)


# ── "I finished it!" → "Want me to mark it done?" (developer, 2026-11-18) ─────────

def events_of(db, task_id):
    return [e.type for e in db.query(models.Event).filter(models.Event.task_id == task_id)]


def test_finishing_gets_a_glad_line_and_the_question_but_marks_nothing(api, db, fake_llm):
    fake_llm.reply = "Yay, the whole report is done! How does it feel?"
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "I finished it!")
    assert body["offer_done"] is True and body["intervention"] == "offer_done"
    assert body["reply"] == f"Yay, the whole report is done! {agent.DONE_QUESTION}"  # its question is cut
    assert api.get(f"/tasks/{t}", headers=h).json()["status"] == "open"
    assert fake_llm.read_calls == [] and fake_llm.decide_calls == []


def test_finishing_inside_a_tapped_reason_still_asks(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    start(api, h, t, "afraid")
    assert say(api, h, t, "lol nvm I finished it")["offer_done"] is True


def test_yes_button_marks_it_done_like_the_checkbox_and_saves_no_user_turn(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    say(api, h, t, "I finished it!")
    calls = len(fake_llm.calls)
    r = api.post("/chat", json={"task_id": t, "mark_done": True}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["task_status"] == "done" and body["reply"] in agent.MARKED_DONE_LINES
    assert len(fake_llm.calls) == calls  # no model call
    assert api.get(f"/tasks/{t}", headers=h).json()["status"] == "done"
    assert events_of(db, t).count("completed") == 1  # what Echo and state detection count
    history = api.get(f"/chat/history?task_id={t}", headers=h).json()
    assert [m["role"] for m in history] == ["user", "assistant", "assistant"]
    # and the checkbox can still undo it
    api.patch(f"/tasks/{t}", json={"status": "open"}, headers=h)
    assert api.get(f"/tasks/{t}", headers=h).json()["status"] == "open"


def test_not_yet_keeps_it_open(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    say(api, h, t, "I finished it!")
    body = api.post("/chat", json={"task_id": t, "mark_done": False}, headers=h).json()
    assert body["task_status"] == "open" and body["reply"] in agent.KEPT_OPEN_LINES
    assert "completed" not in events_of(db, t)


def test_typed_yes_after_the_offer_works_like_the_button(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    say(api, h, t, "it's done!!")
    body = say(api, h, t, "yesss")
    assert body["task_status"] == "done"
    history = api.get(f"/chat/history?task_id={t}", headers=h).json()
    assert history[-2] == {"role": "user", "content": "yesss"}


def test_yes_without_an_offer_is_just_a_message(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    say(api, h, t, "ugh I keep putting this off")
    assert say(api, h, t, "yes")["intervention"] != "marked_done"
    assert api.get(f"/tasks/{t}", headers=h).json()["status"] == "open"


def test_vague_finish_never_gets_the_offer(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    assert not say(api, h, t, "kinda finished").get("offer_done")


def test_mark_done_must_come_alone_and_only_for_your_own_task(api, db, fake_llm):
    _, h = register(api)
    t = make_task(api, h)
    assert api.post("/chat", json={"task_id": t, "mark_done": True, "message": "yes"}, headers=h).status_code == 422
    _, other = register(api)
    assert api.post("/chat", json={"task_id": t, "mark_done": True}, headers=other).status_code == 404
    assert api.get(f"/tasks/{t}", headers=h).json()["status"] == "open"


def test_a_failed_model_still_asks_with_a_fixed_glad_line(api, db, monkeypatch):
    monkeypatch.setattr(llm, "complete", FakeLLM(fail=True))
    _, h = register(api)
    t = make_task(api, h)
    body = say(api, h, t, "I finished it!")
    line = body["reply"].removesuffix(f" {agent.DONE_QUESTION}")
    assert body["offer_done"] is True and line in agent.FINISHED_LINES


# ── the closing note (phone test, 2026-12-03: five sentences, and "I'll check in later" on any task) ─────────

LONG_CLOSING = ("Hey Nith, no need to reply. Python basics is still there when you're ready, and you've already "
                "finished Lessons A, B and C. Lesson D is the only one left. Just open it. I'll check in later.")


def test_a_closing_note_keeps_its_first_two_sentences():
    assert agent._fit_closing(LONG_CLOSING, checkin_coming=True) == (
        "Hey Nith, no need to reply. Python basics is still there when you're ready, and you've already "
        "finished Lessons A, B and C.")


def test_a_closing_note_promises_a_check_in_only_when_one_is_coming():
    promise = "No pressure at all. I'll check in later."
    assert agent._fit_closing(promise, checkin_coming=True) == promise
    assert agent._fit_closing(promise, checkin_coming=False) is None
    assert "check in" not in agent._closing_fallback(False) and "check in" in agent._closing_fallback(True)


def test_declining_the_chat_sends_a_fitted_closing_note(api, db, monkeypatch):
    monkeypatch.setattr(llm, "complete", FakeLLM(reply=LONG_CLOSING))
    _, h = register(api)
    no_date = make_task(api, h)
    for stage, value in (("task_state", "not_started"), ("emotion", "tired")):
        api.post("/checkin/action", json={"task_id": no_date, "stage": stage, "value": value}, headers=h)
    body = api.post("/checkin/action", json={"task_id": no_date, "stage": "chat_opt_in", "value": "no"},
                    headers=h).json()
    note = body["notification"]["body"]
    assert note.count(".") <= 2 and "check in" not in note  # no due date: Buddy won't come back on its own
