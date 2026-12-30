#!/usr/bin/env python3
"""Read remaining AGY (Antigravity/Gemini) quota programmatically.

Reads OAuth credentials from the first of these that exists:
  1. ~/.gemini/antigravity-cli/antigravity-oauth-token   (legacy)
  2. ~/.gemini/jetski-standalone-oauth-token             (written by agy 1.3)
  3. the macOS keychain item (service `gemini`, account `antigravity`), read with
     `security find-generic-password -s gemini -a antigravity -w` (agy 1.5+).
     The value is `go-keyring-base64:<base64 of JSON>` or plain JSON. Only
     `token.refresh_token` is used. Keychain failures name the source
     `keychain gemini/antigravity` and never include the value.
refreshes the access token via Google OAuth2, and queries the CloudCode API endpoints below.

The windows come first from `agy usage --json` (agy 1.6.6), agy's own account view: per model
group a weekly and a five-hour window. It handles its own login, so no token is read for it.
The endpoints are the fallback and the source of the model listing and the AI credits:
https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota         (per-model buckets)
https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary  (account view: per-family 5h/weekly)
https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist            (AI credit balance, best effort)

AI credits: loadCodeAssist is POSTed `{"metadata": {"ideType": "ANTIGRAVITY",
"pluginType": "GEMINI"}}`. Credits come from `paidTier.availableCredits[]`, else
`currentTier.availableCredits[]` (`creditType`, `creditAmount` as string or int).
`minimumCreditAmountForUsage` is taken from the credit entry, its tier, or the
response top level, else 1. Output gains `credits: {status, balance, minimum,
credit_type, source}`. status is `ok` (balance >= minimum), `exhausted` (balance
below minimum) or `unknown` (with `cause`: call failed, no tier, no credits list).
Unknown credits change nothing else. When credits are `exhausted` the quota is
unusable whatever the windows say, so `tightest_remaining_percent` and every
family read status `ok`, 0, `cause: "AI credits balance too low"`,
`exhausted_by: "ai_credits"`, each family keeping its own `reset_time`, and
`--percent` prints 0.

Usage:
    ./agy-usage.py           # human-readable (Gemini models by default)
    ./agy-usage.py --all     # include other non-Claude models
    ./agy-usage.py --claude  # ALSO include Claude buckets (opt-in, see Note)
    ./agy-usage.py --json    # machine-readable, with independent Gemini and Claude families
    ./agy-usage.py --percent # bare integer percentage (lowest remaining among Gemini models)

Exit codes:
    0  successfully retrieved quota
    2  headroom unknown / error reading credentials

Note:
    The machine-readable result always reports Gemini and Claude as independent
    families. The legacy top-level number is always the Gemini family result
    (--all/--claude only widen the model listing); null with a cause when unknown. The endpoint gives these families separate allowances and reset
    schedules. `families` uses the summary endpoint when it answers, else the
    per-model buckets. Each family names its own `source` and its `windows`; a family
    read from the per-model buckets has no weekly number and says `weekly: "not reported"`,
    because those buckets follow the five-hour window (#1850: 97% there, 91% weekly).
    `family_source` is the Gemini family's source. Observed 2026-09-17: 20
    Gemini buckets shared one percentage and reset, while two Claude buckets were
    at 0% and reset six hours later.

    --all is for inspection, not routing. It admits buckets such as
    gpt-oss-120b-medium that sit at 0% and would drive tightest_remaining_percent
    to 0, refusing every dispatch. Route off the default output.

    The model list below is NOT an exhaustive catalog of valid agy models. It only
    contains models for which the CloudCode quota endpoint returned a bucket in
    this response (i.e. models with recorded usage / an assigned quota bucket on
    this account). A newly-released or rarely-used slug (observed: gemini-3.8-flash-low,
    2026-09-08 — works fine via `agy --model`, absent from this probe) can be
    completely valid and still not appear here. Do not conclude a model does not
    exist because it is missing from this output — check `agy models` (or
    `agy-office/scripts/agy-model.sh`) for the actual catalog instead.
"""

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Ordered: first existing file wins. agy 1.3 moved the token; older installs
# keep the legacy location.
TOKEN_LOCATIONS = (
    "~/.gemini/antigravity-cli/antigravity-oauth-token",
    "~/.gemini/jetski-standalone-oauth-token",
)


