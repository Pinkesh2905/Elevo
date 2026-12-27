from .settings_base import *  # noqa


DEBUG = True

# Development convenience defaults
# Respect EMAIL_BACKEND from env (handled in settings_base)
# EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

# Password hashing is slow on purpose; tests create hundreds of users and don't need that.
import sys  # noqa: E402

if "test" in sys.argv:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
