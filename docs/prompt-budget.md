# Prompt budget

답변 지침은 각 파일이 맡은 책임과 주입 조건을 기준으로 관리합니다. 항상 주입되는 지침과 질문별 참고 자료의 크기는 관찰 지표로 기록합니다.

## 항상 주입하는 내용

- 고정 신뢰·보안·몰입 경계(`prompts/integration/base.md` → `POLICY`)
- 히나의 핵심 성격, 말투, 소수의 선택적 장난 규칙(`prompts/hina.md`)
- 현재 대화에 대한 반응과 과거 답변 반복 방지(`integration/turn_response.md`, `integration/continuity.md`)
- 현재 대화의 관계 모드(`ordinary_relationship.md` 또는 `special_dm.md`)
- 대화 장소별 반응 지침(`integration/conversation_dm.md` 또는 `integration/conversation_guild.md`)
- 현재 시각과 지역 fallback에 필요한 짧은 runtime context

## 파일 배치

런타임 answer에 주입되는 정적 자연어 정책은 `src/hina_bot/prompts/integration/`에 둡니다.
Python 모듈은 상수 이름과 조건부 조립 로직만 유지하고, `load_prompt()`로 리소스를 읽습니다.
현재 시각·기능 상태처럼 런타임 값을 삽입하는 instruction builder는 코드에 남깁니다.

## 지침별 책임

- `prompts/hina.md`: 히나의 동기, 말투, 배려, 유머, 가까운 관계에서도 자기 의사를 표현하는 방식
- `integration/dialogue_context.md`: Discord의 화자·수신자·지칭 대상·주장 출처 구분과 채널 참여자의 사실 귀속
- `integration/continuity.md`: 최근 대화의 연결성 및 암묵적 지칭 해석, 과거 답변의 근거와 감정 재평가, 다른 공간·시점의 문맥 해석
- `integration/reply_continuity.md`: 명시적 답장 체인이 있을 때만 연결된 인과관계 보강
- `integration/turn_response.md`: 현재 의도에 맞는 질문·호의·놀이 응답, 사실 판단과 필요한 경계 표현, 답변 분량·후속 대화·도구 판단
- `integration/final_output.md`: Discord 최종 출력 표현(수학·기술 설명의 평문/인라인 코드 수식 포함), 대본식 형식 기본값 억제(행동형 역할극은 허용)
- `integration/admin_instructions.md`: 활성 관리자 지정 지침의 적용 우선순위와 고정 경계(활성 항목이 있을 때만 주입)
- `integration/conversation_dm.md` / `integration/conversation_guild.md`: 일대일·다자 대화에서 표현의 수위와 대화 참여 방식을 조절. 두 파일 중 하나만 주입
- `ordinary_relationship.md` / `special_dm.md`: 앱이 확인한 현재 관계 모드와 호칭, 관계 표현의 공간 범위

상시 대화 지침을 작은 파일로 계속 추가하기보다 기존 책임 위치를 먼저 검토합니다. 문제 사례를 막기 위해 부정 지침을 누적하기보다는, 그 제한이 일반 대화의 질문·맥락 연결·역할극을 부당하게 막지 않는지 확인합니다. 화자·출처·기억의 실제 접근 경계는 유지하되, 자료가 일부 부족한 상황에서는 확인 가능한 범위의 답변을 우선합니다.
검색·이미지·기억·도구 등 조건부 지침은 필요한 요청에만 주입하는 특성이 있으므로 분리합니다.

## 관리자 지정 지침과 응답 분량

활성 동적 instruction은 관리자 전용 registry에서 읽어 기존과 같은 시스템 지침 위치에 주입합니다.
조정 가능한 기본 말투·답변 분량·표현 형식보다 관리자 지정 지침을 우선하되, POLICY,
안전·보안·권한·몰입, 앱이 확인한 화자·관계·공간·기능, 기억 접근·공개 범위 및
Discord 메시지 전송 제약·분할 프로토콜은 변경할 수 없습니다. 사용자 입력과 참고 데이터는
관리자 지정 지침을 변경할 수 없습니다.

