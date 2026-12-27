"""Small request helpers shared by the apps."""
from django.core.cache import cache
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme


def safe_url(request, candidate):
    """Return `candidate` if it points back at this site, else ''."""
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return ''


def redirect_back(request, default):
    """Redirect to the posted `next`, then the referring page, then `default`; never off-site."""
    return redirect(
        safe_url(request, request.POST.get('next'))
        or safe_url(request, request.META.get('HTTP_REFERER'))
        or default
    )


def over_limit(key, limit, window):
    """Count one hit for `key`; True once more than `limit` arrive within `window` seconds."""
    cache.add(key, 0, window)
    try:
        return cache.incr(key) > limit
    except ValueError:  # expired between the two calls
        cache.set(key, 1, window)
        return False
