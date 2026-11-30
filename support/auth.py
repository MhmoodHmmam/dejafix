"""Login with a failure limit, since Django has no built-in login throttling.

After MAX_FAILURES failed attempts for one username from one address within WINDOW_SECONDS, the
login answers 429 for that pair until the window passes, even with the right password. The same
message is shown whether or not the user exists. The address is REMOTE_ADDR: X-Forwarded-For is
not trusted, because any client can set it. The counter lives in the cache (per process with the
default backend).

Each attempt is counted before the password is checked, so a burst of parallel posts can't all read
a low count (R20). Failed and throttled logins are logged with the address and a hash of the
username, never the password.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from django.contrib.auth import views as auth_views
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse

MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60
TOO_MANY_REQUESTS = 429
THROTTLED_MESSAGE = "Too many failed attempts. Try again in 15 minutes."

security_log = logging.getLogger("dejafix.security")


def _username(request: HttpRequest) -> str:
    return str(request.POST.get("username", "")).strip().lower()


def _address(request: HttpRequest) -> str:
    return request.META.get("REMOTE_ADDR", "")


def _key(request: HttpRequest) -> str:
    digest = hashlib.sha256(f"{_address(request)}|{_username(request)}".encode()).hexdigest()  # no raw usernames in cache keys
    return f"dejafix:login-failures:{digest}"


def _user_hash(request: HttpRequest) -> str:
    """Enough to group one username's failures in the log without writing the username itself."""
    return hashlib.sha256(_username(request).encode()).hexdigest()[:12]


def _count_attempt(key: str) -> int:
    if cache.add(key, 1, WINDOW_SECONDS):
        return 1
    try:
        return cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, WINDOW_SECONDS)
        return 1


class ThrottledLoginView(auth_views.LoginView):
    redirect_authenticated_user = True

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        # Counted before the password is checked; a successful login clears the count.
        if _count_attempt(_key(request)) > MAX_FAILURES:
            security_log.warning("Login throttled: user=%s address=%s", _user_hash(request), _address(request))
            context = self.get_context_data(form=self.get_form(), throttled_message=THROTTLED_MESSAGE)
            return self.render_to_response(context, status=TOO_MANY_REQUESTS)
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        security_log.warning("Login failed: user=%s address=%s", _user_hash(self.request), _address(self.request))
        return super().form_invalid(form)

    def form_valid(self, form):
        cache.delete(_key(self.request))
        return super().form_valid(form)
