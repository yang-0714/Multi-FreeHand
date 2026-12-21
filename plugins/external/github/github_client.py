"""GitHub REST client: PAT auth, notifications, enrichment, comments, and followings."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "Multi-FreeHand-GitHub-Channel"
DEFAULT_REQUEST_TIMEOUT_S = 20
MAX_COMMENT_CHARS = 65536
DEFAULT_REASONS = [
    "mention",
    "team_mention",
    "review_requested",
    "assign",
    "comment",
    "author",
]
FOLLOWING_PAGE_SIZE = 100
FOLLOWING_MAX_PAGES = 50
NOTIFICATION_PAGE_SIZE = 50
NOTIFICATION_MAX_PAGES = 5
ISSUE_COMMENT_PAGE_SIZE = 100
ISSUE_COMMENT_MAX_PAGES = 5

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SUBJECT_REF_RE = re.compile(r"/repos/([^/]+)/([^/]+)/(issues|pulls)/([0-9]+)$")
REVIEW_COMMENT_RE = re.compile(r"/repos/([^/]+)/([^/]+)/pulls/comments/([0-9]+)$")
ISSUE_COMMENT_RE = re.compile(r"/repos/([^/]+)/([^/]+)/issues/comments/([0-9]+)$")
REVIEW_RE = re.compile(r"/repos/([^/]+)/([^/]+)/pulls/([0-9]+)/reviews/([0-9]+)$")


class GithubApiError(c.HttpError):
    """A GitHub API error with HTTP status and rate-limit metadata."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        rejected: bool = False,
        rate_limit: bool = False,
    ) -> None:
        super().__init__(message, rejected=rejected)
        self.status = status
        self.rate_limit = rate_limit


class GithubAuthError(GithubApiError):
    """The stored token is missing, expired, or rejected with HTTP 401."""


