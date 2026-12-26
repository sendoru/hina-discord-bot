from hina_bot.core.conversation_session import DEFAULT_SESSION_GAP_MINUTES
from hina_bot.core.memory_context import CURRENT_EGRESS_DECISION
from hina_bot.core.runtime_config import pin_provider_route

from .egress_policy import filter_channel_context, filter_public_context
from .information_pipeline import InformationPipeline
from .memory_summary import SHARED_SUMMARY_POLICY
from .providers import create_provider_client
from .routing_plan import build_routing_plan
from .vision import NATIVE_VIDEO_REJECTED, VISION_REQUEST_ACTIVE, wrap_vision_client

# Keep transport limits above the configurable 300s answer deadline, including
# clients constructed by the production entrypoint and injected into LLM.
ANSWER_TRANSPORT_TIMEOUT_SECONDS = 305.0


class LLM(InformationPipeline):
    """Production LLM orchestrating routing, vision, memory, and RP policy."""

    def __init__(self, settings, client=None, classifier_client=None, *, admin_db=None):
        primary_client = wrap_vision_client(
            client or create_provider_client(
                settings, settings.provider, timeout=ANSWER_TRANSPORT_TIMEOUT_SECONDS,
            ),
            reference_image_path=getattr(settings, "vision_hina_reference_path", ""),
        )
        super().__init__(
            settings,
            client=primary_client,
            classifier_client=classifier_client,
            admin_db=admin_db,
        )

    @pin_provider_route
    async def answer(
        self,
        store,
        scope,
        name: str,
        content: str,
        public_context: list | None = None,
        channel_context: list | None = None,
        emoji_catalog: list | None = None,
        use_memory: bool = True,
        *,
        history_sources=(),
    ) -> str:
        policy = self.settings.external_context_policy
        raw_channel_context = list(channel_context or ())
        raw_public_context = list(public_context or ())
        safe_channel_context = filter_channel_context(
            raw_channel_context,
            scope.user_id,
            policy,
        )
        safe_public_context = filter_public_context(
            raw_public_context,
            scope.user_id,
            policy,
        )
        egress_token = CURRENT_EGRESS_DECISION.set({
            "policy": policy,
            "channel_input": len(raw_channel_context),
            "channel_allowed": len(safe_channel_context),
            "channel_blocked": len(raw_channel_context) - len(safe_channel_context),
            "public_input": len(raw_public_context),
            "public_allowed": len(safe_public_context),
            "public_blocked": len(raw_public_context) - len(safe_public_context),
        })
        vision_token = VISION_REQUEST_ACTIVE.set(True)
        native_video_token = NATIVE_VIDEO_REJECTED.set(False)
        try:
            memory_reader = getattr(store, "memory_mode", None)
            reads = use_memory and (
                not callable(memory_reader) or memory_reader(scope) in {"normal", "read_only"}
            )
            allowed_guilds = self.settings.allowed_guild_ids
            sources = [
                source for source in history_sources
                if (scope.guild_id is not None or self.settings.public_memory_in_dm)
                and (not allowed_guilds or source.guild_id in allowed_guilds)
            ]
            personal_turns = self._recent_complete_turns(
                store, scope, self.settings.history_max_chars,
                gap_minutes=getattr(self.settings, "conversation_session_gap_minutes", DEFAULT_SESSION_GAP_MINUTES),
                history_sources=sources,
            ) if reads else []
            plan = build_routing_plan(
                store,
                scope,
                content,
                safe_channel_context,
                use_memory=reads,
                personal_turns=personal_turns,
                classifier_context_policy=policy,
                session_gap_minutes=getattr(self.settings, "conversation_session_gap_minutes", DEFAULT_SESSION_GAP_MINUTES),
            )
            return await super().answer(
                store,
                scope,
                name,
                content,
                public_context=safe_public_context,
                channel_context=safe_channel_context,
                emoji_catalog=emoji_catalog,
                use_memory=use_memory,
                routing_plan=plan,
                personal_turns=personal_turns,
            )
        finally:
            NATIVE_VIDEO_REJECTED.reset(native_video_token)
            VISION_REQUEST_ACTIVE.reset(vision_token)
            CURRENT_EGRESS_DECISION.reset(egress_token)


__all__ = [
    "LLM",
    "SHARED_SUMMARY_POLICY",
]
