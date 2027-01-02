"""Pure durable external sequencer stop-intent processor (Workstream G / R1-01)."""

from __future__ import annotations

from typing import Protocol


MAX_STOP_ATTEMPTS = 3


class StopIntentStore(Protocol):
    def pending_stop_intents(self, *, limit: int = 50) -> list[dict]: ...
    def mark_stop_sent(self, intent_id: int, observed_at) -> None: ...
    def mark_stop_skipped(self, intent_id: int, reason: str, observed_at) -> None: ...
    def mark_stop_retry_or_failed(self, intent_id: int, attempts: int, error: str, *, failed: bool, observed_at) -> None: ...


def process_stop_intents(store: StopIntentStore, adapter, *, clock, limit: int = 50, credential=None) -> dict:
    """Drain durable stop intents using an explicit adapter (offline double in tests).

    External sending remains disabled; this processor performs only contact-stop/pause calls
    when explicitly invoked with a configured adapter.
    """
    summary = {"sent": 0, "skipped": 0, "retried": 0, "failed": 0}
    for intent in store.pending_stop_intents(limit=limit):
        observed = clock()
        ext_contact = str(intent.get("external_contact_id") or "").strip()
        ext_seq = str(intent.get("external_sequence_id") or "").strip()
        if not ext_contact or not ext_seq:
            store.mark_stop_skipped(intent["id"], "Missing verified external membership identity.", observed)
            summary["skipped"] += 1
            continue
        attempts = int(intent.get("attempts") or 0) + 1
        try:
            if hasattr(adapter, "stop_contact"):
                adapter.stop_contact(
                    external_contact_id=ext_contact,
                    external_sequence_id=ext_seq,
                    reason=intent.get("reason") or "suppressed",
                )
            elif hasattr(adapter, "remove_or_pause_contact") and credential is not None:
                adapter.remove_or_pause_contact(
                    credential,
                    ext_seq,
                    ext_contact,
                    action="pause",
                )
            else:
                raise RuntimeError("Sequencer stop adapter is not configured with credentials.")
        except Exception as error:
            failed = attempts >= MAX_STOP_ATTEMPTS
            store.mark_stop_retry_or_failed(
                intent["id"], attempts, str(error)[:240], failed=failed, observed_at=observed,
            )
            summary["failed" if failed else "retried"] += 1
            continue
        store.mark_stop_sent(intent["id"], observed)
        summary["sent"] += 1
    return summary
