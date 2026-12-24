# Runtime clock and live-information routing

일반 Discord 답변은 항상 앱이 제공하는 **현재 기준 시각**을 전달하고, 현실 세계의 현재 상태에
따라 답이 달라질 수 있는 질문이나 확인이 필요한 과거 사건·구체적 작품 설정에 provider의 웹 검색 기능을 선택적으로 사용합니다.
`CHAT_WEB_SEARCH=false`면 외부 검색만 끄며, 현재 날짜·시각 context는 계속 제공합니다.
`ROUTING_CLASSIFIER_MODE=off`이면서 검색이 켜져 있으면 freshness에 따른 검색 강제/차단 대신
모든 일반 답변에 웹 검색 도구를 `auto`로 제공하고 최종 답변 모델이 검색 여부를 결정합니다.

현재 turn이 `static`이라 검색 tool을 붙이지 않는 경우에도 모델에는 웹 검색 기능 자체의 활성화 여부를
별도의 신뢰된 runtime 상태로 전달합니다. 따라서 사용자가 "검색할 수 있어?"처럼 기능 자체를 물으면
현재 turn에서 검색을 사용하지 않았다는 이유로 전체 기능이 없다고 답하지 않아야 합니다. 이 상태는
사용자 관점의 capability를 사실대로 답하기 위한 근거일 뿐, provider·API·tool 같은 구현 세부를
일반 답변에 노출하기 위한 정보는 아닙니다.

## Runtime context

각 답변에는 다음 값을 system instruction으로 전달합니다.

- 현재 ISO datetime과 요일
- 현재 시간대 구분 (`새벽` / `아침` / `오전` / `오후` / `저녁` / `밤`)
- 현재 계절 (`봄` / `여름` / `가을` / `겨울`)
- 평일/주말 구분
- `RUNTIME_TIMEZONE` (기본 `Asia/Seoul`)
- `RUNTIME_LOCALE` (기본 `ko-KR`)
- 선택적 `RUNTIME_DEFAULT_LOCATION`
- 기본 지역이 설정된 일반 대화에서는 캐시된 현재 날씨 스냅샷

따라서 `지금 몇 시야?`, `오늘 무슨 요일이야?` 같은 질문은 검색 없이 런타임 clock으로
답합니다. 또한 단순 잡담에서도 사용자의 상태·일정·행동과 자연스럽게 관련될 때는 시간대·요일·계절을
반영할 수 있습니다. 예를 들어 아침에 `너무 졸려`라고 하면 현재 시점에 맞는 반응을 할 수 있지만,
관련 없는 답변마다 시간이나 계절을 반복해서 언급하지 않도록 지시합니다. 제공된 현재 시점과
모순되는 시간대 표현을 만들지 않습니다.

`RUNTIME_DEFAULT_LOCATION`은 날씨·교통·영업시간처럼 사용자가 지역을 생략한 경우의 fallback일
뿐이며 실제 사용자 위치로 취급하지 않습니다. 기본 지역도 없으면 지역을 추측하지 않고 필요한
위치를 물어보도록 지시합니다.

## Ambient weather context

`RUNTIME_DEFAULT_LOCATION`이 설정되어 있으면 일반 잡담(`InformationRoute.GENERAL`)에서만 현재
날씨를 보조 환경 context로 준비합니다. 위치 문자열은 Open-Meteo Geocoding API로 좌표화하고,
Forecast API의 current weather에서 다음 항목을 가져옵니다.

- 날씨 상태(WMO weather code를 짧은 한국어 표현으로 변환)
- 기온 / 체감온도
- 습도
- 최근 강수량
- 10 m 풍속
- 낮/밤 여부

날씨 스냅샷은 프로세스 메모리에 **20분 TTL**로 캐시합니다. 갱신 실패 시 답변 자체는 실패시키지
않고 해당 턴에는 ambient weather를 생략하며, 60초 동안 재시도를 억제합니다. 따라서 Discord
메시지마다 외부 날씨 요청을 보내지 않습니다.

이 정보는 사용자의 외출·복장·피로·일정 같은 현실 대화와 관련 있을 때만 자연스럽게 활용하고,
매 답변에 날씨를 억지로 언급하지 않도록 지시합니다. 또한 기본 지역의 날씨를 사용자의 실제 현재
위치라고 단정하거나, 게헨나 같은 세계관 내부 장소의 환경으로 옮겨 쓰지 않습니다.

