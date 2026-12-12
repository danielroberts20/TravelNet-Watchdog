"""
Audit trail of what was done from the admin page: manual actions (requested, finished, refused) and maintenance
changes, with the caller's address. A small JSON-lines file, newest kept, rewritten atomically. It only RECORDS:
it never raises into a request, and it never decides anything.
"""
import json
import logging
import os
import tempfile
import threading

log = logging.getLogger(__name__)
_lock = threading.Lock()


class ActionLog:
    def __init__(self, path: str | None, max_records: int = 300):
        self.path, self.max_records = path, max_records

    def record(self, event: dict) -> None:
        if not self.path:
            return
        try:
            with _lock:
                lines = self._lines()
                lines.append(json.dumps(event))
                lines = lines[-self.max_records:]
                directory = os.path.dirname(self.path) or "."
                fd, tmp = tempfile.mkstemp(prefix=".actions-", dir=directory)
                try:
                    with os.fdopen(fd, "w") as f:
                        f.write("\n".join(lines) + "\n")
                    os.replace(tmp, self.path)
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
        except Exception as e:
            log.warning("Could not write the action log: %s", type(e).__name__)

    def _lines(self) -> list[str]:
        try:
            with open(self.path) as f:
                return [ln.rstrip("\n") for ln in f if ln.strip()]
        except OSError:
            return []

    def recent(self, n: int = 50) -> list[dict]:
        out = []
        for ln in self._lines()[-n:]:
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return out[::-1]                       # newest first


LOG = ActionLog(None)


def configure(path: str | None) -> ActionLog:
    global LOG
    LOG = ActionLog(path)
    return LOG