def token_paths():
    """Expanded at call time so HOME is read when the probe runs, not at import."""
    return [os.path.normpath(os.path.expanduser(p)) for p in TOKEN_LOCATIONS]

# ---------------------------------------------------------------------------
# OAuth client credentials are DISCOVERED from the installed Antigravity CLI,
# never hard-coded here.
#
# They used to be literals in this file. GitHub push protection blocked a
# branch over them (Google OAuth Client ID + Secret, 2026-09-15) and it was
# right to: whatever RFC 8252 says about installed-app secrets not being
# confidential, a credential committed to a repo cannot be rotated without a
# commit, and it turns every future push to this repo into a secret-scanning
# negotiation.
#
# `agy` is a single self-contained binary that necessarily carries the client
# it authenticates as, so the values are already present on any machine that
# can run this probe at all. Reading them from there keeps exactly one copy on
# disk, owned by the tool that owns the credential, and picks up a rotation the
# moment the CLI is upgraded.
# ---------------------------------------------------------------------------
TOKEN_URL = "https://oauth2.googleapis.com/token"
# agy 1.5 talks to the daily host (11k requests in its own log on 2026-11-23). For the
# same account the prod host answers with idle windows (reset = now + window, 100%)
# and no gemini-4 bucket, which let Hydrogen pass the reserve gate at ~0% left
# (#1339). The prod host is a fallback for when the daily host fails.
DAILY_HOST = "https://daily-cloudcode-pa.googleapis.com"
PROD_HOST = "https://cloudcode-pa.googleapis.com"
API_HOSTS = (DAILY_HOST, PROD_HOST)


def _api_url(host, method):
    return f"{host}/v1internal:{method}"


QUOTA_URL = _api_url(DAILY_HOST, "retrieveUserQuota")
# The account view agy itself shows ("5h ... weekly ..."): per model GROUP, with a
# five-hour and a weekly window. Found in agy 1.4.3's own log
# (~/.gemini/antigravity-cli/log, quota_manager.go) and callable with the same
# OAuth token and an empty JSON body.
SUMMARY_URL = _api_url(DAILY_HOST, "retrieveUserQuotaSummary")
LOAD_CODE_ASSIST_URL = _api_url(DAILY_HOST, "loadCodeAssist")
LOAD_CODE_ASSIST_BODY = {"metadata": {"ideType": "ANTIGRAVITY", "pluginType": "GEMINI"}}
CREDITS_EXHAUSTED_CAUSE = "AI credits balance too low"
# Gemini 4 (Hydrogen) is reported as its own family. With no gemini-4 bucket the
# allowance is unknown, and it reads as exhausted rather than inheriting the
# Gemini number, so routing never launches Hydrogen blind (#1339).
GEMINI_4_FAMILY = "gemini-4"
GEMINI_4_UNREPORTED_CAUSE = "gemini-4 allowance not reported; treated as exhausted"
GEMINI_4_MODEL = re.compile(r"gemini-4(?![0-9])")
# The fallback host's windows read idle (100%) for an account agy shows nearly
# spent, so its numbers are never trusted as headroom: only its credits are.
FALLBACK_HOST_CAUSE = "only the fallback quota host answered; its windows read idle, so headroom is unknown"
# The daily attempt is short so the fallback still fits Office's 20 s probe timeout.
DAILY_TIMEOUT_S = 5
# `agy usage --json` takes 3 to 10 s (2026-12-30) and runs beside the endpoint calls. Those stalled for 10 to 40 s
# on the same day, so once agy has answered the probe waits for them only until ENDPOINT_WAIT_S after its start.
ENDPOINT_WAIT_S = 15
AGY_USAGE_SOURCE = "agy usage"
AGY_USAGE_TIMEOUT_S = 12
WEEKLY_NOT_REPORTED = "not reported"
UA = "antigravity-cli"

