"""Spotify token refresh with retries on transient network failures (v2.26.1).

The cron wrappers force-refresh the Spotify token through Hermes' resolver before
doing anything else. That is one HTTPS POST to accounts.spotify.com, and until
v2.26.1 a single failed connect aborted the whole run: on 2026-12-09 16:00 (poll)
and 2026-12-10 03:00 (refresh) the IPv4 connect timed out after 20 s and the
day's playlist was never written.

``refresh_with_retry`` retries ONLY network-level failures, with backoff. Anything
Spotify actually answered (a 4xx/5xx, a revoked or invalid grant, a re-login
request) is raised at once, unchanged: retrying a dead refresh token gains nothing.

Why the old message said "[Errno 101] Network is unreachable": the host resolves
to an IPv4 and a global IPv6 address, this Pi has no IPv6 default route, and
socket.create_connection reports only the LAST address it tried. So the IPv4
timeout was hidden behind the instant IPv6 failure. ``network_check`` probes each
address family separately and logs the real picture to stderr.

Stdlib only; no import of httpx or Hermes, so it loads on any interpreter.
"""
import errno
import socket
import sys
import time

ACCOUNTS_HOST = "accounts.spotify.com"
# Waits between attempts: 4 attempts in total. Worst case ~150 s of waiting plus
# 4 x the resolver's 20 s connect timeout, well inside the 600 s cron watchdog.
DEFAULT_WAITS = (15, 45, 90)

_NET_ERRNOS = {
    errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNREFUSED, errno.ECONNRESET,
    errno.ECONNABORTED, errno.ETIMEDOUT, errno.ENETDOWN, errno.EHOSTDOWN,
}
# httpx's transport errors, matched by class name so httpx need not be importable.
_TRANSPORT_NAMES = {"TransportError", "TimeoutException", "NetworkError", "ProtocolError"}


class TokenRefreshNetworkError(RuntimeError):
    """Every attempt failed on the network; the last error is chained as __cause__."""


def _chain(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _is_network_exc(e):
    if any(c.__name__ in _TRANSPORT_NAMES for c in type(e).__mro__):
        return True
    if isinstance(e, (ConnectionError, TimeoutError, socket.gaierror, socket.timeout)):
        return True
    return isinstance(e, OSError) and getattr(e, "errno", None) in _NET_ERRNOS


def is_transient(exc):
    """True for a network-level failure worth retrying.

    False for a refusal Spotify actually sent (the plugin marks those
    ``relogin_required``), for an explicit ``retryable=False``, and for local
    errors such as a missing file.
    """
    if getattr(exc, "relogin_required", False):
        return False
    retryable = getattr(exc, "retryable", None)
    if retryable is not None:
        return bool(retryable)
    for e in _chain(exc):
        if _is_network_exc(e):
            return True
    # spotify plugin 2.2.1: a captive-portal / proxy page instead of JSON (not relogin).
    return "non-JSON response" in str(exc)


def network_check(host=ACCOUNTS_HOST, port=443, timeout=5.0):
    """One TCP connect per address family; a short human-readable summary."""
    parts = []
    for fam, label in ((socket.AF_INET, "IPv4"), (socket.AF_INET6, "IPv6")):
        try:
            addr = socket.getaddrinfo(host, port, fam, socket.SOCK_STREAM)[0]
        except Exception as e:
            parts.append(f"{label}: no address ({type(e).__name__})")
            continue
        t0 = time.monotonic()
        s = socket.socket(addr[0], addr[1])
        s.settimeout(timeout)
        try:
            s.connect(addr[4])
            parts.append(f"{label} {addr[4][0]}: ok {int((time.monotonic() - t0) * 1000)} ms")
        except Exception as e:
            parts.append(f"{label} {addr[4][0]}: {type(e).__name__} {e}")
        finally:
            s.close()
    return f"{host}:{port} — " + "; ".join(parts)


def _stderr(msg):
    print(msg, file=sys.stderr, flush=True)


def refresh_with_retry(resolve, *, waits=DEFAULT_WAITS, log=_stderr, sleep=time.sleep,
                       check=network_check, **kwargs):
    """Call ``resolve(**kwargs)``; retry transient network failures after each wait in ``waits``.

    Returns the resolver's result. A non-transient error is re-raised unchanged
    on the spot. When every attempt fails on the network, raises
    TokenRefreshNetworkError (the last error chained) with a message the wrappers
    print as the delivered failure line.
    """
    attempts = len(waits) + 1
    started = time.monotonic()
    for i in range(attempts):
        try:
            result = resolve(**kwargs)
        except Exception as exc:
            if not is_transient(exc):
                raise
            if i == 0 and check is not None:
                try:
                    log("spotify token refresh: network check: " + check())
                except Exception as e:  # diagnostics must never break the run
                    log(f"spotify token refresh: network check failed: {type(e).__name__}: {e}")
            if i == attempts - 1:
                mins = (time.monotonic() - started) / 60
                raise TokenRefreshNetworkError(
                    f"couldn't reach Spotify's login server ({ACCOUNTS_HOST}) after {attempts} "
                    f"attempts over {mins:.1f} min — network problem, not the refresh token "
                    f"(last error: {exc})") from exc
            log(f"spotify token refresh: attempt {i + 1}/{attempts} failed "
                f"({type(exc).__name__}: {exc}); retrying in {waits[i]} s")
            sleep(waits[i])
            continue
        if i:
            log(f"spotify token refresh: ok on attempt {i + 1}/{attempts}")
        return result
