"""Hot-reloadable runtime configuration backed by SQLite overrides."""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import (
    CODE_EXECUTION_BACKENDS,
    EXTERNAL_CONTEXT_POLICIES,
    GEMINI_SEARCH_API_MODES,
    GEMINI_SERVICE_TIERS,
    GEMINI_THINKING_LEVELS,
    HISTORY_SEARCH_BACKENDS,
    LOCAL_TOOL_ROUND_LIMIT,
    MODEL_ROUTING_MODES,
    OPENAI_REASONING_EFFORTS,
    PERSONAL_MEMORY_READ_MODES,
    RAG_MODES,
    SUPPORTED_MODEL_PROVIDERS,
    WEB_TOOL_BACKENDS,
    WEB_TOOL_CALL_LIMIT,
    Settings,
    canonical_memory_read_mode,
    canonical_rag_mode,
    parse_call_prefixes,
    parse_discord_id_set,
    parse_external_context_policy,
    parse_openai_effort,
    parse_openrouter_request_options,
    parse_pdf_scope,
    parse_pdf_transport,
)


@dataclass(frozen=True)
class RuntimeSettingSpec:
    attr: str
    env_name: str
    kind: str
    description: str = ""
    minimum: int | float | None = None
    maximum: int | float | None = None
    empty_allowed: bool = False
    choices: tuple[str, ...] = ()


