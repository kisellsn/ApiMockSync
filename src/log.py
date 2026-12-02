import logging
import sys


class _CurrentStdout(logging.StreamHandler):
    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, value):
        pass


log = logging.getLogger("apimocksync")
if not log.handlers:
    _h = _CurrentStdout()
    _h.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


def set_quiet(quiet: bool) -> None:
    log.setLevel(logging.WARNING if quiet else logging.INFO)
