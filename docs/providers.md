# Provider Adapters

All adapters live in `mycode/src/mycode/providers/`. Each implements `ProviderAdapter` from `base.py`.

## Interface

```python
class ProviderAdapter(ABC):
    provider_id: str
    label: str
    env_api_key_names: tuple[str, ...]
    default_models: tuple[str, ...]
    auto_discoverable: bool  # can be found from env alone
    supports_reasoning_effort: bool

    def stream_turn(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]: ...
    def prepare_messages(request: ProviderRequest) -> list[ConversationMessage]: ...
    def project_tool_call_id(tool_call_id: str, used_tool_call_ids: set[str]) -> str: ...
```

`prepare_messages()` converts canonical session history to provider-safe wire format. The base implementation in `base.py` handles:

- Stripping error/cancelled assistant turns
- Dropping thinking and native replay state from another model's assistant turns
- Projecting tool call IDs (some providers restrict charset/length)
- Replacing replay images with a short text notice when `request.supports_image_input` is false
- Replacing replay PDFs with a short text notice when `request.supports_pdf_input` is false
- Flushing interrupted tool calls with synthetic error results

`stream_turn()` yields `ProviderStreamEvent` values, a union of dataclasses in `providers/base.py`:

- `StreamStarted()` — emitted once, on the first event or chunk exposed by the upstream SDK; stops the Agent's `stream_start_timeout` timer and never reaches SDK consumers. A `MessageDone` without a prior marker also counts as stream start.
- `ThinkingDelta(text)` — reasoning text; an empty one reports that reasoning has started when its text comes later, if at all
- `TextDelta(text)` — response text
- `ToolCallStarted()` — the model started writing a tool call, which arrives whole in `MessageDone`. It ends the thinking time, which would otherwise include writing the arguments. Gemini streams only finished calls, so its adapter never yields it
- `MessageDone(message)` — final `ConversationMessage` with all blocks and metadata

`ProviderRequest` carries: provider, model, session_id, messages, system, tools, max_tokens, api_key, api_base, reasoning_effort, legacy_max_tokens, supports_image_input, supports_pdf_input, request_timeout.

Model-specific reasoning efforts are listed in the model catalog (see `docs/sdk.md`). Adapters map explicit values to provider request fields; the provider validates support.

## Timeouts, Retries, and Errors

Retries are owned by the Agent runtime, so provider SDK retries are disabled: openai and anthropic clients are constructed with `max_retries=0`, gemini with an explicit `HttpRetryOptions(attempts=1)` (google-genai defaults to no retries, but flips to multiple attempts once `retry_options` is set at all).

`ProviderRequest.request_timeout` is the per-attempt transport timeout. openai and anthropic clients receive `httpx2.Timeout(request_timeout, connect=5)`, keeping the SDKs' 5s connect default. google-genai only takes a scalar per-request timeout (`HttpOptions.timeout`, milliseconds) that overrides any client-level `httpx2.Timeout`, so gemini has no separate connect phase; its pre-stream waits are bounded by the Agent's `stream_start_timeout` instead.

Adapters raise `ProviderError` for upstream failures. The shared normalizer handles transport errors and HTTP statuses; adapters classify transient errors carried inside successful streams. The Agent only reads `ProviderError.retryable`.

## Usage Normalization

Every adapter maps wire usage to canonical `meta.usage`. Field semantics and mappings are documented in docs/sessions.md. Missing fields remain unknown unless the protocol defines absence as zero.

Provider quirks:

- Gemini proto3 omits zero-valued counts, so absent optional counts become 0 after a usage payload arrives.
- DeepSeek: `prompt_tokens_details.cached_tokens` wins; top-level `prompt_cache_hit_tokens` is the fallback.
- xAI: `usage.cost_in_usd_ticks / 10_000_000_000` is persisted as `meta.cost = {"total": ...}`; responses without the field fall back to the SDK's estimate.
- OpenRouter: `usage.cost` is persisted as `meta.cost = {"total": ...}`. Other Chat Completions providers' `cost` extensions are ignored.
- Anthropic-compatible providers need all input and cache counters to compute effective input.

## Output Token Cap