CLIENT_ID_RE = re.compile(rb"[0-9]{10,}-[a-z0-9]{28,}\.apps\.googleusercontent\.com")
# Exactly 28 characters after the prefix -- Google's fixed client-secret shape.
# NOT `{20,}` and NOT a negative lookahead: in the agy binary the secret abuts
# unrelated string data with no delimiter, so a greedy match runs past the end
# of the credential, and a lookahead matches nothing at all. Both were observed;
# the greedy one produced a plausible value the token endpoint simply rejected.
CLIENT_SECRET_RE = re.compile(rb"GOCSPX-[A-Za-z0-9_-]{28}")
CREDENTIAL_CACHE = os.path.expanduser("~/.cache/auto-office/agy-oauth-client.json")


def _scan_agy_binary(path):
    """Every (client_id, secret) candidate in the agy binary.

    A LIST, not a pair: the binary carries more than one client id and there is
    no reliable structural way to tell which is live. Proximity to the secret
    picks the wrong one, and match order is an implementation detail of
    whatever bundler produced the binary. Rather than encode a brittle "it is
    the second one", hand over every candidate and let the token endpoint
    adjudicate; the winner is cached, so the ambiguity costs one extra request
    once per agy upgrade.

    Streamed in chunks with an overlap, not read whole: the binary is ~180 MB
    and this probe sits on the routing path. The overlap is so a match
    straddling a chunk boundary is not missed -- without it the probe would
    fail intermittently, on some installs and not others.
    """
    ids, secrets = [], []
    tail_bytes = b""
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                buf = tail_bytes + chunk
                for m in CLIENT_ID_RE.finditer(buf):
                    v = m.group(0).decode()
                    if v not in ids:
                        ids.append(v)
                for m in CLIENT_SECRET_RE.finditer(buf):
                    v = m.group(0).decode()
                    if v not in secrets:
                        secrets.append(v)
                tail_bytes = buf[-256:]
    except OSError:
        return []
    return [(i, s) for i in ids for s in secrets]


def _binary_key(binary):
    """Cache key on (path, size, mtime) so an agy upgrade invalidates it.
    Not a content hash: hashing 180 MB to avoid scanning 180 MB saves nothing."""
    st = os.stat(binary)
    return {"path": binary, "size": st.st_size, "mtime": int(st.st_mtime)}


def _read_cached_pair(key):
    try:
        with open(CREDENTIAL_CACHE, "r") as fh:
            blob = json.load(fh)
    except (OSError, ValueError):
        return None
    if all(blob.get(k) == v for k, v in key.items()):
        cid, sec = blob.get("client_id"), blob.get("client_secret")
        if cid and sec:
            return (cid, sec)
    return None