_RUNTIME_SETTING_DESCRIPTIONS: dict[str, str] = {
    "history_search_backend": "서버 검색: auto는 Discord 인덱스 우선 및 보존 기록 fallback, discord는 인덱스만, local은 보존 기록 후보 검색 우선. DM 개인 기록 조회는 독립적입니다.",
    "history_media_tool_enabled": "Gemini Interactions 과거 이미지/음성 원본 조회 도구 활성화 (기본 off).",
    "history_media_max_calls": "답변 한 건의 과거 미디어 조회 최대 호출 수.",
    "history_media_max_images": "답변 한 건의 과거 이미지 최대 개수.",
    "history_media_max_audio_seconds": "답변 한 건의 과거 오디오 최대 누적 재생 시간(초).",
    "history_media_max_total_mb": "답변 한 건의 과거 미디어 다운로드 누적 최대 MiB.",
    "history_media_timeout_seconds": "답변 한 건의 과거 미디어 조회 누적 제한 시간(초).",
    "call_prefixes": "메시지 시작에서 히나 호출로 인식할 접두어 목록입니다. 순서가 유지되며 각 접두어는 최대 32자입니다.",
    "dm_always_reply": "DM에서 호출어·멘션 없이 보낸 일반 메시지에도 항상 답할지 정합니다.",
    "always_reply_channel_ids": "호출어 없이도 사람의 일반 메시지에 답하는 서버 채널 ID 목록입니다.",
    "public_memory_in_dm": "본인 DM에서 공개/비공개 서버에서 같은 사용자와 나눈 완료 대화를 자동 참고하거나 mode=owner로 조회할지 정합니다. 출처의 memory/chatlog 및 서버 허용 설정은 유지되며, Discord 원문의 열람 정책과는 별개입니다.",
    "external_context_policy": "외부 LLM provider로 보낼 수 있는 대화 문맥의 최종 프라이버시 경계를 정합니다.",
    "chat_web_search": "일반 답변의 웹 검색을 허용할지 정합니다.",
    "web_search_backend": "웹 검색 실행 방식입니다. local은 Brave API 키가 필요합니다.",
    "url_context_backend": "URL 조회 실행 방식입니다. auto는 native 우선, 미지원 provider에서는 local입니다.",
    "web_tool_max_calls": "한 답변에서 local 웹 검색과 URL 조회를 합산한 최대 실행 시도 횟수입니다. Native 도구에는 적용하지 않습니다.",
    "local_tool_max_rounds": "한 답변에서 모든 local function의 최대 실행 라운드 수입니다. 마지막 라운드 이후 도구 없이 최종 답변을 요청합니다.",
    "gemini_pdf_scope": "PDF 전송 범위: all 또는 answer,memory,knowledge,decisions 중 쉼표로 구분한 선택. decisions는 Native Gemini만 지원합니다.",
    "gemini_pdf_transport": "Gemini Native 및 PDF 지원 OpenRouter Gemini 입력 전송 방식. text가 기본, pdf는 통합 문서 변환을 사용합니다.",
    "rag_mode": "RAG 모드입니다. full(기본)은 검수된 정적 lore 전체를 compact 고정 문맥으로 보내고 runtime knowledge만 제한적으로 검색합니다. tool은 LLM이 필요할 때 search_lore를 호출해 정적 lore와 동적 지식을 로컬 키워드 검색합니다. decision은 메인 provider의 Decision 선택을 적용하고, off는 지식 검색을 끕니다.",
    "personal_memory_cross_scope": "서버에서 본인의 다른 공간 기억을 읽는 기본값입니다. off이면 직접 동의한 사용자만 허용합니다.",
    "server_memory_read": "서버 공유 기억의 응답 주입과 조회를 제어합니다.",
    "personal_memory_read_mode": "full은 허용된 개인 기억 전체, decision은 그중 선택된 기억을 사용합니다.",
    "community_lore": "community_meme 분류의 lore 항목을 런타임에서 사용할지 정합니다.",
    "model_routing_mode": "fixed 모델 하나를 쓸지, 요청 난이도에 따라 fast/smart tier를 고르는 adaptive routing을 사용할지 정합니다.",
    "provider": "전역 LLM provider입니다. 모델들과 함께 원자적으로 변경하며 진행 중인 요청은 기존 경로를 유지합니다.",
    "model": "fixed routing에서 사용할 기본 LLM 모델 이름입니다.",
    "answer_timeout_seconds": "일반 답변의 각 provider 요청 전체 데드라인(초)입니다. provider 재시도·관리형 도구 호출은 포함되지만 로컬 도구 후 새 요청은 별도 예산을 사용합니다. 출력 교정에는 적용되지 않습니다.",
    "decision_timeout_seconds": "메인 provider의 Decision의 lore·개인 기억 선택 요청 각각에 적용하는 데드라인(초)입니다. 두 요청은 병렬 실행하며, 시간 초과 시 기존 full fallback을 사용합니다. 일반 답변·출력 교정 타임아웃과 독립적입니다.",
    "output_repair_mode": "off: 비활성화, conservative: LLM 교정 우선·보수적 후처리, aggressive: 숫자형 인용 마커와 이스케이프 문자를 먼저 제거하고 필요할 때만 LLM을 호출합니다.",
    "output_repair_model": "교정에 사용할 모델입니다. auto는 현재 fast_model을 사용합니다. 기본 채팅 provider와 API 키를 공유합니다.",
    "output_repair_timeout_seconds": "출력 교정 API 호출의 데드라인(초)입니다. 시간 초과 시 각 모드의 deterministic 교정 결과를 사용합니다.",
    "fast_model": "adaptive routing의 fast tier에서 사용할 모델 이름입니다.",
    "smart_model": "adaptive routing의 smart tier에서 사용할 모델 이름입니다.",
    "output_tokens": "fixed routing에서 한 요청에 허용할 provider 공통 최대 출력 토큰 예산입니다.",
    "fast_output_tokens": "adaptive fast tier의 최대 출력 토큰 예산입니다. SMART_MAX_OUTPUT_TOKENS보다 클 수 없습니다.",
    "smart_output_tokens": "adaptive smart tier와 명시적 장문 요청에 사용할 최대 출력 토큰 예산입니다.",
    "memory_output_tokens": "장기 기억 요약·추출 요청에 사용할 최대 출력 토큰 예산입니다.",
    "routing_classifier_max_output_tokens": "semantic/web routing classifier 응답에 허용할 최대 출력 토큰 예산입니다.",
    "openrouter_request_options": "OpenRouter Responses request options (JSON).",
    "openai_reasoning_effort": "OpenAI fixed 추론 강도입니다. default는 모델 기본값을 사용합니다.",
    "openai_fast_reasoning_effort": "OpenAI fast 추론 강도입니다. default는 모델 기본값을 사용합니다.",
    "openai_smart_reasoning_effort": "OpenAI smart 추론 강도입니다. default는 모델 기본값을 사용합니다.",
    "gemini_thinking_level": "Gemini fixed routing에서 사용할 추론 강도입니다.",
    "gemini_fast_thinking_level": "Gemini adaptive fast tier에서 사용할 추론 강도입니다.",
    "gemini_smart_thinking_level": "Gemini adaptive smart tier에서 사용할 추론 강도입니다.",
    "gemini_store_interactions": "Gemini API 호출 저장의 전역 기본값입니다. 영역별 설정이 inherit일 때 적용됩니다.",
    "gemini_store_answer_interactions": "대화 답변의 호출 저장 설정입니다. inherit이면 전역 기본값을 사용합니다.",
    "gemini_store_memory_interactions": "기억 추출·요약 호출 저장 설정입니다. inherit이면 전역 기본값을 사용합니다.",
    "gemini_store_output_repair_interactions": "출력 후처리 호출 저장 설정입니다. inherit이면 전역 기본값을 사용합니다.",
    "gemini_store_knowledge_interactions": "지식 등록 호출 저장 설정입니다. inherit이면 전역 기본값을 사용합니다.",
    "gemini_service_tier": "Gemini 답변·기억·knowledge 호출의 서비스 등급입니다. flex는 비용을 줄이지만 지연과 실패율이 증가할 수 있습니다.",
    "gemini_search_api_mode": "Gemini 검색에 사용할 API 선택입니다. auto는 Interactions 우선·특정 도구 오류 시 GenerateContent 폴백, interactions/generate_content는 강제 모드입니다.",
    "code_execution_backend": "Gemini 코드 실행 방식입니다. auto: Answer PDF 설정 또는 오디오 입력은 delegated, 나머지는 native. native: 내장 도구만 사용(비호환 입력에서는 미제공). delegated: 필요할 때 별도 Gemini 계산 호출. 다른 provider는 기존 방식 유지.",
    "gemini_store_classifier_interactions": "semantic/web routing classifier 호출 저장 설정입니다. inherit이면 전역 기본값을 사용합니다.",
    "model_routing_smart_threshold": "채팅 routing score가 이 값 이상일 때 smart tier를 선택합니다.",
    "memory_routing_smart_threshold": "장기 기억 routing score가 이 값 이상일 때 smart tier를 선택합니다.",
    "channel_context_chars": "최근 서버 채널 문맥에서 외부 모델 요청에 사용할 본문 문자 수 상한입니다. 0이면 전달하지 않습니다.",
    "channel_related_context_max_chars": "현재 화자가 참여한 주변 대화(speaker_related)의 본문 문자 수 상한입니다. 0이면 자동 포함하지 않습니다. 전체 채널 예산과 주변 발화 배분 한도도 적용됩니다.",
    "channel_related_context_max_messages": "현재 화자가 참여한 주변 대화(speaker_related)의 메시지 수 상한입니다. 0이면 자동 포함하지 않습니다. 전체 18개 슬롯 및 답장·직접 대화 우선순위는 유지됩니다.",
    "recent_context_window_minutes": "현재 서버 채널의 주변 문맥을 자동 참고할 시간 범위(분)입니다. 변경하면 기존 채널 버퍼를 비우고 Discord 히스토리를 다시 수집합니다. 다른 공개 채널의 직접 대화는 통합 개인 대화 세션 경계를 따릅니다. 메시지 수·문자 예산 및 privacy/reset 경계는 유지됩니다.",
    "conversation_session_gap_minutes": "현재 채널/DM 및 목적 공간별 정책에서 허용한 다른 채널의 본인과 히나의 완료된 과거 대화를 통합해 응답에 자동 포함할 때 인접 턴 사이 허용하는 최대 공백(분)입니다. 기본 480분, 양수 15~1440분이면 현재 시각 기준 24시간 절대 상한도 적용됩니다. 0이면 공백 제한과 24시간 상한을 모두 해제하지만 기존 턴 수·문자 예산과 privacy/reset 경계는 유지됩니다. 서버/DM 및 이전 발화 routing에 공통 적용하며, 명시적 답장·검색·장기기억 저장에는 적용하지 않습니다. 실행 중 변경 즉시 다음 요청부터 적용됩니다.",
    "history_max_chars": "DM 및 서버에서 목적 공간별 정책에서 허용한 본인과 히나의 최근 직접 대화를 통합하여 외부 모델에 전달할 때 적용하는 공통 본문 문자 수 상한입니다. 사용자 발화와 히나 답변을 합산하며, 기존 HISTORY_TURNS 및 세션 경계도 적용됩니다.",
    "cooldown": "같은 사용자의 연속 호출을 제한하는 cooldown 시간(초)입니다.",
    "summary_every": "기존 text summary를 갱신하기 전에 필요한 새 대화 턴 수입니다. HISTORY_TURNS 이하여야 합니다.",
    "structured_memory_every": "structured memory extractor가 한 번에 처리할 새 대화 턴 수입니다. HISTORY_TURNS 이하여야 합니다.",
    "structured_memory_stale_after_seconds": "처리되지 않은 structured memory tail을 background sweep 대상으로 볼 때까지 기다리는 시간(초)입니다.",
    "lore_max_items": "한 요청에 retrieval하여 전달할 lore 항목 수의 상한입니다.",
    "lore_max_chars": "한 요청에 retrieval하여 전달할 lore 본문 총 문자 수의 상한입니다.",
    "runtime_timezone": "현재 시각과 상대 날짜 해석, ambient context에 사용할 IANA timezone입니다.",
    "runtime_locale": "ambient context와 외부 정보 요청에 사용할 locale 식별자입니다.",
    "runtime_default_location": "사용자가 지역을 생략했을 때만 날씨·교통·영업시간 등에 쓰는 fallback 위치입니다. 실제 사용자 위치로 간주하지 않습니다.",
    "vision_max_image_mb": "시각 입력 한 장의 최대 전송 용량(MiB)입니다. 초과한 정적 이미지는 압축합니다. 다음 요청부터 적용됩니다.",
    "vision_max_total_mb": "현재·답장·최근 시각 입력의 요청당 총 전송 용량(MiB)입니다. 다음 요청부터 적용됩니다.",
    "empty_call_reply": "호출어·멘션만 있고 본문이 비어 있을 때 보내는 고정 응답입니다.",
    "special_dm_empty_call_reply": "SPECIAL_DM_USER_ID와의 DM에서 빈 호출에만 사용하는 고정 응답입니다. 비우면 EMPTY_CALL_REPLY를 사용합니다.",
    "empty_response_reply": "모델이 빈 문자열을 반환했을 때 Discord에 보내는 최종 fallback 응답입니다.",
}


