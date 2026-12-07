# SOCKS destination policy and browser PAC.

import re


HOST_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+googlevideo\.com", re.I)

def matches_googlevideo(host):
    if not isinstance(host, str):
        return False
    normalized = host.lower()
    if len(normalized) > 253 or normalized.endswith("."):
        return False
    if normalized == "googlevideo.com":
        return True
    return bool(HOST_RE.fullmatch(normalized))

def select_socks_route(host, port, atyp):
    if atyp == 3 and port == 443 and matches_googlevideo(host):
        return "googlevideo-auto"
    return "worker"

def make_pac(domains, host, port):
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    proxy = "SOCKS5 %s:%d" % (host, port)
    return ('function FindProxyForURL(url, host) {\n  host = host.toLowerCase();\n'
            '  if (host == "googlevideo.com" || dnsDomainIs(host, ".googlevideo.com")) return "%s";\n'
            '  return "DIRECT";\n}\n') % proxy
