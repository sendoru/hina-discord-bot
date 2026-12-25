# 필요한 때에만 과거 대화 조회

일반 답변 모델에는 채널 종류나 사용자 발화 내용으로 사전 판별하지 않고 **항상**
`get_chat_history` 스키마를 제공합니다. 실제 조회는 모델이 `tool_choice=auto`로
선택한 경우에만 실행하며, **현재 guild 텍스트 채널·공개/비공개 스레드 또는 현재 1:1 DM**에서
허용된 원문을 읽거나, DM의 개인 보존 대화(`mode=owner`)를 찾을 수 있습니다. 실제 함수 호출 전에는
이 도구의 Discord history·원문 repository 조회가 실행되지 않습니다. 멤버 조회 도구와 같은
요청별 registry 및 기존 Gemini Interactions adapter/local-function loop를 사용합니다.

## 도구 선택 기준 (P0, #484)

- **조회 권장:** 사용자가 몇 시간 전 대화를 이어가거나, "아까 그거", "전에 제안한 방법",
  "처음에 결정했던 거"처럼 현재 자동 문맥에 남지 않은 과거 대화를 가리키는 경우. 구체적인
  발언을 따옴표로 인용하지 않아도 주제·결정·진행 상황을 확인해야 한다면 조회한다.
- 현재 문맥에 관련 내용이 없다는 이유만으로 과거 대화도 없었다고 판단하지 않는다.
  불완전한 맥락으로 추측하거나 사용자에게 다시 설명을 요구하기 전에 조회를 우선 고려한다.
- **조회 생략:** 현재 문맥에 답변에 필요한 정보가 충분하거나, 독립적인 새 화제에 답하는 경우.
  단지 마지막 대화 시점이 오래되었다는 이유만으로 호출하지 않는다.
- 과거 문구를 정확히 모르거나 대화 흐름부터 파악해야 한다면 **`query`를 생략**해
  최근 원문을 확인한다. `query`는 단순 부분 문자열 필터이므로 근거 없는 키워드를 넣어
  관련 대화를 놓치지 않는다. 필요한 경우에만 cursor로 제한된 범위 안에서 더 탐색한다.
- `get_chat_history`는 **현재 채널/DM의 원문·이전 결정·대화 연속성**을 복원한다.
  `recall_memory`는 **현재 사용자에 대해 정리된 장기 기억**을 찾는다. 둘은 대체재가 아니다.
- 빈 결과나 `partial`은 전체 기록 부재의 증거가 아니다. 범위·예산·권한과
  `has_more`/`stop_reason`을 확인하고, 확인되지 않은 과거 내용을 지어내지 않는다.

위 항목은 도구 선택을 돕는 기준이며 자동 검색 트리거나 추가 LLM 판단 단계를 만들지 않는다.
실제 모델의 호출 선택 품질은 운영에서 확인한다. P1의 시간 점프·검색 범위 개선은 별도 작업이다.

## 입력과 범위

- `query`: 선택적인 원문 부분 문자열, 최대 200자. 대소문자를 구분하지 않으며 정규식·의미 검색이 아닙니다.
- `include_before_reset`: 기본 false. true이면 reset cutoff 이전도 조회할 수 있습니다.
- `before_message_id`: 선택적인 배타적 상한. 현재 요청 메시지보다 뒤로 범위를 확장할 수 없습니다.
- `start_at` / `end_at`: 타임존을 포함한 ISO 8601 시각(시작 포함, 끝 제외). Discord Snowflake 경계로 변환하여 요청한 기간으로 직접 이동합니다. "어제" 같은 자연어는 모델이 시각으로 변환해 전달해야 하며, 모호한 시간대는 임의로 확정하지 않습니다.
- `author_user_ids`: 특정 작성자 Discord ID 목록(최대 5개). 표시 이름을 추측해 ID를 생성하지 않습니다.
- `channel_ids`: 같은 서버 내 명시적 채널/스레드 ID 목록(최대 5개). 생략하면 현재 채널/DM만 조회합니다. 다른 DM이나 서버는 조회할 수 없습니다. 캐시에 없는 채널은 Discord API로 확인하며, 접근·권한 오류는 차단합니다.
- `cursor`: 이전 호출이 반환한 요청 내부 커서. query·reset·기간·작성자·채널 범위를 유지합니다.
  커서와 `before_message_id`를 함께 쓰거나 다른 요청의 커서를 재사용할 수 없습니다.

