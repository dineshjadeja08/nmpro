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
        try:
            response = requests.post(EXPO_PUSH_URL, json=messages, headers=headers, timeout=10)
            response.raise_for_status()
            tickets = response.json().get("data", [])
        except (requests.RequestException, ValueError):
            log.warning("Expo push failed for user %s", user_id, exc_info=True)
            continue
        gone = []
        for token, ticket in zip(chunk, tickets if isinstance(tickets, list) else []):
            if ticket.get("status") == "ok":
                accepted += 1
            elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                gone.append(token)
        if gone:
            DeviceToken.objects.filter(token__in=gone).update(is_active=False)
    return accepted