사용자가 `지금 날씨 어때?`처럼 최신 현실 정보를 직접 묻는 경우에는 기존 freshness/web-search
경로가 우선합니다. ambient weather는 그런 요청을 대신하는 정확성 경로가 아니라, 일반 대화에
현실감을 더하기 위한 저비용 보조 context입니다.

`RUNTIME_DEFAULT_LOCATION`을 비우면 ambient weather 네트워크 호출도 발생하지 않습니다.

현재 구현은 Open-Meteo의 geocoding/forecast API와 날씨 데이터를 사용합니다. Open-Meteo 및
원 데이터 제공자에 대한 attribution 요구사항은 Open-Meteo의 CC BY 4.0 라이선스 정책을 따릅니다:
https://open-meteo.com/

## Freshness routing

`freshness.py`는 질문을 네 종류로 분류합니다.

- `static`: 현재 시점과 무관. 웹 검색 tool을 넣지 않음
- `clock`: 현재 날짜·시각만 필요. 런타임 context를 사용하고 웹 검색 tool을 넣지 않음
- `auto`: 시간 의존 가능성이 있지만 외부 확인이 반드시 필요한지는 불명확. 웹 검색 tool을
  제공하되 모델이 필요할 때만 사용
- `required`: 날씨, 시장 가격, 공휴일·공개 일정, 경기 결과, 교통, 영업시간, 최신 업데이트 등
  외부의 현재 상태가 답을 결정하는 고신뢰 질문. 웹 검색을 강제

지역 의존 질문에서 `RUNTIME_DEFAULT_LOCATION`도 없으면 `required`를 `auto`로 낮춥니다. 이는
위치를 임의로 정한 검색을 강제하는 대신 모델이 먼저 지역을 물을 수 있게 하기 위함입니다.

개인 기억 질문과 봇 자신의 정체성/역할극 질문은 freshness 표현이 있어도 외부 검색으로 보내지
않습니다. 예를 들어 `지금 뭐해?`, `아까 내가 뭐라고 했지?`는 현재 현실 정보 검색 문제가
아닙니다.

## 기존 lore 검색과의 결합

Freshness routing은 기존 Blue Archive lore 정책을 대체하지 않습니다.

- 인물 간 접점·관계, 사건 참여, 당시의 인지 범위는 계속 `required`
- 단순 프로필·소속·장비 질문은 로컬 `world_fact`가 충분하면 검색하지 않음
- 로컬 `world_fact`가 부족하면 `required`
- 사용자가 출처를 직접 요구하면 `required`

검색이 제공된 턴에서는 최신성이 없는 구체적 설정이나 사용자 반례도 근거가 부족하면 조회할 수 있습니다. 첫 결과가 부족하면 남은 호출 예산 안에서 다국어 검색어 또는 관련 본문을 확인합니다. 검색 실패나 lore 누락은 사건 부재의 증거가 아니며, 사건 발생·세부 동작·캐릭터 인지 범위는 구별합니다. 이는 모델 지침이며 routing의 도구 제공 조건이나 호출 강제 여부를 변경하지 않습니다.

검색 결과는 자동으로 lore나 memory에 저장하지 않습니다. 세계관 질문에서는 한국 공식 → 다른
공식 → 게임 데이터/스크립트 전사 → 정리형 위키 → 커뮤니티 순으로 우선하며, 로컬 카논과 검색
결과 하나가 충돌한다고 기존 카논을 바로 덮어쓰지 않습니다.

## Vision input과의 관계

비전 입력은 freshness/information routing의 새 route가 아닙니다. 현재 호출 메시지에 이미지가
있으면 기존 텍스트 질문과 함께 시각 입력이 전달되고, routing은 별도로 필요한 사실 출처를 결정합니다.

예를 들어 다음 요청은 이미지와 web을 동시에 사용할 수 있습니다.

```text
[가게 사진 첨부]
히나야 여기 지금 열었어?
```

이 경우 이미지는 장소나 간판을 해석하는 자료이고, `지금 열었어?`는 현재 영업 상태에 의존하므로
기존 live-information route가 web을 선택할 수 있습니다. 반대로 `이 이모지 무슨 표정 같아?`처럼
현재 이미지 자체만 보면 되는 요청은 웹 검색을 요구하지 않습니다.

비전의 현재 범위와 저장 경계는 [`vision-input.md`](vision-input.md)를 참고하세요.

## Provider mapping

공통 `web_search` 요청은 provider adapter가 변환합니다.

- OpenAI: Responses API `web_search`
- Gemini: Google Search
- OpenRouter: `openrouter:web_search` server tool