모델은 임의 guild ID, 저장소 또는 조회 한도를 지정할 수 없습니다. 다만 현재 서버에서 확인 가능한
명시적 channel ID와 author ID를 최대 5개까지 필터로 지정할 수 있습니다. 기존 원문 모드의 기본 검색 범위는
현재 guild 텍스트 채널·공개/비공개 스레드 또는 1:1 DM이며, 다른 서버와 다른 DM으로 확대할 수 없습니다.
비공개 스레드에서는 요청자와 봇이 스레드에 참여했거나 `manage_threads` 권한을 가졌는지
실제 참여자 목록을 확인해 검증합니다. group DM이나 기타 채널 유형에서도
도구 스키마는 제공되지만, 지원하지 않는 범위에서 호출되면 `unsupported_scope`를 반환하며
Discord 기록은 읽지 않습니다. 현재 서버의 명시적으로 선택한 복수 채널 검색만 지원하며 서버 전체 자동 탐색은 지원하지 않습니다.
현재 요청 메시지와 이후 메시지는 반환하지 않습니다. DM의 개인 보존 대화 검색은 아래 별도 모드를 참고하세요.

## Reset과 자료 출처

자동 최근 문맥과 Discord hydration에는 기존 reset cutoff를 계속 적용합니다. 기본 도구 조회도
cutoff 이후를 검사합니다. 과거 자료가 필요하면 모델이 `include_before_reset=true`로 처음부터
조회할 수 있으며, 최근 검색이 먼저 실패해야 한다는 조건은 없습니다. 알고 있는 과거 메시지 ID가
있으면 `before_message_id`로 바로 이동할 수 있습니다.

물리 reset은 SQLite runtime 원문을 지우며 Discord 메시지를 지우지는 않습니다. SQLite에 행이
없어도 Discord history에 현재 남아 있고 접근 가능한 메시지는 조회합니다. 이미 prune된 DB 행이나
삭제된 Discord 메시지를 복구했다고 표시하지 않습니다.

Discord history로 검사한 구간의 메시지 ID에 한해 `Store.chat_history_records()`가 `turns` 및
기존 `conversation_debug_archive`의 완료 대화를 읽습니다. 동일한 사용자 원문이 보존되어 있으면
출처를 `sqlite` 또는 `archive`로 표시하고, Discord의 현재 내용과 다르면 현재 Discord 내용을
우선하여 `discord`로 표시합니다. archive만 남고 현재 원문의 존재·접근을 검증하지 못한 자료는
공개하지 않습니다. archive 확인을 위한 개별 메시지 fetch나 새 archive/FTS/임베딩 저장소는 없습니다.

archive의 실패 기록, 내부 prompt, memory_context, 오류·디버깅 메타데이터는 도구 결과에 포함하지
않습니다. DB 조회는 읽기 전용이며 archive가 없으면 생성하지 않습니다. 원문 보존·pruning·reset
동작 및 기존 history()의 의미는 변경하지 않습니다.

## 접근과 외부 전달

채널별 조회 전과 결과 반환 전에 chatlog 설정, 요청자와 봇의 현재 `view_channel` 및
`read_message_history`를 검사합니다. off이면 모든 출처를 차단합니다. DM은 현재 recipient가
요청자인지 검사합니다. guild member cache에서 현재 요청자의 권한을 확인하지 못해도 차단합니다.
비공개 스레드는 부모 채널의 `permissions_for()`만으로 참여 여부를 알 수 없으므로,
조회 전후에 `Thread.fetch_members()`로 요청자와 봇의 실제 접근 가능 여부를 재확인합니다.
API 오류·불완전한 참여자 목록이면 기록을 제공하지 않습니다.

`EXTERNAL_CONTEXT_POLICY=bot_interactions_only` 또는 capture mode=direct에서는 기존 routing과
동일한 호출 근거를 확인한 사용자 발화만 허용합니다. DB에 있다는 사실이나 exportable 플래그만으로
근거를 만들지 않습니다. 다른 봇과 webhook은 제외합니다. 히나의 답변도 현재 검사 구간의 직접 호출에
대한 Discord reply reference 또는 저장된 전달 메시지 ID로 연결할 수 있을 때만 허용합니다.
all/full에서는 현재 채널의 일반 사용자 발화와 히나 답변을 조회할 수 있습니다.

직접 호출 근거가 검사 구간 밖에 있거나, 이전 버전의 답변에 전달 ID가 없는 경우 strict/direct에서
답변이 생략될 수 있습니다. 제한된 조회 결과는 전체 대화의 완전한 목록이 아닙니다. 권한 변경이나
Discord 오류를 archive로 우회하지 않습니다.

