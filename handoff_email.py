"""Opt-in SMTP transport for local AE handoff notifications."""

import os
import smtplib
import ssl
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import parseaddr

from crm_core.handoffs import DeliveryFailure, POSITIVE_OUTCOMES


def configured_email_delivery(store):
    return HandoffEmailDelivery(store) if os.environ.get("CRM_HANDOFF_EMAIL_ENABLED") == "1" else None


class HandoffEmailDelivery:
    def __init__(self, store):
        self.store = store

    def deliver(self, key, payload):
        host = os.environ.get("CRM_HANDOFF_SMTP_HOST", "").strip()
        sender = parseaddr(os.environ.get("CRM_HANDOFF_SMTP_FROM", ""))[1]
        username = os.environ.get("CRM_HANDOFF_SMTP_USERNAME", "")
        password = os.environ.get("CRM_HANDOFF_SMTP_PASSWORD", "")
        if not host or "@" not in sender or bool(username) != bool(password):
            raise DeliveryFailure("Handoff email requires a configured SMTP host, sender and any paired credentials.")
        try:
            port = int(os.environ.get("CRM_HANDOFF_SMTP_PORT", "587"))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise DeliveryFailure("Handoff email requires a valid SMTP port.") from None

        ae, managers = self.store.notification_recipients(payload["ae_id"])
        if not ae:
            raise DeliveryFailure("The selected AE is no longer active. Review the handoff recipients.")
        recipients = list(dict.fromkeys((ae, *managers)))
        message = _handoff_message(key, payload, sender, ae, recipients[1:])
        data_started = accepted = False
        try:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                if username:
                    smtp.login(username, password)
                if smtp.mail(sender)[0] != 250:
                    raise DeliveryFailure("The email provider rejected the sender.")
                for recipient in recipients:
                    if smtp.rcpt(recipient)[0] not in (250, 251):
                        raise DeliveryFailure("The email provider rejected a recipient before any message was sent.")
                data_started = True
                if smtp.data(message.as_bytes(policy=SMTP))[0] != 250:
                    raise DeliveryFailure("The email provider rejected the handoff message.")
                accepted = True
        except smtplib.SMTPDataError:
            raise DeliveryFailure("The email provider rejected the handoff message.") from None
        except OSError:
            if not accepted:
                detail = ("Delivery is uncertain. Check the recipient inboxes for " + str(message["Message-ID"])
                          + " before retrying.") if data_started else "Could not connect to the configured email provider."
                raise DeliveryFailure(detail) from None
        return str(message["Message-ID"])


def _handoff_message(key, payload, sender, ae, managers):
    account = payload["account"]
    contact = payload["contact"]
    message = EmailMessage()
    message["From"] = sender
    message["To"] = ae
    if managers:
        message["Cc"] = ", ".join(managers)
    message["Subject"] = f"Nunify CRM positive handoff #{account['id']}"
    message["Message-ID"] = f"<nunify-handoff-{key}@{sender.rsplit('@', 1)[1]}>"
    lines = [f"Account: {account['name']}", f"Contact: {contact['name']}"]
    for label, field in (("Title", "title"), ("Email", "email"), ("Phone", "phone"), ("LinkedIn", "linkedin_url")):
        lines.append(f"{label}: {contact.get(field) or 'Unavailable'}")
    lines.extend((
        f"Outcome: {POSITIVE_OUTCOMES[payload['outcome']]}", f"Meeting time: {payload['meeting_at'] or 'Unscheduled'}",
        f"SDR context: {payload['context']}", f"Promised next step: {payload['next_step']}", "", "Recent activities",
    ))
    for activity in payload["conversation"][:10]:
        lines.append(f"{activity['occurred_at']} - {activity['actor']} - {activity['channel']} - {activity['outcome']}")
        if activity["note"]:
            lines.append(activity["note"])
    message.set_content("\n".join(lines))
    return message
