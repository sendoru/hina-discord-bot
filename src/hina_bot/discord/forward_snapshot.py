"""Visible Discord Forward snapshots, shared by text and visual projection."""

from __future__ import annotations


def message_forward_snapshots(message):
    """Use only the bounded snapshots carried by the forwarding message."""
    return (getattr(message, "message_snapshots", None) or ())[:2]


def message_forward_text(message) -> str:
    """Project the visible Forward snapshots without inventing an original author."""
    forwarded = []
    for snapshot in message_forward_snapshots(message):
        text = str(getattr(snapshot, "content", "") or "")
        if text.strip():
            forwarded.append(
                "[Discord 전달 메시지 (Forward; 원 작성자 확인 불가)]\n"
                + text
            )
    return "\n\n".join(forwarded)