def _write_cached_pair(key, cid, sec):
    try:
        os.makedirs(os.path.dirname(CREDENTIAL_CACHE), exist_ok=True)
        fd = os.open(CREDENTIAL_CACHE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({**key, "client_id": cid, "client_secret": sec}, fh)
    except OSError:
        pass


def resolve_oauth_client():
    """(candidates, cache_key, error). Never returns a baked-in default.

    EXPLICIT ENVIRONMENT FIRST, then discovery -- a deliberate inversion of
    "discover, falling back to env". An override that applies only when
    discovery fails is not an override: with `agy` installed it would silently
    do nothing, which is the more confusing of the two failures.
    """
    env_id = os.environ.get("AGY_OAUTH_CLIENT_ID")
    env_secret = os.environ.get("AGY_OAUTH_CLIENT_SECRET")
    if env_id and env_secret:
        return [(env_id, env_secret)], None, None
    if env_id or env_secret:
        return [], None, (
            "Set BOTH AGY_OAUTH_CLIENT_ID and AGY_OAUTH_CLIENT_SECRET, or neither "
            "(one alone cannot authenticate, and silently pairing it with a "
            "discovered value would mix two clients)."
        )

    binary = shutil.which("agy")
    if not binary:
        return [], None, (
            "`agy` not found on PATH, so OAuth client credentials cannot be "
            "discovered. Install the Antigravity CLI, or set "
            "AGY_OAUTH_CLIENT_ID and AGY_OAUTH_CLIENT_SECRET."
        )

    try:
        key = _binary_key(binary)
    except OSError as exc:
        return [], None, f"Cannot stat {binary}: {exc}"

    cached = _read_cached_pair(key)
    if cached:
        return [cached], key, None

    candidates = _scan_agy_binary(binary)
    if not candidates:
        return [], key, (
            f"Could not find OAuth client credentials in {binary}. The CLI's "
            "internals may have changed; set AGY_OAUTH_CLIENT_ID and "
            "AGY_OAUTH_CLIENT_SECRET to override."
        )
    return candidates, key, None


KEYCHAIN_SOURCE = "keychain gemini/antigravity"
KEYCHAIN_CMD = ["security", "find-generic-password", "-s", "gemini", "-a", "antigravity", "-w"]
KEYCHAIN_PREFIX = "go-keyring-base64:"


def _refresh_token_from(data):
    tok_obj = data.get("token") if isinstance(data, dict) else None
    refresh_token = tok_obj.get("refresh_token") if isinstance(tok_obj, dict) else None
    return refresh_token if refresh_token and isinstance(refresh_token, str) else None


def read_keychain_refresh_token():
    """(refresh_token, error, attempted). attempted is False off macOS, without
    `security`, or when the item is absent: those are "not found", not failures.
    Errors name the source and never include the keychain value."""
    if sys.platform != "darwin":
        return None, None, False
    try:
        res = subprocess.run(KEYCHAIN_CMD, capture_output=True, timeout=5, check=False)
    except FileNotFoundError:
        return None, None, False
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"Failed to read {KEYCHAIN_SOURCE}: {type(e).__name__}", True
    if res.returncode == 44:  # errSecItemNotFound
        return None, None, False
    if res.returncode != 0:
        return None, f"Failed to read {KEYCHAIN_SOURCE}: security exited {res.returncode}", True
    try:
        value = (res.stdout or b"").decode("utf-8").strip()
        if value.startswith(KEYCHAIN_PREFIX):
            value = base64.b64decode(value[len(KEYCHAIN_PREFIX):], validate=True).decode("utf-8")
        data = json.loads(value)
    except (ValueError, binascii.Error):
        return None, (
            f"Malformed value in {KEYCHAIN_SOURCE}: not base64 or JSON "
            "(agy may have changed its layout; run `agy` and log in again)"
        ), True
    refresh_token = _refresh_token_from(data)
    if not refresh_token:
        return None, (
            f"{KEYCHAIN_SOURCE} has an unrecognised format: no token.refresh_token "
            "(agy may have changed its layout; run `agy` and log in again)"
        ), True
    return refresh_token, None, True


def read_refresh_token():
    """(refresh_token, error): file locations in order, then the macOS keychain."""
    paths = token_paths()
    token_path = next((p for p in paths if os.path.exists(p)), None)
    if token_path:
        try:
            with open(token_path, "r") as f:
                data = json.load(f)
        except Exception as e:
            return None, f"Failed to read token file {token_path}: {e}"
        refresh_token = _refresh_token_from(data)
        if not refresh_token:
            return None, (
                f"Token file {token_path} has an unrecognised format: no token.refresh_token "
                "(agy may have changed its layout; run `agy` and log in again)"
            )
        return refresh_token, None
    refresh_token, err, _ = read_keychain_refresh_token()
    if refresh_token or err:
        return refresh_token, err
    tried = paths + ([KEYCHAIN_SOURCE] if sys.platform == "darwin" else [])
    return None, "Token not found; tried " + ", ".join(tried) + " (run `agy` and log in)"


def get_refreshed_access_token():
    refresh_token, err = read_refresh_token()
    if err:
        return None, err

    candidates, cache_key, cred_err = resolve_oauth_client()
    if cred_err:
        return None, cred_err

    last_error = None
    for client_id, client_secret in candidates:
        payload = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token"
        }).encode("utf-8")

        req = urllib.request.Request(
            TOKEN_URL,
            data=payload,
            headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"}
        )

        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                token_json = json.load(res)
                access_token = token_json.get("access_token")
                if not access_token:
                    return None, "No access_token returned by OAuth refresh"
                if cache_key:
                    _write_cached_pair(cache_key, client_id, client_secret)
                return access_token, None
        except urllib.error.HTTPError as e:
            body = e.read()[:200].decode("utf-8", "replace")
            last_error = f"OAuth token refresh failed ({e.code}): {body}"
            # A rejected CLIENT means this candidate is the wrong one -- try the
            # next. `invalid_grant` means the user's refresh token is dead, which
            # no other candidate can fix, so stop.
            if "invalid_grant" in body:
                return None, last_error
            if e.code in (400, 401):
                continue
            return None, last_error
        except urllib.error.URLError as e:
            return None, f"OAuth token refresh unreachable: {e.reason}"

    return None, last_error or "No OAuth client candidates available"


