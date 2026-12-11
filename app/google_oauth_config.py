"""Public Google Desktop OAuth metadata for packaged builds.

The release build process replaces these values with the product owner's Google
Desktop OAuth metadata. They are intentionally not confidential: installed apps
cannot protect a client secret. Development and tests may override them using
GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET.
"""

PACKAGED_GOOGLE_OAUTH_CLIENT_ID = ""
PACKAGED_GOOGLE_OAUTH_CLIENT_SECRET = ""
