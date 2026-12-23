"""Offline test of the failure notifications in filter/user_memory_filter.py (v8.8): a memory update or a recall that
fails must reach the user as an error notification with the reason; a turn with nothing to store must not.
The database, the extraction model and the user lookup are faked. No server, no model, no database.

Run inside the Open WebUI container (it has psycopg, aiohttp and open_webui):
  docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_failure_notices.py open-webui:/tmp/
  docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_failure_notices.py /tmp/user_memory_filter.py
"""
import asyncio, importlib.util, json, sys

spec = importlib.util.spec_from_file_location("user_memory_filter", sys.argv[1]); mod = importlib.util.module_from_spec(spec)
sys.modules["user_memory_filter"] = mod; spec.loader.exec_module(mod)

USER = {"id": "user-1234", "valves": None, "role": "admin"}
PLAIN_USER = {"id": "user-5678", "valves": None, "role": "user"}
BODY = {"chat_id": "chat", "messages": [{"role": "user", "content": "my dog Rex is sick"}, {"role": "assistant", "content": "sorry"}]}


class Emitter:
    def __init__(self): self.events = []
    async def __call__(self, event): self.events.append(event)
    def errors(self): return [e["data"]["content"] for e in self.events if e["type"] == "notification" and e["data"]["type"] == "error"]


async def expect_error(coro, *parts):
    try:
        await coro
    except mod.MemoryUpdateError as e:
        for part in parts:
            assert part in str(e), (part, str(e))
        return str(e)
    raise AssertionError(f"no MemoryUpdateError; wanted {parts}")


def new_filter():
    f = mod.Filter()
    f.valves.pii_engine = "none"
    return f


async def run_outlet(f, emitter, user=USER):
    await f.outlet(dict(BODY), __event_emitter__=emitter, __user__=user, __request__=None)
    await asyncio.gather(*list(f._bg_tasks))


