# Configuration primitives shared by CLI and application code.

import re
from urllib.parse import urlsplit
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.I)


class Cfg:
    pass

class ConfigurationError(ValueError):
    pass

def validate_worker_url(value):
    # Validate HTTPS Worker URL and return its hostname and port.
    if not value or not isinstance(value, str):
        raise ConfigurationError("Worker URL не задан")
    if "://" not in value:
        raise ConfigurationError("Worker URL должен начинаться с https://")
    try:
        url = urlsplit(value)
    except ValueError as error:
        raise ConfigurationError("некорректный Worker URL: %s" % error)
    if url.scheme.lower() != "https":
        if url.scheme:
            raise ConfigurationError("Worker URL должен использовать HTTPS, а не %s://" % url.scheme.lower())
        raise ConfigurationError("Worker URL должен начинаться с https://")
    if not url.netloc:
        raise ConfigurationError("Worker URL должен содержать имя хоста")
    if url.username is not None or url.password is not None:
        raise ConfigurationError("Worker URL не должен содержать имя пользователя или пароль")
    if url.path not in ("", "/"):
        raise ConfigurationError("Worker URL должен указывать на корень Worker, без пути")
    if url.query or url.fragment:
        raise ConfigurationError("Worker URL не должен содержать query или fragment")
    try:
        host, port = url.hostname, url.port
    except ValueError as error:
        raise ConfigurationError("некорректный Worker URL: %s" % error)
    if not host:
        raise ConfigurationError("Worker URL должен содержать имя хоста")
    if (any(character.isspace() or ord(character) < 32 for character in host) or
            not host.isascii() or len(host) > 253 or
            any(not _HOST_LABEL_RE.fullmatch(label) for label in host.rstrip(".").split("."))):
        raise ConfigurationError("Worker URL содержит некорректное имя хоста")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigurationError("порт Worker должен находиться в диапазоне 1-65535")
    return host, port or 443
