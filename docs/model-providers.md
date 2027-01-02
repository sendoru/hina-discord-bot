# 모델 provider 설정

봇의 일반 답변과 장기 기억 요약은 같은 `LLM_PROVIDER`와 모델 pool을 사용합니다.
Discord, SQLite 기억, lore 검색, 캐릭터 프롬프트 조립은 provider와 독립적으로 유지하고 실제 모델
호출과 provider별 웹 검색·이미지 입력 형식만 adapter에서 변환합니다.

## 기본 설정

`.env.local`에서 `LLM_PROVIDER`, `LLM_MODEL`과 선택한 provider의 키를 설정합니다.
장기 기억용 별도 provider/model 설정은 두지 않습니다. fixed 모드에서는 답변과 기억 모두
`LLM_MODEL`, adaptive 모드에서는 둘 다 `LLM_FAST_MODEL` / `LLM_SMART_MODEL` 후보군을 공유합니다.
기억 요약의 생성 예산만 `MEMORY_MAX_OUTPUT_TOKENS`로 별도 설정하며 기본값은 `4096`입니다.

### OpenAI

답변과 기억 요청은 fixed/fast/smart에 맞춰 `OPENAI_REASONING_EFFORT`,
`OPENAI_FAST_REASONING_EFFORT`, `OPENAI_SMART_REASONING_EFFORT`를 사용합니다.
값은 default, none, minimal, low, medium, high, xhigh, max입니다. default와 미확인/비추론 모델에는 필드를 생략하며, 알려진 추론 모델에서 미지원 effort는 오류로 처리합니다.
classifier와 repair에는 fast 설정을, knowledge ingest에는 fixed 설정을 사용합니다. 별도 classifier provider를 활성화하면
해당 provider에 분류 입력을 전송합니다. Decision은 메인 provider만 사용합니다.
검색 off에서는 주어진 URL을 직접 열지 않습니다. 검색 활성화 시 Responses web_search,
native 계산 시 code_interpreter를 사용합니다.

```dotenv
LLM_PROVIDER=openai
LLM_MODEL=gpt-4.1-mini
OPENAI_API_KEY=...
MEMORY_MAX_OUTPUT_TOKENS=4096
```

`LLM_MODEL`만 현재 모델 설정으로 사용합니다. 이전 설치의 `OPENAI_MODEL` 및 폐기된 기억/RAG 모드는
입력 마이그레이션에서만 변환됩니다. `hina-env-normalize --write`로 기존 `.env`를 백업하고 정리하세요.
`LLM_MODEL`이 비어 있지 않으면 기존 모델 alias보다 우선합니다. 환경변수로 직접 주입하는 배포는
배포 설정도 직접 갱신하세요. `MEMORY_SESSION_FOLLOWUP`은 제거되며 기존 DB 항목은 시작 시 정리됩니다.
예전에 사용하던 `MEMORY_PROVIDER`, `MEMORY_MODEL`은 더 이상 읽지 않습니다.

### Gemini 직접 API