async def main():
    async def init_store(self, request, user): return None
    async def search(self, uid, text, request, user, threshold, limit): return []
    async def resolve_user(self, user): return None
    applied = []
    async def apply(self, uid, changes, request, user, chat_model=None):
        applied.append(changes); return {"updated": 0, "added": len(changes), "removed": 0, "merged": 0, "written": []}
    mod.Filter._init_store = init_store; mod.Filter._search_facts = search
    mod.Filter._resolve_user = resolve_user; mod.Filter._apply_changes = apply
    real_call = mod.Filter._call_extraction_model
    class NoModels:                                                              # the model table is not read: no controls
        @staticmethod
        async def get_model_by_id(model_id): return None
    mod.Models = NoModels

    # --- the extraction model call: every failure raises with the model id and the reason
    f = new_filter(); f.valves.extraction_model_id = "memory-manager"
    async def gcc_404(request, form_data, user, bypass_filter, bypass_system_prompt): raise RuntimeError("404: Model '' was not found")
    mod.generate_chat_completion = gcc_404
    await expect_error(f._call_extraction_model("p"), "memory-manager", "failed", "404: Model '' was not found")
    async def gcc_no_choices(request, form_data, user, bypass_filter, bypass_system_prompt): return {"choices": []}
    mod.generate_chat_completion = gcc_no_choices
    await expect_error(f._call_extraction_model("p"), "memory-manager", "no choices")
    async def gcc_empty(request, form_data, user, bypass_filter, bypass_system_prompt): return {"choices": [{"message": {"content": ""}}]}
    mod.generate_chat_completion = gcc_empty
    await expect_error(f._call_extraction_model("p"), "memory-manager", "empty answer")
    async def gcc_stream(request, form_data, user, bypass_filter, bypass_system_prompt): return object()
    mod.generate_chat_completion = gcc_stream
    await expect_error(f._call_extraction_model("p"), "unexpected response")
    async def gcc_ok(request, form_data, user, bypass_filter, bypass_system_prompt): return {"choices": [{"message": {"content": '{"facts": []}'}}]}
    mod.generate_chat_completion = gcc_ok
    assert json.loads(await f._call_extraction_model("p")) == {"facts": []}

    # --- the update step: bad answers and a failing store raise; "nothing to store" does not
    answers = {}
    async def call_model(self, prompt, user=None, request=None): return answers["text"]
    mod.Filter._call_extraction_model = call_model
    update = lambda: f._update_user_memory_state("user-1234", "chat", [], {"role": "user", "content": "hello"})
    answers["text"] = "I think there are no facts"
    await expect_error(update(), "not valid JSON")
    answers["text"] = "[1, 2]"
    await expect_error(update(), "not a JSON object")
    answers["text"] = '{"facts": "none"}'
    await expect_error(update(), "no list of facts")
    answers["text"] = '{"facts": []}'
    await update()                                                               # nothing to store: no error
    answers["text"] = '```json\n{"facts": [{"type": "status", "subject": "dog", "value": "Rex is sick"}]}\n```'
    await update()
    assert applied and applied[-1][0]["subject"] == "dog", applied
    async def apply_boom(self, uid, changes, request, user, chat_model=None): raise RuntimeError("connection refused")
    mod.Filter._apply_changes = apply_boom
    await expect_error(update(), "RuntimeError", "connection refused")
    # the write gets each limit in turn: all three run out -> one error naming the last limit
    limits = mod.APPLY_TIMEOUTS_SECONDS; assert limits == (60, 180, 360), limits
    attempts = []
    async def apply_slow(self, uid, changes, request, user, chat_model=None): attempts.append(1); await asyncio.sleep(5)
    mod.Filter._apply_changes = apply_slow; mod.APPLY_TIMEOUTS_SECONDS = (0.02, 0.04, 0.06)
    await expect_error(update(), "writing the facts took longer than 0.06 s")
    assert len(attempts) == 3, attempts
    # too slow for the first two limits, in time for the third -> stored, no error
    attempts.clear(); before = len(applied)
    async def apply_third(self, uid, changes, request, user, chat_model=None):
        attempts.append(1)
        if len(attempts) < 3: await asyncio.sleep(5)
        return await apply(self, uid, changes, request, user)
    mod.Filter._apply_changes = apply_third
    await update()
    assert len(attempts) == 3 and len(applied) == before + 1, (attempts, len(applied), before)
    mod.Filter._apply_changes = apply; mod.APPLY_TIMEOUTS_SECONDS = limits
    # a timeout before the write (embedding, reranker) is not reported as a write
    async def search_slow(self, uid, text, request, user, threshold, limit): raise asyncio.TimeoutError()
    mod.Filter._search_facts = search_slow
    msg = await expect_error(update(), "timed out"); assert "writing" not in msg, msg
    mod.Filter._search_facts = search
    # the model answers but never within the limit
    async def call_slow(self, prompt, user=None, request=None): await asyncio.sleep(5)
    mod.Filter._call_extraction_model = call_slow; mod.EXTRACTION_TIMEOUT_SECONDS = 0.05
    await expect_error(update(), "memory-manager", "gave no answer")
    mod.Filter._call_extraction_model = call_model; mod.EXTRACTION_TIMEOUT_SECONDS = 300
    # every item malformed: the model is off contract, that is a failure; one bad item among good ones is not
    answers["text"] = '{"facts": [{"fact": "Rex is sick"}, "Rex"]}'
    await expect_error(update(), "memory-manager", "2 fact(s), all malformed")
    answers["text"] = '{"facts": [{"fact": "Rex is sick"}, {"type": "status", "subject": "dog", "value": "Rex is sick"}]}'
    await update()
    assert len(applied[-1]) == 1, applied[-1]

    # --- outlet: a failed update shows one error notification, also with show_status off; a good one shows none
    mod.Filter._call_extraction_model = real_call
    mod.generate_chat_completion = gcc_404
    f = new_filter(); f.valves.extraction_model_id = "memory-manager"
    em = Emitter(); await run_outlet(f, em)
    assert len(em.errors()) == 1, em.events
    assert em.errors()[0].startswith(mod.SAVE_FAILED_NOTICE) and "memory-manager" in em.errors()[0] and "404" in em.errors()[0], em.errors()
    # a non-admin is told that it failed, not the reason (it names models, hosts and ports)
    em = Emitter(); await run_outlet(f, em, PLAIN_USER)
    assert len(em.errors()) == 1 and em.errors()[0].startswith(mod.SAVE_FAILED_NOTICE), em.events
    assert "404" not in em.errors()[0] and "memory-manager" not in em.errors()[0] and "administrator" in em.errors()[0], em.errors()
    mod.generate_chat_completion = gcc_ok
    em = Emitter(); await run_outlet(f, em)
    assert em.errors() == [], em.errors()
    await run_outlet(f, None)                                                    # no emitter (API call): no crash
    mod.generate_chat_completion = gcc_404
    await run_outlet(f, None)

    # --- inlet: a recall that fails shows an error notification, also with show_status off, and the chat goes on
    async def init_boom(self, request, user): raise ConnectionError("Cannot open the memory store at db:5432: 503 Service Unavailable")
    mod.Filter._init_store = init_boom
    async def search_boom(self, *a, **k): raise ConnectionError("Cannot open the memory store at db:5432: 503 Service Unavailable")
    mod.Filter._search_facts = search_boom
    f = new_filter(); f.valves.show_status = False
    em = Emitter()
    out = await f.inlet(dict(BODY), __event_emitter__=em, __user__=USER, __request__=None, __metadata__={}, __model__={})
    assert out["messages"] == BODY["messages"], out
    assert len(em.errors()) == 1 and em.errors()[0].startswith(mod.RECALL_FAILED_NOTICE) and "503" in em.errors()[0], em.events

    # any other recall error is shown too, and a failing status line does not hide the notification
    async def search_bug(self, *a, **k): raise KeyError("embedding")
    mod.Filter._init_store = init_store; mod.Filter._search_facts = search_bug
    f = new_filter(); f.valves.show_status = True
    class StatusBreaks(Emitter):
        async def __call__(self, event):
            if event["type"] == "status" and event["data"]["done"]: raise RuntimeError("socket gone")
            await super().__call__(event)
    em = StatusBreaks()
    out = await f.inlet(dict(BODY), __event_emitter__=em, __user__=USER, __request__=None, __metadata__={}, __model__={})
    assert out["messages"] == BODY["messages"] and len(em.errors()) == 1 and "KeyError" in em.errors()[0], em.events
    # a recall that works shows no error
    mod.Filter._search_facts = search
    em = Emitter()
    await f.inlet(dict(BODY), __event_emitter__=em, __user__=USER, __request__=None, __metadata__={}, __model__={})
    assert em.errors() == [], em.events

    # --- a long reason is cut, and a broken emitter never raises
    em = Emitter(); await f._notify_error(em, USER, "Memory", "x" * 1000)
    assert len(em.errors()[0]) == mod.ERROR_NOTICE_MAX_CHARS and em.errors()[0].endswith("…")
    async def bad_emitter(event): raise RuntimeError("socket gone")
    await f._notify_error(bad_emitter, USER, "Memory", "still fine")
    print("OK: failure notifications")


asyncio.run(main())
