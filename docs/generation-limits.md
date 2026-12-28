# Generation limits and incomplete answers

Provider adapters return `finish_reason`, `native_finish_reason`, `generation_id`
(when supplied by OpenRouter), `effective_max_tokens`, configured reasoning controls,
`completion_status`, `truncated`, and provider usage when supplied. These fields travel
through council response stages, SSE, and saved conversation results. No API credentials or
request payloads are included in this metadata.

`truncated: true` means the provider explicitly reported `length` or `max_tokens`.
A missing finish reason produces `truncated: null` and `completion_status: unknown`.
Token usage reaching the configured limit alone is a suspicion, not confirmation.
A token-limited answer with no visible content is `truncated_empty`; reasoning can
consume the entire output allowance. It remains distinguishable from transport
errors and ordinary empty responses. No automatic continuation or truncation retry
is performed. Existing 429 retry and chairman transport-error fallback behavior
is unchanged; truncation itself does not trigger them.

## Settings

Administrators can edit generation limits through the existing runtime settings
API (`PATCH /api/settings`), with the same permissions, export/import, reset, audit,
and persistence behavior as other global settings. Existing installations retain
8192 output tokens per call, including title generation. Ollama now receives that
explicit limit through `options.num_predict`.

```json
{
  "generation_limits": {
    "stage1": {"max_tokens": 8192},
    "stage2": {"max_tokens": 4096},
    "stage3": {"max_tokens": 16384},
    "title": {"max_tokens": 512},
    "continuation": {"max_tokens": 8192}
  },
  "model_generation_limits": {
    "anthropic/claude-fable-5.1": {
      "stage1": {"max_tokens": 16384, "reasoning_effort": "medium"}
    }
  }
}
```

This is an example, not an automatic limit increase. Larger output limits can
require more available provider credit for in-flight requests, even when the final
answer is short. Select values deliberately and monitor provider usage and balance.

- Allowed stage keys: `stage1`, `stage2`, `stage3`, `title`, `continuation`.
  Chairman fallback uses `stage3`; internal search optimization uses the default.
- `max_tokens`: integer 128–65536. The application ceiling does not assert that any
  particular model supports that many output tokens. Provider limits still apply.
- `reasoning_max_tokens`: optional integer 1024–65535, strictly below `max_tokens`.
  This conservative lower bound covers Anthropic's documented minimum.
- `reasoning_effort`: optional `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or
  `max`. Availability depends on the selected model and upstream provider.
- Set either reasoning control, never both. Omit/null both to preserve provider
  default reasoning behavior; the application sends no `reasoning` object then.
- Exact model ID plus stage overrides the entire global stage budget. Omitted
  model stages inherit global settings; omitted global stages use 8192 with no
  explicit reasoning control. Updating either map replaces that map, so send all
  entries to preserve. An empty `model_generation_limits` removes all overrides.

OpenRouter receives `max_tokens` and optional `reasoning.max_tokens` or
`reasoning.effort`. With explicit reasoning configured, provider routing requires
parameter support (`provider.require_parameters: true`). Because this checks all
supplied parameters, explicit reasoning also omits the optional stage temperature
and uses the provider sampling default. This keeps reasoning-only models that do
not support temperature eligible. With reasoning controls unset, the configured
stage temperature is sent as before. This cannot guarantee
that every upstream model honors an exact reasoning sub-budget: some models use
adaptive thinking and may ignore explicit reasoning token budgets. Provider
validation errors remain visible; the app never silently increases the output cap
or silently retries with different reasoning controls.

TrustedRouter receives the same `max_tokens`, `reasoning.max_tokens` and omitted
temperature. An effort is sent as `reasoning_effort`, and no `provider` object is sent.

The Ollama adapter supports output limits only. Explicit reasoning settings return
a configuration error before any inference request; clear them for Ollama models.
Ollama's `think` support varies by model and is not mapped to OpenRouter reasoning
settings. Both reasoning and visible text count toward the output allowance.

## Verification and references

Run `python -m pytest backend/tests/test_generation_controls.py` for provider
response fixtures, stage/model precedence, validation boundaries, explicit
reasoning payloads, empty truncated ranking preservation, and Ollama stage limits.
These tests make no paid model calls.

- [OpenRouter reasoning controls](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens)
- [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)
- [Ollama chat API](https://docs.ollama.com/api/chat)
- [Ollama thinking](https://docs.ollama.com/capabilities/thinking)


## Explicit continuation

The warning appears on each token-limited stage response. Historical responses
without finish metadata are labelled only as possibly truncated when usage reaches
the saved limit (or the legacy 8192 limit). No historical text is rewritten.

`POST /api/conversations/{id}/continue` accepts:

```json
{"message_index":1,"stage":"stage1","model":"anthropic/claude-fable-5.1","request_id":"00000000-0000-4000-8000-000000000001"}
```

The zero-based index identifies the stored assistant message; stage may be stage1/stage2/stage3.
The server verifies ownership, source model and truncation evidence, retains the
original bounded dialogue/document context and invokes only that model. It appends
a new user/assistant pair atomically, with the combined answer, new completion
metadata, usage and continuation provenance. Original answers, rankings and
synthesis remain unchanged; they are not automatically recalculated. Repeated
continuations follow the chain back to the original question and attachments.

Continuation has its own stage budget. Increasing Stage1 alone does not change
it. Empty reasoning-only output can be explicitly continued, but the next attempt
can also exhaust its budget; consider adjusting the continuation controls first.
The application never guarantees a model will finish within an arbitrary cap.
Existing timeouts remain independent of token limits.

A browser click is required for every attempt. Ambiguous network failures reuse
the same request ID; confirmed failed/aborted runs require another deliberate click
with a new ID. Successful replay does not incur another provider call. Errors do
not replace the original text. Higher limits and new continuations can increase
OpenRouter's required in-flight credit reservation.

## Explicit partial reruns

Two more routes rerun one part of a stored council result. Both follow the
continuation rules above: one browser click per attempt, the same `request_id`
handling, an appended user/assistant pair, and an untouched source message. A
failed rerun stores nothing. The new assistant message records what was rerun in
`metadata.retry_of` (`message_index`, `stage`, `model`) and its spend in
`metadata.provider_usage`.

`POST /api/conversations/{id}/retry-model` asks one failed Stage 1 model again:

```json
{"message_index":1,"model":"anthropic/claude-fable-5.1","request_id":"00000000-0000-4000-8000-000000000002"}
```

The model must be an error row of that message's Stage 1. It receives the prompt
of the original run (question, history, attachments, system prompt) with the
stored search evidence; no search is repeated and memory context is not re-read.
The new message holds a one-row `stage1`. The retried answer is not fed into a
new ranking round or synthesis. The retry is a single provider request: a 429
is reported as a failed rerun and is not resent with backoff.

`POST /api/conversations/{id}/regenerate` reruns Stage 3 only:

```json
{"message_index":1,"chairman":"anthropic/claude-fable-5.1","request_id":"00000000-0000-4000-8000-000000000003"}
```

It synthesizes from the stored Stage 1 answers and Stage 2 rankings of the
original council message, also when `message_index` points at an earlier
regeneration or continuation. `chairman` is optional (default: the conversation's
chairman) and must be one of the conversation's council models or its chairman.
If the chairman fails, the existing chairman fallbacks run. The new message holds
only `stage3`. The requested chairman is part of the idempotency digest: the same
`request_id` with another chairman is rejected with `idempotency_conflict`.

Both routes reject with 422 a rerun whose question with its stored document text
exceeds 500,000 characters, the bound `/continue` applies to its context.
