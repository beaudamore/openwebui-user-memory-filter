# Troubleshooting

**A red "Memory: ..." notification appears in the chat**

The filter shows an error notification whenever it fails, whatever the `show_status` valves say:

| Notification starts with | Meaning |
|---|---|
| `Memory: nothing was saved from this message: ...` | The background update after the reply failed. No fact was written for that message. |
| `Memory: saved, but the facts that depend on the change were NOT checked: ...` | The update was stored; the dependent-facts check after it, or the memory manager's review of the facts it handed back, failed (valve `dependent_facts_check`). No dependent fact was removed or rewritten. |
| `Memory: your memories were NOT loaded for this message: ...` | Recall failed before the reply. The model answered without your stored facts. |

For an admin, the text after the colon is the reason. Other users are told to ask their administrator, because the reason can
name hosts, ports and model ids. The reason is always in the server log (`docker logs open-webui 2>&1 | grep "User Memory"`).
A turn with nothing worth storing is not a failure and shows nothing.

**`... the extraction model 'memory-manager' failed: HTTPException: 404: Model '' was not found`**

The `memory-manager` workspace model points at a base model that no connection is serving (for example after the chat
model was swapped). Open **Workspace > Models > memory-manager** and set its base model to one that is running.
Messages sent while this error showed were not stored and are not re-read later.

**Server log: `Conflicting thinking settings: enable_thinking=false with reasoning_effort=low`**

The `memory-manager` model has the plain **Reasoning Effort** parameter set while thinking is off; the Qwen4 template refuses
that and every update fails. Remove Reasoning Effort from the model and choose the level with the model's Thinking control
(its default option is what the filter sends).

**`... writing the facts took longer than 360 s`**

Storing the facts (embedding them, then the database write) ran out of time three times in a row (limits 60 s, 180 s,
360 s; a failed attempt writes nothing and is logged as `Writing the facts took longer than N s - nothing written`). Nothing was written for that message. Check that the
`user-memory-pgvector` container and the embedding model answer.

**`ImportError: no pq wrapper available`**
```bash
pip install "psycopg[binary]"
```

**A memory update is skipped after a very large paste**

The filter sends the raw text of the user's messages to the extraction model with no length cap. It never sees attached
files (Open WebUI runs file retrieval after the filter inlet), so the only oversized input is a raw paste. Keep
**Paste Large Text as File** enabled in Settings > Interface; a raw paste larger than the extraction model's context
makes that call fail, and the filter skips the memory update for that turn without writing anything.

**A fact stated in chat is not stored**

Check the log for `PII pre-scrub ... redacted PII in message` on that turn: the PII engine replaced part of the message
before the extraction model saw it. With `pii_tracer`, the labels acted on are the `pii_tracer_labels` valve
(see [pii-protection.md](pii-protection.md)). A fact the model extracted and the PII check then dropped is logged as
`PII filter: PII blocked in a <type> fact: <label> (score 0.62, 12 chars, 4 digits) detected in value`: the label,
PII-Tracer's score and the shape of the matched text, never the text (a finding of the regex engine has no score: `<label> (12 chars, 10 digits)`). When such hits are false, raise
`pii_tracer_min_score` above their scores. Also check `confidence_floor` and `fact_types`: the log line
`Skipped change item(s) from the model` says how many items were dropped and why.

**Existing facts disappear after a chat**
The extraction model is only asked for changes and the filter upserts its output onto the stored facts: same
type+subject updates the fact and keeps `first_mentioned`, new type+subject is appended, and facts the model did
not return are kept. A fact is dropped only when the model returns it with `"remove": true` (or `"status":
"removed"`). The memory-manager preset's system prompt must match this contract (it is tracked in
[prompt/MERGE_PROMPT_memory-manager.md](../prompt/MERGE_PROMPT_memory-manager.md) and installed in the `model` table).

**"Forget everything" leaves facts behind**

A forget request in chat goes through the extraction model, which returns each matching fact with `"remove": true`.
The model is only shown the `always_inject_types` facts plus the `max_memories` facts nearest to the message, so it can
only remove those. The log line `Applied changes for user ...: ... removed` shows how many rows went. To remove
everything, or one specific fact, use the settings panel or the action ([memory-settings-panel.md](memory-settings-panel.md),
[memory-management-action.md](memory-management-action.md)); they delete rows directly.

**A deleted or changed fact still shows up in an old chat**

Recalled facts are saved with the reply and replayed with that chat, so a chat that recalled a fact before it was deleted
or changed still carries the old line. New chats do not.
