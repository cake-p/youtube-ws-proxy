# Per-googlevideo route decisions and force-file policy.

import os
import time
from . import runtime as rt
from .runtime import HOST_RE, log, vlog


class Decisions:
    # Manual choices outrank force-file and TTL decisions.
    def __init__(self, ttl, force_file):
        self.ttl, self.force_file = ttl, force_file
        self.d, self.manual, self.forced = {}, set(), set()
        self._mt = None

    def _reload(self):
        if not self.force_file:
            return
        try:
            modified = os.path.getmtime(self.force_file)
        except OSError:
            self.forced, self._mt = set(), None
            return
        if modified != self._mt:
            self._mt = modified
            try:
                with open(self.force_file, encoding="utf-8-sig", errors="ignore") as source:
                    self.forced = {match.group(0).lower() for match in HOST_RE.finditer(source.read())}
                log("gv-bad: принудительно через Worker узлов: %d" % len(self.forced))
                elog = rt.event_log()
                if elog:
                    elog.simple("FORCED_FILE_LOADED", file=self.force_file, count=len(self.forced))
            except OSError:
                self.forced = set()

    def get(self, host):
        self._reload()
        if host in self.manual:
            return self.manual[host]
        if host in self.forced:
            return "worker"
        decision = self.d.get(host)
        if decision and decision[1] > time.time():
            return decision[0]
        return None

    def set(self, host, decision, manual=False):
        if decision not in ("direct", "worker"):
            raise ValueError("decision must be direct or worker")
        if self.d.get(host, (None, 0))[0] != decision:
            vlog("Решение:", host, "->", decision)
        self.d[host] = (decision, time.time() + self.ttl)
        if manual:
            self.manual[host] = decision
        # Manual decisions stay effective until set_auto() explicitly removes them.
        if len(self.d) > 4000:
            now = time.time()
            self.d = {key: value for key, value in self.d.items() if value[1] > now}
            if len(self.d) > 4000:
                for key in list(self.d)[:len(self.d) - 4000]:
                    self.d.pop(key, None)

    def is_manual(self, host):
        return host in self.manual
        
    def set_auto(self, host):
        self.manual.pop(host, None)
        self.d.pop(host, None)