def _runtime_spec(
    attr: str,
    env_name: str,
    kind: str,
    **kwargs,
) -> RuntimeSettingSpec:
    return RuntimeSettingSpec(
        attr,
        env_name,
        kind,
        description=_RUNTIME_SETTING_DESCRIPTIONS[attr],
        **kwargs,
    )


RUNTIME_SETTING_SPECS: dict[str, RuntimeSettingSpec] = {
    "history_search_backend": _runtime_spec(
        "history_search_backend", "CHAT_HISTORY_SEARCH_BACKEND", "string",
        choices=tuple(sorted(HISTORY_SEARCH_BACKENDS)),
    ),
    "history_media_tool_enabled": _runtime_spec(
        "history_media_tool_enabled", "HISTORY_MEDIA_TOOL_ENABLED", "bool"
    ),
    "history_media_max_calls": _runtime_spec(
        "history_media_max_calls", "HISTORY_MEDIA_MAX_CALLS", "int", minimum=1, maximum=2
    ),
    "history_media_max_images": _runtime_spec(
        "history_media_max_images", "HISTORY_MEDIA_MAX_IMAGES", "int", minimum=1, maximum=3
    ),
    "history_media_max_audio_seconds": _runtime_spec(
        "history_media_max_audio_seconds", "HISTORY_MEDIA_MAX_AUDIO_SECONDS", "int",
        minimum=1, maximum=300
    ),
    "history_media_max_total_mb": _runtime_spec(
        "history_media_max_total_mb", "HISTORY_MEDIA_MAX_TOTAL_MB", "int", minimum=1, maximum=12
    ),
    "history_media_timeout_seconds": _runtime_spec(
        "history_media_timeout_seconds", "HISTORY_MEDIA_TIMEOUT_SECONDS", "int", minimum=1, maximum=15
    ),
    "vision_max_image_mb": _runtime_spec(
        "vision_max_image_mb", "VISION_MAX_IMAGE_MB", "int", minimum=1, maximum=20
    ),
    "vision_max_total_mb": _runtime_spec(
        "vision_max_total_mb", "VISION_MAX_TOTAL_MB", "int", minimum=1, maximum=32
    ),
    "call_prefixes": _runtime_spec(
        "call_prefixes", "CALL_PREFIXES", "prefixes", maximum=20
    ),
    "dm_always_reply": _runtime_spec("dm_always_reply", "DM_ALWAYS_REPLY", "bool"),
    "always_reply_channel_ids": _runtime_spec(
        "always_reply_channel_ids",
        "ALWAYS_REPLY_CHANNEL_IDS",
        "discord_ids",
        maximum=100,
        empty_allowed=True,
    ),
    "public_memory_in_dm": _runtime_spec(
        "public_memory_in_dm", "PUBLIC_SERVER_MEMORY_IN_DM", "bool"
    ),
    "external_context_policy": _runtime_spec(
        "external_context_policy",
        "EXTERNAL_CONTEXT_POLICY",
        "string",
        choices=tuple(sorted(EXTERNAL_CONTEXT_POLICIES)),
    ),
    "chat_web_search": _runtime_spec("chat_web_search", "CHAT_WEB_SEARCH", "bool"),
    "web_search_backend": _runtime_spec("web_search_backend", "WEB_SEARCH_BACKEND", "string", choices=tuple(sorted(WEB_TOOL_BACKENDS))),
    "url_context_backend": _runtime_spec("url_context_backend", "URL_CONTEXT_BACKEND", "string", choices=tuple(sorted(WEB_TOOL_BACKENDS))),
    "web_tool_max_calls": _runtime_spec(
        "web_tool_max_calls", "WEB_TOOL_MAX_CALLS", "int", minimum=1, maximum=WEB_TOOL_CALL_LIMIT,
    ),
    "local_tool_max_rounds": _runtime_spec(
        "local_tool_max_rounds", "LOCAL_TOOL_MAX_ROUNDS", "int", minimum=1, maximum=LOCAL_TOOL_ROUND_LIMIT,
    ),
    "gemini_pdf_scope": _runtime_spec(
        "gemini_pdf_scope", "GEMINI_PDF_SCOPE", "string",
    ),
    "gemini_pdf_transport": _runtime_spec(
        "gemini_pdf_transport", "GEMINI_PDF_TRANSPORT", "string", choices=("text", "pdf"),
    ),
    "rag_mode": _runtime_spec(
        "rag_mode",
        "RAG_MODE",
        "string",
        choices=tuple(sorted(RAG_MODES)),
    ),
    "personal_memory_cross_scope": _runtime_spec(
        "personal_memory_cross_scope", "PERSONAL_MEMORY_CROSS_SCOPE", "string", choices=("on", "off"),
    ),
    "server_memory_read": _runtime_spec("server_memory_read", "SERVER_MEMORY_READ", "string", choices=("on", "off")),
    "personal_memory_read_mode": _runtime_spec(
        "personal_memory_read_mode",
        "PERSONAL_MEMORY_READ_MODE",
        "string",
        choices=tuple(sorted(PERSONAL_MEMORY_READ_MODES)),
    ),
    "community_lore": _runtime_spec("community_lore", "COMMUNITY_LORE", "bool"),
    "model_routing_mode": _runtime_spec(
        "model_routing_mode",
        "MODEL_ROUTING_MODE",
        "string",
        choices=tuple(sorted(MODEL_ROUTING_MODES)),
    ),
    "provider": _runtime_spec(
        "provider", "LLM_PROVIDER", "string", choices=tuple(sorted(SUPPORTED_MODEL_PROVIDERS))
    ),
    "model": _runtime_spec("model", "LLM_MODEL", "string", maximum=200),
    "answer_timeout_seconds": _runtime_spec(
        "answer_timeout_seconds", "ANSWER_TIMEOUT_SECONDS", "float",
        minimum=1.0, maximum=300.0,
    ),
    "decision_timeout_seconds": _runtime_spec(
        "decision_timeout_seconds", "DECISION_TIMEOUT_SECONDS", "float",
        minimum=0.25, maximum=30.0,
    ),
    "output_repair_mode": _runtime_spec(
        "output_repair_mode", "OUTPUT_REPAIR_MODE", "string",
        choices=("off", "conservative", "aggressive"),
    ),
    "output_repair_model": _runtime_spec(
        "output_repair_model", "OUTPUT_REPAIR_MODEL", "string", maximum=200,
    ),
    "output_repair_timeout_seconds": _runtime_spec(
        "output_repair_timeout_seconds", "OUTPUT_REPAIR_TIMEOUT_SECONDS", "float",
        minimum=0.25, maximum=30.0,
    ),
    "fast_model": _runtime_spec("fast_model", "LLM_FAST_MODEL", "string", maximum=200),
    "smart_model": _runtime_spec("smart_model", "LLM_SMART_MODEL", "string", maximum=200),
    "output_tokens": _runtime_spec(
        "output_tokens", "MAX_OUTPUT_TOKENS", "int", minimum=128, maximum=65536
    ),
    "fast_output_tokens": _runtime_spec(
        "fast_output_tokens", "FAST_MAX_OUTPUT_TOKENS", "int", minimum=128, maximum=65536
    ),
    "smart_output_tokens": _runtime_spec(
        "smart_output_tokens", "SMART_MAX_OUTPUT_TOKENS", "int", minimum=128, maximum=65536
    ),
    "memory_output_tokens": _runtime_spec(
        "memory_output_tokens", "MEMORY_MAX_OUTPUT_TOKENS", "int", minimum=128, maximum=65536
    ),
    "routing_classifier_max_output_tokens": _runtime_spec(
        "routing_classifier_max_output_tokens",
        "ROUTING_CLASSIFIER_MAX_OUTPUT_TOKENS",
        "int",
        minimum=32,
        maximum=1024,
    ),
    "openrouter_request_options": _runtime_spec(
        "openrouter_request_options", "OPENROUTER_REQUEST_OPTIONS", "openrouter_request_options",
    ),
    "openai_reasoning_effort": _runtime_spec(
        "openai_reasoning_effort", "OPENAI_REASONING_EFFORT", "string", choices=OPENAI_REASONING_EFFORTS,
    ),
    "openai_fast_reasoning_effort": _runtime_spec(
        "openai_fast_reasoning_effort", "OPENAI_FAST_REASONING_EFFORT", "string", choices=OPENAI_REASONING_EFFORTS,
    ),
    "openai_smart_reasoning_effort": _runtime_spec(
        "openai_smart_reasoning_effort", "OPENAI_SMART_REASONING_EFFORT", "string", choices=OPENAI_REASONING_EFFORTS,
    ),
    "gemini_thinking_level": _runtime_spec(
        "gemini_thinking_level",
        "GEMINI_THINKING_LEVEL",
        "gemini_thinking_level",
        choices=tuple(sorted(GEMINI_THINKING_LEVELS)),
    ),
    "gemini_fast_thinking_level": _runtime_spec(
        "gemini_fast_thinking_level",
        "GEMINI_FAST_THINKING_LEVEL",
        "gemini_thinking_level",
        choices=tuple(sorted(GEMINI_THINKING_LEVELS)),
    ),
    "gemini_smart_thinking_level": _runtime_spec(
        "gemini_smart_thinking_level",
        "GEMINI_SMART_THINKING_LEVEL",
        "gemini_thinking_level",
        choices=tuple(sorted(GEMINI_THINKING_LEVELS)),
    ),
    "gemini_store_interactions": _runtime_spec(
        "gemini_store_interactions", "GEMINI_STORE_INTERACTIONS", "bool"
    ),
    "gemini_store_answer_interactions": _runtime_spec(
        "gemini_store_answer_interactions", "GEMINI_STORE_ANSWER_INTERACTIONS", "optional_bool"
    ),
    "gemini_store_memory_interactions": _runtime_spec(
        "gemini_store_memory_interactions", "GEMINI_STORE_MEMORY_INTERACTIONS", "optional_bool"
    ),
    "gemini_store_output_repair_interactions": _runtime_spec(
        "gemini_store_output_repair_interactions",
        "GEMINI_STORE_OUTPUT_REPAIR_INTERACTIONS", "optional_bool"
    ),
    "gemini_store_knowledge_interactions": _runtime_spec(
        "gemini_store_knowledge_interactions",
        "GEMINI_STORE_KNOWLEDGE_INTERACTIONS", "optional_bool"
    ),
    "gemini_service_tier": _runtime_spec(
        "gemini_service_tier", "GEMINI_SERVICE_TIER", "string",
        choices=tuple(sorted(GEMINI_SERVICE_TIERS)),
    ),
    "gemini_search_api_mode": _runtime_spec(
        "gemini_search_api_mode",
        "GEMINI_SEARCH_API_MODE",
        "string",
        choices=tuple(sorted(GEMINI_SEARCH_API_MODES)),
    ),
    "code_execution_backend": _runtime_spec(
        "code_execution_backend",
        "CODE_EXECUTION_BACKEND",
        "string",
        choices=tuple(sorted(CODE_EXECUTION_BACKENDS)),
    ),
    "gemini_store_classifier_interactions": _runtime_spec(
        "gemini_store_classifier_interactions",
        "GEMINI_STORE_CLASSIFIER_INTERACTIONS",
        "optional_bool",
    ),
    "model_routing_smart_threshold": _runtime_spec(
        "model_routing_smart_threshold",
        "MODEL_ROUTING_SMART_THRESHOLD",
        "float",
        minimum=0.1,
        maximum=10.0,
    ),
    "memory_routing_smart_threshold": _runtime_spec(
        "memory_routing_smart_threshold",
        "MEMORY_ROUTING_SMART_THRESHOLD",
        "float",
        minimum=0.1,
        maximum=10.0,
    ),
    "channel_context_chars": _runtime_spec(
        "channel_context_chars", "CHANNEL_CONTEXT_CHARS", "int", minimum=0, maximum=12000
    ),
    "channel_related_context_max_chars": _runtime_spec(
        "channel_related_context_max_chars", "CHANNEL_RELATED_CONTEXT_MAX_CHARS", "int",
        minimum=0, maximum=12000,
    ),
    "channel_related_context_max_messages": _runtime_spec(
        "channel_related_context_max_messages", "CHANNEL_RELATED_CONTEXT_MAX_MESSAGES", "int",
        minimum=0, maximum=18,
    ),
    "recent_context_window_minutes": _runtime_spec(
        "recent_context_window_minutes", "RECENT_CONTEXT_WINDOW_MINUTES", "int", minimum=15, maximum=180
    ),
    "conversation_session_gap_minutes": _runtime_spec(
        "conversation_session_gap_minutes", "CONVERSATION_SESSION_GAP_MINUTES", "int", minimum=0, maximum=1440
    ),
    "history_max_chars": _runtime_spec(
        "history_max_chars", "HISTORY_MAX_CHARS", "int", minimum=0, maximum=120000
    ),
    "cooldown": _runtime_spec(
        "cooldown", "COOLDOWN_SECONDS", "float", minimum=0.0, maximum=3600.0
    ),
    "summary_every": _runtime_spec(
        "summary_every", "SUMMARY_EVERY", "int", minimum=2, maximum=30
    ),
    "structured_memory_every": _runtime_spec(
        "structured_memory_every", "STRUCTURED_MEMORY_EVERY", "int", minimum=2, maximum=30
    ),
    "structured_memory_stale_after_seconds": _runtime_spec(
        "structured_memory_stale_after_seconds",
        "STRUCTURED_MEMORY_STALE_AFTER_SECONDS",
        "int",
        minimum=60,
        maximum=7 * 24 * 60 * 60,
    ),
    "lore_max_items": _runtime_spec(
        "lore_max_items", "LORE_MAX_ITEMS", "int", minimum=0, maximum=20
    ),
    "lore_max_chars": _runtime_spec(
        "lore_max_chars", "LORE_MAX_CHARS", "int", minimum=0, maximum=12000
    ),
    "runtime_timezone": _runtime_spec(
        "runtime_timezone", "RUNTIME_TIMEZONE", "string", maximum=100
    ),
    "runtime_locale": _runtime_spec(
        "runtime_locale", "RUNTIME_LOCALE", "string", maximum=32
    ),
    "runtime_default_location": _runtime_spec(
        "runtime_default_location",
        "RUNTIME_DEFAULT_LOCATION",
        "string",
        maximum=100,
        empty_allowed=True,
    ),
    "empty_call_reply": _runtime_spec(
        "empty_call_reply", "EMPTY_CALL_REPLY", "string", maximum=200
    ),
    "special_dm_empty_call_reply": _runtime_spec(
        "special_dm_empty_call_reply",
        "SPECIAL_DM_EMPTY_CALL_REPLY",
        "string",
        maximum=200,
        empty_allowed=True,
    ),
    "empty_response_reply": _runtime_spec(
        "empty_response_reply", "EMPTY_RESPONSE_REPLY", "string", maximum=200
    ),
}

