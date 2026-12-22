# Testing

## Test Database Connection

```bash
docker exec -it user-memory-pgvector psql -U user_memory -d user_memory -c "SELECT 1;"
```

## View Stored Memories

```bash
docker exec -it user-memory-pgvector psql -U user_memory -d user_memory -c \
  "SELECT user_id, count(*) AS facts, max(last_updated) FROM user_facts GROUP BY user_id;"
docker exec -it user-memory-pgvector psql -U user_memory -d user_memory -c \
  "SELECT type, subject, value, sentiment, confidence, first_mentioned, last_updated
   FROM user_facts WHERE user_id = '<user id>' ORDER BY first_mentioned;"
# fix one fact by hand
docker exec -it user-memory-pgvector psql -U user_memory -d user_memory -c \
  "UPDATE user_facts SET value = 'in 50s', last_updated = now()
   WHERE user_id = '<user id>' AND type = 'identity' AND subject = 'age';"
```

## PII engine offline test
`tests/test_pii_engine.py` fakes the PII-Tracer server, the extraction model and the database and checks both engines, the
label defaults (names kept), dropping a flagged fact, both fallbacks, and one whole background update. Run it inside the Open WebUI
container (it has psycopg, aiohttp and open_webui):

```
docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_pii_engine.py open-webui:/tmp/
docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_pii_engine.py /tmp/user_memory_filter.py   # ends with ALL PII ENGINE TESTS PASSED
# (importing the filter imports open_webui, whose startup logging appears first; the read-only static-file errors are harmless)
```

## Failure notification offline test
`tests/test_failure_notices.py` fakes the extraction model, the database and the user lookup and checks that every failure of
the update and of the recall reaches the user as one error notification with the reason (also with `show_status` off), and that
a turn with nothing to store shows none. Same way to run:

```
docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_failure_notices.py open-webui:/tmp/
docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_failure_notices.py /tmp/user_memory_filter.py   # ends with OK: failure notifications
# (the tracebacks printed before the last line are the failures the test provokes)
```

## Model controls offline test
`tests/test_model_controls.py` fakes the model table and the model call and checks that the default option of the extraction
model's controls is in the request the filter sends (Thinking Low and Off, JSON text parsed), that a model without controls
is sent unchanged, and that a default naming a removed option fails the update. Same way to run:

```
docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_model_controls.py open-webui:/tmp/
docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_model_controls.py /tmp/user_memory_filter.py   # ends with OK: model controls
```

## Dependent-facts check offline test
`tests/test_dependent_facts.py` fakes the database and both model calls and checks the second pass: on by
default, asked only after a change, on the right model, with the changed fact described and the nearby facts numbered, the
named facts removed, and every failure reported as "saved, but ... NOT checked" with the first pass left stored. Same way to run:

```
docker cp filter/user_memory_filter.py open-webui:/tmp/ && docker cp tests/test_dependent_facts.py open-webui:/tmp/
docker exec -e PYTHONPATH=/app/backend open-webui python /tmp/test_dependent_facts.py /tmp/user_memory_filter.py   # ends with OK: dependent facts
```

## Watch it work

```bash
docker logs -f open-webui 2>&1 | grep "User Memory"
```
