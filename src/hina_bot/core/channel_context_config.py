"""Shared schema for channel input budgets (not personal history or storage retention)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelContextSetting:
    default: int
    minimum: int
    maximum: int
    label: str
    description: str
    recent_attr: str | None = None


def _caps(prefix, attr, label, description, chars, messages):
    return {
        f"{prefix}_max_chars": ChannelContextSetting(
            chars, 0, 12000, f"{label} · 최대 문자 수",
            f"{description} 본문 문자 수의 실제 상한입니다. 전체 남은 예산도 적용되며, "
            "0이면 이 유형을 선택하지 않습니다.", f"{attr}_max_chars",
        ),
        f"{prefix}_max_messages": ChannelContextSetting(
            messages, 0, 100, f"{label} · 최대 메시지 수",
            f"{description} 메시지 수의 실제 상한입니다. 전체 남은 슬롯도 적용되며, "
            "0이면 이 유형을 선택하지 않습니다.", f"{attr}_max_messages",
        ),
    }


# Order is also the dashboard's reading order: shared cap, lane priority, collection limits.
CHANNEL_CONTEXT_SETTINGS = {
    "channel_context_chars": ChannelContextSetting(
        6000, 0, 12000, "전체 · 최대 문자 수",
        "현재 서버 채널 문맥에 선택되는 모든 유형의 본문 문자 수 합계 상한입니다. "
        "JSON 메타데이터/토큰 수/현재 요청 본문/별도 통합 개인 대화 기록은 포함하지 않습니다. "
        "0이면 이 문맥 선택을 끕니다.", "budget",
    ),
    "channel_context_max_messages": ChannelContextSetting(
        18, 0, 100, "전체 · 최대 메시지 수",
        "답장 체인, 참조 원문, 자동 조회 기록, 직접 및 주변 대화를 합친 최대 메시지 수입니다. "
        "이미지·음성만 있는 항목도 한 슬롯을 사용합니다. 0이면 이 문맥 선택을 끕니다.",
        "max_messages",
    ),
    **_caps("channel_reply_context", "reply", "답장 체인",
            "현재 요청에 명시적으로 연결된 답장과 복원된 인과 체인입니다.", 4000, 6),
    **_caps("channel_prior_source_context", "prior_source", "이전 참조 원문",
            "이전 본인과의 히나 답변에 연결된 제3자 참고 원문입니다.", 1200, 2),
    **_caps("channel_target_basic_context", "target_basic", "대상 사용자 조회 (Basic)",
            "현재 요청에서 특정 사용자의 최근 발언을 자동 조회한 문맥(모든 대상 합계)입니다.",
            1200, 3),
    **_caps("channel_target_deep_context", "target_deep", "대상 사용자 조회 (Deep)",
            "현재 요청에서 특정 사용자의 기록/평가를 요청해 자동 조회한 문맥(모든 대상 합계)입니다.",
            2400, 8),
    **_caps("channel_thread_context", "thread", "직접 대화",
            "현재 채널에서 현재 화자가 히나를 호출하거나 답장하고 히나가 응답한 대화 "
            "(speaker_thread)입니다. 별도 통합 개인 대화 기록에는 적용되지 않습니다.", 3000, 8),
    **_caps("channel_related_context", "related", "화자 관련 주변 대화",
            "현재 화자의 일반 발언, 다른 사용자가 현재 화자에게 건 답장, "
            "히나의 비직접 응답 등(speaker_related)입니다. 히나와의 직접 대화는 제외합니다.",
            900, 4),
    **_caps("channel_ambient_context", "ambient", "일반 채널 대화",
            "현재 화자와 직접 관련되지 않은 다른 참가자들의 주변 대화(channel_ambient)입니다.",
            2000, 18),
    "channel_context_candidate_messages": ChannelContextSetting(
        30, 1, 100, "채널 후보 버퍼 · 최대 메시지 수",
        "채널별로 보관하고 Discord에서 최근 이력을 복원할 때 조회하는 최대 후보 메시지 수입니다. "
        "전달 상한과 별개이며 변경하면 후보 버퍼를 초기화합니다.", "limit",
    ),
    "channel_reply_lookup_depth": ChannelContextSetting(
        6, 1, 20, "답장 탐색 · 최대 깊이",
        "서버 채널에서 현재 답장의 인과 체인을 탐색할 최대 메시지 수입니다. "
        "전달 상한과 별개이며, 권한·reset 경계와 조회 타임아웃은 유지됩니다.",
    ),
    "channel_target_basic_lookup_messages": ChannelContextSetting(
        120, 1, 1000, "대상 사용자 Basic · 조회 후보 수",
        "Basic 자동 조회에서 Discord 이력을 탐색할 최대 메시지 수입니다. 전달 상한과 별개입니다.",
    ),
    "channel_target_basic_lookup_days": ChannelContextSetting(
        1, 1, 30, "대상 사용자 Basic · 조회 기간(일)",
        "Basic 자동 조회에서 탐색할 과거 일수입니다. 전달 상한과 별개입니다.",
    ),
    "channel_target_deep_lookup_messages": ChannelContextSetting(
        300, 1, 1000, "대상 사용자 Deep · 조회 후보 수",
        "Deep 자동 조회에서 Discord 이력을 탐색할 최대 메시지 수입니다. 전달 상한과 별개입니다.",
    ),
    "channel_target_deep_lookup_days": ChannelContextSetting(
        7, 1, 30, "대상 사용자 Deep · 조회 기간(일)",
        "Deep 자동 조회에서 탐색할 과거 일수입니다. 전달 상한과 별개입니다.",
    ),
}


def recent_context_kwargs(settings):
    return {
        spec.recent_attr: getattr(settings, key)
        for key, spec in CHANNEL_CONTEXT_SETTINGS.items()
        if spec.recent_attr is not None
    }


def validate_channel_context_settings(settings):
    for key, spec in CHANNEL_CONTEXT_SETTINGS.items():
        if not spec.minimum <= getattr(settings, key) <= spec.maximum:
            raise ValueError(f"{key.upper()} 범위: {spec.minimum}~{spec.maximum}")
