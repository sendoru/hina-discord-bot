# Local function tools

The Discord `count_chat_history` function provides separately budgeted
date-range counts and grouped statistics. See
[history aggregation](chat-history-tool.md#p2-exact-bounded-aggregation).

The optional Discord `get_message_media` handler returns JSON metadata plus
request-local native media blocks. The registry keeps media separate from
serialized output and only executes the function on supported Gemini
Interactions continuations. The adapter sends typed image/audio blocks in
`function_result.result`; a fresh tool-free recovery presents the same media as
historical reference input. No media data is placed in usage telemetry.
See [historical attachments](chat-history-tool.md#p2-on-demand-historical-attachments).

The media-aware `read_url` handler uses the same metadata/media separation, with
its own public-web budgets and explicit media capability checks. Gemini 3+
Interactions carries native image/video result blocks; image-capable stateless
provider continuations carry the tool's JSON result first, then separately
labeled untrusted image reference input. Unsupported models receive text and
media metadata only. Discord attachments remain bound to their original user
message, and the existing separately authorized history-media tool retains its
Interactions-only policy. See [X/Twitter posts](runtime-web-search.md#xtwitter-posts).

The runtime separates two kinds of model tools:

- Provider-managed tools, such as web search. The provider executes these.
- Local function tools. The model chooses a function, but the bot process executes an explicitly
  registered handler and sends a structured result back to the model.

## Provider-neutral shape

Local tools use a common function schema:

```json
{
  "type": "function",
  "name": "example",
  "description": "What the function does.",
  "parameters": {
    "type": "object",
    "properties": {}
  }
}
```

This is the canonical execution contract. The adapters translate it for the wire
without mutating that contract or the original function-call replay.

For strict OpenAI-compatible requests, a wire-only projection marks every
property required and encodes optional parameters as nullable (including enum nulls).
The adapter identifies the tools it actually projected; just those calls decode
optional nulls as omitted parameters before validation. Required nulls and unknown
fields are still rejected, and original function-call arguments are preserved
for provider continuations. Non-strict calls do not get this normalization.

## Registry and execution boundary

`LocalToolRegistry` is an explicit allowlist. A function cannot execute merely because the model
invented its name.

Before invoking a handler, the registry validates the JSON object against its
registered schema: declared types (without coercion), required fields, enum values,
closed objects, nested array elements, length/item bounds, numeric bounds and string
patterns. The local validator deliberately supports this project's bounded JSON Schema
subset; unsupported schema keywords fail at declaration time rather than being ignored.
Invalid calls return a model-safe field/constraint hint without exposing input values
or unknown field names. History lookup schema failures consume the same separate
correction budget as mode-specific errors; lore search retains its existing attempt
budget. Piston and delegated computation preserve their respective
`invalid_code_arguments` and `invalid_computation_arguments` errors with schema hints;
rejection before execution does not consume the backend call budget. Format/semantic checks (timestamps, mode compatibility, permissions, budgets)
remain in handlers.

Handlers receive a JSON object and must return JSON-serializable data. They may be synchronous or
asynchronous. Expected failures may raise `LocalToolError` with a safe error code. Unexpected
exceptions are converted to `internal_tool_error`; exception messages are never sent to the model.

The executor:

1. sends the model request,
2. extracts structured function-call items from the provider response,
3. executes registered handlers,
4. appends function-call outputs,
5. lets the model continue with `tool_choice=auto` while local-tool rounds remain,
6. after the last permitted local-tool round, makes one **tool-free final answer request**
   with the collected tool results and original conversation state.

The loop is bounded to four local-tool execution rounds by default. When the shared
local web budget runs out, both web functions are disabled in the registry and omitted
from subsequent requests along with their usage instructions. Other enabled tools
remain available until the round limit. Piston execution and Gemini delegated
computation have a separate per-answer budget (`CODE_EXECUTION_MAX_CALLS`, default
2, range 1–16); only that tool and its policies are removed when exhausted.
Identical calls within the same answer can reuse cached results/errors even when
the budget is exhausted, without another execution. Exhaustion of an unrelated
tool does not remove the web or code tool policies. See [runtime budgets](runtime-web-search.md#runtime-budgets).

At the round limit, or when budget exhaustion leaves no tools available, the
final continuation omits all tool schemas and tool-specific instructions. Gemini
Interactions explicitly sends `generation_config.tool_choice=none`; generateContent
sends function calling mode `NONE`. Other providers omit the tool-choice option.
The finalization policy in
`src/hina_bot/prompts/integration/local_tool_finalization.md` directs the model to
answer from the conversation and the evidence already gathered. If Gemini still
returns a structured function call, it is never executed. One fresh
tool-disabled request uses the original conversation and collected results as untrusted
reference data, without the previous interaction ID or native tool-call history.
A further call raises `ToolRoundLimitError`; other providers retain the hard stop.

Plain text resembling tool-call protocol is never executed. Before Discord delivery,
the answer is checked for raw protocol such as `<tool_call>` and `<arg_key>`, both
before and after optional output repair. Code and quoted examples are preserved.
A leak triggers one tool-free regeneration using the same conversation, accumulated
local tool results, and continuation state (Gemini instead uses the fresh request
with reference data). The rejected answer is omitted from the retry input. Gemini
shares the one recovery attempt between a structured tool call and a raw protocol
leak. A second leak or a structured function call during regeneration follows the
existing Discord generation failure path.

## Provider adapters

- OpenAI: known structured-output model families use explicit `strict: true` for
  compatible closed function schemas; other schemas/models explicitly opt out of
  implicit strict normalization.
- Gemini: function declarations, calls, and results are translated to/from Interactions API steps.
  Gemini 3/4 function-only auto requests use `generation_config.tool_choice=validated`.
  Mixed provider-managed tools, forced selection, unknown models and tool-free
  finalization retain their previous selection modes.
- OpenRouter: strict function declarations are enabled only when every catalog endpoint
  eligible under the existing provider `only` restriction affirmatively advertises
  `strict_tool_schemas`. Unknown or mixed capability stays non-strict; provider
  selection/fallback preferences are not narrowed. Web search uses the OpenRouter
  server tool while local function declarations remain model
  tools, so both may coexist in an auto-selection request.

## Current rollout

`execute_code`는 [Piston 코드 실행](model-providers.md#piston-코드-실행)이 선택된 답변에서만
등록되는 공통 도구입니다. 별도 HTTP 샌드박스로 최소 소스/입력만 전송하며,
기존 OpenAI/Gemini native 및 Gemini delegated 실행과 동시에 노출하지 않습니다.

모든 Discord 답변 요청에 `get_current_channel_members` 로컬 function tool 스키마를
등록합니다. 실제 호출은 모델이 판단하며, 현재 guild 텍스트 채널·공개/비공개 스레드에서만
멤버를 조회합니다. 다른 공간에서는 안전한 오류를 반환합니다. 모델이 현재 채널의
사람을 이름·별명으로 식별하거나 정확한 mention ID가 필요하다고 판단한 경우에만
이 도구를 호출합니다. 멤버 명단은 초기 answer request에 포함되지 않으며, 실제 tool call 이후의
function output으로만 provider에 전달됩니다.

도구 자체의 Discord 접근·privacy 범위는 [채널 멤버 도구](channel-member-tool.md)를 참고하세요.

모든 Discord 답변 요청의 registry에는 `get_chat_history`와 `find_past_interactions`를
사전 내용/채널 유형 판정 없이 등록합니다. 전자는 일반 채널 원문·인덱스·저장된 DM 개인 대화
검색, 후자는 현재 화자와 히나의 Discord 원문 검증된 상호작용 조회입니다. 두 도구는 실제
조회 및 잘못된 인자 재시도 예산을 공유하고 소진되면 후속 스키마에서 함께 제외됩니다. 모델이 실제로 호출했을 때 현재 채널·공개/비공개 스레드 또는 1:1 DM의 접근 가능 범위를
검증하며, DM 전용 mode=owner는 로컬에 보존된 본인의 완료 대화만 별도 검색합니다.
지원하지 않는 채널에서는 안전한 도구 오류를 반환합니다. 자동 문맥과 reset 이전 명시 조회의 구분, 조회 예산·권한·출처 처리는
[과거 대화 조회 도구](chat-history-tool.md)를 참고하세요.

서버 조회가 가능한 요청에서는 `recall_memory`로 P4 서버 공유 기억을 조회합니다. 개인 기억 읽기 모드와 독립적으로 동작하며, 호출할 때 원 채널의 열람권을 확인합니다. 개인 기억은 답변을 만들기 전에 선택합니다. [구조화 기억](structured-memory.md#personal-memory-read-modes)
