# Eval results

Cases run: **10** (skipped/incomplete: 0)

| Metric | Value |
|---|---|
| File-match rate | 90% |
| Root-cause match rate | 70% |
| Avg tool calls / case | 7.4 |

## Per-case results

| Case | File match | Root cause | Tool calls | Confidence | Time (s) |
|---|---|---|---|---|---|
| case-01 | ❌ | ✅ | 8 | medium | 21.5 |
| case-02 | ✅ | ❌ | 8 | high | 23.8 |
| case-03 | ✅ | ✅ | 8 | high | 18.1 |
| case-04 | ✅ | ❌ | 8 | medium | 23.6 |
| case-05 | ✅ | ✅ | 8 | high | 24.0 |
| case-06 | ✅ | ✅ | 7 | medium | 25.9 |
| case-07 | ✅ | ✅ | 8 | high | 23.2 |
| case-08 | ✅ | ❌ | 8 | medium | 15.5 |
| case-09 | ✅ | ✅ | 5 | high | 16.8 |
| case-10 | ✅ | ✅ | 6 | high | 20.1 |

## Agent diagnoses

- **case-01**: The nested JSON key parser does not properly handle backslash escape sequences within bracket notation. When users specify double backslashes (\\) to represent a literal backslash, the parser strips them instead of converting them to a single backslash in the final JSON key.
  - files: `httpie/cli/argtypes.py, httpie/cli/dicts.py`
- **case-02**: The ErrorHandlerCallable type definition in src/flask/typing.py uses t.Any for the exception parameter, which creates a type variance issue. When a user provides a properly typed error handler with a specific exception type (e.g., Exception), mypy rejects it because Callable[[Exception], X] is not assignable to Callable[[t.Any], X] due to contravariance of function parameters.
  - files: `src/flask/typing.py, src/flask/sansio/scaffold.py`
- **case-03**: In RequestContext.push() method, the session is opened via _get_session() before URL routing/matching is performed via match_request(). Since request.endpoint is derived from url_rule which is only set during match_request(), the endpoint is always None when open_session() is called.
  - files: `src/flask/ctx.py`
- **case-04**: The error handler lookup in `_find_error_handler` iterates through an exception's MRO and returns the first matching handler found in the handler_map, but the lookup doesn't cache the resolved handler based on the specific exception class that was raised. This causes MRO resolution to be sensitive to the order in which exceptions are handled, leading to incorrect handler selection for exception subclasses.
  - files: `src/flask/sansio/app.py`
- **case-05**: Commit 19fd4d6 (#3126) changed the Fish completion format from using a comma separator to a newline separator. The Python side started returning {item.type}\n{value}\n{help_escaped}, but the Fish script template either used an unquoted \n (which breaks syntax) or quoted "\n" (which gets flattened by command substitution). Additionally, help text containing newlines in the data would break the parsing.
  - files: `src/click/shell_completion.py`
- **case-06**: In the development version 8.5.0.dev0, the echo function used a line like 'out = out or ""' which would convert empty bytes to an empty string, and then later code would incorrectly try to append b'\n' to a string or write a string to a binary stream. The current codebase appears to have been fixed to use a match statement that properly preserves the type of the input.
  - files: `src/click/utils.py`
- **case-07**: In version 8.4.0, the parameter source was not being set before process_value() (which includes type conversion) was called on the parameter. The source should be recorded immediately after consume_value() but before type conversion so that get_parameter_source() returns the correct value during ParamType.convert().
  - files: `src/click/core.py`
- **case-08**: Python 3.8.12 introduced a change in urllib.parse.urlparse that affects how authentication credentials in proxy URLs are parsed. The proxy_headers method in HTTPAdapter extracts auth via get_auth_from_url(), which relies on urlparse. If urlparse changed how it handles credentials in URLs, this would cause proxy authentication headers not to be properly generated, resulting in 407 responses from the proxy server.
  - files: `src/requests/adapters.py, src/requests/utils.py`
- **case-09**: The `copy()` method in LRUCache creates a new instance and copies the queue data, but fails to call `_postinit()` after modifying the queue. This leaves the method aliases (_popleft, _pop, _remove, _append) pointing to the original queue instead of the copied queue, causing an IndexError when trying to pop from an empty deque.
  - files: `src/jinja2/utils.py`
- **case-10**: The base Undefined class is missing a __contains__ method implementation. While StrictUndefined tries to override it with _fail_with_undefined_error, the absence of __contains__ in the base class causes Python to fall back to iterating the object, which leads to a TypeError when the 'in' operator is used.
  - files: `src/jinja2/runtime.py`
