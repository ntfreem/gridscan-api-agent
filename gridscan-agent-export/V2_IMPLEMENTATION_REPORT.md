# Gridscan Agent V2 — Implementation Report

Status: **ready for review, not deployed.** V1 remains in production unchanged.

## 1. Clean Git history

V2 was first built in Emergent and pushed as a branch built on the repository's pre-rewrite history, which still contained secrets removed on 2026-12-04. That branch was deleted. This branch brings over only `gridscan-agent-export/`, onto the security-cleaned `main`, with no Emergent history:

- `e6379aa` Bring in V2 multi-API agent (Gridscan + Cardano KB) as built in Emergent
- `a45ef2a` Fix V2 routing, tool loading and circuit breaker; restore the 5.x temperature test
- `ce27037` Report gridscan in apis_used when running with Gridscan only
- `4939908` Live tests: fix batch field and CIP number; replace the retired default model
- `435d320` Routing classifier: leave room for thinking; don't name a tool that doesn't exist

Before each push: the branch descends from `main` with no merge commits; no Emergent commit is reachable except the shared initial commit; all added lines were scanned for keys, tokens, connection strings, private addresses and the production credential values (none found; only test placeholders); no environment files, logs, bundles, test reports or vendored code are included. The KB OpenAPI spec's 39 response examples were removed because they held records captured from a live knowledge base; the 32 generated tool definitions are byte-identical without them.

## 2. Defects corrected

| # | Defect (as built) | Effect | Fix |
|---|---|---|---|
| 1 | KB pattern "what is the X" matched data questions | "What is the latest block?" went to both APIs and got 17 of 89 Gridscan tools | "what is the X" counts for the KB only when nothing points at live data |
| 2 | Combined mode promised more tools on request; nothing provided them | Operations outside the priority subset were unreachable | `load_more_tools` loads an API's full tool set (no API call, not reported) |
| 3 | Circuit breaker counted 4xx as API failure | Five mistyped hashes blocked every session for 30 s | Only no answer, 5xx and 429 count |
| 4 | Half-open let every request through | No real probe | One probe at a time |
| 5 | An API that failed to load still enabled multi-API mode | Questions routed to an API with no tools | Requires two APIs with tools |
| 6 | KB registered without a base URL | Every KB call failed | Not registered; warning logged |
| 7 | Turns using both APIs never recorded "both" | Follow-ups went to one API | Recorded |
| 8 | Claude 5.x temperature test turned into a skip | Regression check from #16 disabled | Restored |
| 9 | `apis_used` was `[""]` in Gridscan-only mode | Wrong metadata | Reports `gridscan` |
| 10 | Default model `claude-sonnet-4-5-20250929` retired 2026-11-30 | Every chat failed without `AGENT_MODEL` | Default `claude-sonnet-5-5` |
| 11 | Routing classifier `max_tokens=20` | Claude 5.x always thinks first, so the answer never fit: every ambiguous question fell back to "both" | 1024 (only tokens used are billed) |
| 12 | Combined-mode note named "pool delegators" as a loadable tool | Gridscan has no such endpoint; the model invented a tool name | No examples; unknown-tool error tells the model not to guess |
| 13 | Live tests: batch field `entry_ids`, CIP-1694 | Test errors (API field is `ids`; this KB holds a subset of CIPs) | Corrected |

Defects 9–13 were found by live verification.

**Knowledge Base unavailable (behaviour specified for production).** The agent's KB instructions now say: say plainly that the KB could not be reached; keep answering the Gridscan parts; general explanations only when labelled as not supported by retrieved documentation; never cite or imply documentation that was not retrieved; no definitive claims about specific technical details (values, formulas, CIP requirements) without a retrieved source; say which part of a combined answer is unavailable. This is a prompt change only (no new behaviour in code). Each code defect has a regression test in `tests/test_v2_fixes.py` that fails on the code as built.

## 3. Test results