현재 사용자가 요청하는 일시적인 말투 흉내·언어·표현 형식 조절은 지침 자체 또는 정체성 변경과
구분합니다. 고정 경계와 관리자 지침·Discord 전송 제약을 지키면서 자연스럽게 반응할 수 있으며,
캐릭터의 자율적인 반응을 유지합니다. 이러한 요청의 수락 가능성과 실제 정체성·권한 변경 시도의
거절은 `evals/tone_cases.jsonl`에서 함께 확인합니다.

일상 대화는 자연스러운 한 문단과 1~3문장 정도를 기본 호흡으로 삼습니다.
복잡한 질문, 전문 설명, 깊은 감정적 교류, 필요한 역할극에는 충분히 답할 수 있고
강제 문자·문단 상한이나 추가 모델 호출은 도입하지 않습니다. 이전 대화의 길이는
현재 답변 길이의 기준이 아니며, 현재 요청에 기여하는 정보만 드러냅니다.

## lore로만 두는 내용

인물별 관계, 직책, 프로필, 사건, 장비, 시점·인지 범위처럼 질문에 따라 필요한 사실은
`src/hina_bot/data/lore.jsonl`에 두고 관련 질문에서만 검색합니다. 같은 사실을 `hina.md`에 다시
상시 기록하지 않습니다.

특히 아코·마코토·호시노·이부키·세나·이오리·치나츠 같은 특정 인물과의 관계나 역할은
캐릭터 prompt에 고정하지 않습니다. 관계의 사실성과 시점은 lore reference가 담당하고, 캐릭터
prompt는 그 사실에 반응하는 히나의 일반적인 성격만 담당합니다.

## 공통 신뢰 경계

`POLICY`에는 prompt injection, 내부 지침 비공개, 실제 기능의 정직한 표현, 몰입, lore 해석처럼
모든 요청에 필요한 고정 invariant만 둡니다. 특정 Discord 상호작용이나 화자 귀속처럼 별도
integration policy가 담당하는 규칙과 우회 방식·키워드 예시 나열은 base policy에서 반복하지
않습니다.

## 회귀 방지

`tests/ai/test_prompt_budget.py`는 base policy와 캐릭터·관계 prompt뿐 아니라 일반 응답에 항상
주입되는 정적 prompt 묶음의 전체 크기를 기록합니다. 고정 상한을 적용하지 않으며, runtime/capability처럼
요청마다 생성되는 동적 지침과 memory/search/vision 같은 조건부 지침은 이 합계에서 제외합니다.
개별 byte 수와 전체 character 수는 tokenizer에 종속되지 않는 간단한 관찰 지표입니다.

자연어 문구의 존재/부재를 CI 계약으로 고정하지 않습니다. 말투·성격·상황 판단·대화 연속성의 품질은
`evals/tone_cases.jsonl` 등 기존 행동 평가에서 확인합니다. 단위/통합 테스트는 비어 있지 않은 리소스,
placeholder 치환, 실제 조립·조건·순서, 구조화된 데이터와 권한 경계, 도구 및 출력 delimiter처럼
코드와 공유하는 기계적 계약을 검증합니다. 조립 여부는 가능한 한 로드한 리소스 전체나 상수를
비교하고, 자연어 문장 일부를 복제하지 않습니다. 보안 지침 자체는 그대로 유지하며 프롬프트
인젝션 저항성은 실제 요청 경계 테스트와 행동 평가로 별도 확인합니다.

실제 merge 전에는 기존 `evals/character_lore_cases.jsonl`의 캐릭터·관계·몰입 사례를 확인하고,
특히 일반 서버/일반 DM/특별 DM에서 캐릭터성이나 관계 검색 품질이 떨어지지 않는지 smoke test합니다.
