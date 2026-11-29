"""In tenant mode nothing of a stranger's starts on a machine whose firewall is not in place.

Everything that starts a container or a build with hardening asks ensure() first. It sets the rules again through the
root helpers, so a helper that is missing or old, or a command that fails, shows here and stops the start.

Blocking: call from a thread.
"""
import threading
import time

from containers import egress, quota
from mesh import helper

TRUSTED_SECONDS = 60          # rules that were just set are not set again for every start

_lock = threading.Lock()
_good_until = 0.0


class FirewallMissing(RuntimeError):
    pass


def ensure() -> None:
    """Raise FirewallMissing unless apps can be kept off this machine and off private addresses right now."""
    global _good_until
    with _lock:
        if time.monotonic() < _good_until:
            return
        try:
            helper.isolate_apps()            # this machine's own ports
            quota.tenant_firewall(True)      # mail, builds, databases
            egress.ensure()                  # private addresses
        except Exception as exc:
            raise FirewallMissing(f"The firewall of this server could not be set up, so nothing is started on it: {exc} "
                                  "(run: cloudbase update)") from None
        _good_until = time.monotonic() + TRUSTED_SECONDS