- Offline: **194 passed**, 59 skipped (live tests without credentials). `pytest-asyncio` required (`asyncio_mode = "auto"`).
- Prepared live suites (`test_v2_live_kb_comprehensive.py`, `test_v2_live_integration.py`): **59 / 59 passed** against the live Gridscan API and Knowledge Base, with a `kb.read` key and a short-lived `kb.read`+`kb.internal` key. This covers all 32 approved KB operations, permission tests, and agent end-to-end chats.
- Gridscan-only mode (no `CARDANO_KB_*` settings): V1 code path, 89 tools, unprefixed tool names, identical to the current production behaviour.

## 4. Live integration verification

Run against an isolated development instance, API calls capped at 10/minute per API, read-only operations only. Answers were checked against data fetched directly from each API at the same time, not only HTTP status.

| Area | Result |
|---|---|
| Gridscan-only retrieval | Epoch, block counts, block details matched the API exactly. |
| KB-only retrieval | CIP-30 summary accurate to the source, cited with the document title and its URL, labelled as documentation. |
| Combined retrieval / context engineering | Live data and documentation in separate, labelled sections; the KB section cited the top retrieved source. |
| Semantic routing | Deterministic routes correct for data, concept, CIP and combined questions; after fix 11 the classifier routed ambiguous questions correctly (5/5 in a direct test). |
| Hierarchical tool selection | Combined questions start with the 17 + 15 priority tools. |
| Dynamic tool expansion | Model called `load_more_tools` (+72 Gridscan tools) and then a non-priority operation (pool governance votes). For a non-existent operation it reported that no tool provides it and did not guess. |
| Session follow-ups | Follow-up routed to the KB from session context; a later data question in the same session switched to Gridscan. |
| Source attribution | Every KB answer named its source document; none invented URLs; missing documents (e.g. a CIP not in the KB) were reported as missing. |
| Permission enforcement | Invalid key → 401. `kb.read`: technical notes return an empty list (not an error), which the agent explains. `kb.internal`: the 4 technical notes, titles exact. Neither key returns restricted customer records. |
| Circuit breaker | With the KB unreachable, the breaker opened after 5 consecutive failures and later KB calls failed fast. |
| Partial API failure | Gridscan answers continued; a combined question returned the live data and said the documentation part was unavailable. With the KB-unavailable instructions: 4 / 4 answers labelled background as not from retrieved documentation, cited nothing, declined to state an exact formula or parameter value from memory, and kept Gridscan figures exact. |

## 5. Client compatibility (BridgeBot)

1. With the KB enabled, `/api/health` `tools_loaded` is 121 (both APIs). A client that describes that number as "Gridscan endpoints" overstates them; the per-API counts are under `apis`.
2. A client that labels every answer as coming from the Gridscan API mislabels KB answers; `apis_used` in each chat response says which APIs were used.

A backward-compatible client change (prepared separately, not applied) uses existing response metadata only. It counts Gridscan endpoints from `apis.gridscan.tools` and mentions the Knowledge Base only when the agent reports one. It attributes sources from the APIs whose calls actually returned data (tool-name prefix, falling back to `apis_used` for answers from earlier lookups). When one API's calls all failed, it tells the bot that those parts are unavailable and that any background given for them is not evidence. A V1 agent, or V2 with no KB settings, gets exactly today's behaviour.

## 6. Remaining limitations

- The agent makes KB calls with `CARDANO_KB_API_KEY` only: technical notes appear only if that key has `kb.internal`.
- `/api/health` `apis.*.healthy` is set at start-up; it doesn't reflect an open circuit breaker (the breaker state itself is reported alongside).
- Gridscan's epoch `end_time` is the last block's time while an epoch is in progress; one answer called it the "scheduled end". Derived figures the model calculates itself (e.g. an implied saturation point) are labelled as its own but are not verified.
- The routing classifier adds one model call (about 0.5–2 s) for questions the deterministic patterns don't settle.
- Multi-API mode changes tool names (`gridscan_` / `cardano_kb_` prefixes) seen by clients in `tool_calls`.
- The test server still runs without authentication unless `AGENT_API_KEY` is set.
