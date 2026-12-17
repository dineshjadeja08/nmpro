"""Push to the NMPRO Partner app through Expo's push service (FCM/APNs behind it).

The app registers its Expo push token at POST /api/devices/register/ (DeviceToken). Job offers are sent on the
"job-alerts" Android channel, which plays the app's job ringtone.
"""
import logging

import requests
from django.conf import settings

from .models import DeviceToken

log = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
BATCH = 100


def is_expo_token(token: str) -> bool:
    return token.startswith(("ExponentPushToken[", "ExpoPushToken["))


def _send(messages, headers, user_id):
    """POST messages to Expo. A user's phones can belong to different Expo projects (old and new app builds);
    Expo refuses such a mixed request (PUSH_TOO_MANY_EXPERIENCE_IDS), so we resend one request per project.
    Yields (messages, tickets) pairs that Expo accepted."""
    try:
        response = requests.post(EXPO_PUSH_URL, json=messages, headers=headers, timeout=10)
        if response.status_code == 400:
            errors = (response.json() or {}).get("errors") or []
            mixed = next((e for e in errors if e.get("code") == "PUSH_TOO_MANY_EXPERIENCE_IDS"), None)
            if mixed and isinstance(mixed.get("details"), dict) and len(messages) > 1:
                by_token = {m["to"]: m for m in messages}
                for project_tokens in mixed["details"].values():
                    group = [by_token[t] for t in project_tokens if t in by_token]
                    if group:
                        yield from _send(group, headers, user_id)
                return
        response.raise_for_status()
        tickets = response.json().get("data", [])
    except (requests.RequestException, ValueError):
        log.warning("Expo push failed for user %s", user_id, exc_info=True)
        return
    yield messages, tickets if isinstance(tickets, list) else []


def _record(group):
    """Count accepted tickets and switch off tokens Expo says are gone."""
    messages, tickets = group
    accepted, gone = 0, []
    for message, ticket in zip(messages, tickets):
        if ticket.get("status") == "ok":
            accepted += 1
        else:
            error = (ticket.get("details") or {}).get("error")
            log.warning("Expo push not accepted: %s %s", error, ticket.get("message", "")[:200])
            if error == "DeviceNotRegistered":
                gone.append(message["to"])
    if gone:
        DeviceToken.objects.filter(token__in=gone).update(is_active=False)
    return accepted


def send_to_user(user_id, title, body, data=None, channel_id="job-alerts", sound="job_alert.wav"):
    """Send one notification to every active Expo token of a user. Returns how many were accepted."""
    if not settings.EXPO_PUSH_ENABLED:
        return 0
    tokens = [t for t in DeviceToken.objects.filter(user_id=user_id, is_active=True).values_list("token", flat=True)
              if is_expo_token(t)]
    if not tokens:
        return 0
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if settings.EXPO_PUSH_ACCESS_TOKEN:
        headers["Authorization"] = f"Bearer {settings.EXPO_PUSH_ACCESS_TOKEN}"
    accepted = 0
    for start in range(0, len(tokens), BATCH):
        chunk = tokens[start:start + BATCH]
        messages = [{"to": t, "title": title, "body": body, "data": data or {}, "sound": sound,
                     "channelId": channel_id, "priority": "high", "ttl": 600} for t in chunk]
        for group in _send(messages, headers, user_id):
            accepted += _record(group)
    return accepted
