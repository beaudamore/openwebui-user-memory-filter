"""Offline test of the model controls in the extraction call of filter/user_memory_filter.py (v8.7): the default
option of each control the extraction model has (Workspace > Models, for example Thinking) must be in the request the
filter sends, expanded by Open WebUI's own functions; a model without controls is sent as before.
The model table and the model call are faked. No server, no model, no database.

Run inside the Open WebUI container (it has psycopg, aiohttp and open_webui):
  docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_model_controls.py open-webui:/tmp/
  docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_model_controls.py /tmp/user_memory_filter.py
"""
import asyncio, importlib.util, sys

spec = importlib.util.spec_from_file_location("user_memory_filter", sys.argv[1]); mod = importlib.util.module_from_spec(spec)
sys.modules["user_memory_filter"] = mod; spec.loader.exec_module(mod)

LOW = {"chat_template_kwargs": '{"enable_thinking": true, "reasoning_effort": "low", "reasoning_strength": "low"}',
       "reasoning_budget_tokens": "-1"}
OFF = {"chat_template_kwargs": '{"enable_thinking": false}', "reasoning_budget_tokens": "0"}


def thinking(default):
    return {"thinking": {"label": "Thinking", "default": default,
                         "options": {"off": {"label": "Off", "params": OFF}, "low": {"label": "Low", "params": LOW}}}}


class Preset:
    """Stands in for a row of Open WebUI's model table."""
    def __init__(self, params): self.params = self; self._params = params
    def model_dump(self): return dict(self._params)


async def main():
    presets, sent = {}, []
    class FakeModels:
        @staticmethod
        async def get_model_by_id(model_id): return presets.get(model_id)
    async def gcc(request, form_data, user, bypass_filter, bypass_system_prompt):
        sent.append(dict(form_data)); return {"choices": [{"message": {"content": '{"facts": []}'}}]}
    mod.Models = FakeModels; mod.generate_chat_completion = gcc
    f = mod.Filter(); f.valves.extraction_model_id = "memory-manager"

    async def request_for(params):
        presets["memory-manager"] = Preset(params) if params is not None else None
        await f._call_extraction_model("p"); return sent[-1]

    # Thinking default Low: the same fields a chat with Thinking = Low sends, JSON text parsed
    body = await request_for({"model_controls": thinking("low"), "temperature": 0.1})
    assert body["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "low", "reasoning_strength": "low"}, body
    assert body["reasoning_budget_tokens"] == -1, body
    assert body["model"] == "memory-manager" and body["stream"] is False and "model_controls" not in body, body
    assert "temperature" not in body, body                                      # plain parameters stay Open WebUI's job

    # Thinking default Off
    body = await request_for({"model_controls": thinking("off")})
    assert body["chat_template_kwargs"] == {"enable_thinking": False} and body["reasoning_budget_tokens"] == 0, body

    # a control without a default, a model without controls, a base model that has no preset: nothing added
    for params in ({"model_controls": thinking(None)}, {"temperature": 0.1}, {}, None):
        body = await request_for(params)
        assert set(body) <= {"model", "messages", "stream", "metadata"}, body

    # a default that names a removed option fails the update with a reason, it is not sent half-configured
    before = len(sent)
    try:
        await request_for({"model_controls": thinking("medium")})
    except mod.MemoryUpdateError as e:
        assert "memory-manager" in str(e), e
    else:
        raise AssertionError("a broken control must fail the call")
    assert len(sent) == before, "nothing may be sent"
    print("OK: model controls")


asyncio.run(main())
