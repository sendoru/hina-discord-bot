from contextvars import ContextVar

from hina_bot.core.channel_context_config import CHANNEL_CONTEXT_SETTINGS
from hina_bot.core.recent import RecentMessages

from ..ai.egress_policy import filter_channel_context
from .chatlog_capture import capture_mode
from .reply_context import REPLY_CONTEXT
from .target_context import TARGET_CONTEXT
from .turn_provenance import CURRENT_TURN_PROVENANCE

CURRENT_DIRECT_TRIGGER = ContextVar("current_direct_trigger", default=False)
CURRENT_CHANNEL_CONTEXT = ContextVar("current_channel_context", default=None)


def _author_id(row: dict) -> str:
    return str(row.get("author_user_id") or row.get("user_id") or "")


def _is_reference_material(row: dict, current_user_id: int | str) -> bool:
    if row.get("provenance_class") == "reference_material":
        return True
    role = str(row.get("role") or "")
    return role not in {"assistant"} and _author_id(row) != str(current_user_id)


def _reference_sources(provenance: dict, current_user_id: int | str, max_sources: int) -> list[dict]:
    """Return bounded original reference material, never assistant paraphrases."""

    if max_sources <= 0:
        return []
    selected: list[dict] = []
    seen: set[str] = set()
    for raw in provenance.get("origin_sources", ()):
        row = dict(raw)
        source_id = str(row.get("message_id") or "")
        if not source_id or source_id in seen:
            continue
        if not _is_reference_material(row, current_user_id):
            continue
        row["provenance_class"] = "reference_material"
        selected.append(row)
        seen.add(source_id)
        if len(selected) >= max_sources:
            break
    return selected