`auto`에서는 tool만 제공하고 `tool_choice=required`를 보내지 않습니다. `required`에서만 강제
선택합니다. 검색 context는 현재 `low`를 사용합니다.

## Gemini URL Context

Gemini 3.x Interactions API에서는 `url_context` 도구로 공개 웹페이지, 문서, PDF 등
메시지에 포함된 링크의 내용을 읽을 수 있습니다. URL backend가 활성화된 모든 일반 답변에
도구를 제공하며, 현재 메시지뿐 아니라 답장·주변 대화 또는 도구 결과의 링크도 확인할 수 있습니다.
링크가 제공되었다고 해서 반드시 열지는 않으며 실제 조회는 모델이 결정합니다.
검색 결과의 링크를 더 자세히 검토해야 할 때 Google Search와 함께 사용할 수도 있습니다.

- `URL_CONTEXT_BACKEND`로 활성화 여부와 실행 backend를 선택합니다.
- `CHAT_WEB_SEARCH=false`여도 현재 사용자 메시지의 링크는 URL Context로 읽을 수 있습니다.
- 코드 실행·로컬 함수 호출과 공존하며, `tool_choice=any`를 강제하지 않습니다.
- URL의 내용은 신뢰할 수 없는 외부 자료로 취급합니다. 조회 실패 시 내용을 확인한 것처럼 답해서는 안 됩니다.
- 공개 URL만 지원하며, 로그인/유료벽·YouTube·Google Workspace 문서·오디오/동영상은 지원하지 않습니다.
- Interactions 요청당 최대 20개 URL, URL당 최대 34MB가 지원됩니다. URL 조회 텍스트는 입력 토큰 사용량에 포함됩니다.

Interactions 응답의 `url_context_call` / `url_context_result`를 해석하고, 텍스트에 포함된
`url_citation` 표기를 기존 검색 출처 처리와 동일하게 유지합니다.
`data/logs/usage.jsonl`에는 `url_context_calls`, `url_context_used`,
`url_context_status_counts` (success/error/paywall/unsafe/unknown)가 기록됩니다.
집계된 Discord 응답에는 `url_context_calls`가 포함됩니다. 기존 content-free 로그 정책을
유지하기 위해 **조회한 원본 URL, 경로, 페이지 본문은 usage 로그에 저장하지 않습니다.**
API 전체 응답의 사용 토큰에는 URL로 읽은 내용이 반영됩니다.

`GEMINI_SEARCH_API_MODE=auto`에서 Interactions의 도구 호환성 오류를 진단하면,
새 요청이고 로컬 함수가 실행되지 않은 경우에만 GenerateContent 재시도를 허용합니다.
GenerateContent fallback에도 `url_context`를 포함하고, `urlContextMetadata`의
상태를 집계합니다. `generate_content` 모드 설정은 검색 도구가 포함된 새 요청에만
직접 적용되며, URL Context만 있는 메시지는 Interactions부터 시작합니다.
실제 Gemini API 키로 링크 조회·인용·혼합 도구 동작을 확인해야 합니다.

## Gemini Interactions 장애 우회 및 운영 설정

Gemini 웹 검색은 기본적으로 **Interactions API**의 `google_search` 도구를 사용합니다.
`GEMINI_SEARCH_API_MODE`는 런타임 설정으로 Dashboard 또는 `/config set`에서 즉시 변경할 수
있으며, `CHAT_WEB_SEARCH=false`인 경우에는 검색 API 모드에 관계없이 웹 검색을 제공하지 않습니다.

| `GEMINI_SEARCH_API_MODE` | 검색을 포함한 새 요청 | 오류 시 동작 |
| --- | --- | --- |
| `auto` (기본값) | Interactions 우선 | 아래 조건일 때만 GenerateContent 단일 재시도 |
| `interactions` | Interactions 고정 | 자동 재시도 없음 |
| `generate_content` | GenerateContent 고정 | 자동 재시도 없음 |

검색 도구가 **없는** Gemini 요청(기억 요약, 검색 비활성화 등)은 세 모드 모두 Interactions를
사용합니다. `required` 검색도 Gemini에서는 강제 `tool_choice=any`가 아니라
Google Search 사용 지침으로 요청합니다.

### `auto` 모드의 정확한 fallback 조건

최초 Interactions 요청에서 웹 검색 도구가 제공된 경우에 한하여 다음을 도구 호환성 오류로 봅니다.

1. 응답 상태가 `requires_action`인데 클라이언트가 실행할 `function_call`이 없는 경우
   (`unexpected_requires_action`; Google Search/Code Execution은 서버가 실행해야 함)
