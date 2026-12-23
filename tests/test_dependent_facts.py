"""Offline test of the dependent-facts check in filter/user_memory_filter.py (v8.10, valve dependent_facts_check): after an
update that changed a fact, one model is asked which nearby stored facts can no longer be true as written, and those are
handed back to the memory manager, which removes or rewrites each one.
The database and the three model calls are faked. No server, no model, no database.

Run inside the Open WebUI container (it has psycopg, aiohttp and open_webui):
  docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_dependent_facts.py open-webui:/tmp/
  docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_dependent_facts.py /tmp/user_memory_filter.py
"""
import asyncio, importlib.util, json, sys

spec = importlib.util.spec_from_file_location("user_memory_filter", sys.argv[1]); mod = importlib.util.module_from_spec(spec)
sys.modules["user_memory_filter"] = mod; spec.loader.exec_module(mod)

USER = {"id": "user-1234", "valves": None, "role": "admin"}
BODY = {"chat_id": "chat", "model": "jake", "messages": [{"role": "user", "content": "I never bought that boat"}, {"role": "assistant", "content": "ok"}]}

def fact(type_, subject, value, similarity=None):
    f = {"type": type_, "subject": subject, "value": value, "sentiment": None, "confidence": 1.0,
         "first_mentioned": "2026-01-01T00:00:00+00:00", "last_updated": "2026-01-01T00:00:00+00:00"}
    if similarity is not None: f["similarity"] = similarity
    return f

NAME = fact("identity", "name", "Sam")                                            # always injected: no similarity
BOAT = fact("ownership", "boat", "a 22 ft boat", 0.9)
MOTOR = fact("goal", "boat_motor", "wants to fit a new outboard motor to his boat", 0.8)
OPINION = fact("preference", "opinion_boats", "thinks boats are money pits", 0.7)
STORE = [NAME, BOAT, MOTOR, OPINION]
REMOVE_MOTOR = json.dumps({"facts": [{"type": "goal", "subject": "boat_motor", "value": "x", "remove": True}]})
FIRST_ANSWER = json.dumps({"facts": [{"type": "ownership", "subject": "boat", "value": "a 22 ft boat", "remove": True}]})


class Emitter:
    def __init__(self): self.events = []
    async def __call__(self, event): self.events.append(event)
    def errors(self): return [e["data"]["content"] for e in self.events if e["type"] == "notification" and e["data"]["type"] == "error"]