class TargetAwareRecentMessages(RecentMessages):
    def __init__(self, *args, store=None, external_context_policy="full", **kwargs):
        for spec in CHANNEL_CONTEXT_SETTINGS.values():
            attr = spec.recent_attr
            if attr is not None and attr not in {"budget", "limit"}:
                setattr(self, attr, kwargs.pop(attr, spec.default))
        super().__init__(*args, **kwargs)
        self.store = store
        self.external_context_policy = external_context_policy

    def add(
        self,
        scope,
        message_id,
        name,
        content,
        *,
        role="user",
        unix_time=None,
        author_user_id=None,
        reply_target_user_id=None,
        direct_trigger=None,
        trigger_kind=None,
        reply_to_message_id=None,
        source_implicit_channel_reply=False,
        has_visual=False,
        has_audio=False,
        capture_turn_provenance=False,
    ):
        direct = direct_trigger
        if role != "assistant" and direct is None:
            direct = bool(CURRENT_DIRECT_TRIGGER.get())
        if (
            role != "assistant"
            and self.store is not None
            and capture_mode(self.store, scope) == "direct"
            and not direct
        ):
            return

        super().add(
            scope,
            message_id,
            name,
            content,
            role=role,
            unix_time=unix_time,
            author_user_id=author_user_id,
            reply_target_user_id=reply_target_user_id,
            direct_trigger=direct,
            trigger_kind=trigger_kind,
            reply_to_message_id=reply_to_message_id,
            source_implicit_channel_reply=source_implicit_channel_reply,
            has_visual=has_visual,
            has_audio=has_audio,
            capture_turn_provenance=capture_turn_provenance,
        )
        # These excerpts are for ordinary follow-ups. Explicit replies use live messages.
        if role == "assistant" and capture_turn_provenance:
            provenance = CURRENT_TURN_PROVENANCE.get() or {}
            for row in self.buffers.get(self._key(scope), ()):
                if row["message_id"] != message_id:
                    continue
                if provenance.get("history_lookup"):
                    row["provenance_class"] = "reference_derived"
                    row["history_lookup"] = dict(provenance["history_lookup"])
                references = _reference_sources(
                    provenance, scope.user_id, max(2, self.prior_source_max_messages),
                )
                if references:
                    row["prior_reference_sources"] = references
                    row["provenance_class"] = "reference_derived"
                    row["reference_source_ids"] = [source["message_id"] for source in references]
                    row["reference_source_author_ids"] = [_author_id(source) for source in references]
                break

    @staticmethod
    def _take_recent(rows, budget, slots):
        """Take the newest rows within a local budget and return them chronologically."""
        selected = []
        remaining = max(0, int(budget))
        slots = max(0, int(slots))
        for row in reversed(rows):
            if remaining <= 0 or len(selected) >= slots:
                break
            content = str(row.get("content", ""))
            if not content and not row.get("has_visual") and not row.get("has_audio"):
                continue
            item = dict(row)
            item["content"] = content[:remaining]
            if len(item["content"]) < len(content):
                item["truncated"] = True
            remaining -= len(item["content"])
            selected.append(item)
        return list(reversed(selected)), remaining

    @staticmethod
    def _merge_in_source_order(source, *groups):
        selected = {}
        for group in groups:
            for row in group:
                selected[str(row.get("message_id", ""))] = row
        return [
            selected[str(row.get("message_id", ""))]
            for row in source
            if str(row.get("message_id", "")) in selected
        ]

    @classmethod
    def _take_with_anchors(cls, bundle, anchors, budget, slots):
        """Share the reserved budget across causal anchors before taking other rows."""
        remaining = max(0, int(budget))
        slots = max(0, int(slots))
        if not bundle or remaining <= 0 or slots <= 0:
            return [], remaining

        required = [row for row in reversed(bundle) if str(row["message_id"]) in anchors][:slots]
        selected_required = []
        for index, row in enumerate(required):
            if remaining <= 0:
                break
            anchors_left = len(required) - index
            share = max(1, remaining // anchors_left)
            content = str(row.get("content", ""))
            if not content and not row.get("has_visual") and not row.get("has_audio"):
                continue
            item = dict(row)
            item["content"] = content[:share]
            if len(item["content"]) < len(content):
                item["truncated"] = True
            remaining -= len(item["content"])
            selected_required.append(item)

        optional = [row for row in bundle if str(row["message_id"]) not in anchors]
        optional_selected, remaining = cls._take_recent(
            optional,
            remaining,
            max(0, slots - len(selected_required)),
        )
        return (
            cls._merge_in_source_order(
                bundle,
                optional_selected,
                selected_required,
            ),
            remaining,
        )

    @staticmethod
    def _classify_channel_rows(rows, active_chain, current_user_id, bot_user_id):
        by_id = {str(row["message_id"]): row for row in (*rows, *active_chain) if row.get("message_id")}

        def implicit_side_reply(row):
            if row.get("source_implicit_channel_reply"):
                return True
            origin = by_id.get(str(row.get("reply_to_message_id") or ""))
            if not origin or origin.get("trigger_kind") == "explicit":
                return False
            origin_reply = origin.get("reply_to_message_id")
            if not origin_reply:
                return False
            target = by_id.get(str(origin_reply))
            return not (
                (bot_user_id is not None and str(origin.get("reply_target_user_id") or "") == str(bot_user_id))
                or (target and target.get("role") == "assistant")
            )

        answered = {
            str(row["reply_to_message_id"]) for row in by_id.values()
            if row.get("role") == "assistant"
            and str(row.get("reply_target_user_id") or "") == current_user_id
            and row.get("reply_to_message_id")
        }
        for row in rows:
            role = row.get("role")
            own = role == "user" and _author_id(row) == current_user_id
            reply_to = row.get("reply_to_message_id")
            target_row = by_id.get(str(reply_to))
            if target_row and _author_id(target_row) and not row.get("reply_target_user_id"):
                row["reply_target_user_id"] = _author_id(target_row)
            target = str(row.get("reply_target_user_id") or "")
            reply_to_hina = (
                (bool(target) and target == str(bot_user_id))
                or (bool(target_row) and target_row.get("role") == "assistant")
            )

            side_response = role == "assistant" and implicit_side_reply(row)
            if side_response:
                row["source_implicit_channel_reply"] = True
            strength = None
            if role == "assistant" and target == current_user_id and not side_response:
                strength = "delivered_reply"
            elif own:
                if reply_to_hina:
                    strength = "discord_reply"
                elif row.get("trigger_kind") == "explicit" or (
                    row.get("direct_trigger") is True and not row.get("trigger_kind") and not reply_to
                ):
                    strength = "explicit_call"
                elif not reply_to and str(row["message_id"]) in answered:
                    strength = "answered_trigger"

            if strength:
                row.update(context_kind="speaker_thread", reference_strength=strength)
                row.setdefault("provenance_class", "conversation")
            elif own or (role in {"user", "bot", "assistant"} and target == current_user_id):
                row["context_kind"] = "speaker_related"
                row.setdefault("provenance_class", "ambient")
            else:
                row["context_kind"] = "channel_ambient"
                row.setdefault("provenance_class", "ambient")

    def context(
        self, scope, before_id, *, excluded_ids=(), explicit_reply=False, bot_user_id=None,
    ):
        current_user_id = str(scope.user_id)
        active_chain = filter_channel_context(
            REPLY_CONTEXT.get(), scope.user_id, self.external_context_policy,
        )
        excluded = {str(value) for value in excluded_ids}
        excluded.update(str(row["message_id"]) for row in active_chain if row.get("message_id"))
        candidates = super().candidates(scope, before_id)
        self._classify_channel_rows(candidates, active_chain, current_user_id, bot_user_id)
        base = [row for row in candidates if str(row["message_id"]) not in excluded]

        sources = []
        if not explicit_reply and not active_chain:
            turn = next((
                row for row in reversed(base)
                if row.get("role") == "assistant"
                and row.get("context_kind") == "speaker_thread"
                and str(row.get("reply_target_user_id")) == current_user_id
            ), None)
            if turn is not None:
                sources = [
                    dict(
                        source,
                        context_kind="prior_reply_source",
                        reference_strength="prior_reference_material",
                        source_turn_message_id=str(turn["message_id"]),
                        source_turn_user_id=current_user_id,
                    )
                    for source in reversed(turn.get("prior_reference_sources", ()))
                ]
        sources = filter_channel_context(sources, scope.user_id, self.external_context_policy)
        # Prefer the channel copy's text and attachment metadata when a carried source is
        # still in the window. Keep the causal link and role of the carried reference.
        by_id = {str(row["message_id"]): row for row in base}
        sources = [
            {**source, **by_id.get(str(source["message_id"]), {}),
             "context_kind": "prior_reply_source",
             "reference_strength": "prior_reference_material",
             "provenance_class": "reference_material",
             "source_turn_message_id": source["source_turn_message_id"],
             "source_turn_user_id": current_user_id}
            for source in sources if str(source["message_id"]) not in excluded
        ]
        sources_by_id = {str(row["message_id"]): row for row in sources}
        # Flatten before returning rows. Nested text must never bypass egress policy.
        for row in (*base, *sources):
            row.pop("prior_reference_sources", None)

        seen = set(excluded)
        extra = []
        for target in TARGET_CONTEXT.get():
            for sampled in target.get("sampled_messages", ()):
                message_id = str(sampled.get("message_id", ""))
                if message_id and message_id in seen:
                    continue
                source = sources_by_id.get(message_id, {})
                recent = by_id.get(message_id, {})
                extra.append({
                    **{key: recent[key] for key in ("reply_to_message_id", "trigger_kind")
                       if key in recent},
                    **{key: source[key] for key in ("source_turn_message_id", "source_turn_user_id")
                       if key in source},
                    "message_id": message_id,
                    "user_id": str(target.get("user_id", "")),
                    "author_user_id": str(target.get("user_id", "")),
                    "reply_target_user_id": recent.get("reply_target_user_id"),
                    "direct_trigger": sampled.get("direct_trigger"),
                    **({"has_visual": True} if sampled.get("has_visual") else {}),
                    **({"has_audio": True} if sampled.get("has_audio") else {}),
                    "target_retrieval_mode": str(target.get("retrieval_mode", "")),
                    "explicit_history_request": bool(
                        target.get("explicit_history_request", False)
                    ),
                    "name": str(target.get("name", ""))[:100],
                    "content": str(sampled.get("content", "")),
                    **({"truncated": True} if sampled.get("truncated") else {}),
                    "role": "user",
                    "context_kind": "target_user_history",
                    "provenance_class": "reference_material",
                    "at": str(sampled.get("at", "")),
                })
                if message_id:
                    seen.add(message_id)

        extra = filter_channel_context(extra, scope.user_id, self.external_context_policy)
        extra_ids = {str(row["message_id"]) for row in extra if row.get("message_id")}
        sources = [row for row in sources if str(row["message_id"]) not in extra_ids]
        specialized_ids = extra_ids | sources_by_id.keys()
        ordinary = [row for row in base if str(row["message_id"]) not in specialized_ids]
        speaker_thread = [row for row in ordinary if row["context_kind"] == "speaker_thread"]
        speaker_related = [row for row in ordinary if row["context_kind"] == "speaker_related"]
        ambient = [row for row in ordinary if row["context_kind"] == "channel_ambient"]

        # All lanes share the same remaining text and item budgets. Each lane's
        # configured caps are absolute maxima, not reservations or ratios.
        remaining = max(0, int(self.budget))
        slots = max(0, int(self.max_messages))

        def take(rows, lane, anchors=None):
            nonlocal remaining, slots
            chars = max(0, min(remaining, getattr(self, f"{lane}_max_chars")))
            items = max(0, min(slots, getattr(self, f"{lane}_max_messages")))
            if anchors is None:
                selected, unused = self._take_recent(rows, chars, items)
            else:
                selected, unused = self._take_with_anchors(rows, anchors, chars, items)
            remaining -= chars - unused
            slots -= len(selected)
            return selected

        reply_anchors = {
            str(row["message_id"]) for row in active_chain
            if row.get("context_kind") in {"reply_origin_request", "replied_message"}
        }
        active_reply_selected = take(active_chain, "reply", reply_anchors)
        source_selected = take(sources, "prior_source")

        # A request for a target's history is more relevant than automatic context.
        deep_target = any(row.get("target_retrieval_mode") == "deep" for row in extra)
        target_selected = take(extra, "target_deep" if deep_target else "target_basic")

        turn_anchors = set()
        if speaker_thread:
            latest = speaker_thread[-1]
            trigger_id = str(latest.get("reply_to_message_id") or "")
            if latest.get("role") == "assistant" and any(
                str(row["message_id"]) == trigger_id and row["role"] == "user"
                for row in speaker_thread
            ):
                turn_anchors = {str(latest["message_id"]), trigger_id}
        thread_selected = take(speaker_thread, "thread", turn_anchors)
        related_selected = take(speaker_related, "related")
        ambient_selected = take(ambient, "ambient")

        # All these rows refer to Discord messages in the current channel. Restore snowflake
        # order across categories while keeping the active reply chain in causal order.
        selected = (
            target_selected + thread_selected + related_selected
            + ambient_selected + source_selected
        )

        def snowflake(row):
            message_id = str(row.get("message_id") or "")
            return int(message_id) if message_id.isdecimal() else 0

        selected.sort(key=snowflake)
        return selected + active_reply_selected
