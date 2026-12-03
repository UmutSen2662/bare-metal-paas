"""Shared input validation for values that cross into shell/system boundaries."""

import re

# shadow-utils usernames must start with a letter or underscore and are limited
# to 32 characters. We keep the character set the deploy form already used.
APP_NAME_PATTERN = r"^[a-z][a-z0-9-]{0,31}$"

# Permissive enough for DNS names, localhost, and IPs, but rejects whitespace
# and braces so a domain cannot break out of its Caddyfile block.
DOMAIN_PATTERN = r"^[A-Za-z0-9.-]{1,253}$"

# e.g. node@20, node@lts, python@3.14, node@24:static
LANGUAGE_VERSION_PATTERN = r"^[a-z]+@[A-Za-z0-9.]+(?::static)?$"

# HTTPS clone URLs only. The URL is interpolated into a shell command, so
# whitespace, quotes, backticks, and shell metacharacters are rejected.
REPO_URL_PATTERN = r"^https?://[^\s'\"`;$|&<>\\]+$"

# Build/start commands are intentionally arbitrary, but a newline would let
# them inject extra systemd/Caddy directives. One line only.
COMMAND_PATTERN = r"^[^\r\n]+$"

APP_NAME_RE = re.compile(APP_NAME_PATTERN)
DOMAIN_RE = re.compile(DOMAIN_PATTERN)


def validate_app_name(name: str) -> str:
    """Reject names that are unsafe as Linux usernames and file paths."""
    if not APP_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid app name: {name!r}")
    return name
