# Eval results

Model: **claude-haiku-4-5-20251001**

Cases run: **10** (skipped/incomplete: 0)

| Metric | Value |
|---|---|
| File-match rate | 90% |
| Root-cause match rate | 40% |
| Avg tool calls / case | 7.9 |
| Total tokens (in / out) | 373,323 / 19,214 |
| Est. total cost | $0.4693 |

## Confidence calibration

Does the agent's self-reported confidence actually predict correctness?

| Confidence | n | File-match rate | Root-cause match rate |
|---|---|---|---|
| high | 8 | 100% | 50% |
| medium | 2 | 50% | 0% |

## Per-case results

| Case | File match | Root cause | Tool calls | Budget hit | Confidence | Tokens (in/out) | Cost | Time (s) |
|---|---|---|---|---|---|---|---|---|
| case-01 | ✅ | ❌ | 8 |  | high | 66327/2323 | $0.0779 | 27.9 |
| case-02 | ✅ | ❌ | 7 |  | high | 26557/1447 | $0.0338 | 23.3 |
| case-03 | ✅ | ✅ | 8 |  | high | 30678/1505 | $0.0382 | 20.1 |
| case-04 | ✅ | ❌ | 8 | ⚠️ | high | 20232/1474 | $0.0276 | 25.8 |
| case-05 | ✅ | ❌ | 8 | ⚠️ | high | 41901/1805 | $0.0509 | 26.2 |
| case-06 | ✅ | ❌ | 8 |  | medium | 39247/3519 | $0.0568 | 36.3 |
| case-07 | ✅ | ✅ | 8 | ⚠️ | high | 31544/1762 | $0.0404 | 18.6 |
| case-08 | ❌ | ❌ | 8 | ⚠️ | medium | 36358/1495 | $0.0438 | 21.8 |
| case-09 | ✅ | ✅ | 8 | ⚠️ | high | 33991/1282 | $0.0404 | 17.2 |
| case-10 | ✅ | ✅ | 8 |  | high | 46488/2602 | $0.0595 | 28.6 |

## Agent diagnoses

- **case-01**: The tokenize() function in parse.py incorrectly handles escaped backslashes followed by non-special characters. When encountering '\\8', it fails to properly recognize and preserve the escaped backslash as a literal character in the final key.
  - files: `httpie/cli/nested_json/parse.py`
  - judge (❌): The agent's diagnosis incorrectly attributes the root cause to a generic tokenization problem with escaped backslashes and non-special characters, whereas the ground truth specifically identifies the issue as faulty backslash-escape handling *within the nested JSON builder itself* when processing integer indexes in nested-JSON keys—a more specific mechanism than generic tokenization failure.
- **case-02**: The ErrorHandlerCallable type in src/flask/typing.py is defined with t.Any as the parameter type to work around variance issues, but this causes mypy to reject properly typed error handlers that specify concrete exception types like Exception or HTTPException.
  - files: `src/flask/typing.py`
  - judge (❌): The agent identifies the wrong causal mechanism. The ground truth states the type annotation was too *restrictive* (requiring Exception exactly), whereas the agent claims it uses t.Any (which would be overly permissive). These are opposite problems with opposite solutions.
- **case-03**: In RequestContext.push(), the session is opened (_get_session() at line 439) before URL matching is performed (match_request() at line 444). Since request.endpoint depends on url_rule being set by match_request(), the endpoint is always None during open_session() calls.
  - files: `src/flask/ctx.py`
  - judge (✅): The agent correctly identifies the causal mechanism: session_interface.open_session is called before match_request(), which means request.endpoint is None during open_session because url_rule hasn't been set yet by match_request(). This matches the ground truth's root cause.
- **case-04**: Timeout validation is not happening early enough in the urlopen method before a connection is acquired from the pool. When an invalid timeout string is passed with block=True, the connection gets acquired from the pool but then the invalid timeout causes an error during operation, which when returned to a full pool raises FullPoolError instead of the expected ValueError.
  - files: `src/urllib3/connectionpool.py`
  - judge (❌): The agent's diagnosis incorrectly states that "the connection gets acquired from the pool but then the invalid timeout causes an error during operation"; the ground truth shows validation happens *after* acquiring the connection, so the FullPoolError occurs *during* the acquire attempt itself (on a full, blocking pool), not during subsequent operation. The agent describes the symptom backward.
