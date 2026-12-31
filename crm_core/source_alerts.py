"""Pure R1-13 source health alert contract and offline recorder (no SMTP or HTTP)."""

from typing import Protocol


ALERT_KINDS = ("skipped", "failed", "low_yield", "zero_records")
URGENT_ALERT_KINDS = ("failed", "low_yield", "zero_records")


class SourceAlertPort(Protocol):
    def send(self, *, source_slug: str, run_id: int | None, kind: str, message: str, occurred_at: str) -> None: ...


class RecordingAlertSink:
    """Offline test/local double capturing outbound Admin source-health alerts."""

    def __init__(self):
        self.messages = []

    def send(self, *, source_slug: str, run_id: int | None, kind: str, message: str, occurred_at: str) -> None:
        self.messages.append({
            "source_slug": source_slug,
            "run_id": run_id,
            "kind": kind,
            "message": message,
            "occurred_at": occurred_at,
            "subject": alert_subject(source_slug, kind),
        })


def alert_subject(source_slug, kind):
    label = (kind or "alert").replace("_", " ").capitalize()
    return f"[Nunify Outbound] Source health: {source_slug} - {label}"


def should_notify_admin(kind):
    return kind in URGENT_ALERT_KINDS


def dispatch_health_alert(port: SourceAlertPort, *, source_slug, run_id, kind, message, occurred_at):
    if kind not in ALERT_KINDS:
        raise ValueError(f"Unsupported source health alert kind: {kind}")
    if not should_notify_admin(kind):
        return False
    port.send(source_slug=source_slug, run_id=run_id, kind=kind, message=message, occurred_at=occurred_at)
    return True