2. HTTP 400/422/500/501/503 오류에 **도구 관련 문자열**
   (`google_search`, `code_execution`, `tool`, `function_call` 등)이 명시된 경우

이때 동일 요청을 GenerateContent로 **한 번만** 다시 보냅니다. GenerateContent까지 실패하면
원래의 오류 처리 경로로 전달하고 추가 fallback은 하지 않습니다. 단순 타임아웃, HTTP 429,
모델 이름 오류처럼 도구와 무관한 실패, 정상 완료이지만 답변 내용이 기대와 다른 경우에는
API fallback을 실행하지 않습니다.

이미 로컬 함수 호출이 시작된 **후속 요청**에는 fallback을 허용하지 않습니다. 사용자 측에서
호출한 기능이 중복 실행되는 것을 막기 위한 제한입니다. 후속 요청은 기존에 사용한 API를
유지하며, `store=true`의 `previous_interaction_id`도 Interactions로 계속 처리합니다.
모드 변경은 새로운 턴부터 적용된다고 생각하면 됩니다. 기존 API가 실제 검색을 일부 수행한 뒤
비정상 응답을 반환했다면 fallback이 검색을 다시 실행해 과금이 중복될 수 있습니다.

### 연속 실패 시 임시 우회 (circuit breaker)

같은 프로세스의 Gemini 클라이언트에서 도구 호환성 실패가 **연속 2회** 발생하면, 5분 동안
웹 검색을 포함하는 **새 요청**은 Interactions를 시도하지 않고 GenerateContent로 전송합니다.
이후 새 요청에서 Interactions를 다시 시험하고, 정상 응답이면 실패 횟수를 초기화합니다.
수동 `interactions`/`generate_content` 모드에서는 회로 차단이 적용되지 않습니다.
상태는 **프로세스 메모리에만** 유지되므로 재시작하면 초기화되며, 다중 프로세스 간 공유하지 않습니다.

운영 중 문제가 재발하면 `GEMINI_SEARCH_API_MODE=generate_content`로 즉시 고정할 수 있습니다.
`Gemini Interactions search fallback` / `Gemini search API circuit opened` 경고 로그와
`unexpected_requires_action` 진단 코드를 확인하세요. `auto`가 실제 Gemini API 버그를 완전히
차단해 준다는 보장은 없고, 사용자의 실제 API 키로 혼합 도구 동작을 검증해야 합니다.

## 현재 정보의 신뢰 기준

현재 상태를 묻는 질문에서는 검색 결과의 게시·관측·발표 시점을 런타임 기준 시각과 비교하도록
지시합니다. 오래된 자료만 확인되면 이를 현재 값처럼 표현하지 않아야 합니다. 지역 정보는 사용자
또는 설정에서 주어진 지역만 사용하고, 사용자 위치를 추측하지 않습니다.

## Usage telemetry

`UsageLogger`는 freshness 정책을 결정하지 않고 호출 telemetry만 기록합니다.

`data/logs/usage.jsonl`의 각 API row에는 다음 필드가 기록됩니다.

- `web_search_used`: 해당 logical response에서 실제 검색을 사용했는지
- `web_search_calls`: 생성된 `web_search_call` output item 수

`discord-usage.jsonl`에는 한 Discord 응답에 딸린 모든 API 호출의 `web_search_calls` 합계가
기록됩니다. 사용자 메시지, 검색어, 검색 결과 URL은 usage telemetry에 저장하지 않습니다.

## Local web tools (experimental)

`WEB_SEARCH_BACKEND` and `URL_CONTEXT_BACKEND` are runtime choices: `native` (default, preserves previous behavior), `auto` (native if adapter supports it, otherwise local if configured), `local`, `off`. `CHAT_WEB_SEARCH=false` disables search regardless of backend but does not disable direct URL lookup. Local search needs startup secret `BRAVE_SEARCH_API_KEY`; missing key disables local search, with no implicit paid native fallback. URL lookup needs no API key. Select local explicitly to avoid using provider-managed web tools. Required local search is requested through trusted instructions (not guaranteed by a provider-specific forced tool choice). Both tools share the existing local-function executor. Results are untrusted data, not system instructions. External queries and URLs leave the bot's network; don't include private conversation data or secrets.