OPENROUTER_OPTIONS_FILE_SNAPSHOT_KEY = "_openrouter_request_options_from_file"

ENV_TO_RUNTIME_ATTR = {spec.env_name: attr for attr, spec in RUNTIME_SETTING_SPECS.items()}

_TRUE = {"1", "true", "yes", "on", "enable", "enabled"}
_FALSE = {"0", "false", "no", "off", "disable", "disabled"}


def runtime_setting_attr(key: str) -> str:
    normalized = key.strip()
    if normalized in RUNTIME_SETTING_SPECS:
        return normalized
    upper = normalized.upper()
    if upper in ENV_TO_RUNTIME_ATTR:
        return ENV_TO_RUNTIME_ATTR[upper]
    raise ValueError(f"알 수 없는 런타임 설정이에요: {key}")


def parse_runtime_value(spec: RuntimeSettingSpec, raw: str, *, settings=None) -> Any:
    if spec.kind == "openrouter_request_options":
        return parse_openrouter_request_options(raw)
    if spec.kind == "prefixes":
        return parse_call_prefixes(raw)
    text = raw.strip()
    if spec.kind in {"bool", "optional_bool"}:
        lowered = text.lower()
        if spec.kind == "optional_bool" and lowered == "inherit":
            return None
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise ValueError("불리언 값은 on/off 또는 true/false로 입력해 주세요.")

    if spec.kind == "int":
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError("정수 값을 입력해 주세요.") from exc
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError(f"{spec.env_name}는 {spec.minimum} 이상이어야 해요.")
        if spec.attr == "conversation_session_gap_minutes" and 0 < value < 15:
            raise ValueError(f"{spec.env_name}는 0 또는 15~1440이어야 해요.")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"{spec.env_name}는 {spec.maximum} 이하여야 해요.")
        return value

    if spec.kind == "float":
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError("숫자 값을 입력해 주세요.") from exc
        if not isfinite(value):
            raise ValueError("유한한 숫자 값을 입력해 주세요.")
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError(f"{spec.env_name}는 {spec.minimum} 이상이어야 해요.")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"{spec.env_name}는 {spec.maximum} 이하여야 해요.")
        return value

    if spec.kind == "gemini_thinking_level":
        level = text.lower()
        if level not in GEMINI_THINKING_LEVELS:
            allowed = ", ".join(sorted(GEMINI_THINKING_LEVELS))
            raise ValueError(f"{spec.env_name}은 {allowed} 중 하나여야 해요.")
        return level

    if spec.kind == "discord_ids":
        return parse_discord_id_set(text, spec.env_name)

    if spec.kind == "string":
        if spec.attr == "external_context_policy":
            return parse_external_context_policy(text)
        if spec.attr == "gemini_pdf_scope":
            return parse_pdf_scope(text)
        if spec.attr.startswith("openai_") and spec.attr.endswith("reasoning_effort"):
            return parse_openai_effort(text)
        if spec.attr == "gemini_pdf_transport":
            return parse_pdf_transport(text)
        if spec.attr in {"gemini_search_api_mode", "gemini_service_tier", "code_execution_backend", "web_search_backend", "url_context_backend"}:
            text = text.lower()
        if spec.empty_allowed and text.lower() in {"none", "null", "off", "-"}:
            text = ""
        if not text and not spec.empty_allowed:
            raise ValueError("빈 값은 사용할 수 없어요.")
        if spec.maximum is not None and len(text) > spec.maximum:
            raise ValueError(f"{spec.env_name}는 {spec.maximum}자 이하여야 해요.")
        if any(char in text for char in "\r\n\0"):
            raise ValueError("줄바꿈이나 NUL 문자는 사용할 수 없어요.")
        if spec.choices and text not in spec.choices:
            allowed = ", ".join(spec.choices)
            raise ValueError(f"{spec.env_name}는 {allowed} 중 하나여야 해요.")
        if spec.attr == "runtime_timezone":
            try:
                ZoneInfo(text)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"알 수 없는 RUNTIME_TIMEZONE이에요: {text}") from exc
        return text

    raise ValueError(f"지원하지 않는 설정 형식이에요: {spec.kind}")