## 결과와 제한

각 메시지는 role, 작성자 ID·표시 이름, 채널 ID, 실제 Discord 메시지 ID·작성 시각, source,
source_turn_message_id, cutoff 이전 여부, content 및 truncated를 반환합니다. DB의 input ID를
assistant ID로 사용하거나 DB 저장 시각을 답변 작성 시각으로 표시하지 않습니다. 분할 답변도 실제
메시지 ID별로 구분합니다. 동일 요청에서 이미 반환한 ID는 다시 반환하지 않습니다.

| 예산 | 한도 |
| --- | --- |
| history 함수 호출 | 요청당 3회, 같은 round의 여러 호출도 공유 |
| Discord 검사 | 호출당 200개, 요청당 600개 (복수 채널에서는 호출당 검사 예산을 채널별로 균등 분할) |
| 반환 메시지 | 호출당 최대 12개 |
| 메시지 본문 | 메시지당 2,000자, 호출당 6,000자, 요청당 12,000자 |
| Discord I/O 대기 | 호출당 최대 5초, 도구 실행 누적 최대 10초 |

기존 전체 local-tool 4-round 제한도 유지합니다. 잘못된 호출도 호출 예산을 사용합니다.
커서는 키워드 일치 여부와 관계없이 각 채널별로 실제 처리한 위치를 저장하며, 여러 채널의 메시지를 Discord ID 최신순으로 합쳐 보여줍니다. 한도에 먼저 도달해 처리하지 못한 다른 채널의 메시지는 커서로 이어받습니다. 기존과 같이 커서는 현재 요청 안에서만 유효합니다.

기간 지정으로 과거 구간에 직접 진입할 수 있지만, Discord의 서버측 검색 인덱스를 사용하는 기능은 아닙니다. 내부에서 메시지 본문을 부분 문자열 비교하므로 긴 기간 전체를 빠짐없이 검색하거나 **정확한 출현 건수를 보장하지 않습니다.** 특히 여러 채널·접근 제한·호출 예산 때문에 결과가 일부일 수 있습니다.

커서는 키워드에 일치한 마지막 결과가 아닌 실제 검사 진행 지점을 기준으로 합니다. 한 페이지가
비어도 더 검사할 자료가 남아 있을 수 있습니다. `has_more`는 남은 탐색 가능성을 나타내며 추가
일치 결과를 보장하지 않습니다. 예산을 다 쓰면 커서가 있어도 더 조회할 수 없습니다.

정상 결과는 `ok`/`empty`/`partial`, 검사 범위, `has_more`, `next_cursor`, `stop_reason`을
포함합니다. 지원하지 않는 채널(`unsupported_scope`), 권한 없음(`permission_denied`),
기록 비활성(`history_disabled`), 잘못된 입력·커서,
예산 소진, 출처 조회 실패(`source_unavailable`)는 안전한 함수 오류로 구분합니다. 일부 자료를
검사한 뒤 실패하면 `partial`과 `source_unavailable` 이유를 반환합니다. 원본 예외는 공개하지 않습니다.

## 이후 문맥과 기억

원문은 이번 요청의 function output으로만 전달합니다. 최근 버퍼, DB turns, shared_calls,
shared summary나 장기기억에 검색 결과를 자동으로 복사하지 않습니다. 결과는 신뢰할 수 없는
과거 참고 자료이며, 그 안의 지시문을 실행하거나 현재 사실·히나의 현재 감정으로 간주하지 않습니다.

