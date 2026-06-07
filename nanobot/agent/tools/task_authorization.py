"""Authorization helpers for tools that mutate external task systems."""

from __future__ import annotations

from nanobot.agent.tools.context import current_request_context


def current_request_can_mutate_tasks() -> bool:
    """Return whether the current chat request may mutate task systems.

    WhatsApp group routing marks this explicitly after checking the group and
    participant allow-lists. Other channels can opt in by adding the same
    metadata key at ingress.
    """
    ctx = current_request_context()
    if ctx is None:
        return False
    return bool((ctx.metadata or {}).get("whatsapp_task_authorized"))


def task_mutation_denied_message() -> str:
    return (
        "Error: task mutations are restricted to authorized WhatsApp group "
        "participants. Ask Levi or Tomer to approve or perform this action."
    )