Local search uses Brave Web Search, returning up to five titles, URLs and snippets. Generic local URL fetch supports public HTTP(S) HTML/plain text over IPv4, default ports only; no JS, PDF, private networks, IP literals, login, cookies, proxies or credentials. A registered URL adapter may accept other content types for its fixed API/CDN hosts. DNS results are validated and used directly by the connector; redirect hops are revalidated against both the public-network policy and any adapter-specific host allowlist. The whole read_url call (including fallback and media downloads) has a 10-second timeout, at most 12 HTTP requests, at most 1 MiB per page/JSON response, and a shared 12 MiB download cap. Ordinary HTML output remains limited to 12,000 characters. No durable caching or detailed web telemetry yet; native usage counters do not count local tools. Paid API smoke test and production security/egress validation remain required. See https://api-dashboard.search.brave.com/api-reference/web/search/get.

### X/Twitter posts

The local `read_url` tool recognizes public X/Twitter status permalinks (including supported Fx/Vx embed aliases and photo/video path suffixes). It removes URL tracking parameters and queries the public [FxTwitter v2 API](https://docs.fxembed.com/api/introduction/) using only the numeric post ID. The original post, author, timestamp, quoted post, parent link and bounded media metadata are marked as untrusted evidence. If the API cannot provide a usable post, the official X oEmbed endpoint provides a text-only fallback; explicitly unavailable/deleted/protected posts are not retried through alternative services. oEmbed does not establish whether media, quotes or replies exist.

The optional `scope` argument defaults to `post` (the focal post and its quote). `thread` adds up to five surrounding posts; `conversation` also adds up to five replies from one page. Related posts are deduplicated, attribution is preserved, there is no automatic pagination, and the result identifies bounded or unavailable context. If the expanded lookup fails, the focal post is retained when possible. Non-X URLs support only the default scope.

For supported models, actual photos from the X CDN are transmitted as validated native image data; Gemini 3+ Interactions may also receive one bounded MP4, with a 30-second maximum processing window. OpenRouter requires affirmative image support from its public model catalog, OpenAI uses its explicit image-capable model list, and Gemini generateContent uses ordinary reference images. On other continuations or if MP4 is too large/unavailable, only a validated thumbnail (if supported) or metadata is returned. Each answer has a shared media budget of four delivered items, six download attempts, and 8 MiB of media across all URL calls; per-image and per-video limits are 4 MiB and 6 MiB. Downloads use only fixed X CDN hosts, never arbitrary externally linked media. Binary media is request-local and not serialized into tool JSON.


### YouTube video metadata (P0)

The local `read_url` adapter recognizes video permalinks on `youtube.com` (including watch, Shorts, live and embedded-video URLs), `youtu.be`, and YouTube's privacy-enhanced embed host. It normalizes the video ID to a canonical HTTPS watch URL and discards all other query/fragment data, including playlist and timestamp parameters. It requests only YouTube's public oEmbed JSON endpoint, without a YouTube Data API key, login, script execution, or playlist traversal. Returned iframe markup is used only for identity validation; it is never executed or forwarded.

P0 returns the title, channel name/link and thumbnail metadata, identified as untrusted metadata rather than a transcript or observed video content. If the active provider explicitly supports image input, the thumbnail is downloaded only from an allowlisted YouTube thumbnail CDN and validated/sent through the existing shared media budget. Missing, unsupported or failed thumbnails leave the metadata available. Unavailable or non-embeddable oEmbed results are reported as unavailable without trying alternate access. Only the default scope is supported.

The adapter does **not** retrieve the description, duration, statistics, comments, captions, audio or video content in P0. Native video understanding, timestamp handling and any expanded metadata API are separate work. No new settings or dependencies are needed.


URL lookup tools are offered on every answer whenever the resolved URL backend is enabled, including when web search is disabled or the link appears only in reply/history context. Invocation is optional; the existing web-search required policy is unchanged.

### Runtime budgets

- `WEB_TOOL_MAX_CALLS` (default 4, 1–64) counts combined local search and URL fetch attempts per answer, including unsuccessful attempts. Once the final attempt begins, both web schemas become unavailable. While the tool loop is still active, additional structured calls to either function return `web_call_limit` without an external request. Other local tools stay available and native tools have their own limits.
- `LOCAL_TOOL_MAX_ROUNDS` (default 4, 1–16) bounds local function execution rounds per answer, including history and lore. A round may contain several calls. The final model request drops tools and tool-specific instructions and retains the results already gathered. The [Discord output guard](local-function-tools.md#registry-and-execution-boundary) can regenerate that answer once with tools disabled.

Both settings are available in Dashboard → Runtime Config → Search & Tools and `/config set`. A change takes effect on subsequent turns, without resetting in-flight budgets. No unlimited mode is provided; HTTP timeout, response size and redirect limits remain unchanged.