def _post_quota(url, access_token, body=None, timeout=10):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": UA,
        "Content-Type": "application/json"
    }

    data = json.dumps(body).encode("utf-8") if body is not None else b"{}"
    req = urllib.request.Request(url, data=data, headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.load(res), None
    except urllib.error.HTTPError as e:
        body = e.read()[:200].decode("utf-8", "replace")
        return None, f"API returned status {e.code}: {body}"
    except urllib.error.URLError as e:
        return None, f"Quota API unreachable: {e.reason}"
    except Exception as e:
        return None, f"Failed to query quota API: {e}"


def _credit_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def credits_from(response):
    """Credits block from a loadCodeAssist response. Never raises."""
    unknown = {"status": "unknown", "balance": None, "minimum": None, "credit_type": None, "source": None}
    if not isinstance(response, dict):
        return {**unknown, "cause": "loadCodeAssist returned no usable response"}
    tiers = [(n, response.get(n)) for n in ("paidTier", "currentTier") if isinstance(response.get(n), dict)]
    if not tiers:
        return {**unknown, "cause": "loadCodeAssist reported no tier"}
    for source, tier in tiers:
        entries = tier.get("availableCredits")
        for entry in entries if isinstance(entries, list) else []:
            balance = _credit_int(entry.get("creditAmount")) if isinstance(entry, dict) else None
            if balance is None:
                continue
            minimum = next((m for m in (
                _credit_int(c.get("minimumCreditAmountForUsage")) for c in (entry, tier, response)
            ) if m is not None), 1)
            return {
                "status": "ok" if balance >= minimum else "exhausted",
                "balance": balance,
                "minimum": minimum,
                "credit_type": entry.get("creditType"),
                "source": source,
            }
    return {**unknown, "cause": "loadCodeAssist reported no availableCredits"}


def fetch_agy_quota():
    """(per-model quota, account-view summary, credits, error). Summary and credits
    are best effort: the summary is None when its endpoint fails (families fall back
    to the buckets) and credits are `unknown` when loadCodeAssist fails.

    The per-model quota is read from the first host in API_HOSTS that answers; the
    summary and credits come from that same host, and `api_host` names it."""
    access_token, err = get_refreshed_access_token()
    if err:
        return None, None, None, err
    errors = []
    for host in API_HOSTS:
        kwargs = {"timeout": DAILY_TIMEOUT_S} if host == DAILY_HOST else {}
        data, err = _post_quota(_api_url(host, "retrieveUserQuota"), access_token, **kwargs)
        if not err:
            break
        errors.append(f"{host}: {err}")
    else:
        return None, None, None, "; ".join(errors)
    data = {**data, "api_host": host} if isinstance(data, dict) else {"buckets": [], "api_host": host}
    summary, _ = _post_quota(_api_url(host, "retrieveUserQuotaSummary"), access_token)
    loaded, load_err = _post_quota(_api_url(host, "loadCodeAssist"), access_token, LOAD_CODE_ASSIST_BODY)
    credits = {
        "status": "unknown", "balance": None, "minimum": None, "credit_type": None,
        "source": None, "cause": f"loadCodeAssist failed: {load_err}",
    } if load_err else credits_from(loaded)
    return data, summary, credits, None


def read_agy_usage():
    """(summary, cause): agy's own account view in the retrieveUserQuotaSummary shape, or None and why.

    `agy usage --json` answers {"command": {"data": {"groups": [{"name", "buckets": [{"id", "window",
    "remaining_fraction", "reset_time"}]}]}}}. Its output is never echoed, only the cause of a failure."""
    binary = shutil.which("agy")
    if not binary:
        return None, "agy not found on PATH"
    try:
        res = subprocess.run([binary, "usage", "--json"], capture_output=True, stdin=subprocess.DEVNULL,
                             timeout=AGY_USAGE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return None, f"agy usage gave no answer in {AGY_USAGE_TIMEOUT_S} s"
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"agy usage failed: {type(e).__name__}"
    if res.returncode != 0:
        return None, f"agy usage exited {res.returncode}"
    try:
        groups = json.loads((res.stdout or b"").decode("utf-8"))["command"]["data"]["groups"]
        summary = {"groups": [{"displayName": g.get("name"), "buckets": [
            {"bucketId": b.get("id"), "window": b.get("window"),
             "remainingFraction": b.get("remaining_fraction"), "resetTime": b.get("reset_time")}
            for b in g.get("buckets") or []]} for g in groups]}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, "agy usage answered in an unknown format"
    if not summary_families(summary):
        return None, "agy usage reported no readable window"
    return summary, None


def _summary_family(group):
    name = str(group.get("displayName") or "").lower()
    ids = " ".join(str(b.get("bucketId") or "") for b in group.get("buckets") or []).lower()
    if "gemini" in name or "gemini" in ids:
        return "gemini"
    if "claude" in name or "3p-" in ids:
        return "claude"
    return None


def summary_families(summary):
    """Per-family tightest window from the account-view summary, {} when unusable.

    A family's headroom is its tightest window (5h or weekly) -- the same number
    agy's status line shows against the model."""
    families = {}
    groups = summary.get("groups") if isinstance(summary, dict) else None
    for group in groups if isinstance(groups, list) else []:
        family = _summary_family(group) if isinstance(group, dict) else None
        buckets = [b for b in group.get("buckets") or [] if isinstance(b, dict)] if family else []
        buckets = [b for b in buckets if isinstance(b.get("remainingFraction"), (int, float))]
        if not buckets:
            continue
        tightest = min(buckets, key=lambda b: b["remainingFraction"])
        families[family] = {
            "tightest_remaining_percent": int(round(tightest["remainingFraction"] * 100, 1)),
            "reset_time": tightest.get("resetTime"),
            "status": "ok",
        }
    return families


def summary_windows(summary):
    """Per family, each named window (weekly, 5h) with its percent and reset, {} when unusable."""
    windows = {}
    for group in summary.get("groups") or [] if isinstance(summary, dict) else []:
        family = _summary_family(group) if isinstance(group, dict) else None
        for b in group.get("buckets") or [] if family else []:
            if isinstance(b, dict) and b.get("window") and isinstance(b.get("remainingFraction"), (int, float)):
                windows.setdefault(family, {})[str(b["window"])] = {
                    "remaining_percent": int(round(b["remainingFraction"] * 100, 1)),
                    "reset_time": b.get("resetTime"),
                }
    return windows


def _apply_summary(families, summary, source):
    """Replace each family the summary reports, naming its source and windows. Returns the families replaced."""
    account, windows = summary_families(summary), summary_windows(summary)
    for name, family in account.items():
        families[name] = {**family, "source": source, "windows": windows.get(name, {}),
                          **({} if "weekly" in windows.get(name, {}) else {"weekly": WEEKLY_NOT_REPORTED})}
    return set(account)


def process_quota(data, all_models=False, include_claude=False):
    buckets = data.get("buckets", [])
    models = {}
    filtered_buckets = []
    min_pct = None

    for b in buckets:
        frac = b.get("remainingFraction")
        if not isinstance(frac, (int, float)):
            continue  # a bucket with no readable fraction is unknown, never 100%
        model_id = b.get("modelId") or ""
        model_lower = model_id.lower()

        # Claude is a separate allowance on a separate reset, and agy is used
        # here for Gemini only -- so it is excluded unless asked for explicitly.
        is_claude = "claude" in model_lower
        if is_claude and not include_claude:
            continue

        is_gemini = model_lower.startswith("gemini")
        if not all_models and not (is_gemini or is_claude):
            continue

        pct = round(frac * 100, 1)
        reset_time = b.get("resetTime")

        models[model_id] = {
            "remaining_percent": pct,
            "reset_time": reset_time
        }
        filtered_buckets.append(b)

        if min_pct is None or pct < min_pct:
            min_pct = pct

    family_buckets = {"gemini": [], "claude": [], GEMINI_4_FAMILY: []}
    for bucket in buckets:
        if not isinstance(bucket.get("remainingFraction"), (int, float)):
            continue
        model_id = str(bucket.get("modelId") or "").lower()
        if model_id.startswith("gemini"):
            family_buckets["gemini"].append(bucket)
            if GEMINI_4_MODEL.match(model_id):
                family_buckets[GEMINI_4_FAMILY].append(bucket)
        elif "claude" in model_id:
            family_buckets["claude"].append(bucket)

    families = {}
    for family, members in family_buckets.items():
        if not members and family == GEMINI_4_FAMILY:
            families[family] = {
                "tightest_remaining_percent": 0,
                "reset_time": None,
                "status": "ok",
                "cause": GEMINI_4_UNREPORTED_CAUSE,
                "exhausted_by": "unreported",
            }
            continue
        if not members:
            families[family] = {
                "tightest_remaining_percent": None,
                "reset_time": None,
                "status": "unknown",
                "cause": f"{family} family quota not reported",
            }
            continue
        tightest = min(members, key=lambda bucket: bucket["remainingFraction"])
        families[family] = {
            "tightest_remaining_percent": int(round(tightest["remainingFraction"] * 100, 1)),
            "reset_time": tightest.get("resetTime"),
            "status": "ok",
        }

    return {
        "tightest_remaining_percent": int(min_pct) if min_pct is not None else None,
        "families": families,
        "models": models,
        "raw_buckets": filtered_buckets,
        "note": (
            "models lists only quota-tracked buckets returned by this response, not an "
            "exhaustive catalog of valid agy models. A model's absence here does not mean "
            "it does not exist — check `agy models` for the actual catalog."
        )
    }


def read_sources():
    """(quota, summary, credits, error, usage, usage_cause). The endpoints run in a daemon thread, so a stalled one
    never holds back an answer agy already gave.

    Without that answer the probe waits for them with no deadline of its own, on purpose: Office kills a probe after
    20 s and then uses its last good reading (`candidates._stale_fallback`). It does that only for a timeout, so a
    probe that gave up by itself and reported unknown would lose that reading."""
    started = time.monotonic()
    box = {}

    def endpoints():
        try:
            box["result"] = fetch_agy_quota()
        except Exception as e:  # reported below as an error, never as headroom
            box["result"] = (None, None, None, f"quota endpoints failed: {type(e).__name__}")

    worker = threading.Thread(target=endpoints, daemon=True)
    worker.start()
    usage, usage_cause = read_agy_usage()
    worker.join(max(0.0, ENDPOINT_WAIT_S - (time.monotonic() - started)) if usage else None)
    result = box.get("result") or (None, None, None, f"no answer in {ENDPOINT_WAIT_S} s")
    return (*result, usage, usage_cause)


def main(argv):
    raw_data, summary, credits, err, usage, usage_cause = read_sources()
    if err and usage:
        # agy's own view needs no token from this probe, so a failed endpoint only costs the listing and credits.
        err_cause, raw_data, summary, err = err, {"buckets": []}, None, None
        credits = {"status": "unknown", "balance": None, "minimum": None, "credit_type": None,
                   "source": None, "cause": f"quota endpoints: {err_cause}"}
    if err:
        if "--json" in argv:
            unknown_family = {
                "tightest_remaining_percent": None,
                "reset_time": None,
                "status": "unknown",
            }
            print(json.dumps({
                "error": err,
                "remaining_percent": None,
                "tightest_remaining_percent": None,
                "families": {family: dict(unknown_family) for family in ("gemini", "claude", GEMINI_4_FAMILY)},
            }, indent=2))
        else:
            print(f"AGY quota probe UNKNOWN: {err}", file=sys.stderr)
        return 2

    all_models = "--all" in argv
    include_claude = "--claude" in argv
    processed = process_quota(
        raw_data, all_models=all_models, include_claude=include_claude
    )
    processed["api_host"] = raw_data.get("api_host")
    families = processed["families"]
    for family in families.values():
        if family.get("status") == "ok" and not family.get("exhausted_by"):
            family.update({"source": "retrieveUserQuota", "weekly": WEEKLY_NOT_REPORTED})
    _apply_summary(families, summary, "retrieveUserQuotaSummary")
    if processed["api_host"] not in (None, DAILY_HOST):
        for name, family in families.items():
            if name == GEMINI_4_FAMILY:
                # Never launch Hydrogen on a fallback reading, even one that names a gemini-4 bucket.
                family.update({"tightest_remaining_percent": 0, "status": "ok", "cause": FALLBACK_HOST_CAUSE,
                               "exhausted_by": "unreported"})
            elif family.get("status") == "ok":
                family.update({"tightest_remaining_percent": None, "status": "unknown", "cause": FALLBACK_HOST_CAUSE})
    # agy's own view outranks every endpoint, also when only the fallback host answered.
    from_agy = _apply_summary(families, usage, AGY_USAGE_SOURCE)
    if usage_cause:
        processed["agy_usage_cause"] = usage_cause
    # Hydrogen draws on the Gemini allowance (one shared weekly bucket on the daily
    # host, 2026-11-23), so gemini-4 never reads above the Gemini family. agy lists the
    # Gemini 4 models inside its Gemini group, so that group also answers for an unreported gemini-4.
    gemini, gemini_4 = families["gemini"], families[GEMINI_4_FAMILY]
    if "gemini" in from_agy and gemini_4.get("exhausted_by") == "unreported":
        gemini_4 = families[GEMINI_4_FAMILY] = dict(gemini)
    if gemini.get("status") == "ok" and gemini["tightest_remaining_percent"] < gemini_4["tightest_remaining_percent"]:
        families[GEMINI_4_FAMILY] = dict(gemini)
    processed["scope"] = "gemini+claude" if include_claude else (
        "gemini+other" if all_models else "gemini"
    )
    processed["family_source"] = families["gemini"].get("source")
    # The legacy number is always the Gemini family result, whatever --all/--claude
    # list, so it never disagrees with `families.gemini` (and stays unknown, with
    # the family's cause, when that is).
    gemini = processed["families"]["gemini"]
    if gemini["status"] == "ok":
        processed["tightest_remaining_percent"] = gemini["tightest_remaining_percent"]
    else:
        processed["tightest_remaining_percent"] = None
        processed["cause"] = gemini.get("cause") or "quota unavailable"
    processed["credits"] = credits
    if credits and credits.get("status") == "exhausted":
        for family in processed["families"].values():
            family.update({
                "tightest_remaining_percent": 0,
                "status": "ok",
                "cause": CREDITS_EXHAUSTED_CAUSE,
                "exhausted_by": "ai_credits",
            })
        processed.update({
            "tightest_remaining_percent": 0,
            "cause": CREDITS_EXHAUSTED_CAUSE,
            "exhausted_by": "ai_credits",
        })
    tightest_pct = processed["tightest_remaining_percent"]
    if tightest_pct is None:
        processed.setdefault("cause", "no quota bucket with a readable remainingFraction")

    if "--percent" in argv:
        if tightest_pct is None:
            print(f"AGY quota probe UNKNOWN: {processed['cause']}", file=sys.stderr)
            return 2
        print(tightest_pct)
        return 0
    elif "--json" in argv:
        print(json.dumps(processed, indent=2))
        return 0
    else:
        print("=== AGY (Antigravity/Gemini) Quota ===")
        print(f"Scope: {processed['scope']}"
              + ("" if include_claude else "  (Claude excluded; pass --claude to include)"))
        if credits and credits.get("status") != "unknown":
            print(f"AI credits: {credits['status']} (balance {credits['balance']}, minimum {credits['minimum']})")
        partial = processed["families"]["gemini"].get("weekly") == WEEKLY_NOT_REPORTED
        print(("Gemini Headroom, weekly limit not reported: " if partial else "Overall Tightest Headroom: ")
              + (f"{tightest_pct}% left" if tightest_pct is not None else f"UNKNOWN ({processed['cause']})"))
        print(f"Source: {processed['family_source'] or 'none'}"
              + (f" ({processed['agy_usage_cause']})" if processed.get("agy_usage_cause") else ""))
        for window, info in processed["families"]["gemini"].get("windows", {}).items():
            print(f"  - {window}: {info['remaining_percent']}% remaining (resets: {info['reset_time'] or 'N/A'})")
        print("\nModel Breakdown (quota-tracked models only — NOT an exhaustive catalog;")
        print("a model missing here may still be valid, check `agy models` before ruling it out):")
        for model_id, info in processed["models"].items():
            pct = info["remaining_percent"]
            reset = info.get("reset_time", "N/A")
            print(f"  - {model_id}: {pct}% remaining (resets: {reset})")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
