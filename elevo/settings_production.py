from .settings_base import *  # noqa


DEBUG = False

SECURE_SSL_REDIRECT = False
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SECURE = True
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
SECURE_HSTS_SECONDS = 60 * 60 * 24 * 30
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

# Keep social out of default institutional sales path.
SALES_DEMO_MODE = env.bool("SALES_DEMO_MODE", default=True)
SHOW_SOCIAL_IN_SALES_DEMO = env.bool("SHOW_SOCIAL_IN_SALES_DEMO", default=False)

# The mock executor runs submitted code inside the web server, with access to its
# secrets. It is a local-development tool; never allow it here, whatever the env says.
USE_MOCK_EXECUTOR = False
