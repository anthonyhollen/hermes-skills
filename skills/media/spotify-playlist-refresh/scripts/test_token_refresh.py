#!/usr/bin/env python3
"""
Token-refresh retry suite (v2.26.1).

Covers src/token_refresh.py: the cron wrappers retry the Spotify token refresh on
network failures only (2026-12-10 03:00: one IPv4 connect timeout skipped the
day's refresh), never on a refusal Spotify actually sent, and give up with a
clear message.

Run:  python3 scripts/test_token_refresh.py     (exit 0 on success)
Stdlib only; no network (the network check and sleeps are stubbed).
"""
import errno
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "spotify-refresh" / "src"))
import token_refresh as tr  # noqa: E402

FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


# Stand-ins shaped like httpx's and Hermes' exceptions.
class TransportError(Exception):
    pass


class ConnectError(TransportError):
    pass


class AuthError(RuntimeError):
    def __init__(self, msg, relogin_required=False, retryable=None):
        super().__init__(msg)
        self.relogin_required = relogin_required
        self.retryable = retryable


def network_auth_error():
    """What spotify_auth._token_post raises when the POST never connects."""
    try:
        try:
            raise ConnectError("[Errno 101] Network is unreachable")
        except ConnectError as exc:
            raise AuthError("Spotify token refresh failed: [Errno 101] Network is unreachable") from exc
    except AuthError as e:
        return e


def run(outcomes, **kw):
    """Drive refresh_with_retry with a scripted resolver; return (result|exc, calls, sleeps, logs)."""
    calls, sleeps, logs = [], [], []
    seq = list(outcomes)

    def resolve(**kwargs):
        calls.append(kwargs)
        o = seq.pop(0)
        if isinstance(o, BaseException):
            raise o
        return o

    try:
        res = tr.refresh_with_retry(resolve, sleep=sleeps.append, log=logs.append,
                                    check=lambda: "stub check", force_refresh=True, **kw)
    except Exception as e:  # noqa: BLE001
        res = e
    return res, calls, sleeps, logs


# 1. Transient failures, then success: returns creds, waits per schedule, one network check.
res, calls, sleeps, logs = run([network_auth_error(), network_auth_error(), {"access_token": "T"}])
check("retries then returns creds", res == {"access_token": "T"})
check("resolver kwargs passed through", all(c == {"force_refresh": True} for c in calls) and len(calls) == 3)
check("waits follow DEFAULT_WAITS", sleeps == [15, 45])
check("network check logged once", sum("stub check" in l for l in logs) == 1)
check("success after retry is logged", any("ok on attempt 3/4" in l for l in logs))

# 2. First try succeeds: no sleep, no log noise.
res, calls, sleeps, logs = run([{"access_token": "T"}])
check("first-try success is silent", res == {"access_token": "T"} and not sleeps and not logs)

# 3. Spotify refused the grant (relogin): raised at once, unchanged, no retry.
refused = AuthError("Spotify token refresh failed. Run `hermes spotify login` again.", relogin_required=True)
res, calls, sleeps, logs = run([refused, {"access_token": "T"}])
check("relogin error not retried", res is refused and len(calls) == 1 and not sleeps)

# 4. Explicit retryable=False wins over a network cause.
e = network_auth_error()
e.retryable = False
res, calls, *_ = run([e, {"access_token": "T"}])
check("retryable=False not retried", res is e and len(calls) == 1)

# 5. Local errors are not network errors.
missing = FileNotFoundError(errno.ENOENT, "no auth.json")
res, calls, *_ = run([missing, {"access_token": "T"}])
check("FileNotFoundError not retried", res is missing and len(calls) == 1)
res, calls, *_ = run([ValueError("bad"), {"access_token": "T"}])
check("plain ValueError not retried", isinstance(res, ValueError) and len(calls) == 1)

# 6. All attempts fail on the network: TokenRefreshNetworkError, last error chained, clear text.
errs = [network_auth_error() for _ in range(4)]
res, calls, sleeps, logs = run(errs)
check("gives up after 4 attempts", isinstance(res, tr.TokenRefreshNetworkError) and len(calls) == 4)
check("all waits used", sleeps == [15, 45, 90])
check("last error chained", res.__cause__ is errs[-1])
check("message says network, not token", "network problem, not the refresh token" in str(res)
      and "after 4 attempts" in str(res))

# 7. Custom waits; raw socket-level errors count as transient.
res, calls, sleeps, _ = run([OSError(errno.ETIMEDOUT, "timed out"), TimeoutError("t"), {"access_token": "T"}],
                            waits=(1, 2))
check("custom waits + raw OSError/TimeoutError retried", res == {"access_token": "T"} and sleeps == [1, 2])

# 8. Captive-portal / proxy page (plugin 2.2.1 non-JSON, not relogin) is transient.
portal = AuthError("Spotify token refresh returned a non-JSON response (a proxy or captive portal?).")
check("non-JSON response is transient", tr.is_transient(portal))

# 9. A failing network check never breaks the run.
calls2, logs2 = [], []
def boom():
    raise RuntimeError("dns down")
seq = [network_auth_error(), {"access_token": "T"}]
def resolve(**kw):
    calls2.append(kw)
    o = seq.pop(0)
    if isinstance(o, BaseException):
        raise o
    return o
res = tr.refresh_with_retry(resolve, sleep=lambda s: None, log=logs2.append, check=boom)
check("broken network check is tolerated", res == {"access_token": "T"}
      and any("network check failed" in l for l in logs2))

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'all token_refresh tests passed'}")
sys.exit(1 if FAILS else 0)