def encode_runtime_value(value: Any) -> str:
    if isinstance(value, tuple):
        value = list(value)
    elif isinstance(value, (set, frozenset)):
        value = sorted(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def decode_runtime_value(spec: RuntimeSettingSpec, encoded: str, *, settings=None) -> Any:
    if spec.kind == "openrouter_request_options":
        return parse_openrouter_request_options(encoded)
    value = json.loads(encoded)
    if spec.kind in {"bool", "optional_bool"}:
        if spec.kind == "optional_bool" and value is None:
            return None
        if type(value) is not bool:
            raise ValueError("stored value is not boolean")
        return value
    if spec.kind == "int":
        if type(value) is not int:
            raise ValueError("stored value is not integer")
        return parse_runtime_value(spec, str(value), settings=settings)
    if spec.kind == "float":
        if type(value) not in {int, float}:
            raise ValueError("stored value is not numeric")
        return parse_runtime_value(spec, str(value), settings=settings)
    if spec.kind == "gemini_thinking_level":
        if not isinstance(value, str):
            raise ValueError("stored value is not a Gemini thinking level")
        return parse_runtime_value(spec, value, settings=settings)
    if spec.kind == "prefixes":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError("stored value is not a prefix list")
        return parse_call_prefixes(",".join(value))
    if spec.kind == "discord_ids":
        if not isinstance(value, list) or any(type(item) is not int for item in value):
            raise ValueError("stored value is not a Discord ID list")
        return parse_discord_id_set(",".join(str(item) for item in value), spec.env_name)
    if spec.kind == "string":
        if not isinstance(value, str):
            raise ValueError("stored value is not string")
        if spec.attr == "personal_memory_read_mode":
            value = canonical_memory_read_mode(value)
        elif spec.attr == "rag_mode":
            value = canonical_rag_mode(value)
        elif spec.attr == "gemini_pdf_transport":
            value = parse_pdf_transport(value, legacy=True)
        return parse_runtime_value(spec, value or "none", settings=settings)
    raise ValueError(f"unsupported runtime setting kind: {spec.kind}")


def format_runtime_value(value: Any) -> str:
    if isinstance(value, dict):
        return encode_runtime_value(value)
    if isinstance(value, tuple):
        return ", ".join(value)
    if isinstance(value, (set, frozenset)):
        return ", ".join(str(item) for item in sorted(value)) or "(비움)"
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None:
        return "inherit"
    if value == "":
        return "(비움)"
    return str(value)


def _validate_combined_runtime_value(settings, attr: str, value: Any) -> None:
    effective = {
        "fast_output_tokens": value if attr == "fast_output_tokens" else settings.fast_output_tokens,
        "smart_output_tokens": value if attr == "smart_output_tokens" else settings.smart_output_tokens,
        "summary_every": value if attr == "summary_every" else settings.summary_every,
        "structured_memory_every": (
            value if attr == "structured_memory_every" else settings.structured_memory_every
        ),
    }
    if effective["fast_output_tokens"] > effective["smart_output_tokens"]:
        raise ValueError("FAST_MAX_OUTPUT_TOKENS는 SMART_MAX_OUTPUT_TOKENS 이하여야 해요.")
    history_turns = settings.history_turns
    if effective["summary_every"] > history_turns:
        raise ValueError("SUMMARY_EVERY는 HISTORY_TURNS 이하여야 해요.")
    if effective["structured_memory_every"] > history_turns:
        raise ValueError("STRUCTURED_MEMORY_EVERY는 HISTORY_TURNS 이하여야 해요.")



PROVIDER_ROUTE_KEYS = ("provider", "model", "fast_model", "smart_model", "output_repair_model")

# Pin provider-facing options, not authorization or memory access policy:
# revocations and other privacy controls must remain live.
_PROVIDER_SNAPSHOT_KEYS = frozenset(PROVIDER_ROUTE_KEYS) | frozenset(
    key for key in RUNTIME_SETTING_SPECS
    if key.startswith(("gemini_", "openai_", "openrouter_"))
    or key in {
        "model_routing_mode", "model_routing_smart_threshold", "memory_routing_smart_threshold",
        "output_tokens", "fast_output_tokens", "smart_output_tokens", "memory_output_tokens",
        "answer_timeout_seconds", "decision_timeout_seconds", "output_repair_mode",
        "output_repair_timeout_seconds", "chat_web_search", "code_execution_backend",
        "web_search_backend", "url_context_backend", "web_tool_max_calls", "local_tool_max_rounds",
    }
)


def pin_provider_route(function):
    """Keep one provider route across await points and nested operations."""
    @wraps(function)
    async def wrapped(owner, *args, **kwargs):
        settings = getattr(owner, "settings", None)
        if settings is None:
            settings = getattr(getattr(owner, "llm", None), "settings", None)
        if isinstance(settings, RuntimeSettings):
            with settings.pin_provider_route():
                return await function(owner, *args, **kwargs)
        return await function(owner, *args, **kwargs)
    return wrapped


class RuntimeSettings:
    """Read-through Settings facade with persistent SQLite overrides.

    Precedence is: SQLite runtime override > startup Settings (.env/.env.local) > code default.
    Settings.load() already resolves the latter two layers before this facade is created.
    """

    def __init__(self, base: Settings, store):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_overrides", {})
        object.__setattr__(self, "_provider_snapshot", ContextVar("provider_route", default=None))
        self.reload()

    def capture_startup_snapshot(self) -> None:
        """Record base environment values only at the actual bot start entrypoint."""
        rows = [
            (attr, encode_runtime_value(getattr(self._base, attr)))
            for attr in RUNTIME_SETTING_SPECS
        ]
        if self._base.openrouter_request_options_file:
            rows.append((OPENROUTER_OPTIONS_FILE_SNAPSHOT_KEY, "true"))
        self._store.settings.replace_startup_snapshot(rows)

    @property
    def base(self) -> Settings:
        return self._base

    def _stored(self) -> dict[str, str]:
        return self._store.settings.runtime_values()

    def reload(self) -> None:
        loaded: dict[str, Any] = {}
        stored = self._stored()
        for attr, encoded in stored.items():
            spec = RUNTIME_SETTING_SPECS.get(attr)
            if spec is None:
                continue
            try:
                loaded[attr] = decode_runtime_value(spec, encoded, settings=self._base)
                if attr in {"gemini_pdf_transport", "gemini_pdf_scope"}:
                    canonical = encode_runtime_value(loaded[attr])
                    if canonical != encoded:
                        self._store.settings.set_runtime_value(attr, canonical)
            except (TypeError, ValueError, json.JSONDecodeError):
                # Fail closed to the startup value if the DB contains an old or malformed value.
                continue
        if "provider" in stored:
            # A damaged or partially restored route must not silently send content
            # to another provider.
            if not all(key in loaded for key in PROVIDER_ROUTE_KEYS):
                raise ValueError("Incomplete persisted provider route")
            self._validate_provider_route(loaded)
        object.__setattr__(self, "_overrides", loaded)

    @contextmanager
    def pin_provider_route(self):
        if self._provider_snapshot.get() is not None:
            yield
            return
        snapshot = deepcopy({key: getattr(self, key) for key in _PROVIDER_SNAPSHOT_KEYS})
        token = self._provider_snapshot.set(snapshot)
        try:
            yield
        finally:
            self._provider_snapshot.reset(token)

    def __getattr__(self, name: str):
        snapshot = object.__getattribute__(self, "_provider_snapshot").get()
        if snapshot is not None and name in snapshot:
            return snapshot[name]
        overrides = object.__getattribute__(self, "_overrides")
        if name in overrides:
            return overrides[name]
        return getattr(object.__getattribute__(self, "_base"), name)

    def base_value(self, key: str):
        attr = runtime_setting_attr(key)
        return getattr(self._base, attr)

    def override_value(self, key: str):
        attr = runtime_setting_attr(key)
        return self._overrides.get(attr)

    def source(self, key: str) -> str:
        attr = runtime_setting_attr(key)
        return "db" if attr in self._overrides else "startup"

    def _write(self, attr: str, encoded: str | None) -> None:
        self._store.settings.set_runtime_value(attr, encoded)

    def _validate_provider_route(self, values):
        provider = values["provider"]
        if not self._base.api_key_for(provider):
            raise ValueError(f"{provider} provider API key is not configured at startup")

    def set_provider_route(self, raw: dict[str, str]) -> dict[str, str]:
        if set(raw) != set(PROVIDER_ROUTE_KEYS):
            raise ValueError("Provider and all model fields must be supplied together")
        if not all(isinstance(value, str) for value in raw.values()):
            raise ValueError("Invalid provider route values")
        values = {
            key: parse_runtime_value(RUNTIME_SETTING_SPECS[key], raw[key], settings=self)
            for key in PROVIDER_ROUTE_KEYS
        }
        self._validate_provider_route(values)
        self._store.settings.set_runtime_values({
            key: encode_runtime_value(value) for key, value in values.items()
        })
        self._overrides.update(values)
        return values

    def reset_provider_route(self) -> str:
        self._store.settings.set_runtime_values(dict.fromkeys(PROVIDER_ROUTE_KEYS))
        for key in PROVIDER_ROUTE_KEYS:
            self._overrides.pop(key, None)
        return self._base.provider

    def set_text(self, key: str, raw: str):
        attr = runtime_setting_attr(key)
        if attr == "provider":
            raise ValueError("Use the atomic provider route editor")
        spec = RUNTIME_SETTING_SPECS[attr]
        value = parse_runtime_value(spec, raw, settings=self)
        _validate_combined_runtime_value(self, attr, value)
        self._write(attr, encode_runtime_value(value))
        self._overrides[attr] = value
        return value

    def update_discord_id(self, key: str, discord_id: int, *, enabled: bool) -> bool:
        """Add/remove one ID from the effective set, preserving all other entries.

        Mutations run synchronously in the bot process (including Dashboard jobs), so
        no coroutine can interleave the read/validation/write on this event loop.
        No-op updates preserve the existing DB/startup source.
        """
        attr = runtime_setting_attr(key)
        spec = RUNTIME_SETTING_SPECS[attr]
        if spec.kind != "discord_ids":
            raise ValueError(f"{spec.env_name}는 Discord ID 목록 설정이 아니에요.")
        if type(discord_id) is not int or discord_id <= 0:
            raise ValueError("Discord 채널 ID는 양의 정수여야 해요.")
        if type(enabled) is not bool:
            raise ValueError("enabled는 불리언 값이어야 해요.")

        current = frozenset(getattr(self, attr))
        if (discord_id in current) == enabled:
            return False
        updated = current | {discord_id} if enabled else current - {discord_id}
        # Reuse the same parser, 100-item bound, DB override and cross-field
        # validation as Dashboard runtime.set; do not implement another writer.
        self.set_text(attr, ",".join(str(item) for item in sorted(updated)))
        return True

    def reset(self, key: str):
        attr = runtime_setting_attr(key)
        if attr == "provider":
            return self.reset_provider_route()
        if attr in PROVIDER_ROUTE_KEYS and "provider" in self._overrides:
            raise ValueError("Reset the complete provider route instead of an individual model")
        value = getattr(self._base, attr)
        _validate_combined_runtime_value(self, attr, value)
        self._write(attr, None)
        self._overrides.pop(attr, None)
        return value

    def reset_all(self) -> int:
        """Restore the complete startup baseline, including coupled settings."""
        count = self._store.settings.clear_runtime_values()
        # Update the in-process cache only after the DB transaction commits.
        self._overrides.clear()
        return count

    def rows(self) -> list[tuple[RuntimeSettingSpec, Any, str]]:
        return [
            (spec, getattr(self, attr), self.source(attr))
            for attr, spec in RUNTIME_SETTING_SPECS.items()
        ]