# ---- shared helpers ----------------------------------------------------------------------------------------------- #
def to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def parse_iso_ms(value: Any) -> int:
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def header_date_iso(headers: dict[str, str], key: str = "date") -> str:
    value = headers.get(key) or headers.get(key.lower()) or ""
    if not value:
        return ""
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_token(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("GitHub token is required")
    text = value.strip()
    if any(ch.isspace() for ch in text):
        raise ValueError("GitHub token must not contain whitespace")
    return text


def api_base(config: dict[str, Any]) -> str:
    return str(config.get("apiURL") or API_BASE).rstrip("/")


def request_timeout_s(config: dict[str, Any]) -> float:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    raw = poll.get("requestTimeoutS", DEFAULT_REQUEST_TIMEOUT_S)
    if isinstance(raw, bool) or raw is None:
        return float(DEFAULT_REQUEST_TIMEOUT_S)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(DEFAULT_REQUEST_TIMEOUT_S)
    if not math.isfinite(value) or value <= 0:
        return float(DEFAULT_REQUEST_TIMEOUT_S)
    return min(22.0, max(1.0, value))


def parse_scopes(value: Any) -> list[str]:
    if not isinstance(value, str):
        return []
    scopes: list[str] = []
    seen: set[str] = set()
    for part in value.split(","):
        text = part.strip()
        if text and text not in seen:
            seen.add(text)
            scopes.append(text)
    return scopes


def write_private_json(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _header_map(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    try:
        items = headers.items()
    except AttributeError:
        return {}
    return {str(key).lower(): str(value) for key, value in items}


def _clean_url(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    return url.strip().split("?", 1)[0].split("#", 1)[0]


# ---- notification normalization ---------------------------------------------------------------------------------- #
def parse_notification_ref(thread: Any) -> dict[str, Any] | None:
    if not isinstance(thread, dict):
        return None
    repository = thread.get("repository") if isinstance(thread.get("repository"), dict) else {}
    full_name = repository.get("full_name") if isinstance(repository.get("full_name"), str) else ""
    if not full_name or not REPO_NAME_RE.fullmatch(full_name):
        return None
    subject = thread.get("subject") if isinstance(thread.get("subject"), dict) else {}
    subject_type = subject.get("type")
    if subject_type not in ("Issue", "PullRequest"):
        return None
    owner, name = full_name.split("/", 1)
    subject_url = subject.get("url") if isinstance(subject.get("url"), str) else ""
    match = SUBJECT_REF_RE.search(_clean_url(subject_url))
    if match is None:
        return None
    if match.group(1).lower() != owner.lower() or match.group(2).lower() != name.lower():
        return None
    number = to_int(match.group(4))
    if number <= 0:
        return None
    latest = subject.get("latest_comment_url")
    return {
        "owner": owner,
        "name": name,
        "repo": full_name,
        "number": number,
        "type": subject_type,
        "kind": "pull" if match.group(3) == "pulls" else "issue",
        "title": str(subject.get("title") or ""),
        "subject_url": subject_url,
        "latest_comment_url": latest if isinstance(latest, str) else "",
    }


def classify_latest_url(url: Any) -> tuple[str, str]:
    clean = _clean_url(url)
    if not clean:
        return "subject", ""
    match = REVIEW_COMMENT_RE.search(clean)
    if match:
        return "review_comment", match.group(3)
    match = ISSUE_COMMENT_RE.search(clean)
    if match:
        return "issue_comment", match.group(3)
    match = REVIEW_RE.search(clean)
    if match:
        return "review", match.group(4)
    return "subject", ""


def event_id_for(thread: Any, ref: dict[str, Any] | None = None) -> str:
    if not isinstance(thread, dict):
        return ""
    thread_id = str(thread.get("id") or "").strip()
    if not thread_id:
        return ""
    ref = ref if ref is not None else parse_notification_ref(thread)
    if ref is None:
        return ""
    kind, detail_id = classify_latest_url(ref.get("latest_comment_url"))
    if kind == "subject":
        return f"{thread_id}:subject:{thread.get('updated_at') or '0'}"
    return f"{thread_id}:{kind}:{detail_id}"


def html_url_fallback(ref: dict[str, Any]) -> str:
    segment = "pull" if ref.get("kind") == "pull" else "issues"
    return f"https://github.com/{ref['repo']}/{segment}/{ref['number']}"


def _selected_line(detail: dict[str, Any] | None) -> int | None:
    if not isinstance(detail, dict):
        return None
    for key in ("line", "original_line", "start_line"):
        value = detail.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def build_event(
    thread: Any,
    ref: dict[str, Any],
    detail_kind: str,
    detail: Any,
    detail_id: str = "",
) -> dict[str, Any] | None:
    if not isinstance(thread, dict) or not isinstance(ref, dict):
        return None
    thread_id = str(thread.get("id") or "").strip()
    if not thread_id:
        return None
    detail_map = detail if isinstance(detail, dict) else {}
    updated_at = str(thread.get("updated_at") or "")
    reason = str(thread.get("reason") or "")
    detail_user = detail_map.get("user") if isinstance(detail_map.get("user"), dict) else {}
    detail_login = str(detail_user.get("login") or "")
    detail_type = str(detail_user.get("type") or "")

    peer = f"issue:{ref['repo']}#{ref['number']}"
    scope = "issue"
    body = ""
    title = str(ref.get("title") or detail_map.get("title") or "")
    url = html_url_fallback(ref)
    created_at = updated_at
    sender = ""
    sender_type = ""
    comment_id = ""
    path = ""
    line: int | None = None
    review_state = ""

    if detail_kind == "review_comment":
        comment_id = str(detail_id or detail_map.get("id") or "")
        if not comment_id.isdigit() or int(comment_id) <= 0:
            return None
        peer = f"review:{ref['repo']}#{ref['number']}:{comment_id}"
        scope = "review"
        sender = detail_login
        sender_type = detail_type
        body = str(detail_map.get("body") or "")
        url = str(detail_map.get("html_url") or url)
        created_at = str(detail_map.get("created_at") or updated_at)
        path = str(detail_map.get("path") or "")
        line = _selected_line(detail_map)
    elif detail_kind == "issue_comment":
        comment_id = str(detail_id or detail_map.get("id") or "")
        if not comment_id.isdigit() or int(comment_id) <= 0:
            return None
        sender = detail_login
        sender_type = detail_type
        body = str(detail_map.get("body") or "")
        url = str(detail_map.get("html_url") or url)
        created_at = str(detail_map.get("created_at") or updated_at)
    elif detail_kind == "review":
        comment_id = str(detail_id or detail_map.get("id") or "")
        if not comment_id.isdigit() or int(comment_id) <= 0:
            return None
        sender = detail_login
        sender_type = detail_type
        body = str(detail_map.get("body") or "")
        url = str(detail_map.get("html_url") or url)
        created_at = str(detail_map.get("submitted_at") or detail_map.get("created_at") or updated_at)
        review_state = str(detail_map.get("state") or "")
    else:
        detail_kind = "subject"
        detail_id = ""
        if detail_map:
            title = str(detail_map.get("title") or title)
            body = str(detail_map.get("body") or "")
            url = str(detail_map.get("html_url") or url)
            created_at = str(detail_map.get("created_at") or updated_at)

    event_id = event_id_for(thread, ref)
    if not event_id:
        return None
    event: dict[str, Any] = {
        "id": event_id,
        "threadId": thread_id,
        "peer": peer,
        "sender": sender,
        "senderType": sender_type,
        "scope": scope,
        "reason": reason,
        "kind": detail_kind,
        "type": ref["type"],
        "repo": ref["repo"],
        "number": ref["number"],
        "title": title,
        "body": body,
        "url": url,
        "createdAt": created_at,
        "updatedAt": updated_at,
    }
    if comment_id:
        event["commentId"] = comment_id
    if path:
        event["path"] = path
    if line is not None:
        event["line"] = line
    if review_state:
        event["state"] = review_state
    return event


def notification_summary(thread: Any) -> dict[str, Any] | None:
    if not isinstance(thread, dict):
        return None
    repository = thread.get("repository") if isinstance(thread.get("repository"), dict) else {}
    subject = thread.get("subject") if isinstance(thread.get("subject"), dict) else {}
    ref = parse_notification_ref(thread)
    return {
        "id": str(thread.get("id") or ""),
        "repo": str(repository.get("full_name") or ""),
        "type": str(subject.get("type") or ""),
        "number": ref["number"] if ref else 0,
        "title": str(subject.get("title") or ""),
        "reason": str(thread.get("reason") or ""),
        "unread": bool(thread.get("unread")),
        "updatedAt": str(thread.get("updated_at") or ""),
        "url": html_url_fallback(ref) if ref else "",
        "apiUrl": str(subject.get("url") or ""),
    }


# ---- client ------------------------------------------------------------------------------------------------------ #
class GithubClient:
    def __init__(self, pdir: Path, account: str, config: dict[str, Any] | None = None) -> None:
        self.pdir = Path(pdir)
        self.account = account
        self.config = config if isinstance(config, dict) else {}

    # ---- state paths -------------------------------------------------------------------------------------------- #
    def credential_path(self) -> Path:
        return c.channel_credential_path(self.pdir, self.account)

    def state_dir(self) -> Path:
        return c.installed_dir(self.pdir) / "state"

    def cooldown_path(self) -> Path:
        return self.state_dir() / "cooldown.json"

    # ---- credentials -------------------------------------------------------------------------------------------- #
    def credentials(self) -> dict[str, Any]:
        return c.read_channel_credential(self.pdir, self.account)

    def token(self, credential: dict[str, Any] | None = None) -> str:
        values = credential if credential is not None else self.credentials()
        return normalize_token(values.get("token"))

    def store_identity(
        self, login: str, uid: Any, name: str, scopes: list[str] | None = None
    ) -> None:
        credential = self.credentials()
        if not credential.get("token"):
            return
        updated = {
            **credential,
            "login": str(login),
            "uid": str(uid),
            "name": str(name or ""),
            "scopes": list(scopes or []),
            "verified_at": c.now_ms(),
        }
        if updated != credential:
            c.write_channel_credential(self.pdir, self.account, updated)

    # ---- cooldown ----------------------------------------------------------------------------------------------- #
    def cooldown_until_ms(self) -> int:
        data = c.read_json(self.cooldown_path(), {})
        accounts = data.get("accounts") if isinstance(data, dict) and isinstance(data.get("accounts"), dict) else {}
        item = accounts.get(self.account) if isinstance(accounts, dict) else None
        until = item.get("until") if isinstance(item, dict) else None
        if isinstance(until, int) and not isinstance(until, bool):
            return until
        return 0

    def _check_cooldown(self) -> None:
        until = self.cooldown_until_ms()
        if until > c.now_ms():
            raise GithubApiError(
                f"GitHub API rate-limit cooldown active until {ms_iso(until)}",
                status=429,
                rejected=True,
                rate_limit=True,
            )

    def _trip_cooldown(self, until_ms: int, status: int) -> None:
        path = self.cooldown_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.parent / ".cooldown.lock"
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                data = c.read_json(path, {})
                accounts = (
                    data.get("accounts")
                    if isinstance(data, dict) and isinstance(data.get("accounts"), dict)
                    else {}
                )
                accounts = dict(accounts)
                accounts[self.account] = {
                    "until": int(until_ms),
                    "status": int(status),
                    "at": c.now_ms(),
                }
                write_private_json(path, {"accounts": accounts})
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _rate_limit_until(self, headers: dict[str, str], status: int) -> int:
        now = c.now_ms()
        retry_after = headers.get("retry-after", "").strip()
        if retry_after:
            try:
                seconds = float(retry_after)
            except ValueError:
                seconds = 0.0
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    return max(now + 1000, int(parsed.timestamp() * 1000))
                except (TypeError, ValueError, OverflowError):
                    seconds = 0.0
            if seconds > 0 and math.isfinite(seconds):
                return now + int(seconds * 1000) + 1000
        remaining = headers.get("x-ratelimit-remaining", "").strip()
        reset = headers.get("x-ratelimit-reset", "").strip()
        if remaining == "0":
            if reset.isdigit():
                reset_ms = int(reset) * 1000
                if reset_ms > now:
                    return reset_ms + 1000
            return now + 60_000
        if status == 429:
            return now + 60_000
        return 0

    # ---- transport ---------------------------------------------------------------------------------------------- #
    def _allowed_url(self, url: str) -> bool:
        base = api_base(self.config)
        return url == base or url.startswith(base + "/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> tuple[Any, dict[str, str], int]:
        self._check_cooldown()
        token = self.token()
        if path.startswith("http://") or path.startswith("https://"):
            if not self._allowed_url(path):
                raise ValueError("GitHub API URL is outside the configured apiURL")
            url = path
        else:
            url = api_base(self.config) + (path if path.startswith("/") else "/" + path)
        if params:
            query = urllib.parse.urlencode(
                {key: str(value) for key, value in params.items() if value is not None}
            )
            if query:
                url = url + ("&" if "?" in url else "?") + query
        request_headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {token}",
        }
        for key, value in (headers or {}).items():
            request_headers[str(key)] = str(value)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=request_timeout_s(self.config)) as response:
                raw = response.read()
                status = response.status
                response_headers = _header_map(response.headers)
        except urllib.error.HTTPError as exc:
            status = exc.code
            response_headers = _header_map(exc.headers)
            try:
                raw = exc.read()
            except Exception:  # noqa: BLE001
                raw = b""
            if status == 304 and allow_not_modified:
                return None, response_headers, 304
            payload: Any = {}
            try:
                parsed = json.loads(raw.decode("utf-8", "replace")) if raw else {}
                payload = parsed
            except ValueError:
                payload = {}
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message") or payload.get("error") or "")
            if not message:
                message = raw.decode("utf-8", "replace")[:200] or f"HTTP {status}"
            message = message.replace(token, "[redacted]")
            if status in (403, 429):
                until = self._rate_limit_until(response_headers, status)
                if until:
                    self._trip_cooldown(until, status)
                    raise GithubApiError(
                        f"GitHub API rate limit exceeded (HTTP {status}); retry after {ms_iso(until)}",
                        status=status,
                        rejected=True,
                        rate_limit=True,
                    )
            if status == 401:
                raise GithubAuthError(
                    "GitHub token is invalid or expired (HTTP 401)", status=401, rejected=True
                )
            if status == 403:
                raise GithubApiError(
                    f"GitHub permission denied (HTTP 403): {message}", status=403, rejected=True
                )
            if status == 404:
                raise GithubApiError(
                    f"GitHub resource not found (HTTP 404): {message}", status=404, rejected=True
                )
            if 400 <= status < 500:
                raise GithubApiError(
                    f"GitHub rejected the request (HTTP {status}): {message}",
                    status=status,
                    rejected=True,
                )
            raise GithubApiError(
                f"GitHub API error (HTTP {status}): {message}", status=status, rejected=False
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise GithubApiError(f"GitHub request failed: {reason}", status=0, rejected=False) from None
        if status == 204 or not raw:
            return {}, response_headers, status
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise GithubApiError("GitHub returned invalid JSON", status=status, rejected=False) from None
        return parsed, response_headers, status

    # ---- account and verification ------------------------------------------------------------------------------- #
    def whoami(self) -> dict[str, Any]:
        credential = self.credentials()
        raw = credential.get("token")
        if not isinstance(raw, str) or not raw.strip():
            return {"loggedIn": False}
        try:
            data, headers, _status = self._request("GET", "/user")
        except GithubAuthError as exc:
            return {"loggedIn": False, "error": str(exc)}
        if not isinstance(data, dict):
            return {"loggedIn": False, "error": "GitHub /user returned invalid data"}
        login = data.get("login")
        uid = data.get("id")
        if (
            not isinstance(login, str)
            or not login.strip()
            or isinstance(uid, bool)
            or not isinstance(uid, int)
            or uid <= 0
        ):
            return {"loggedIn": False, "error": "GitHub /user response is missing login or id"}
        return {
            "loggedIn": True,
            "login": login.strip(),
            "uid": str(uid),
            "name": str(data.get("name") or ""),
            "scopes": parse_scopes(headers.get("x-oauth-scopes", "")),
        }

    def verify_identity(self) -> dict[str, Any]:
        data, headers, _status = self._request("GET", "/user")
        if not isinstance(data, dict):
            raise ValueError("GitHub /user returned invalid data")
        login = data.get("login")
        uid = data.get("id")
        if not isinstance(login, str) or not login.strip():
            raise ValueError("GitHub /user response is missing login")
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            raise ValueError("GitHub /user response is missing id")
        scopes = parse_scopes(headers.get("x-oauth-scopes", ""))
        try:
            self._request("GET", "/notifications", params={"per_page": 1}, allow_not_modified=True)
        except GithubApiError as exc:
            if exc.status == 403 and not exc.rate_limit:
                raise ValueError(
                    "GitHub Notifications API requires a classic personal access token with the "
                    "notifications or repo scope; fine-grained tokens are not supported"
                ) from None
            raise
        name = str(data.get("name") or "")
        self.store_identity(login.strip(), str(uid), name, scopes)
        return {"login": login.strip(), "uid": str(uid), "name": name, "scopes": scopes}

    # ---- notifications ------------------------------------------------------------------------------------------ #
    def list_notifications(
        self,
        *,
        all_: bool = False,
        participating: bool = False,
        since: str | None = None,
        page: int = 1,
        per_page: int = NOTIFICATION_PAGE_SIZE,
        if_modified_since: str | None = None,
    ) -> tuple[list[dict[str, Any]] | None, dict[str, str], int]:
        max_per_page = NOTIFICATION_PAGE_SIZE
        safe_per_page = min(max_per_page, max(1, to_int(per_page, max_per_page)))
        params: dict[str, Any] = {"per_page": str(safe_per_page)}
        if all_:
            params["all"] = "true"
        if participating:
            params["participating"] = "true"
        if since:
            params["since"] = since
        if page > 1:
            params["page"] = str(page)
        headers = {"If-Modified-Since": if_modified_since} if if_modified_since else None
        data, response_headers, status = self._request(
            "GET", "/notifications", params=params, headers=headers, allow_not_modified=True
        )
        if status == 304:
            return None, response_headers, 304
        if not isinstance(data, list):
            raise GithubApiError(
                "GitHub notifications response is not a list", status=status, rejected=False
            )
        return [item for item in data if isinstance(item, dict)], response_headers, status

    def fetch_url(self, url: Any) -> dict[str, Any] | None:
        if not isinstance(url, str) or not url.strip():
            return None
        try:
            data, _headers, _status = self._request("GET", url.strip())
        except GithubApiError as exc:
            if exc.rate_limit or exc.status in (401, 0) or exc.status >= 500:
                raise
            if exc.status in (403, 404, 410):
                return None
            raise
        return data if isinstance(data, dict) else None

    def enrich_notification(self, thread: Any) -> dict[str, Any] | None:
        ref = parse_notification_ref(thread)
        if ref is None:
            return None
        kind, detail_id = classify_latest_url(ref.get("latest_comment_url"))
        if kind == "subject":
            detail = self.fetch_url(ref.get("subject_url"))
        else:
            detail = self.fetch_url(ref.get("latest_comment_url"))
        return build_event(thread, ref, kind, detail, detail_id)

    # ---- followings --------------------------------------------------------------------------------------------- #
    def list_following_page(self, page: int) -> tuple[list[str], bool]:
        data, headers, _status = self._request(
            "GET",
            "/user/following",
            params={"per_page": str(FOLLOWING_PAGE_SIZE), "page": str(max(1, page))},
        )
        if not isinstance(data, list):
            raise GithubApiError(
                "GitHub following response is not a list", status=200, rejected=False
            )
        logins: list[str] = []
        seen: set[str] = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            login = item.get("login")
            if not isinstance(login, str) or not login.strip():
                continue
            text = login.strip()
            if text not in seen:
                seen.add(text)
                logins.append(text)
        link = headers.get("link", "")
        if 'rel="next"' in link or "rel='next'" in link:
            has_more = True
        elif link:
            has_more = False
        else:
            has_more = len(data) >= FOLLOWING_PAGE_SIZE
        return logins, has_more

    # ---- reading ------------------------------------------------------------------------------------------------ #
    def get_issue(self, owner: str, repo: str, number: Any) -> dict[str, Any]:
        number_text = str(to_int(number))
        data, _headers, status = self._request(
            "GET",
            f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
            f"/issues/{number_text}",
        )
        if not isinstance(data, dict):
            raise GithubApiError("GitHub issue response is invalid", status=status, rejected=False)
        return data

    def list_issue_comments(self, owner: str, repo: str, number: Any) -> list[dict[str, Any]]:
        number_text = str(to_int(number))
        comments: list[dict[str, Any]] = []
        for page in range(1, ISSUE_COMMENT_MAX_PAGES + 1):
            params: dict[str, Any] = {
                "per_page": str(ISSUE_COMMENT_PAGE_SIZE),
                "page": str(page),
            }
            data, _headers, status = self._request(
                "GET",
                f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
                f"/issues/{number_text}/comments",
                params=params,
            )
            if not isinstance(data, list):
                raise GithubApiError(
                    "GitHub issue comments response is not a list", status=status, rejected=False
                )
            rows = [item for item in data if isinstance(item, dict)]
            comments.extend(rows)
            if len(data) < ISSUE_COMMENT_PAGE_SIZE:
                break
        return comments

    def get_review_comment(self, owner: str, repo: str, comment_id: Any) -> dict[str, Any] | None:
        data, _headers, _status = self._request(
            "GET",
            f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
            f"/pulls/comments/{str(to_int(comment_id))}",
        )
        return data if isinstance(data, dict) else None

    # ---- writing ------------------------------------------------------------------------------------------------ #
    def create_issue_comment(
        self, owner: str, repo: str, number: Any, body: str
    ) -> dict[str, Any]:
        data, _headers, status = self._request(
            "POST",
            f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
            f"/issues/{str(to_int(number))}/comments",
            body={"body": body},
        )
        if not isinstance(data, dict):
            raise GithubApiError("GitHub returned no comment receipt", status=status, rejected=False)
        return data

    def reply_review_comment(
        self, owner: str, repo: str, number: Any, comment_id: Any, body: str
    ) -> dict[str, Any]:
        data, _headers, status = self._request(
            "POST",
            f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
            f"/pulls/{str(to_int(number))}/comments/{str(to_int(comment_id))}/replies",
            body={"body": body},
        )
        if not isinstance(data, dict):
            raise GithubApiError("GitHub returned no comment receipt", status=status, rejected=False)
        return data
