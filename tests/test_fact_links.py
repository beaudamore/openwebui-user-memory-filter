"""Offline test of the pure parts of the v8.9 fact fields in filter/user_memory_filter.py: the "depends_on" links a
change carries, the stored row -> fact mapping with the model and link columns, and how a recalled fact shows the chat
model it was told to and the fact it depends on. No server, no model, no database.

Run inside the Open WebUI container (it has psycopg, aiohttp and open_webui):
  docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_fact_links.py open-webui:/tmp/
  docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_fact_links.py /tmp/user_memory_filter.py
"""
import asyncio, importlib.util, json, sys
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location("user_memory_filter", sys.argv[1]); mod = importlib.util.module_from_spec(spec)
sys.modules["user_memory_filter"] = mod; spec.loader.exec_module(mod)

# --- the links of a change
links = mod._change_links
assert links({"type": "goal", "subject": "x"}) is None                            # no key: keep what is stored
assert links({"depends_on": "boat"}) is None and links({"depends_on": None}) is None
assert links({"depends_on": []}) == []                                            # empty list: clear
assert links({"depends_on": [{"type": "Ownership", "subject": " Boat "}, {"type": "ownership", "subject": "boat"},
                             {"type": "goal"}, "boat", {"type": 3, "subject": "x"}, {"type": "goal", "subject": "trip"}]}) \
    == [("ownership", "boat"), ("goal", "trip")]                                  # normalised, no repeats, bad entries out
assert json.loads(mod.Filter._links_json([("ownership", "boat")])) == [{"type": "ownership", "subject": "boat"}]

# --- a stored row as a fact
when = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
row = ("goal", "boat_motor", "wants a new motor", "positive", 1.0, when, when, "jake", "father-spyridon",
       [{"type": "ownership", "subject": "boat"}])
fact = mod.Filter._row_to_fact(row)
assert fact["first_model"] == "jake" and fact["last_model"] == "father-spyridon", fact
assert fact["depends_on"] == [{"type": "ownership", "subject": "boat"}] and "similarity" not in fact, fact
assert mod.Filter._row_to_fact(row + (0.61234,))["similarity"] == 0.612
old = mod.Filter._row_to_fact(("goal", "trip", "wants a trip", None, 0.8, when, when, None, None, None))
assert old["depends_on"] == [] and old["first_model"] is None, old                # a row from before v8.9

# --- what the chat model is shown
f = mod.Filter()
line = f.fact_line(fact)
assert "first told to jake, last told to father-spyridon" in line and "depends on Boat" in line, line
assert line.startswith("  - Boat Motor: wants a new motor (sentiment positive, confidence 1, first stated 2026-12-01"), line
same = f.fact_line({**fact, "last_model": "jake", "depends_on": []})
assert "told to jake" in same and "first told to" not in same and "depends on" not in same, same
unknown_first = f.fact_line({**fact, "first_model": None, "last_model": "jake"})
assert "last told to jake" in unknown_first and "first told to" not in unknown_first, unknown_first
plain = f.fact_line(old)
assert "told to" not in plain and "depends on" not in plain, plain
two = f.fact_line({**fact, "depends_on": [{"type": "ownership", "subject": "boat"}, {"type": "goal", "subject": "lake_house"}, "x"]})
assert "depends on Boat, Lake House" in two, two

# --- a change list split into upserts, removals and links
upserts, removals, change_links = mod.Filter._parse_changes([
    {"type": "Ownership", "subject": "Boat", "value": " a 22 ft boat ", "sentiment": "Positive", "confidence": 1.0},
    {"type": "ownership", "subject": "canoe", "value": "", "remove": True, "depends_on": [{"type": "goal", "subject": "x"}]},
    {"type": "goal", "subject": "boat_motor", "value": "wants a motor", "depends_on": [{"type": "ownership", "subject": "boat"}]},
    {"type": "goal", "subject": "trip", "value": "wants a trip", "depends_on": []},
])
assert upserts[0] == ("ownership", "boat", "a 22 ft boat", "positive", 1.0), upserts
assert removals == [("ownership", "canoe")], removals                             # a removal carries no links
assert change_links == [(1, [("ownership", "boat")]), (2, [])], change_links


# --- storing links: the SQL is faked, the choice of targets is real
class Cursor:
    def __init__(self, row): self.row = row
    async def fetchone(self): return self.row


class Conn:
    """Stands in for the database: knows which facts exist and records what is written."""
    def __init__(self, existing): self.existing = existing; self.updates = []
    async def execute(self, sql, params):
        if sql.startswith("SELECT"):
            return Cursor(self.existing.get((params[1], params[2])))
        self.updates.append(params); return Cursor(None)


async def links_stored():
    conn = Conn({("ownership", "boat"): ("ownership", "Boat"), ("goal", "boat_motor"): ("goal", "boat_motor")})
    await f._store_links(
        conn, "u", ("goal", "boat_motor"),
        [("ownership", "boat"), ("goal", "boat_motor"), ("goal", "nowhere"), ("goal", "kayak")],
        {("goal", "kayak"): ("goal", "canoe")},                                   # this update merged kayak into canoe
    )
    stored, user_id, type_, subject = conn.updates[0]
    assert (user_id, type_, subject) == ("u", "goal", "boat_motor"), conn.updates
    # the stored spelling of the target, the merged row, no self-link, no unknown fact
    assert json.loads(stored) == [{"type": "ownership", "subject": "Boat"}, {"type": "goal", "subject": "canoe"}], stored
    conn = Conn({})
    await f._store_links(conn, "u", ("goal", "trip"), [], {})
    assert json.loads(conn.updates[0][0]) == [], conn.updates                     # an empty list clears the links

    # a removed row brings the dependents its delete reported: no database read
    dependent = {"type": "goal", "subject": "boat_motor", "value": "wants a motor", "depends_on_changed": "ownership / boat"}
    async def no_connect(self): raise AssertionError("the table must not be read for a removed row")
    real_connect = mod.Filter._connect; mod.Filter._connect = no_connect
    try:
        assert await f._linked_facts("u", [{"type": "ownership", "subject": "boat", "value": "x", "action": "removed",
                                             "dependents": [dependent]}]) == [dependent]
    finally:
        mod.Filter._connect = real_connect

asyncio.run(links_stored())
print("OK: fact links")
