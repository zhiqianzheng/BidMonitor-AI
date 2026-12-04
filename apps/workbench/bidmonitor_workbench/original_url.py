"""Check whether a stored notice has a public original that can be opened."""
import ipaddress
import re
import socket
from functools import lru_cache
from urllib.parse import urlsplit

from .collectors.registry import redact_url_secrets
from .source_policy import excluded_aggregator_url

_DOMAIN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$', re.I)


@lru_cache(maxsize=4096)
def public_original_host(url):
    """Validate a browser destination, without any outbound network request."""
    if not isinstance(url, str) or not url or len(url) > 8192:
        return ''
    if '\\' in url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        return ''
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ('https', 'http') or parsed.username is not None or
                parsed.password is not None or not parsed.hostname or parsed.port == 0):
            return ''
        host = parsed.hostname.rstrip('.').encode('idna').decode().lower()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # Browsers also accept historical decimal, octal and hex IPv4 spellings.
            try:
                socket.inet_aton(host)
            except OSError:
                pass
            else:
                return ''
            if not _DOMAIN.fullmatch(host) or host.endswith(('.localhost', '.local', '.internal', '.lan', '.localdomain')):
                return ''
        else:
            if not address.is_global or address.is_multicast:
                return ''
        if excluded_aggregator_url(url) or redact_url_secrets(url) != url or ';jsessionid=' in url.lower():
            return ''
        return host.removeprefix('www.')
    except (UnicodeError, ValueError):
        return ''