async def main():
    searches, applied, calls, models = [], [], [], []
    state = {"first": FIRST_ANSWER, "second": '{"untrue": [1]}', "third": REMOVE_MOTOR, "written": None, "linked": []}

    async def init_store(self, request, user): return None
    async def resolve_user(self, user): return None
    async def search(self, uid, text, request, user, threshold, limit):
        searches.append((text, limit)); return list(STORE)
    async def linked(self, uid, written): return [dict(f) for f in state["linked"]]
    async def apply(self, uid, changes, request, user, chat_model=None):
        applied.append(changes); models.append(chat_model)
        # like the real store: a removal reports the stored value, an upsert an update of the row it names
        stored = {mod._fact_key(f): f for f in STORE}
        written = state["written"] if state["written"] is not None and len(applied) == 1 else [
            {"type": c["type"], "subject": c["subject"], "action": "removed" if c.get("remove") else "updated",
             "value": stored.get(mod._fact_key(c), {}).get("value", "") if c.get("remove") else c["value"]} for c in changes]
        removed = sum(1 for w in written if w["action"] == "removed")
        return {"updated": len(written) - removed, "added": 0, "removed": removed, "merged": 0, "written": written}
    async def call_model(self, model_id, messages, user=None, request=None, own_system_prompt=False):
        # model_id None = the memory manager: its first call is the update, a later one the review of handed-back facts
        which = "second" if model_id else ("third" if any(c[0] is None for c in calls) else "first")
        calls.append((model_id, messages, own_system_prompt))
        if isinstance(state[which], Exception): raise state[which]
        return state[which]
    mod.Filter._init_store = init_store; mod.Filter._resolve_user = resolve_user
    mod.Filter._search_facts = search; mod.Filter._apply_changes = apply; mod.Filter._call_model = call_model
    mod.Filter._linked_facts = linked

    async def turn(check=True, model_valve=""):
        searches.clear(); applied.clear(); calls.clear(); models.clear()
        f = mod.Filter(); f.valves.pii_engine = "none"; f.valves.show_status = False
        f.valves.dependent_facts_check = check; f.valves.dependent_facts_model_id = model_valve
        emitter = Emitter()
        await f.outlet(dict(BODY), __event_emitter__=emitter, __user__=USER, __request__=None)
        await asyncio.gather(*list(f._bg_tasks))
        return emitter

    # the check is on by default; valve off: one model call, the first pass only
    assert mod.Filter().valves.dependent_facts_check is True
    e = await turn(check=False)
    assert len(calls) == 1 and len(applied) == 1 and not e.errors(), (calls, applied, e.errors())

    # valve on: second call on the extraction model, its own system prompt replaced by the check's
    e = await turn()
    assert not e.errors(), e.errors()
    assert [(c[0], c[2]) for c in calls] == [(None, False), ("memory-manager", True), (None, False)], calls
    system, user = calls[1][1]
    assert system == {"role": "system", "content": mod.DEPENDENTS_SYSTEM_PROMPT}, system
    text = user["content"]
    assert "USER MESSAGE:\nI never bought that boat" in text, text
    assert '- REMOVED ownership / boat: "a 22 ft boat"' in text, text
    assert "1. goal / boat_motor: wants to fit a new outboard motor to his boat" in text, text
    assert "2. preference / opinion_boats: thinks boats are money pits" in text, text
    assert "identity" not in text and "3." not in text, text                     # no always-injected fact, not the changed fact
    assert searches[-1] == ("boat: a 22 ft boat", mod.DEPENDENTS_NEAREST_PER_CHANGE), searches
    # the fact the check named goes back to the memory manager (its own prompt), alone, with what changed
    review = calls[2][1]
    assert len(review) == 1 and review[0]["role"] == "user", review
    text = review[0]["content"]
    existing = json.loads(text.split("EXISTING FACTS:\n")[1].split("\n\nEARLIER MESSAGES")[0])
    assert [(f["type"], f["subject"]) for f in existing] == [("goal", "boat_motor")], existing
    assert '"content": "I never bought that boat"' in text.split("NEW MESSAGE:\n")[1], text
    assert text.endswith('WHAT CHANGED (already stored from the NEW MESSAGE):\n- REMOVED ownership / boat: "a 22 ft boat"'), text
    assert "WHAT CHANGED" not in calls[0][1][0]["content"], calls[0]                # the update call itself has no such section
    assert applied[1] == [{"type": "goal", "subject": "boat_motor", "value": "x", "remove": True}], applied
    assert models == ["jake", "jake"], models                                    # the chat model goes to the store

    # a fact recorded as depending on the changed fact comes first and is marked, also when it is not among the nearest
    TRAILER = fact("ownership", "boat_trailer", "a trailer for the boat")
    state["linked"] = [{**TRAILER, "depends_on_changed": "ownership / boat"}, {**MOTOR, "depends_on_changed": "ownership / boat"}]
    e = await turn(); assert not e.errors(), e.errors()
    text = calls[1][1][1]["content"]
    assert "1. ownership / boat_trailer: a trailer for the boat [recorded as depending on ownership / boat]" in text, text
    assert "2. goal / boat_motor: wants to fit a new outboard motor to his boat [recorded as depending on ownership / boat]" in text, text
    assert "3. preference / opinion_boats: thinks boats are money pits\n" in text + "\n" and "4." not in text, text
    assert len(applied) == 1, applied          # the manager answered about a fact that was not handed back: dropped
    assert json.loads(calls[2][1][0]["content"].split("(context only, already processed):\n")[1].split("\n\nNEW MESSAGE")[0]) == []
    # a fact that is untrue only in part is rewritten, not deleted
    # (its confidence and sentiment are the stored ones, whatever the answer rates it)
    state["third"] = json.dumps({"facts": [{"type": "ownership", "subject": "boat_trailer", "value": "a trailer", "confidence": 0.1},
                                           {"type": "goal", "subject": "new", "value": "a new fact", "confidence": 1.0}]})
    e = await turn(); assert not e.errors(), e.errors()
    assert applied[1] == [{"type": "ownership", "subject": "boat_trailer", "value": "a trailer", "confidence": 1.0, "sentiment": None}], applied
    # the manager finds the fact still true after all: nothing more is written
    state["third"] = '{"facts": []}'
    e = await turn(); assert len(calls) == 3 and len(applied) == 1 and not e.errors(), (calls, applied, e.errors())
    state["linked"] = []; state["third"] = REMOVE_MOTOR

    # the valve names the model
    await turn(model_valve="memory-dependents")
    assert calls[1][0] == "memory-dependents", calls

    # every nearby fact can still be true: nothing more is written
    state["second"] = '```json\n{"untrue": []}\n```'
    e = await turn(); assert len(applied) == 1 and not e.errors(), (applied, e.errors())

    # the first pass changed nothing: no second call
    state["first"] = '{"facts": []}'
    e = await turn(); assert len(calls) == 1 and not applied and not e.errors(), (calls, applied)
    state["first"] = FIRST_ANSWER

    # a changed fact (not a removal) is described with its old and new value, and searched by its new text
    state["first"] = json.dumps({"facts": [{"type": "ownership", "subject": "boat", "value": "sold the boat in 2026"}]})
    state["second"] = '{"untrue": [1, 1]}'
    await turn()
    assert '- CHANGED ownership / boat: was "a 22 ft boat", is now "sold the boat in 2026"' in calls[1][1][1]["content"]
    assert searches[-1][0] == "boat: sold the boat in 2026", searches
    assert applied[1] == [{"type": "goal", "subject": "boat_motor", "value": "x", "remove": True}], applied   # a repeated number counts once
    assert len(json.loads(calls[2][1][0]["content"].split("EXISTING FACTS:\n")[1].split("\n\nEARLIER MESSAGES")[0])) == 1
    state["first"] = json.dumps({"facts": [{"type": "goal", "subject": "kayak", "value": "wants a kayak"}]})
    state["written"] = [{"type": "goal", "subject": "kayak", "value": "wants a kayak", "action": "added"}]
    await turn(); assert '- NEW goal / kayak: "wants a kayak"' in calls[1][1][1]["content"]

    # the store merged the change into another subject: that row is what changed, so it is not a candidate
    state["written"] = [{"type": "goal", "subject": "boat_motor", "value": "wants a kayak motor", "action": "updated"}]
    state["second"] = '{"untrue": []}'
    await turn()
    text = calls[1][1][1]["content"]
    assert '- CHANGED goal / boat_motor: was "wants to fit a new outboard motor to his boat", is now "wants a kayak motor"' in text, text
    assert "1. ownership / boat: a 22 ft boat" in text and ". goal / boat_motor" not in text, text

    # the model named changes but the store wrote none of them (identical rows): no second call
    state["written"] = []
    e = await turn(); assert len(calls) == 1 and len(applied) == 1 and not e.errors(), (calls, applied)
    state["written"] = None; state["first"] = FIRST_ANSWER

    # failures of the check: the first pass stays stored, the notice says so, nothing is removed on a bad answer
    for bad, part in (("no idea", "not valid JSON"), ('{"untrue": "1"}', "no usable list"), ('{"untrue": [3]}', "no usable list"),
                      ('{"untrue": [0]}', "no usable list"), ('{"untrue": [true]}', "no usable list"), ('{"facts": []}', "no usable list"),
                      (RuntimeError("connection refused"), "RuntimeError: connection refused")):
        state["second"] = bad
        e = await turn()
        assert len(applied) == 1, (bad, applied)
        assert len(e.errors()) == 1 and e.errors()[0].startswith(mod.DEPENDENTS_FAILED_NOTICE) and part in e.errors()[0], (bad, e.errors())
        assert "memory-manager" in e.errors()[0] or isinstance(bad, Exception), e.errors()
    # the review by the memory manager fails: same notice, the fact stays
    state["second"] = '{"untrue": [1]}'
    for bad, part in (("garbage", "not valid JSON"), (RuntimeError("connection refused"), "RuntimeError: connection refused")):
        state["third"] = bad
        e = await turn()
        assert len(calls) == 3 and len(applied) == 1, (bad, calls, applied)
        assert len(e.errors()) == 1 and e.errors()[0].startswith(mod.DEPENDENTS_FAILED_NOTICE) and part in e.errors()[0], (bad, e.errors())
    state["third"] = REMOVE_MOTOR
    # a first-pass failure still says nothing was saved
    state["first"] = "garbage"; state["second"] = '{"untrue": []}'
    e = await turn(); assert e.errors() and e.errors()[0].startswith(mod.SAVE_FAILED_NOTICE), e.errors()
    # _only_handed_back on its own
    f = mod.Filter()
    POS = {**MOTOR, "sentiment": "positive", "confidence": 0.9}
    rm = {"type": "goal", "subject": "boat_motor", "remove": True}
    rw = {"type": "Goal", "subject": "Boat_Motor", "value": "wants a motor", "confidence": 0.2}
    assert f._only_handed_back([rm], [POS]) == [rm]
    assert f._only_handed_back([rw], [POS]) == [{**rw, "sentiment": "positive", "confidence": 0.9}]
    assert f._only_handed_back([{**rw, "sentiment": "negative"}], [POS])[0]["sentiment"] == "negative"
    assert f._only_handed_back([rm, rw], [POS]) == [{**rw, "sentiment": "positive", "confidence": 0.9}]   # rewrite wins over removal
    assert f._only_handed_back([rm, {"type": "goal", "subject": "role", "value": "moved here"}], [POS]) == []   # the fact stays
    assert f._only_handed_back([rm, "junk"], [POS]) == [] and f._only_handed_back([], [POS]) == []
    assert f._only_handed_back([rw], [{**MOTOR, "confidence": None}])[0]["confidence"] == 0.2
    print("OK: dependent facts")


asyncio.run(main())