기본 Gemini 직접 호출은 Standard 등급과 Interactions API를 사용합니다.
`GEMINI_FLEX_ENABLED=true` (기본 false, Runtime Config에서 변경 가능)를 설정하면
일반 답변·기억 추출/요약·knowledge ingest만 GenerateContent + Flex로 전송합니다.
classifier, output repair, Decision, Gemini 위임 계산 및 OpenRouter에는 적용하지 않습니다.
같은 답변의 도구 후속 요청도 동일한 API와 tier를 유지하며 GenerateContent는 전체 문맥과
원본 model parts/thought signatures를 재전송합니다. PDF, 현재 입력 미디어, 일반 local/native 도구는
그대로 지원하지만 Interactions 전용 과거 원본 미디어 조회 도구는 Flex에서 노출하지 않습니다.
원문 저장 범위는 기존 `GEMINI_STORE_SCOPES`를 따릅니다.
Flex는 지연 및 429/503 가능성이 높고 기존 타임아웃 정책을 따릅니다. 자동 Standard 재시도는
하지 않으며 Google이 보고한 요청/실제 tier(미보고 시 unknown)를 trace에 기록합니다.
지원하지 않는 모델에 대해 Google 자체 Standard 처리 가능성이 있으므로 실제 tier를 확인하세요.
[Flex 문서](https://ai.google.dev/gemini-api/docs/flex-inference).

## adaptive 모델 라우팅

`MODEL_ROUTING_MODE=adaptive`에서는 일반 답변과 장기 기억 요약이 fast/smart 모델 pool을 공유하지만,
두 작업의 난이도는 서로 다른 방식으로 계산합니다.

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash
MODEL_ROUTING_MODE=adaptive
MODEL_ROUTING_SMART_THRESHOLD=2.0
MEMORY_ROUTING_SMART_THRESHOLD=2.0
LLM_FAST_MODEL=gemini-3.5-flash-lite
LLM_SMART_MODEL=gemini-3.6-flash
FAST_MAX_OUTPUT_TOKENS=4096
SMART_MAX_OUTPUT_TOKENS=8192
MEMORY_MAX_OUTPUT_TOKENS=4096
GEMINI_FAST_THINKING_LEVEL=minimal
GEMINI_SMART_THINKING_LEVEL=medium
# Gemini 원문 저장: off, all 또는 선택한 호출 영역
GEMINI_STORE_SCOPES=off

# 선택 사항: off | shadow | active
ROUTING_CLASSIFIER_MODE=off
```

### 채팅 `chat-v6`

채팅 baseline은 의미가 비슷한 작은 규칙을 여러 개 더하지 않고 다음 **물리적 load**를 계산합니다.

- `request_load`: 현재 사용자 입력 길이. 기존 soft curve를 유지해 짧은 입력에는 작은 점수만 주고,
  약 4000자에서 최대 `2.0`에 도달합니다.
- `context_load`: 실제 외부 모델 요청에 허용되는 memory/history, 개인 recent, same-speaker thread,
  reply/reference chain, 명시적 target history 등 직접 문맥의 문자량입니다. 1000자까지는 0이고,
  이후 제곱근 곡선으로 증가해 4500자에서 `1.0`, 15000자에서 최대 `2.0`에 도달합니다.
- `ambient_context_load`: `context_kind=channel_ambient` 또는 `speaker_related`인 주변 채널 대화의 문자량입니다.
  같은 1000~15000자 제곱근 곡선을 쓰되 최대 `0.5`로 제한합니다. 따라서 기본 threshold `2.0`에서는
  unrelated ambient chatter만으로 smart tier를 선택할 수 없습니다.
- `evidence_load`: 실제 lore/reference 본문량을 500자까지 0으로 두고, 이후 제곱근 곡선으로
  증가시켜 2750자에서 `0.5`, 9500자에서 최대 `1.0`에 도달하게 합니다. 최종 검색 모드가
  `required`이면 별도로 `0.5`를 더합니다. route 이름 자체에는 점수를 주지 않습니다.
- `visual_load`: 실제 모델에 전달되는 시각 입력 개수를 4개까지 선형으로 계산해 최대 `1.0`으로
  제한합니다. attachment/sticker/emoji 또는 recent/reply provenance별 별도 가중치는 없습니다.

문자량 기반 load는 추가 문맥의 한계효용이 줄어든다는 가정으로 제곱근 곡선을 사용합니다. 기존
선형 ramp의 중간점 점수는 유지하되 포화 구간을 뒤로 밀어, 작은 문맥은 의미 있게 반영하면서 이미
큰 문맥에 몇 천 자가 더 붙는 효과는 줄입니다.

이 physical load들을 합한 objective score에 semantic score를 더해 `MODEL_ROUTING_SMART_THRESHOLD`와 비교합니다.
기본 threshold는 `2.0`, 허용 범위는 `0.1`~`10.0`입니다.

분석·설계·구현·디버깅·증명처럼 오탐 가능성이 낮은 명시적 복잡 작업과, 같은 사용자의 그런 요청에
대한 짧은 follow-up은 cheap local semantic hint `high=2.0`으로 처리합니다. 인용된 제3자 원문이
복잡하다는 이유만으로 별도 점수를 주지는 않습니다.

긴 답변 요청은 모델 지능과 생성 길이를 분리합니다. `단계별로 자세히 설명해 줘`처럼 추론 자체는
단순하지만 긴 출력이 필요한 요청은 fast tier를 유지할 수 있고, 이 경우 생성 예산만
`SMART_MAX_OUTPUT_TOKENS`까지 확장합니다. 별도 `LONG_MAX_OUTPUT_TOKENS` 설정은 두지 않습니다.

### semantic classifier를 결합한 `chat-hybrid-v6`

`ROUTING_CLASSIFIER_MODE`로 작은 classifier를 선택적으로 결합할 수 있습니다. classifier는 한 번의
요청에서 **추론 난이도**와 **웹 검색 필요성**을 독립적으로 반환합니다.

- `off`: classifier를 호출하지 않고 `chat-v6`를 사용하며, 웹 검색이 활성화돼 있으면 모든 일반 답변에 웹 검색 도구를 `auto`로 제공합니다 (`required` 강제도 적용하지 않음).
- `shadow`: 실제 답변은 baseline을 유지하고 classifier가 제안한 model/web 결과만 백그라운드 telemetry에
  기록합니다. 비용은 발생하지만 답변 경로는 기다리지 않습니다.
- `active`: classifier 결과를 실제 model/web 선택에 사용합니다. 정책명은 `chat-hybrid-v6`입니다.

추론 난이도는 별도 axis/band 조합표 없이 직접 점수로 변환합니다.

- `low`: `0.0`
- `medium`: `1.0`
- `high`: `2.0`

최종 점수는 `request_load + context_load + ambient_context_load + evidence_load + visual_load + semantic_score`입니다.
물리적 load와 local high-confidence hint만으로 이미 smart threshold에 도달했다면 reasoning 판정은
생략할 수 있습니다. 다만 web decision이 잠기지 않았다면 같은 combined classifier 호출은 웹 판정을
위해 계속 실행할 수 있습니다.

웹 검색은 먼저 deterministic baseline과 `locked` 여부를 만듭니다. 검색 비활성화, 로컬 전용 route,
명시적 출처 요청, 확실한 live web route, 위치가 필요한데 기본 위치가 없는 경우, 충분한 로컬 근거가
있는 경우처럼 고신뢰 결정은 classifier가 바꾸지 못합니다. 일반 STATIC 질의의 `none`과 모호한 시간
의존 질의의 `auto`는 열어 두고 `web_need=none|auto|required`로 보정할 수 있습니다.

active에서는 classifier/web 결정을 먼저 끝낸 뒤 최종 `ModelPlan`을 한 번 만듭니다. 이전처럼 web mode가
바뀐 뒤 baseline plan과 hybrid plan을 다시 만드는 단계는 없습니다.

reasoning의 `uncertain` 또는 classifier 실패는 semantic score만 local/deterministic baseline으로
fallback합니다. `web_uncertain`은 검색 모드만 deterministic baseline으로 유지합니다. classifier 오류가
사용자 답변 자체를 실패시키지는 않습니다.

```dotenv
ROUTING_CLASSIFIER_MODE=shadow
# 비우면 각각 LLM_PROVIDER와 LLM_FAST_MODEL을 상속합니다.
ROUTING_CLASSIFIER_PROVIDER=openai
ROUTING_CLASSIFIER_MODEL=gpt-4.1-mini
# 비우면 위 provider의 기존 API key를 사용합니다.
ROUTING_CLASSIFIER_API_KEY=
ROUTING_CLASSIFIER_TIMEOUT_SECONDS=4
ROUTING_CLASSIFIER_MAX_OUTPUT_TOKENS=256
```

classifier client는 일반 답변 client와 분리되며 vision, 웹 도구, retry를 사용하지 않습니다. 별도 API
key는 quota·비용·폐기 범위를 분리할 때만 필요합니다. 별도 provider를 지정하면 현재 사용자 요청뿐
아니라 아래에서 허용된 routing context도 그 provider에 전달되므로 운영자가 명시적으로 선택해야 합니다.

classifier에는 현재 사용자 요청과 기존 `prior_user_request`/reply anchor 외에 최대 **4000자, 8개 항목**의
`routing_context`를 전달합니다. 최근 채널 전체를 넘기지는 않고, 이미 context subsystem이 선택한
`reply_origin_source` → `reply_origin_request` → `replied_message` 인과 체인과 `prior_reply_source`,
그리고 현재 사용자와 히나 사이의 `speaker_thread`만 사용합니다. reply 인과 문맥이 있으면 최대 2800자를
우선 확보하고 남는 예산을 speaker thread에 사용합니다. 각 항목에는 `kind`, `role`, `ownership`을 함께
보내 제3자 인용문을 현재 사용자의 지시로 오인하지 않도록 합니다.

이 context도 `EXTERNAL_CONTEXT_POLICY`를 그대로 따릅니다. `bot_interactions_only`에서는 임의의 제3자
메시지 원문이 classifier에 전달되지 않습니다. `full`에서는 사용자가 명시적으로 reply한 제3자 원문이
`ownership=external`인 인용 문맥으로 포함될 수 있으며, classifier provider를 별도로 설정했다면 해당
provider에도 전달됩니다. physical load score, ambient 채널 대화 전체, target-user history, memory/note/lore,
캐릭터 프롬프트, 이미지와 식별자는 classifier에 보내지 않습니다. 현재 schema는 `level`, `codes`,
`uncertain`, `web_need`, `web_codes`, `web_uncertain` 여섯 필드를 모두 요구하며 예전 reasoning-only
3-field 응답은 더 이상 허용하지 않습니다.

### 장기 기억 `memory-v2`

장기 기억 routing은 semantic classifier나 한국어 의미 regex를 사용하지 않고 실제 memory 작업의
payload 크기를 봅니다.

- structured extraction은 기존 summary가 없으므로 `pending_load`가 주된 신호입니다. 실제 extractor
  payload를 compact JSON으로 직렬화한 문자 수가 800자까지는 0이고 5000자에서 `2.0`에 도달합니다.
- 남아 있는 shared-summary 경로는 기존 shared summary 길이에서 `capacity_load`를 계산하고 같은
  `pending_load`를 더합니다. shared summary 목표 길이는 1200자입니다.

최종 memory score는 관측된 load의 합입니다. 별도 `memory_update_signal`,
`compaction_pressure`, `extra_pending_turns`, `shared_scope_discount`는 사용하지 않습니다.
DM structured extraction은 사용자 발화와 히나 답변을 모두 payload에 넣고, 공개 서버 extraction과
shared summary는 공개 경계에 맞는 입력만 사용합니다.

`MEMORY_ROUTING_SMART_THRESHOLD` 기본값은 `2.0`, 허용 범위는 `0.1`~`10.0`입니다. 채팅 score와 기억
score의 의미가 다르므로 threshold는 계속 분리합니다.

두 threshold는 Dashboard `/admin/runtime`의 `MODEL_ROUTING_SMART_THRESHOLD` 및
`MEMORY_ROUTING_SMART_THRESHOLD` 항목에서 수정하거나 DB override를 초기화할 수 있습니다.
범용 `/config set/reset` 슬래시 명령은 제거됐습니다.

`MODEL_ROUTING_MODE=fixed`가 호환 기본값입니다. 이 경우 답변과 기억 모두 `LLM_MODEL`을 사용하고,
기억 요약에는 `MEMORY_MAX_OUTPUT_TOKENS`가 적용됩니다.

## 생성 예산과 telemetry

`FAST_MAX_OUTPUT_TOKENS`와 `SMART_MAX_OUTPUT_TOKENS`는 adaptive 일반 답변의 provider 공통 전체 생성
예산입니다. `MEMORY_MAX_OUTPUT_TOKENS`는 fast/smart 기억 요약 모두에 공통으로 적용됩니다. reasoning
또는 thought token을 사용하는 provider에서는 숨은 추론 토큰도 이 예산에 포함될 수 있으므로 이 값이
사용자에게 보이는 텍스트 길이를 직접 뜻하지는 않습니다.

선택 결과는 `usage.jsonl`의 `model_tier`, `model_route_score`, `model_route_threshold`,
`model_route_margin`, `model_route_policy`, `model_route_components`, `model_route_reasons`,
`requested_max_output_tokens`에 남습니다. 채팅 component는 `request_load`, `context_load`,
`ambient_context_load`, `evidence_load`, `visual_load`, `semantic_score`이고 기억은 `capacity_load`,
`pending_load`만 사용합니다. 정책 버전은 채팅 `chat-v6`, hybrid 채팅 `chat-hybrid-v6`, 기억 `memory-v2`입니다.

hybrid에서는 `semantic_route_status`, `semantic_route_level`, `semantic_route_codes`,
`model_route_decision_source`, `model_route_baseline_tier`와 검색 결정 metadata도 기록합니다. 이전
`model_route_objective_axes` / `model_route_objective_bands`는 더 이상 routing 결과에 생성하지 않습니다.
분류기 호출은 `operation=model_route_classify`, shadow 비교 결과는 `operation=model_route_shadow`로
남으며 요청 원문이나 자유 형식 설명은 기록하지 않습니다.

## 장기 기억 생성 예산

일반 답변의 persistent personal memory는 `memory_items` 기반 structured memory만 사용합니다.
기존 개인 summary table이 남아 있는 DB는 Store 시작 시 structured extraction cursor baseline만
이전한 뒤 해당 table을 제거합니다.

공개 `shared_summary`는 아직 별도 legacy 경로로 유지되며 사용자·채널 scope별 공개 기억을
1200자 이내로 생성하고 저장 시 1500자에서 잘라냅니다. 기억 생성 호출은
`MEMORY_MAX_OUTPUT_TOKENS`를 사용하며 기본값은 `4096`입니다.

문자 수 제한은 저장할 정보량을 제어하는 정책이고 token 제한은 provider 생성 상한입니다.

### Gemini

```dotenv
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.5-flash
GEMINI_API_KEY=...
MODEL_ROUTING_MODE=adaptive
LLM_FAST_MODEL=gemini-3.5-flash-lite
LLM_SMART_MODEL=gemini-3.6-flash
GEMINI_FAST_THINKING_LEVEL=minimal
GEMINI_SMART_THINKING_LEVEL=medium
MEMORY_MAX_OUTPUT_TOKENS=4096
```

Gemini는 Interactions API를 직접 사용합니다. 현재 메시지에 URL이 포함되거나 Google Search를 허용한 답변에는
`url_context`를 함께 제공할 수 있으며, 실제 링크 조회는 모델이 판단합니다.
웹 검색이 활성화됐을 때 검색이 필요한 일반 답변은
내부 `web_search` 요청을 Interactions API의 `google_search` 도구로 변환합니다.
검색·코드 실행·로컬 함수가 함께 있어도 Interactions API에 전달하며, 검색·코드 실행은 서버가 처리하고
로컬 함수 호출만 클라이언트가 이어서 실행합니다. `required` 검색은 지침으로 요청하고
`generation_config.tool_choice=any`를 강제하지 않습니다. 기억 요약에는 웹 검색 도구를 붙이지
않습니다. Gemini 3.x의 `max_output_tokens`에는 사용자에게 보이는 답변뿐 아니라 내부 thought token도
포함됩니다.

- `GEMINI_THINKING_LEVEL`: fixed 모드 답변과 기억 요약의 추론 강도
- `GEMINI_FAST_THINKING_LEVEL`, `GEMINI_SMART_THINKING_LEVEL`: adaptive fast/smart 추론 강도. 기본값은 각각 `minimal`, `medium`입니다.

Gemini에서 생성 예산이 너무 작으면 thought token이 예산을 대부분 소진해 빈 출력이 발생할 수 있습니다.
문제가 발생하면 `usage.jsonl`의 `status`, `reasoning_tokens`, `response_error_codes`,
`requested_max_output_tokens`를 확인합니다.

### OpenRouter

```dotenv
LLM_PROVIDER=openrouter
LLM_MODEL=anthropic/claude-sonnet-4.6
OPENROUTER_API_KEY=...
MEMORY_MAX_OUTPUT_TOKENS=4096
```

OpenRouter에서는 OpenAI-compatible Responses API를 사용하고, 일반 답변에서 검색이 필요한 경우
`openrouter:web_search` server tool으로 변환합니다.

## Gemini 코드 실행 위임

기본 auto 모드에서 일반 Gemini 요청은 기존 native `code_execution`을 유지합니다. 오디오를 포함한
답변 요청에서는 해당 도구 대신 `request_computation` 로컬 함수를 제공합니다.
이 함수는 봇 호스트에서 Python을 실행하지 않고, 실제 함수 호출이 발생할 때만
adaptive에서는 기존 fast 모델, fixed에서는 기존 고정 모델에 최소한의 계산용 텍스트를 보내
Google managed code execution을 실행합니다. thinking은 해당 모델의 기존 설정이 minimal이면
minimal, 그 외에는 low로 제한합니다. 별도의 사전 분류/Decision 호출은 없습니다.

코드 실행 방식은 자동 선택합니다. 일반 Gemini 요청에서는 native, Answer PDF
또는 비호환 오디오 입력에서는 delegated를 사용합니다. OpenAI는 native를 유지하고,
OpenRouter는 Piston 주소가 있으면 Piston을 사용합니다. usage에는 실제 선택된 backend가 기록됩니다.
세부 모드와 배포 조건은 아래 [Piston 코드 실행](#piston-코드-실행)을 참고하세요.

위임 호출은 원래 미디어, 전체 대화 문맥, 다른 도구, interaction ID를 전달하지 않고
저장 설정을 false로 지정합니다. 답변당 기본 2회(`CODE_EXECUTION_MAX_CALLS`), 동시 최대 4회, 20초와 기존 답변
timeout 중 짧은 제한, 입력/반환 데이터 각각 16 KiB, 최대 생성 4096 tokens를 적용합니다.
동일 요청의 결과/실패는 한 답변 내 재사용하며 빈 결과 재시도를 하지 않습니다.
실제 코드 실행 결과가 확인되지 않으면 실패로 반환합니다. `usage.jsonl`에는
`operation=code_execution.delegated`로 별도 호출이 기록됩니다.

위임 실행은 PDF 인코딩과 독립적입니다. 실제 API 조합과 모델 품질은 유료 테스트 없이
개발했으므로 운영 검증이 필요합니다. 위임 계산은 원본 오디오를 직접 읽지 못하고 답변 모델이 전달하는 관측값에
의존합니다.

## Piston 코드 실행

별도 VM에서 운영하는 [Piston](https://github.com/engineer-man/piston)의
[API v2](https://github.com/engineer-man/piston/blob/master/docs/api-v2.md)를 사용해
다양한 언어를 실행할 수 있습니다. 봇 프로세스는 코드를 직접 실행하지 않습니다.

```dotenv
CODE_EXECUTION_MODE=auto
CODE_EXECUTION_MAX_CALLS=2
PISTON_API_URL=http://10.0.1.20:2000/api/v2
```

| CODE_EXECUTION_MODE | Gemini | OpenAI | OpenRouter |
| --- | --- | --- | --- |
| `auto` (기본) | native / PDF·오디오 시 delegated | native | Piston |
| `native` | native / PDF·오디오 시 delegated | native | 미지원 |
| `piston` | Piston | Piston | Piston |
| `off` | 미지원 | 미지원 | 미지원 |

`PISTON_API_URL`은 시작 설정이며 Dashboard에서 변경할 수 없습니다. 빈 주소일 때는
Piston 도구를 등록하지 않습니다. 모드는 Dashboard → Runtime config → Search & Tools에서
변경할 수 있습니다. 같은 화면의 `CODE_EXECUTION_MAX_CALLS`는 Piston과 Gemini delegated에 공통 적용되는
한 답변의 신규 실행 시도 상한(기본 2, 범위 1–16)입니다. Gemini/OpenAI native 코드 실행은
provider 내부 동작이므로 이 값의 적용 대상이 아닙니다. 신규 시도에는 실행 실패도 포함하며,
동일 입력의 캐시 재사용, 잘못된 인자 및 동시 실행 한도로 인한 거절에는 횟수를 차감하지 않습니다.
한도를 소진하면 해당 도구와 사용 지침을
다음 모델 요청에서 제거합니다. `LOCAL_TOOL_MAX_ROUNDS`는 코드 실행을 포함한 모든 local tool
라운드에 별도로 적용되므로, 실제 실행 가능 횟수는 라운드 예산의 영향을 받습니다. 각 실행·모델
요청에는 별도 timeout이 적용되므로, 높은 호출 상한은 전체 응답 지연과 서버 부하를 늘릴 수 있습니다.
이전에 제거한 `CODE_EXECUTION_BACKEND`는 재사용하지 않습니다
(기존 DB/env의 오래된 값은 계속 폐기).

- `execute_code(language, code, stdin?, filename?)`: 단일 UTF-8 소스 파일 실행.
  설치된 언어 및 별칭을 지원하며 공유 별칭은 Piston 자체의 선택에 따릅니다.
  실제 선택된 언어와 버전을 반환합니다. Piston은 stdin 마지막에 개행이 없으면 개행을 추가합니다.
  언어/파일명 문법과 비어 있지 않은 code는 닫힌 도구 스키마로 검증합니다. 설치 언어 확인,
  공백뿐인 코드 및 UTF-8 합산 바이트 제한은 실행 시 별도로 검증합니다.
- 최초 호출 때만 설치 런타임을 조회하고 5분간 캐시합니다. 일반 대화에는 별도 HTTP 호출이
  없으며, 없는 언어는 설치 목록과 함께 오류를 반환합니다. 자동 설치/삭제·실행 재시도·다른 백엔드로
  자동 fallback은 하지 않습니다.
- 컴파일/실행 결과, exit code, signal, timeout/output-limit 등의 상태와 (서버가 제공하면)
  CPU/벽시계 시간(ms)·메모리(bytes)를 구분합니다. 컴파일 실패 시 run은 null입니다.
- 답변당 기본 2번의 새로운 실행 시도(설정 가능), 봇 프로세스당 동시 2개, 입력 코드+stdin 합산 32 KiB,
  HTTP 응답 128 KiB, stdout/stderr 각각 최대 4 KiB(UTF-8/JSON 기준)로 제한합니다.
  동일한 입력의 실행 결과 또는 오류는 한 답변 내 재사용합니다. HTTP 전체 시간은 답변 timeout과
  20초 중 짧은 값이며, timeout 시 원격 작업의 즉시 중단을 보장하지 않습니다.
- 실행 요청은 컴파일 10,000ms / 실행 3,000ms, 컴파일 메모리 512 MiB / 실행 메모리 256 MiB를
  명시합니다. 서버에서 더 작은 최대값을 설정하면 Piston이 요청을 거절할 수 있습니다.
  서버 자체의 CPU/프로세스/출력/디스크 제한도 별도로 설정해야 합니다.
- 모델은 URL, HTTP 헤더, 실행 인자, 리소스 상한, 파일 경로, 패키지 관리 API를 지정할 수 없습니다.
  HTTP redirect 및 환경 proxy는 사용하지 않습니다.

**운영 보안:** Piston의 privileged 컨테이너는 봇과 별도 VM에서 운영하고,
sandbox 네트워크 차단(`PISTON_DISABLE_NETWORKING=true`), 전용 방화벽 및 private API 접근 제한을
적용하세요. API의 패키지 관리 경로를 봇에 노출할 필요가 없습니다.
Piston 서버에는 봇 DB, 키, 공유 호스트 디렉터리를 제공하지 마세요. 전용 VM의 보안과
서버 측 강제 제한은 봇 HTTP 클라이언트가 대신 검증할 수 없습니다.

실행 시도는 `usage.jsonl` 및 trace timeline에 `operation=code_execution.piston`으로
기록합니다. 코드·stdin·stdout·서버 주소는 이 실행 이벤트에 기록하지 않으며
모델 교환 기록에는 도구 인자/결과가 기존 정책에 따라 포함될 수 있습니다.
Piston 이벤트는 유료 모델 API 호출이나 토큰 집계에 추가하지 않습니다.


## 이미지 입력과 모델 capability

세 provider 모두 일반 답변에 이미지 입력을 전달할 수 있습니다.

- OpenAI: Responses `input_image` data URL
- Gemini: Interactions API inline `image` block
- OpenRouter: OpenAI-compatible Responses `input_image`

adaptive에서는 `LLM_FAST_MODEL`과 `LLM_SMART_MODEL` 모두 실제 채팅 이미지 입력을 받을 수 있으므로 두
모델의 vision 지원 여부를 확인해야 합니다. 기억 요약에는 이미지 bytes를 전달하지 않습니다. 자세한
범위와 저장 경계는 [`vision-input.md`](vision-input.md)를 참고하세요.

## 선택적 출력 형식 교정

Discord 응답에 잘못 포함된 숫자형 인용 마커(`[1]`, `[1:2]`,
`[1562812225691983904]`), 리터럴 `\n`, 일반 대화에 섞인
`<b></b>` 같은 HTML 태그를 최소한으로 교정합니다.
LLM 교정이 필요한 경우 최초 답변 텍스트와 짧은 교정 지침만 보냅니다.
대화 문맥·기억·이미지·도구·캐릭터 프롬프트는 재전달하지 않습니다.

Runtime Settings와 `.env`의 설정은 다음과 같습니다.

| 런타임 키 | 기본값 | 설명 |
| --- | --- | --- |
| `output_repair_mode` | `off` | `off`: 비활성, `conservative`: 기존 보수적 모델 우선 교정, `aggressive`: 규칙 기반 교정 우선 |
| `output_repair_model` | `auto` | `auto`는 현재 `fast_model`, 그 밖에는 동일 provider의 모델 이름 |
| `output_repair_timeout_seconds` | `3.0` | LLM 교정 호출 데드라인(초), 0.25~30.0초, 런타임 즉시 변경 가능 |

- **Conservative:** 숫자 마커, 이스케이프 문자 또는 HTML 태그가 의심되면
  LLM 교정을 먼저 요청합니다. 실패·타임아웃·미완료·빈 응답이면 원본을 사용하고,
  이후 명확한 17~32자리 숫자 마커와 이스케이프 문자만 deterministic하게 보정합니다.
  LLM이 정상 완료됐어도 같은 후처리를 수행합니다. 짧은 `[1]`, `[1:2]` 등은
  여전히 LLM 판단 대상입니다.
- **Aggressive:** 먼저 `[숫자]` 또는 `[숫자:숫자]` 형태(각 숫자 1~32자리)를
  앞뒤 문맥에 관계없이 제거하고, 이스케이프 문자를 정규화합니다.
  이 단계에서 문제를 모두 해결했다면 **LLM을 호출하지 않습니다.**
  아직 교정할 형식 오류가 남아 있을 때만 LLM을 호출합니다.
  실패하면 선제 교정된 텍스트를 유지하고, 성공하면 마지막 deterministic 교정을 다시 적용합니다.
  일반적인 각주나 실제 숫자 설명도 제거될 수 있으므로 이 모드는 의도적으로 공격적입니다.
- **보호 대상:** 인라인·펜스 코드, URL, Markdown 링크의 일부인 `[1](https://…)`,
  의도적으로 인용한 단독 이스케이프 문자, Windows/UNC 경로, 이중 백슬래시는 유지합니다.
  문장 중간에서 마커를 제거할 때는 필요하면 단어 사이에 공백 하나를 남깁니다.
  제거 결과가 빈 답변이 되는 경우에는 원본을 유지해 빈 Discord 응답을 피합니다.
- **이스케이프 문자:** 코드·URL·경로 등 보호 영역 바깥의 리터럴 `\n`,
  `\r\n`, `\r`은 줄바꿈으로, `\t`는 탭으로 정규화합니다.
  이스케이프 처리와 마커 처리는 반복 적용해도 추가 변경이 없도록 합니다.

LLM 교정 요청에는 최대 512 출력 토큰과 설정된 데드라인을 사용합니다.
추가 호출에 원본 답변 외 민감한 문맥은 보내지 않습니다.
`off` 모드에서는 deterministic 처리도 수행하지 않습니다.

### 기존 설정에서 전환하기 (1회)

**이전 `active`·`shadow` 값에 대한 alias나 자동 마이그레이션은 제공하지 않습니다.**
새 코드를 배포하기 전에 봇을 중지하고 SQLite DB를 백업한 뒤 운영 환경을 전환하세요.
`.env`/`.env.local`에 이전 `OUTPUT_REPAIR_MODE`가 있으면 `conservative`
(기존 `active`) 또는 `off`(기존 `shadow`)로 변경합니다.
DB의 `runtime_config`에 override가 있다면 아래 SQL로 한 번만 수정합니다.

```sql
UPDATE runtime_config
SET value = '"conservative"', updated_at = CURRENT_TIMESTAMP
WHERE key = 'output_repair_mode' AND value = '"active"';

UPDATE runtime_config
SET value = '"off"', updated_at = CURRENT_TIMESTAMP
WHERE key = 'output_repair_mode' AND value = '"shadow"';
```

DB를 변경하지 않고 이전 값으로 재시작하면 유효하지 않은 override가 무시되어,
대시보드에서는 기본값(대개 `off`)으로 나타날 수 있으니 주의하세요.

`usage.jsonl`의 `operation=output_repair`는 LLM 호출이 있는 경우에만 추가
API 토큰·지연시간을 기록합니다. `operation=output.marker_fallback`와
`operation=output.escape_fallback`에는 실제 deterministic 교정이 발생했을 때만
개수를 기록합니다. 텍스트 원문은 telemetry에 중복 기록하지 않습니다.

## 같은 eval을 여러 provider에서 비교

```bash
uv run hina-eval --provider openai --model gpt-4.1-mini --limit 5
uv run hina-eval --provider gemini --model gemini-3.5-flash --limit 5
uv run hina-eval --provider openrouter --model anthropic/claude-sonnet-4.6 --limit 5
```

`hina-routing-eval`은 semantic classifier의 reasoning level과 최종 model tier를 비교합니다. classifier가
함께 반환하는 web 판단은 unit test에서 별도로 검증합니다. 자세한 내용은 [`../evals/README.md`](../evals/README.md)를
참고하세요.

## 현재 범위

provider 선택은 실제 Discord 답변, 장기 기억 요약, runtime knowledge ingest가 사용하는 LLM 호출,
`hina-eval`에 적용됩니다. 기존 `hina-lore extract`/`verify-web` 파이프라인과
`scripts/run_prompt_injection_eval.py`는 아직 OpenAI 전용 보조 도구입니다.

웹 검색은 각 provider의 기능과 과금 정책을 따릅니다. `WEB_SEARCH_BACKEND=off`로 공통 검색 사용을 끌 수
있습니다. provider나 모델을 바꾼 뒤에는 주요 eval과 실제 Discord smoke test를 다시 실행하는 것을
권장합니다.

## Native PDF context transport (P9)

`GEMINI_PDF_SCOPE=off` defaults to text. `all` enables PDF for all eligible
operations; a comma-separated selection from answer, memory, knowledge, decisions
enables only those scopes. Startup, stored runtime overrides and environment
normalization share the same canonical parser.
`GEMINI_PDF_FONT_SIZE` controls the font size in integer points (6–14,
default 8), as a startup environment value or runtime override in the dashboard.
It applies to the next newly prepared PDF without a restart, including Decisions.
`GEMINI_PDF_FONT` remains a local TrueType font path (restart required); The existing GEMINI-prefixed
keys apply to both native Gemini and explicit OpenRouter Gemini models that
advertise file input in OpenRouter's model catalog. OpenAI and other OpenRouter
models retain text transport. The decisions scope stays native-Gemini-only.

The explicit pdf setting collects eligible original text in input order and
renders one consolidated PDF. Tiny sections share the same pages and embedded
fonts. The renderer uses A4, fixed 16 pt margins and leading of 1.2 times the
configured font size (9.6 pt at the default 8 pt). Smaller font sizes can
reduce pages further, but may impair model readability; measure before adopting them.
The denser layout reduces pages without changing the selected source text, or
setting a lower provider resolution. The same exact extraction guard applies.
An offline extraction roundtrip guards against silent glyph or line loss.
Supplementary Unicode characters (including emoji) use UTF-16BE ToUnicode
mappings, correcting ReportLab's raw scalar hex output in the local PDF font
subclass before serialization. Unsupported glyphs still fall back to the
original text; no warnings are suppressed. The Docker image includes DejaVu
Sans and DejaVu Math TeX Gyre as fallback fonts, in addition to Nanum. The
renderer also discovers Noto Sans Math when installed, preserving mathematical
alphanumeric symbols without normalizing them into ordinary Latin letters.
The new per-document guard is 240,000 source characters, 1.5 MB PDF bytes
and 100 pages; the wire body guard remains 8 MB for answer operations.
A bounded planner may render temporary fragments locally to isolate failures,
but never sends multiple generated PDF documents. If final consolidation fails,
the largest already verified fragment is retained as the sole document when
available; remaining fragments stay native. If none is verified, the exact
original native input is retained. No extra remote request.

| Input | PDF policy |
|---|---|
| Answer references | History, direct reply, memories, lore, emoji metadata in the consolidated document. Native current speaker and current utterance. Direct replies remain native when preserving a replay role boundary requires it. |
| App-owned prompt components | Continuity, world core, character, dialogue context, turn response, conversation-space policy, applicable structured memory and vision guidance, and compact lore; moved only after successful document creation and exact component validation. Native system retains policy, privacy, identity/provenance, relationship, runtime, administrator, tool and output rules. |
| Memory and knowledge | Authorized existing operation input, with native image/audio and metadata preserved. |
| Decisions | Candidate map in a single document; native selection rules, current turn and questions. Exact original IDs and 240,000-byte logical and wire guards, 1,000 questions, bounded local prep budget and selection fallback. |
| DM replay and local tool results | Native roles, call IDs and provider envelopes remain unchanged; no unsafe relocation of result data. |

The system explicitly distinguishes app_guidance from app_reference and
untrusted user-derived JSON; this is not a claim of equivalent provider-level
instruction authority. A failed encoder, incompatible native code tool or
wire-size guard retains the original full native system. Stored continuations
use the previous interaction ID without resending the document; only successfully
moved app components may be omitted from the continuation system text.
Stateless continuations reuse the prepared document and original logical input.
Stored continuations do not reattach the original images or audio.
Changing runtime config affects subsequent requests.

Enabling PDF for Answer automatically selects delegated computation even on local
encoding fallback; audio also selects delegated. A late body guard fallback retains
the selected backend for that turn to preserve continuation consistency.
No extra classifier or paid shadow traffic. OpenRouter keeps its own existing tool backend and does not
enable Gemini native or delegated code execution merely because PDF is selected.

OpenRouter uses the same prepared reference projection, instruction validation,
original-text fallback, and 8 MB JSON body guard as Gemini. The wire adapter
serializes the generated document as a Responses API `input_file` with inline
base64 `file_data`. It adds the managed `file-parser` plugin with
`pdf.engine=native` only when a verified document is actually transmitted.
Unknown or unsupported file capability, failed encoding, and rejected local
projection keep the original text and full system instructions. No OCR/parser
fallback or extra paid retry is added. Arbitrary caller-provided file inputs
remain unsupported. Provider routing and reasoning preferences, native media,
function call IDs, and encrypted reasoning replay retain their existing behavior.
Stateless answer continuations reuse the prepared document; the selected model's
capability is checked before each wire projection. The existing authorized
memory and knowledge operation inputs use this same transport and scope. Actual
billed token reductions and latency over OpenRouter must be measured separately.

Trace and Analytics report physical document count, pages, PDF bytes, section
coverage, eligible/native fallback reasons and observed provider modality tokens.
Unreported modalities remain unknown; a cumulative provider count is not
treated as an incremental per-call count. Coverage is original characters,
not billed tokens. `scripts/pdf_context_benchmark.py` compares the current
production layout against the previous 10 pt / 30 pt / 13 pt layout and other
synthetic density configurations locally. `scripts/pdf_usage_report.py`
uses explicitly supplied input/cache prices and existing usage logs to estimate
input cost; compare model, operation, media, cache, API and attempts. Estimates
are not invoices. No model fidelity or actual cost saving is established by
mock tests or extraction alone.

See Google's [document guide](https://aistudio.google.com/docs/document-processing)
and [Decisions input schema](https://aistudio.google.com/docs/decisions-api#input).

#### Whole-resource answer guidance transport

Existing Markdown resources and the prompt loader are unchanged. The request
assembler explicitly selects complete, app-owned resources for the single PDF:
character, continuity, world core, conversation space, dialogue context,
turn response, structured memory (only when enabled for this turn), and vision
input (only with active visuals). Compact lore remains app reference data.

Base policy, reference provenance, current relationship mode, dynamic admin
instructions, runtime facts, tool rules and the entire final output protocol
remain native. A concise native PDF guidance policy preserves identity,
disclosure, sensitive-memory and image trust boundaries. PDF instructions
cannot override native policy. No markers or fragmented Markdown files.

The full original instructions remain in their original order in text mode or
pre-send fallback. The vision policy is included before PDF preparation only
when vision augmentation is active; the wrapper does not append it again.
Actual images/audio stay native. No additional config or remote API call.
Live model adherence and cost savings still require normal-traffic validation.

Answer PDF preparation allows up to 10 seconds. Decisions preparation allows up to
2 seconds, capped by its configured timeout, separate from the existing HTTP
timeout. Lock wait occurs asynchronously and is subject to the planner deadline;
cancellation requests cooperative renderer shutdown without queueing additional
worker threads. If a combined render times out or fails after verified fragments
were obtained, the largest completed fragment is transmitted as the single PDF
and the rest remains native. If no verified fragment exists, the complete original
native request is retained. Telemetry records initial failure, attempt count and
consolidation failure without exposing source text.

## OpenAI P0 호출 경로와 검증 범위 (#620)

| 호출 경로 | 실제 요청 및 회귀 근거 |
|---|---|
| Discord 답변 → request_assembly → VisionClient → usage | 공통 권한 필터와 문맥 조립 후 Responses로 요청. test_egress_request_boundary, test_chat_web_search, test_vision |
| Lore / 개인 기억 → retrieval_decisions → DecisionsClient | 현재 provider에만 요청. OpenAI는 GPT-6 Luna native Decisions predicate (400개씩 분할), Gemini는 기존 Decisions API. 후보 재조회, full fallback은 test_personal_memory_read_mode |
| 로컬 도구 및 계산 → LocalToolExecutor / managed_tools | OpenAI의 stateless 응답 output을 순서대로 재전송하며 call_id로 결과를 연결. native code_interpreter는 OpenAI 관리 컨테이너 사용. test_openai_parity, test_managed_code_execution |
| 개인 기억 추출 / directive 검증 / reconciliation / 공유 요약 → memory_summary | 동일한 memory plan과 요청을 사용. test_memory_extraction_v2, test_memory_store_logging, test_shared_summary_consistency |
| 서버 기억 → server_memory_extraction → _memory_request | 응답 후 원본 메시지 및 대상 재검증. test_server_memory_p4 |
| knowledge ingest / classifier / repair → usage | ingest strict schema 및 로컬 검증, classifier 별도 지정 provider, repair의 미완료 응답은 원문 유지. test_runtime_knowledge, test_semantic_model_routing, test_output_repair |
| 운영 설정 → Settings / RuntimeSettings / admin_runtime | 환경 변수와 런타임 선택값 검증. test_openai_parity, test_runtime_config, test_admin_runtime |

모델 지원 여부는 공식 [GPT-4.1 mini](https://developers.openai.com/api/docs/models/gpt-4.1-mini),
[GPT-5.4 mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini) 및
[stateless reasoning](https://developers.openai.com/api/docs/guides/reasoning) 문서를 기준으로 확인했다.
실모델 품질·비용은 이 회귀 테스트의 측정 대상에서 제외한다.

## P1 구현 경계

| 경로 | 담당 모듈과 보존하는 동작 |
|---|---|
| 답변·기억·classifier·repair·knowledge | `provider_contract.operation_options`가 호출자가 선택한 모델과 tier로 reasoning, store, include, thinking을 조립한다. classifier는 자신의 provider를 명시한다. 모델 선택과 출력 예산은 각 planner가 소유한다. |
| 이미지·음성·PDF | `vision`과 각 adapter가 입력 형태를 처리한다. OpenAI 참고 이미지 모델 목록에서 미확인과 미지원을 구별하며, 지원이 확인된 경우에만 참고 이미지를 추가한다. PDF 변환 및 원본 복원은 `pdf_transport`가 소유하고, 각 adapter가 API별 전송 형식을 담당한다. |
| 도구·위임 실행 | `managed_tools`의 지원 값은 adapter가 표현할 수 있는 선언을 뜻한다. 개별 모델의 도구 지원은 미확인이다. `delegated_code_execution`은 현재 Gemini client와 기존 fast/fixed 예산을 사용한다. |
| 응답·재시도 | `usage`는 Responses 형태의 usage를 집계한다. 저장된 Gemini interaction ID를 도구 루프와 공유해 누적 사용량의 차이를 기록한다. 답변의 503 재시도 예산은 턴 단위이며 OpenAI 함수 결과 재전송은 같은 모델을 사용한다. |
| 후속 요청 | `local_tools`가 OpenAI 암호화 reasoning과 출력 순서, Gemini 저장 ID 또는 원래 단계를 보존한다. Gemini adapter는 Interactions만 사용한다. |
| native Decisions | `decisions`와 `retrieval_decisions`가 후보 검증, 배치 한도, deadline, egress 및 전체 fallback을 소유한다. 일반 생성 요청 옵션과 분리된다. |

OpenRouter는 기존 adapter를 사용한다. 이 경계는 provider 간 자동 전송, 모델별 도구 검색 또는 operation별 라우팅을 추가하지 않는다.

### OpenRouter request options

Set `OPENROUTER_REQUEST_OPTIONS` to a JSON object using the top-level OpenRouter
`/responses` request structure. It applies to generation calls routed to
OpenRouter, including answers and tool continuations, memory work, the semantic
classifier when configured for OpenRouter, repair, and knowledge ingest.

```dotenv
OPENROUTER_REQUEST_OPTIONS='{"provider":{"order":["SiliconFlow"],"allow_fallbacks":false},"reasoning":{"effort":"low"},"temperature":0.8}'
```

Other upstream options such as `top_p` and `service_tier` pass through. OpenRouter
and the chosen model determine which options they accept. The bot validates a
JSON object, rejects duplicate keys and non-finite numbers, and checks the
routing and reasoning fields it uses.

- The bot controls model selection (`model`, `models`, `route`, `preset`),
  instructions and inputs, tools and plugins, output shape and token limits,
  streaming and background execution, continuation and storage, and
  per-conversation `session_id`. Startup and runtime config reject these keys,
  including equivalent fields such as `messages`, `response_format`, `text`,
  `max_tokens`, `max_completion_tokens`, and `max_output_tokens`.
- Generation options override bot defaults. OpenRouter reasoning is configured
  only through the `reasoning` request option. Omit it to use model defaults,
  or use an explicit `null`. The bot retains encrypted reasoning for replay.
- The bot omits a global `stop` sequence from calls with tools or required
  output contracts, including memory extraction, summarization, classification,
  repair, and knowledge ingest. It preserves the operation's model, prompt,
  schema and output budget. OpenRouter Decision routing still uses the
  full-context fallback.
- An empty object uses the bot's defaults for request options. Within
  `provider`, use `only` and `ignore` to restrict providers, `order` to rank
  them, and `allow_fallbacks` to control upstream fallback for the chosen model.
  `data_collection: "deny"` and `zdr: true` request retention restrictions.
  With no provider preferences, account and routing defaults apply.
  `sort` accepts price, latency, throughput, or an object with `by` and
  optional `partition` (model or none). Latency (seconds) and throughput
  (tokens per second) preferences accept a positive number or p50/p75/p90/p99
  cutoffs. `max_price` accepts prompt and completion caps in USD per million
  tokens and a request cap in USD per request.

See the [Responses API](https://openrouter.ai/docs/api/api-reference/responses/create-a-response)
and [provider routing](https://openrouter.ai/docs/guides/routing/provider-selection).

The retired fixed, fast, and smart OpenRouter effort settings are no longer
used. Set `"reasoning":{"effort":"low"}` or `"reasoning":{"enabled":false}`
in the JSON instead. A single JSON object applies across all tiers.

Set OPENROUTER_AFFINITY_SECRET to a private random secret to enable answer cache
affinity. The session ID is an HMAC of the conversation scope. Leaving the secret
empty disables affinity. Rotating the secret changes session IDs.
Support depends on the endpoint. Responses requests are stateless.

The adapter reads public model and endpoint metadata only for capability-dependent
requests. Successful lookups expire after ten minutes, failures after one minute.
The cache holds up to 32 models. Catalog requests contain only the model slug.
Parameter support may vary across upstreams. A mixed or missing endpoint list
is unknown. The adapter forces `require_parameters: true` for explicit reasoning, function tools,
and JSON Schema requests, even if the general preference is false. Model variants
are catalogued separately except routing-only :floor, :nitro and :exacto.
Automatic router models and preset/family aliases are rejected. Modality declarations
are model-level and do not guarantee a particular upstream will accept a specific input.
Unavailable/unknown answer media is omitted before generation; explicit media gets
an unavailable notice and passive media is omitted. Known image-capable models can
receive the configured Hina reference image. Memory extraction retains its existing
text-only fallback, so omitted photos cannot become visual grounding evidence.
A rejected call does not switch APIs or models.

Search off omits the server tool. Auto leaves it model-selectable. Required with
local functions uses Responses `allowed_tools` in required mode with only the
search tool eligible on the first round. Local continuation replays ordered
output items, including encrypted reasoning, then appends function outputs.
For continuation, the selected provider name must resolve to one endpoint tag in
the model catalog. Only that tag is allowed, with fallback disabled, and current
privacy/allowlist constraints still apply. Ambiguous or missing attribution stops
the continuation rather than guessing. Actual upstream acceptance remains unverified.
Server-side search may involve a search service. Upstream retention settings
should not be read as a retention guarantee for that service.
OpenRouter Decisions uses full context fallback. No native selector is called.

Per-call usage stores the returned model, selected endpoint provider from
`X-OpenRouter-Metadata`, response ID, USD cost, cached and cache-write token
counts and reasoning tokens when returned. Missing values stay unknown. Reasoning
is part of output tokens. Cost details are not added to the reported total.
No generation-detail lookup is made. SDK retries and automatic answer retries
are disabled for OpenRouter. Upstream retries follow the routing preferences.

OpenRouter audio is request-scoped. The pending memory-audio store remains Gemini-only.

### Startup file, runtime override, and migration

Copy `config/openrouter_request_options.example.json` to
`config/openrouter_request_options.json` and set
`OPENROUTER_REQUEST_OPTIONS_FILE=config/openrouter_request_options.json`.
Paths are relative to the process working directory. Compose mounts `./config`
read-only at `/app/config`.

The runtime DB override replaces the whole object. Reset restores the startup
baseline. Startup uses the file when a path is set, then inline JSON, then
`{}`. An unreadable or invalid file fails startup. Restart to reload edits to
the file. An active provider operation retains its pinned runtime options.

Before upgrading, wrap old provider-only JSON under `"provider"` and change
`OPENROUTER_PROVIDER_PREFERENCES` to `OPENROUTER_REQUEST_OPTIONS`. For an external
file, wrap the JSON in the file and change the environment variable to
`OPENROUTER_REQUEST_OPTIONS_FILE`. For an automatic conversion to inline JSON,
run `uv run hina-env-normalize --env .env.local --write` from the project root
(use the actual dotenv filename). The tool backs up the dotenv file and
leaves the original JSON file in place. At first bot startup the saved SQLite
override is converted to the new key. The dashboard provides a collapsed JSON
preview, multiline editor, and startup-source indicator. See [dotenv tooling](env-tools.md).

The usage trace records the effective request options after endpoint pinning
and `require_parameters` handling. It shows known numeric and enum settings,
routing flags and counts. Free-form option names and values, provider lists,
metadata and session identifiers are excluded from the trace. Keep credentials
in startup secrets because runtime config displays the editable JSON.

### Global provider hot switch

Dashboard → Runtime Config → Models & Generation → LLM_PROVIDER switches
the main provider and fixed, fast, smart and repair model IDs together in one
audited SQLite transaction. Set each desired provider's API key in the startup
environment first; keys never enter runtime overrides or the dashboard. Use
`auto` for the repair model to follow the fast model. Model IDs are operator
inputs, not live-verified; no paid validation request is sent.

New operations use the selected route. An active Discord turn (including media
preflight, tool continuation, retries, Decisions, repair and memory work it
starts) retains its provider-facing settings. Independently scheduled memory
and knowledge work pins its route at entry. The separate classifier retains
its startup provider and credentials. Provider clients are created lazily and
reused until shutdown. Unsupported Decisions use the existing full fallback;
no automatic cross-provider fallback is introduced.

The route persists across restart. Reset route clears the entire provider/model
group; Clear All Overrides also restores it. Individual model overrides remain
editable, but resetting them independently while a provider route override is
active is rejected to avoid inheriting a model from a different provider.
A persisted incomplete route or missing credential fails startup explicitly;
restore the credential or remove the entire route override before restarting.

## 설정 통합 마이그레이션

기존 환경과 DB를 백업한 뒤 기존 `.env`를 유지한 상태로 새 봇을 먼저 시작하세요.
시작 시 `runtime_config`와 `runtime_config_startup`의 폐기된 키를 제거하고,
기존 저장 및 검색 정책을 새 값으로 통합합니다. 이후 `hina-env-normalize --write`로
기존 `.env`를 정리할 수 있습니다. `hina-env-export`도 업그레이드 전 DB를 읽을 수
있습니다.

- `PUBLIC_SERVER_MEMORY_IN_DM`는 본인 DM에서 항상 허용되며 기존 소유권,
  서버 allowlist, memory/chatlog read gate 및 원문 열람 권한은 유지합니다.
- `GEMINI_SERVICE_TIER`, `GEMINI_SEARCH_API_MODE`, `CODE_EXECUTION_BACKEND`는
  폐기된 키로 유지합니다. 새 Flex opt-in은 `GEMINI_FLEX_ENABLED`이며, 기존 Flex 값은 자동 복원하지 않습니다.
- 예전 `CHAT_WEB_SEARCH=false`는 `WEB_SEARCH_BACKEND=off`로,
  `AUDIO_INPUT_ENABLED=off`는 `AUDIO_MAX_ATTACHMENTS=0`으로 변환합니다.
- 이전 Gemini 저장의 전역/영역별 값을 `GEMINI_STORE_SCOPES`로 합칩니다.
  명시적 저장 해제 영역을 유지합니다.
- 이전 `GEMINI_PDF_TRANSPORT=text|auto`는 `GEMINI_PDF_SCOPE=off`로,
  `pdf`는 기존 선택 범위로 변환합니다. 이전 비활성화 시의 선택 범위는
  더 이상 별도로 저장하지 않습니다. 기존 환경에서 transport 키 없이 scope만
  지정했다면 새 버전에서는 활성화 범위로 해석되므로, 비활성화를 원하면 `off`로 설정하세요.