`ProviderRequest.max_tokens` (fed from the catalog's `max_output_tokens`, sourced from models.dev `limit.output`) means **the total generated tokens for one response, reasoning included**. Hitting the cap surfaces as the provider's length finish reason, which normalizes to canonical `stop_reason="length"`.

The agent sends the model's maximum output, lowered to the room the context leaves in the window: `context_window - reported - 2 × estimated - 4096`, but not below 4096. The context is the one `should_compact()` measures (`docs/sessions.md`), taken from the messages the request sends: `reported` is the `usage.total_tokens` of the last valid response, and `estimated` covers the messages after it at four characters per token. When no response has reported usage for it, `reported` is 0 and the agent estimates the whole request (messages, system prompt and tool definitions). The estimate counts twice because four characters per token runs low on code, numbers and CJK text, while the reported part is the provider's own count. Some providers reject a request whose input plus output limit exceeds the window, and a model's maximum output can be most of its window.

Endpoints disagree on which wire field carries this cap, so each adapter sends the one whose documented meaning is the total-output cap on its endpoint:

| adapter       | wire field              | why                                                                                            |
| ------------- | ----------------------- | ---------------------------------------------------------------------------------------------- |
| `openai_chat` | `max_completion_tokens` | OpenAI's current parameter; `max_tokens` is deprecated and rejected by OpenAI reasoning models |
| `deepseek`    | `max_tokens`            | caps reasoning and answer; `max_completion_tokens` is silently ignored                         |
| `zai`         | `max_tokens`            | only documented field; thinking tokens count inside its budget                                 |
| `openrouter`  | `max_completion_tokens` | OpenRouter's recommended field; `max_tokens` is deprecated there                               |
| `xai`         | `max_output_tokens`     | the Responses cap covers reasoning and answer tokens together                                  |

DeepSeek and Z.AI pin the legacy name via `max_tokens_field`. Generic `openai_chat` endpoints send `max_completion_tokens` by default; endpoints that only implement `max_tokens` (Ollama, older llama.cpp, Together, NVIDIA) silently drop it, so set `providers.<name>.legacy_max_tokens` on such providers (see `docs/config.md`).

## Adapters

### `anthropic` — `anthropic_like.py`

- SDK: `anthropic` (official)
- API: Anthropic Messages API
- Base URL: `https://api.anthropic.com`
- API key env: `ANTHROPIC_API_KEY`
- Default models: `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5`
- `supports_reasoning_effort`: true
- Always sends `thinking: {type: "adaptive", display: "summarized"}`
- Yields an empty `ThinkingDelta` at the start of each thinking block, since Claude 5.6 and later send a block's summary only once its reasoning ends, and may send none
- Claude 5.1 and later tie each thinking block to everything before it. After compaction or a changed tool set or system prompt, a request can fail that check with a 400, so requests ask the API to drop those blocks instead (`block_binding.prefix_mismatch_behavior: "drop_block"`, beta `thinking-binding-controls-2026-08-01`)
- Sends explicit values unchanged through `output_config.effort`
- Replays native `thinking` and `redacted_thinking` from any Claude model unchanged; the API drops the blocks the requested model cannot read. Thinking blocks without a native payload are dropped
- Sends top-level ephemeral `cache_control` for automatic conversation caching and an explicit `cache_control` breakpoint on the system prompt block
- Tool call IDs projected to ASCII-safe format (letters, numbers, underscores, dashes, max 64 chars) with SHA1 collision suffix
- Images serialize as Anthropic `image` blocks with base64 `source`
- PDFs serialize as Anthropic `document` blocks with base64 `source`

### `moonshotai` — `anthropic_like.py`

- SDK: `anthropic` against Moonshot's Anthropic-compatible endpoint
- Base URL: `https://api.moonshot.ai/anthropic`
- API key env: `MOONSHOT_API_KEY`
- Default models: `kimi-k3.1-pro`, `kimi-k3.2-flash`
- `supports_reasoning_effort`: true; explicit values pass unchanged through `output_config.effort`
- Does not send a `thinking` field: K3 models always reason, and the endpoint has no setting to turn reasoning on or off
- Replays native thinking blocks unchanged across tool loops
- Relies on Moonshot's automatic prefix caching without sending `cache_control`, and sends `session_id` as `metadata.user_id` for cache routing
- Shares Anthropic-like tool call ID projection
- Same image format as `anthropic`
- Same PDF format as `anthropic`

### `minimax` — `anthropic_like.py`

- SDK: `anthropic` against MiniMax's Anthropic-compatible endpoint
- Base URL: `https://api.minimax.io/anthropic`
- API key env: `MINIMAX_API_KEY`
- Default models: `MiniMax-M4`, `MiniMax-M3.1-Flash`
- `supports_reasoning_effort`: true; explicit values pass unchanged through `output_config.effort`
- Does not send a `thinking` field: current MiniMax models always reason
- Replays native thinking blocks unchanged across tool loops
- Relies on MiniMax's automatic prefix caching without sending `cache_control`
- Shares Anthropic-like tool call ID projection
- Same image format as `anthropic`
- Same PDF format as `anthropic`

### `google` — `gemini.py`

- SDK: `google-genai>=3.0.0` (official)
- API: Gemini Developer API
- Base URL: `https://generativelanguage.googleapis.com`
- API version: `v1beta`, which keeps the `*-latest` model aliases that `v1` lacks; an `api_base` already ending in `/v1` or `/v1beta` is used as is
- API key env: `GEMINI_API_KEY`, `GOOGLE_API_KEY`
- Default models: `gemini-4-hydrogen`, `gemini-4-argon`, `gemini-4-carbon`
- `supports_reasoning_effort`: true; explicit values are converted to Gemini's `ThinkingLevel` enum
- Replays original parts with their function-call ids and thought signatures
- Cross-provider tool-loop fallback: adds documented dummy thought signature to avoid 400 errors
- Empty-text streaming parts that carry thought signatures must still be persisted
- Gemini validates function_call id/name match between function_call and function_response pairs
- `thinking_config.include_thoughts` always true; explicit effort controls `thinking_level`
- Images serialize as `inline_data`
- PDFs serialize as `inline_data`

### `google_vertex` — `gemini.py`

- SDK: `google-genai>=3.0.0` (official)
- API: Google Agent Platform (formerly Vertex AI), selected with `enterprise=True`
- Base URL: built by the SDK from the auth mode and location; an explicit `api_base` overrides it
- API key env: `GOOGLE_CLOUD_API_KEY`
- ADC env: `GOOGLE_CLOUD_PROJECT` (required) and `GOOGLE_CLOUD_LOCATION` (optional; the SDK defaults ADC requests to `global`)
- Auth values are resolved independently and passed explicitly: key alone selects express mode; project/location alone uses Application Default Credentials; key + project/location uses the project-bound combined mode and skips ADC
- Combined key + project without location builds an invalid `locations/None` resource path (still true in google-genai 3.0.0); set `GOOGLE_CLOUD_LOCATION` whenever combining them
- Never uses the SDK's implicit key discovery, so `GEMINI_API_KEY`/`GOOGLE_API_KEY` cannot leak from the `google` provider
- ADC is opt-in via a configured entry such as `{"type": "google_vertex"}`; `GOOGLE_CLOUD_PROJECT` alone does not auto-discover the provider (see `docs/config.md`)
- Default models, model metadata, reasoning effort, message projection, streaming, thought signatures, and image/PDF input are all inherited from `google`

### `openai` — `openai_responses.py`

- SDK: `openai` (official)
- API: OpenAI Responses API
- Base URL: `https://api.openai.com/v1`
- API key env: `OPENAI_API_KEY`
- Default models: `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`
- `supports_reasoning_effort`: true (sent through `reasoning.effort`)
- Runs stateless: `store=false`, `include=["reasoning.encrypted_content"]`
- Sends the system prompt as the first `input` item, a `developer` message, not as top-level `instructions`: GPT-6.2+ appends `instructions` after `input` and bills them at the uncached rate
- Requests `reasoning.summary=auto` unless effort is `none`; streams `response.reasoning_summary_text.delta` as canonical thinking and does not surface raw `response.reasoning_text.delta`
- Yields an empty `ThinkingDelta` when a reasoning item is added, since its summary comes later and many items have none
- Final reasoning items use `summary` text for the canonical thinking block and retain full native output items for replay
- OpenAI recommends reserving at least ~25k `max_output_tokens` for reasoning + output when first tuning reasoning models to avoid incomplete responses during reasoning
- Replays complete native output items for the same model with the fields the endpoint returned (assistant messages keep `phase`); a `function_call` item marked `invalid_input` replays with `arguments: "{}"`
- Tool results replay as `function_call_output`
- Passes `prompt_cache_key` using current session id
- Tool schemas use `strict: true` with nullable optional parameters. A schema with dynamic object keys (`additionalProperties`, `patternProperties`), which strict mode cannot express, is sent as written with `strict: false`
- Images serialize as `input_image`
- PDFs serialize as `input_file`

### `openai_chat` — `openai_chat.py`

- SDK: `openai` (official)
- API: OpenAI Chat Completions
- `supports_reasoning_effort`: false by default; set it `true` in config (see `docs/config.md`) for endpoints that accept the standard top-level `reasoning_effort`
- Forwards any explicit effort through the standard top-level `reasoning_effort`; `None` leaves it unset
- `auto_discoverable`: false (base class only, not used directly)
- Intended for third-party OpenAI-compatible providers when Responses API is unavailable
- Reads reasoning from the non-standard `reasoning_content`, `reasoning`, `reasoning_text`, and `reasoning_details` fields, and replays same-model reasoning in the field it arrived in
- Sends `stream_options: {include_usage: true}`
- Images serialize as `image_url` parts with data URLs
- PDFs serialize as `file` parts with base64 data URLs

### `deepseek` — `openai_chat.py`

- SDK: `openai` against DeepSeek's OpenAI-compatible endpoint
- Base URL: `https://api.deepseek.com`
- API key env: `DEEPSEEK_API_KEY`
- Default models: `deepseek-flash`, `deepseek-v4-pro`
- `supports_reasoning_effort`: true; `none` sends `thinking: {type: "disabled"}`, while other explicit values pass through unchanged with thinking enabled
- `auto_discoverable`: true
- Every replayed assistant message carries `reasoning_content`, `""` when it has none: in thinking mode a request with tools fails with 400 without it

### `zai` — `openai_chat.py`

- SDK: `openai` against Z.AI's OpenAI-compatible endpoint
- Base URL: `https://api.z.ai/api/paas/v4/`
- API key env: `ZAI_API_KEY`
- Default models: `glm-5.4`, `glm-5.3-flash`
- `supports_reasoning_effort`: true; thinking enabled by default via `thinking: {type: "enabled", clear_thinking: false}`; explicit values pass through unchanged
- `auto_discoverable`: true
- `clear_thinking: false` preserves same-model reasoning across tool loops; historical `reasoning_content` is replayed unmodified

### `openrouter` — `openai_chat.py`

- SDK: `openai` against OpenRouter's OpenAI-compatible endpoint
- Base URL: `https://openrouter.ai/api/v1`
- API key env: `OPENROUTER_API_KEY`
- Default models: `openrouter/auto`
- `supports_reasoning_effort`: true (forwarded through `extra_body.reasoning.effort`)
- `auto_discoverable`: true
- Replays same-model `reasoning_details` unchanged
- Sends the session id as top-level `session_id`, so the session sticks to one upstream and its cache
- For `anthropic/` models sends top-level `cache_control: {type: "ephemeral"}`: Claude caches only when asked
- Same image format as `openai_chat`
- Same PDF format as `openai_chat`

### `xai` — `openai_responses.py`

- SDK: `openai` against xAI's Responses endpoint
- Base URL: `https://api.x.ai/v1`
- API key env: `XAI_API_KEY`
- Default models: `grok-4.7`
- `supports_reasoning_effort`: true (sent through `reasoning.effort`)
- `auto_discoverable`: true
- Same stateless replay, leading `developer` system message, `prompt_cache_key`, and image/PDF formats as `openai`
- Streams `response.reasoning_text.delta` as thinking in addition to the summary deltas; final reasoning items use `summary` text, falling back to `content` when the summary carries no text
- Tool schemas are sent exactly as defined, without `strict: true` or the strict-mode rewriting; xAI validates arguments against the supplied schema, so optional parameters keep their defaults

## Stop Reason Normalization

Adapters persist only these canonical values: `stop`, `tool_use`, `length`, `error`, and `unknown` (the Agent adds `cancelled` for user cancellation).

| adapter          | provider values                                                                                                                                        |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Anthropic-like   | `end_turn`, `stop_sequence` -> `stop`; `tool_use` -> `tool_use`; `max_tokens`, `model_context_window_exceeded` -> `length`; `refusal` -> `error`       |
| OpenAI Chat      | `stop` -> `stop`; `tool_calls`, `function_call` -> `tool_use`; `length`, `model_context_window_exceeded` -> `length`; `content_filter` -> `error`      |
| Gemini           | `STOP` -> `stop`; `MAX_TOKENS` -> `length`; documented safety, policy, recitation, and malformed tool-call reasons -> `error`                          |
| OpenAI Responses | `completed` -> `stop` or `tool_use` from output items; `incomplete.max_output_tokens` -> `length`; `incomplete.content_filter` and `failed` -> `error` |

An adapter returns `unknown` for a provider value outside its documented mapping. Raw provider values are not stored in assistant metadata.

For an `error` response, an adapter may set `meta.error` to the provider's own reason, as Anthropic-like adapters do for a refusal. Otherwise the Agent stores a generic message.

## Message Replay

Before serialization, replay history is normalized:

1. Skip assistant messages with `stop_reason` in `{error, cancelled}`
2. Project tool call IDs to provider-safe format (only Anthropic-like adapters override this)
3. Replace unsupported replay images and PDFs with short text notices
4. Insert synthetic error tool results when pending tool calls would otherwise make replay invalid
5. Drop thinking and native replay state from assistant messages of another provider or model, unless the adapter's `accepts_native_state()` allows it

Native replay state (signatures, encrypted reasoning, provider extras) is valid only for the model that produced it, OpenRouter included. The exception is Claude models on the `anthropic` adapter, which can read some of each other's thinking (`accepts_native_state()`). Any other model's thinking is dropped rather than replayed as text, which the new model would read as part of its own reply. Its text and tool calls stay; adapters add what their endpoint requires (Gemini's dummy thought signature, DeepSeek's empty `reasoning_content`).

Upstream behavior references:

- Anthropic [preserved thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking): another provider's turn goes back as `text` and `tool_use`; between Claude models the whole history goes back unchanged, thinking included. [Prefix checks](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks): what a thinking block is tied to and `prefix_mismatch_behavior`. [Prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching): top-level `cache_control` moves the conversation breakpoint automatically and combines with an explicit `system` breakpoint.
- Moonshot [Messages API](https://platform.kimi.ai/docs/api/messages.md): `cache_control` applies only at the top level (markers inside `messages` are ignored) and only selects the TTL, since prefixes are cached without it; `metadata.user_id` improves session cache hit rates.
- MiniMax [prompt caching](https://platform.minimax.io/docs/api-reference/text-prompt-caching.md): prefix caching is automatic without `cache_control`.
- DeepSeek [thinking mode](https://api-docs.deepseek.com/guides/thinking_mode): a request with tools must pass back `reasoning_content` for every earlier turn.
- Gemini [thought signatures](https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures): replay signatures in their original parts; use the documented dummy signature for transferred tool traces.
- OpenAI [reasoning](https://developers.openai.com/api/docs/guides/reasoning#preserve-reasoning-without-stored-responses): stateless Responses requests replay the complete native output items. [Prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching): reusable instructions go in the first `developer` message of `input`.
- OpenAI Chat/SDK: additive response fields are allowed by the [API compatibility policy](https://developers.openai.com/api/reference/overview#backwards-compatibility), and the official Python SDK exposes undocumented response properties through [`model_extra`](https://github.com/openai/openai-python#undocumented-request-params).
- xAI: [stateless Responses and encrypted reasoning](https://docs.x.ai/developers/model-capabilities/text/generate-text), [cache routing](https://docs.x.ai/developers/advanced-api-usage/prompt-caching/maximizing-cache-hits), [tool schemas](https://docs.x.ai/developers/model-capabilities/text/structured-outputs), and [request cost tracking](https://docs.x.ai/developers/cost-tracking).
- OpenRouter: [prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching) recommends top-level `cache_control` for multi-turn Claude conversations and takes `session_id` as the sticky routing key.
- OpenRouter: [reasoning tokens](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens#preserving-reasoning) can be returned and replayed as `reasoning`, `reasoning_content`, or structured `reasoning_details`; streamed `reasoning_details` chunks must be concatenated in order and replayed unmodified.
- Z.AI: [preserved/interleaved thinking](https://docs.z.ai/guides/capabilities/thinking-mode#preserved-thinking) requires returning historical `reasoning_content` unmodified when `clear_thinking: false` is used.