- **case-05**: Commit #3126 attempted to change the Fish completion separator from comma (,) to newline (\n), but Fish shell's command substitution flattens newlines, breaking the parsing. The current code at line 193 of _SOURCE_FISH template uses a comma separator which is incompatible with multi-line help text that contains newlines.
  - files: `src/click/shell_completion.py`
  - judge (❌): The agent identifies a separator/newline parsing issue as the root cause, but the ground truth indicates the actual problem was that the completion function itself failed after a template change—a different broken behavior than separator incompatibility with help text.
- **case-06**: The code at line 318 (or nearby) in src/click/utils.py previously used `out = out or ""` which would convert empty bytes to an empty string. When nl=True, this would cause the code to append a string newline to what should remain bytes, then attempt to write a string to a binary stream.
  - files: `src/click/utils.py`
  - judge (❌): The agent's diagnosis identifies a type mismatch symptom (string newline appended to bytes, then written to binary stream) but mischaracterizes the root mechanism. The ground truth indicates the bug was in empty-message *handling* that failed before writing, whereas the agent attributes it to a conditional expression (`out or ""`) converting empty bytes to string, which would be a different causal pathway. The agent's theory about the `or` operator is plausible but doesn't match the actual bug mechanism described in the ground truth.
- **case-07**: The `_parameter_source` dictionary in the Click context is not being properly initialized or populated before `ParamType.convert()` is called, causing `get_parameter_source()` to return `None` instead of the correct `ParameterSource` value during type conversion.
  - files: `src/click/core.py`
  - judge (✅): The agent correctly identifies that parameter sources are not available when needed during type conversion (the broken behavior), and pinpoints the root cause as improper initialization/population timing relative to when `ParamType.convert()` executes, which matches the ground truth's "recorded too late in parameter processing" mechanism.
- **case-08**: Python 3.8.12 introduced changes to http.client header handling that break the Proxy-Connection header management in urllib3/requests proxy authentication. The Proxy-Connection header (used for establishing CONNECT tunnels through proxies) is likely being stripped or not properly preserved, causing 407 authentication required responses.
  - files: `src/requests/adapters.py`
  - judge (❌): The agent's diagnosis focuses on http.client header handling and Proxy-Connection header stripping, whereas the ground truth identifies the root cause as incorrect parsing of credentials embedded in proxy URLs (userinfo component mishandling in the auth extraction logic). These are fundamentally different failure mechanisms—one involves header management, the other involves credential extraction—so this diagnosis does not match the known underlying cause.
- **case-09**: The pool timeout only applies to waiting for a connection from the queue (wait_for_connection), but when a ConnectionNotAvailable exception occurs due to another request stealing the connection, the code retries the entire operation with the same timeout without resetting the timeout timer. This causes the while loop at lines 224-246 in connection_pool.py to retry indefinitely without ever raising a PoolTimeout when the timeout value has already been consumed.
  - files: `httpcore/_async/connection_pool.py, httpcore/_sync/connection_pool.py`
  - judge (✅): The agent correctly identifies that the timeout timer is not reset on retry after ConnectionNotAvailable, allowing the effective wait to exceed the configured timeout — which is the core causal mechanism of the bug.
- **case-10**: The base `Undefined` class does not define a `__contains__` method. When the `in` operator is used on an undefined value, Python falls back to checking `__iter__` instead, which causes unexpected behavior with StrictUndefined where `__iter__` is set to raise an error but `__contains__` is missing.
  - files: `src/jinja2/runtime.py`
  - judge (✅): The agent correctly identifies that `Undefined` lacked `__contains__`, causing `in` operator to fall back to `__iter__` and raise a bare TypeError instead of UndefinedError, matching the ground truth's causal mechanism.
