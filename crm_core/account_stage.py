"""Account stage transitions initiated from the account page."""

from datetime import datetime
from typing import Protocol

from crm_core.assignment import require_revision


DISQUALIFICATION_REASONS = {
    "wrong_fit": "Wrong fit",
    "no_events": "No events",
    "already_customer": "Already customer",
    "competitor": "Competitor",
    "other": "Other",
}
DISQUALIFICATION_DISPLAY_REASONS = {
    **DISQUALIFICATION_REASONS,
    "low_fit": "Low fit",
    "manager_override": "Manager override",
    "suppressed": "Suppressed",
}
MANUAL_STAGES = {"nurture", "disqualified"}
TERMINAL_STAGES = {"won", "lost"}
PROTECTED_STAGES = {"positive", "handed_off"} | TERMINAL_STAGES


class InvalidAccountStage(ValueError):
    pass


class AccountStageConflict(ValueError):
    pass


class AccountStageStore(Protocol):
    def manual_disqualification_reason(self, account_id: int) -> str | None: ...

    def save_account_stage(self, account, actor_id: int, stage: str, reason: str,
                           occurred_at: datetime) -> None: ...


def can_change_account_stage(account):
    return bool(account["owner_id"]) and account["stage"] not in PROTECTED_STAGES


def change_account_stage(store: AccountStageStore, account, *, actor_id, revision, expected_stage,
                         stage, reason, occurred_at):
    require_revision(account, revision)
    if expected_stage != account["stage"]:
        raise AccountStageConflict("The account stage changed while this form was open. Reload the account.")
    if not can_change_account_stage(account):
        raise AccountStageConflict("This account stage is protected from manual changes.")
    if stage not in MANUAL_STAGES:
        raise InvalidAccountStage("Choose Nurture or Disqualified.")
    if stage == "disqualified" and reason not in DISQUALIFICATION_REASONS:
        raise InvalidAccountStage("Choose a disqualification reason.")
    if stage == "nurture":
        reason = ""
    if stage == account["stage"] and (not reason or reason == store.manual_disqualification_reason(account["id"])):
        return False
    store.save_account_stage(account, actor_id, stage, reason, occurred_at)
    return True