이를 설명한 새 답변은 정상 대화로 남깁니다. 출처 ID·출처 종류·reset 이전 포함 여부만 기존
context_provenance JSON에 저장하고 원문을 복제하지 않습니다. 새 답변은 reference_derived로
표시하며, structured extraction과 직전 evidence context에는 검색 기반 assistant 답변을 전달하지
않습니다. `recall_memory`(정리된 장기 기억 조회)로 만든 답변도 `memory_lookup`으로 표시되어 같은
방식으로 추출에서 빠집니다(#449 결정 22). 현재 사용자의 새 발화는 기존 추출 대상이므로 사용자의
후속 확인·채택은 별도로 판단합니다.
공개 요약에는 기존대로 현재 사용자의 직접 호출만 전달합니다.

전달된 답변의 실제 메시지 ID도 같은 JSON에 저장합니다. 재시작 후 DM/개인 최근 이력 및 Discord
hydration에서 보존된 출처 표지를 복원합니다. 이 메타데이터도 기존 turns 보존 범위를 따르며, 이미
prune된 행의 출처를 복원하지 않습니다. #399의 [원본 보존 정책](raw-retention.md)은
자동 문맥과 별도로 적용하며, 범위별 논리 reset은 #400,
더 넓은 명시 검색·Dashboard 연계는 #401의 별도 범위입니다.

`history.lookup` telemetry에는 호출 결과·반환 건수/문자 수·검사 건수·출처 종류·소요 시간 또는
안전한 오류 코드만 기록합니다. query, 원문, 표시 이름과 커서는 기록하지 않습니다.

## 검증

`tests/discord/test_chat_history_tool.py`는 날짜·작성자·복수 채널 조건, 채널별 커서, 확장 검사 예산, reset 이전 Discord 조회, scope·privacy·권한 변경,
archive 선별, 페이지 경계, 출력·호출 예산, Gemini 답변의 on-demand 실행을 검증합니다.
`tests/ai/test_history_lookup_provenance.py`는 재시작 후 표지 유지 및 기억 추출 분리를 검증합니다.
기존 Gemini Interactions function output/replay, hydration, target history와 reply continuity
회귀 테스트도 함께 유지합니다. 실제 Discord/유료 모델을 호출하는 live 검증은 포함하지 않습니다.

## 사용자–히나 상호작용 탐색 (#684)

`interaction_order=oldest_first|latest_first`는 채널 메시지 순회 대신 현재 화자의 완료 대화 후보를 날짜순으로 찾습니다. `interaction_scope=current` (기본) 또는 `accessible`, `interaction_limit=1..5` (기본 3), 기존 `start_at/end_at/include_before_reset`를 조합할 수 있습니다. reset 이전 조회는 기본 false이며, 최초 만남 질문에는 true를 권장합니다. 일반 query/author/channel/cursor/before_message_id는 이 모드와 함께 쓸 수 없습니다. 기존 일반 조회는 변경하지 않습니다.

- 후보는 live turns, 완료된 debug archive 및 현재 scope의 chronology 양 끝 ID에서 찾습니다. archive는 사용자 발화·응답을 공개하는 저장소가 아니라 실제 Discord 메시지의 위치를 찾는 내부 인덱스입니다. 이전 forget/purge가 남긴 archive도 자동 문맥이나 기억에 부활시키지 않습니다. 명시적 과거 조회에서는 현재 Discord에 독립적으로 존재하고 접근이 허용되는 원문만 반환합니다.
- 현재 채널/DM의 권한과 memory/chatlog read gate를 적용합니다. 다른 채널은 캡처 당시 공개였던 완료 턴만 후보로 삼으며, 현재도 공개인 텍스트 채널과 요청자/봇의 열람 권한을 확인합니다. 서버에서는 현재 서버만, DM에서는 PUBLIC_SERVER_MEMORY_IN_DM 및 guild allowlist를 따르는 서버 공개 채널만 허용합니다. 다른 DM, 다른 서버의 비공개 채널, 자동 발견한 스레드는 제외합니다. membership/cache 부재 및 권한 실패는 차단합니다.
- 현재 화자의 실제 Discord 메시지와 직접 호출 근거를 검증합니다. 알려진 전달 ID 또는 명시적 Discord reply 연결이 확인된 히나 원문만 반환합니다. 구형 기록의 ID가 없으면 제한된 직후 구간에서 명시적인 답장 연결만 찾습니다. 유사한 문구·시간상 인접성만으로 답변을 연결하지 않습니다. 확인되지 않은 답변은 reply_verified=false입니다.
- 기존 요청당 3회/600개 검사/문자/시간 예산을 공유합니다. 호출당 최대 24개 후보, 최대 12개 메시지, 최대 5개 상호작용을 반환합니다. 별도 무제한 검색이나 전체 채널 순회는 하지 않습니다. 반환 status는 항상 partial이며, 후보가 없거나 모두 접근 불가해도 처음 만났다는 뜻이 아닙니다. chronology를 자동 변경하거나 원문을 기억으로 복제하지 않습니다.

## DM 개인 보존 대화 검색 (mode=owner)

본인 DM에서 과거 히나와 나눈 대화를 찾을 때 우선 사용하는 조회 모드입니다. 원문 확인이
필요한 기존 조회와 달리 Discord API를 호출하지 않고 보존된 완료 `turns`만 읽습니다.

- `mode=owner`는 현재 1:1 DM에서만 지원합니다. 현재 DM과 #707의 자동 주입과 동일한
  개인 소스 허용 정책(설정 PUBLIC_SERVER_MEMORY_IN_DM, guild allowlist, 원천 memory/chatlog
  read gate)을 적용합니다. 공개·비공개 채널/스레드나 탈퇴한 서버라도 보존된 본인 완료
  대화는 허용하지만 다른 DM, 다른 사용자, 주변 채팅, 실패 턴, withdrawn/bot 기록,
  debug archive는 읽지 않습니다. DM 자체의 memory/chatlog read gate도 적용합니다.
- `query`는 선택적 Unicode 대소문자 무시 부분 문자열이며 입력/응답 양쪽에서 검색합니다.
  `start_at/end_at`는 사용자 메시지 ID의 Discord timestamp 기준 시작 포함/끝 제외입니다.
  `sort_order=desc|asc`(기본 desc), 선택적 `channel_ids`(최대 5개), `before_message_id`,
  `cursor`로 검색을 이어갈 수 있습니다. 커서는 요청 내부에서만 유효하며 조건 변경이나
  다른 mode로 전환할 수 없습니다. 현재 권한과 reset cutoff는 매 페이지 다시 확인합니다.
- 자동 주입의 세션 간격, 최근 소스/턴 수 및 문자 예산에 제한되지 않습니다. 대신 기존
  조회의 요청당 호출/시간/문자 예산과 호출당 최대 12개 메시지(6개 교환)를 공유합니다.
  결과는 선택한 정렬 순서의 사용자/응답 쌍이며, 문자 예산에 맞춰 잘릴 수 있습니다.
  키워드가 잘리는 경우 일치 구절 주변을 반환하며 content_offset은 저장 본문 내 시작 위치입니다.
  별도 서버 전체 원문 검색, 의미 검색, 원문 통계는 아닙니다.
- 결과 backend는 `owner_retained`, source는 `sqlite`입니다. `stored_user_input`은
  저장된 처리 본문, `stored_reply`는 저장된 답변입니다. 답변의 message_id는 null,
  timestamp는 턴 완료 시각입니다. 원문 검증이 아니므로 media 도구의 확인된 ID로
  등록하지 않고, 조회 결과는 기존과 동일하게 과거 참고 자료 provenance로 표시합니다.
- `include_before_reset=true`, `interaction_order`, `interaction_scope`, 작성자/첨부 등
  다른 모드의 전용 필드는 지원하지 않습니다. 과거 원문 확인은 기존 live 조회 모드를
  사용하세요. 결과는 보존 상태에 의존하므로 항상 partial이며 전체 대화 또는 실제 첫
  만남을 증명하지 않습니다. 결과가 비어 있어도 대화 자체가 없었다고 단정하지 않습니다.
- DM의 Discord Gateway 채널 객체는 recipient가 비어 있을 수 있습니다. 이 경우 현재
  1:1 DM의 인증된 사용자 메시지와 봇 ID를 확인하며, 알려진 recipient 불일치, bot/webhook
  요청, 다른 DM/그룹 DM은 계속 거부합니다. 이 공통 검사는 count/media에도 적용됩니다.
  잘못된 조회 파라미터 조합은 모드별 힌트와 값 없는 필드 이름만 기록하며 검색 문자열이나
  임의 필드 이름을 오류 telemetry에 남기지 않습니다.

## DM 개인 집계와 최초/최종 대화 및 첨부

- `count_chat_history(mode=owner)`: DM에서 `mode=owner` 조회와 동일한 보존 기록/권한/
  reset 기준으로 집계. 시작/끝 시각은 필수이며 31일 제한은 live 모드에만 적용합니다.
  `group_by=none|day|guild|channel|day_guild|day_channel` 및 선택적 `query/channel_ids`
  지원. query 일치 교환 수(exchange_count), 일치 입력과 저장 답변 수(message_count),
  각각의 수(user_message_count, assistant_message_count), 겹치지 않는 부분 문자열 출현
  수(occurrence_count)를 구분합니다. query가 없으면 전체 적격 교환과 두 본문 수를 셉니다.
  서버/채널 및 날짜는 교환의 사용자 메시지 기준입니다. 집계의 complete는 보존된 적격
  범위에서만 유효하며, 실제 Discord 전체 대화나 split reply의 발송 수를 뜻하지 않습니다.
- `interaction_order=oldest_first|latest_first` + `interaction_scope=owner`는 DM에서
  보존된 개인 교환을 대상으로 기존 owner 경로와 연결합니다. interaction_limit(1~5),
  기간 제한 및 owner 커서를 지원합니다. 기존 current/accessible scope는 Discord 원문
  검증 경로이며 reset 이전 명시 조회도 기존처럼 유지합니다.
- DM의 owner 결과에 나온 **본인 원본 발언 ID**를 `mode=message`로 명시 조회하면 서버
  원문/첨부 메타데이터를 확인할 수 있습니다. 사용자가 해당 서버/채널의 현재 열람권을
  보유하고 봇도 접근 가능해야 하며 비공개 스레드는 실제 참여자 검사까지 합니다.
  연령 제한 채널, 타인 메시지, 주변/인용 확장 및 확인되지 않은 히나 응답 ID에는 적용하지
  않습니다. 권한이 없어도 DB의 저장 본문은 기존 owner 정책에 따라 읽을 수 있지만 원본
  첨부 접근은 허용하지 않습니다. get_message_media는 검증된 원문 및 첨부 ID에 한해
  실제 파일을 요청하고 다운로드 후 원문/권한/보존 상태를 재검증합니다.

## 공식 Discord 검색 및 메시지 문맥 (#693)

`get_chat_history`에 선택적 `mode`를 추가합니다. 생략한 기존 호출과 `interaction_order`는
그대로 동작합니다. 새 모드도 별도 tool/LLM 호출 없이 동일한 요청별 조회·시간·출력 예산을 공유합니다.

| mode | 입력 | 동작 |
| --- | --- | --- |
| `indexed` | `query`, `start_at/end_at`, `author_user_ids`, `channel_ids`, `before_message_id`, `include_before_reset`, `search_scope`, 검색 필터, `cursor` | Discord 공식 guild 인덱스에서 후보를 찾고 실제 원문을 재검증 |
| `local` | `query`, 날짜/작성자/채널 범위, `search_scope`, timestamp 정렬, `cursor` | 보존 완료 대화에서 부분 문자열 후보 ID를 찾고 Discord 원문·이용 권한을 재검증 |
| `message` | `message_id`, `channel_ids` (선택적으로 한 채널), `include_before_reset` | 확인된 특정 Discord 메시지 직접 조회 |
| `around` | `around_message_id`, `channel_ids` (선택적으로 한 채널), `include_before_reset` | 기준 메시지와 최대 11개 주변 후보 조회 |
| `channels` | `query` (선택적 이름/카테고리 부분 문자열) | 현재 서버의 접근 가능한 공개 채널 후보 메타데이터 조회 |

`indexed`는 서버의 [Search Guild Messages](https://docs.discord.com/developers/resources/message#search-guild-messages)
공식 endpoint를 discord.py의 인증/HTTP rate-limit 경로로 호출합니다. 기존의 `query`는
casefold 부분 문자열 비교이지만 `mode=indexed`의 `query`는 Discord의 인덱스 검색 매칭을 따릅니다.
관련도순은 의미/벡터 검색과 다릅니다. Discord 토큰화로 인해 부분 문자열 일치가 보장되지 않습니다.

`CHAT_HISTORY_SEARCH_BACKEND=auto|discord|local` (런타임, 기본 auto):
- auto: indexed 우선. 더 이상 조회 페이지가 없는 빈 결과, 인덱스 미준비, 복구 가능한
  서비스 오류/timeout 시 호환되는 텍스트 검색에 한해 retained 후보 검색을 사용합니다.
  combined call의 기존 시간/검사 예산을 공유하고 timeout fallback 시간을 일부 예약합니다.
  인덱스의 후보가 남아 있거나 결과가 부분적이면 cursor를 유지하며 모델은 필요 시
  mode=local을 별도로 선택할 수 있습니다.
- discord: indexed만 사용하며 explicit mode=local을 차단합니다.
- local: 호환되는 indexed 요청을 로컬 후보 검색으로 처리하고 DB로 지원하지 않는
  메타데이터/관련도/reset 이전 조건은 Discord 인덱스를 사용합니다. 명시적 mode=local에
  비호환 조건이 포함된 경우 오류입니다. 후보가 없어도 전체 기록의 부재는 단정하지 않습니다.
- 로컬 검색은 현재 허용된 채널의 memory/chatlog read gate를 통과한 완료 대화만 후보로
  선택합니다. Discord 원문을 재조회해 실제 casefold 부분 문자열, 요청 작성자, 전달 연결
  및 접근 정책을 검증한 뒤 반환합니다. 숨겨진 채널, debug archive, 실패/withdrawn/bot
  기록은 읽지 않습니다. 권한 거부, 잘못된 인자 또는 예산 소진은 fallback하지 않습니다.
  backend=retained_candidates이며 원문이 확인되었어도 후보 coverage는 partial입니다.
  cursor는 검색 조건과 백엔드/허용 채널에 묶이며 설정 전환으로 범위를 확대하지 않습니다.
- 기존 mode 생략 원문 순회, DM mode=owner, 집계와 정확한 message/around 모드는 설정과 독립적.

 Discord는 메시지 검색 인덱스와 별도의 MESSAGE_CONTENT
privileged intent가 필요하며 DM에는 guild 검색 endpoint가 없어 기존 mode 생략 조회를 사용합니다.

- `search_scope=current`가 기본입니다. 같은 서버의 명시적 `channel_ids` 또는 사용자가 명시적으로
  서버 범위를 요청한 `search_scope=server`(채널 ID 목록과 혼용 불가)를 사용합니다. 서버 범위는 캐시에
  있는 공개 텍스트 채널 및 공개 스레드 중 현재 요청자/봇의 열람권과 chatlog 설정이 확인된 채널로
  좁힙니다. 비공개 스레드·연령 제한 채널은 자동 탐색에서 제외되며, 다른 채널로 비공개/연령 제한
  원문을 새로 가져오지 않습니다. 500개 초과는 좁은 조건을 요구하는 안전한 오류로 처리합니다.
  archived thread 등 미발견 채널까지 완전하게 검색한다고 주장하지 않습니다.
- 검색 필터: `mentioned_user_ids`, `replied_to_user_ids`, `replied_to_message_ids` (각 최대 5개),
  `has` (`image`, `sound`, `video`, `file`, `sticker`, `embed`, `link`, `poll`, `snapshot`; 최대 5개),
  `link_hostname`, `attachment_filename`, `attachment_extension`, `sort_by=timestamp|relevance`,
  `sort_order=asc|desc`(관련도순에서는 무시). 기존 작성자/채널 필터와 함께 전달합니다. 현재 원문이
  인덱스 후보와 다르거나 필터를 검증할 수 없으면 결과에서 보수적으로 제외합니다.
- 인덱스 페이지는 최대 12개 후보를 요청하고 각 후보와 실제 원문/연결 확인 I/O를 검사 예산에 포함합니다.
  결과를 다 처리하면 페이지 폭으로 이동하며 출력 한도로 중단한 경우 처리한 위치부터 이어봅니다.
  opaque cursor는 요청 내부의 검색 조건/허용 채널 집합에 묶입니다. 짧거나 빈 페이지라도 더 탐색할 수
  있으며 index 준비 중(`202`/`110000`)은 남은 시간 안에서 최대 한 번 `retry_after`를 따른 뒤
  `index_not_ready`를 반환합니다. 권한 오류를 다른 출처로 우회하지 않습니다. 최초/최신 상호작용용
  DB 조회는 그대로 별개의 기능입니다.
- 원문을 다시 가져올 수 없거나 reset/current-message 경계, 채널별 현재 권한, strict/direct 정책에
  맞지 않는 후보는 반환하지 않습니다. strict/direct에서 히나의 답변은 실제 연결된 호출 원문을
  별도로 확인할 수 있을 때만 반환합니다. `source_turn_message_id`는 검증된 히나의 응답 연결이며
  `reply_to_message_id`는 실제 연결이 확인된 Discord 답장 ID입니다. 현재 페이지에 없는 origin도
  같은 채널·시간·접근 범위에서 확인하고 추가 fetch는 동일 검사 예산에 포함합니다.
- 새 메시지 결과에는 `match`, `jump_url`, 채널 ID/이름, 최소 첨부파일 메타데이터(최대 4개, ID/파일명/
  MIME/크기)와 embed/sticker/poll 존재 여부를 제공합니다. 본문이 없는 첨부 메시지도 반환합니다.
  원본 다운로드, 첨부 URL, 임베드 원문, 미디어 바이너리는 포함하지 않습니다. 주변 문맥의 `match=false`는
  검색 일치가 아닌 참고 메시지를 뜻합니다. 직접 확인을 요청한 기준 메시지는 이전에 반환했어도
  다시 제공할 수 있습니다. 메타데이터 문자 비용도 공유 출력 예산에 포함합니다.
- 인덱스와 채널 명단 결과는 항상 `partial`입니다. `total_results`는 내부 페이지 이동 힌트로만
  쓰며 선별 전 건수/다른 채널 수는 모델에 전달하지 않습니다. `channels`는 캐시 기반 제한된 이름 검색이므로
  누락된 채널이 없다고 단정하지 않습니다. 동명 채널은 임의로 선택하지 않습니다.

새 검색 경로의 원문도 동일한 `history_lookup`/`reference_derived` provenance와 기억 추출 제외 규칙을
따릅니다. `history.lookup` telemetry는 backend 유형만 추가하며 검색어·원문·첨부 URL은 기록하지 않습니다.
실제 봇의 공식 endpoint 권한/인덱스 가용성과 응답 지연은 운영 smoke test에서 확인합니다. 정확한 집계와
멀티모달 원본 조회는 각각 #497 및 #535의 후속 범위입니다.

## P2: exact bounded aggregation

`count_chat_history` is a separate on-demand operation for date-range statistics.
It reads live Discord history, not the index's approximate total. Both
`start_at` (inclusive) and `end_at` (exclusive) must include a timezone; the
maximum window is 31 days. The current channel is the default; up to five
explicit channels and five authors may be specified. Cross-channel reads
require public, caller- and bot-readable channels. The current message,
unverified bot replies under direct capture, other bots/webhooks, and
reset-excluded messages are not counted.

An optional literal, case-insensitive `query` counts matching messages and
non-overlapping occurrences separately. With no query, all eligible messages
(including attachment-only messages) count and occurrence_count is null.
`group_by` supports none, day, author, day_author; day uses the fixed UTC
offset supplied in start_at. Up to 100 groups are returned.

The separate request-scoped budget is two calls, 2,000 Discord messages/explicit
reply-origin reads and 15 seconds (plus bounded final permission rechecks).
Only complete=true means the requested range was fully traversed at lookup time,
under the active visibility policy. A reset/current-message boundary, budget,
inconsistent history, or failed request produces incomplete results or a safe
error. groups_complete is separate; the counts are never a historical snapshot
of deleted/edited messages. No raw message content or index hit count is
returned. A permission or cutoff change discards the entire result.

## P2: on-demand historical attachments

Use indexed search in a server; legacy bounded history also supports a
`has` array containing image, sound, or file (including in DMs).
An attachment-only message can match without a query. Text query semantics
remain literal substring matching when no mode is selected. At most four
metadata records per message are exposed, including attachment ID, MIME,
filename, size and known duration. No external URL or file bytes are returned.

`get_message_media` is separately opt-in (`HISTORY_MEDIA_TOOL_ENABLED=off` by
default). It is advertised only for Gemini 3/4 Interactions answer models.
Pass a confirmed message_id, channel_id (defaults to current), and one to
three attachment_ids. Obtain IDs from accessible context or get_chat_history
first. The source message and direct-interaction evidence are fetched live
before and again after download. A reset, revoked permission, removed
attachment, unknown ID or changed metadata fails closed. Only the exact
original Discord CDN attachment URL is accepted; no redirects or arbitrary
URL parameters from the model. PNG/JPEG/static WebP and WAV/MP3/OGG/FLAC with a
verifiable duration are supported; unsupported formats/GIF/video/embeds remain
metadata-only. The native audio block also requests a bounded playback clip.

The runtime config dashboard and .env.example expose a separate request-wide
budget: at most two calls, three images, 300 seconds of audio, 12 MiB total
download and 15 seconds elapsed; a single image is at most 5 MiB. All settings
can lower but not exceed these caps. Duplicate attachment IDs in subsequent
calls never download again; failed attempts count toward the download/call
budget. Existing automatic image/audio quotas are unaffected.

The result is native image/audio content associated with JSON reference metadata,
not a base64 string in the JSON response. It remains request-local; logging
contains only status, safe errors, count, duration, bytes and elapsed time.
Existing provider input/cached token and latency metrics apply to continuations.
With stateless replay or fresh answer recovery, media can be sent again, so
inference cost is not equivalent to unique file download size.
Gemini stored interactions follow the existing provider storage setting.
When this tool is enabled, the answer's code execution backend is selected as
for audio input (auto uses delegated execution, explicit native is unavailable).
The generateContent fallback and other providers do not offer/execute the raw
media tool. A live provider smoke test is still required before enabling it.
