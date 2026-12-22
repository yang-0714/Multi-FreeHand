#!/usr/bin/env python3
"""GitHub channel plugin CLI: token verification, notifications, comments, polling, and channel worker."""

from __future__ import annotations

import json
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

REPO_PLUGINS = Path(__file__).resolve().parents[2]
for _path in (str(REPO_PLUGINS), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
from _shared import common as c  # noqa: E402
from _shared import platform_compat as fcntl
from _shared import delivery  # noqa: E402
import github_client as tc  # noqa: E402

PLUGIN = "github"
PDIR = Path(__file__).resolve().parent
CLI_HELP = "`multi-freehand plugin github --help`"
SEED = c.channel_seed()

ISSUE_TARGET_RE = re.compile(r"^issue:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]+)$")
REVIEW_TARGET_RE = re.compile(
    r"^review:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]+):([0-9]+)$"
)
BARE_TARGET_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]+)$")

OPS = {
    "whoami": "Check the stored GitHub token live and return the signed-in login, user id, name, and token scopes.",
    "verify": "Verify the stored classic PAT, check Notifications API access, and cache the login for the Web hint.",
    "list": "List recent GitHub notification threads: args {all?, participating?, since?, page?, perPage?}.",
    "thread": "Read an issue or pull request with its conversation comments: args {target}.",
    "send": "Comment on an issue/PR or reply to an inline pull request review comment; text only; returns a send receipt.",
    "poll": "Run one incremental notification poll; the first poll establishes a baseline unless poll.replayUnread is true.",
    "receive": "Runtime: deliver one raw GitHub notification event unchanged to the bound Chat.",
}


def client_for(account: str, config: dict[str, Any]) -> tc.GithubClient:
    return tc.GithubClient(PDIR, account, config)


@contextmanager
def _state_transaction(
    outer: dict[str, Any] | None = None, *, locked: bool = False
) -> Iterator[dict[str, Any]]:
    if locked:
        state = outer if isinstance(outer, dict) else c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = c.channel_seed()
        yield state
        c.write_json(c.state_path(PDIR), state)
        return
    with c.state_lock(PDIR):
        state = c.load_state(PDIR, SEED)
        if not isinstance(state, dict):
            state = c.channel_seed()
        yield state
        c.write_json(c.state_path(PDIR), state)


# ---- send -------------------------------------------------------------------------------------------------------- #
def _positive_digits(value: Any, label: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{label} must be a positive integer")
    text = str(value).strip()
    if not text.isdigit() or int(text) <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return text


def _parse_target(target: str, *, allow_bare: bool = False) -> dict[str, Any]:
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target is required")
    text = target.strip()
    match = ISSUE_TARGET_RE.fullmatch(text)
    if match:
        owner, repo = match.group(1), match.group(2)
        if owner in (".", "..") or repo in (".", ".."):
            raise ValueError("target has an invalid owner/repo")
        return {
            "kind": "issue",
            "owner": owner,
            "repo": repo,
            "number": _positive_digits(match.group(3), "issue number"),
            "commentId": "",
        }
    match = REVIEW_TARGET_RE.fullmatch(text)
    if match:
        owner, repo = match.group(1), match.group(2)
        if owner in (".", "..") or repo in (".", ".."):
            raise ValueError("target has an invalid owner/repo")
        return {
            "kind": "review",
            "owner": owner,
            "repo": repo,
            "number": _positive_digits(match.group(3), "pull request number"),
            "commentId": _positive_digits(match.group(4), "review comment id"),
        }
    if allow_bare:
        match = BARE_TARGET_RE.fullmatch(text)
        if match:
            owner, repo = match.group(1), match.group(2)
            if owner in (".", "..") or repo in (".", ".."):
                raise ValueError("target has an invalid owner/repo")
            return {
                "kind": "issue",
                "owner": owner,
                "repo": repo,
                "number": _positive_digits(match.group(3), "issue number"),
                "commentId": "",
            }
        raise ValueError(
            "target must be issue:<owner>/<repo>#<number>, "
            "review:<owner>/<repo>#<number>:<comment_id>, or <owner>/<repo>#<number>"
        )
    raise ValueError(
        "target must be issue:<owner>/<repo>#<number> or "
        "review:<owner>/<repo>#<number>:<comment_id>"
    )


def _send_callable(
    client: tc.GithubClient, parsed: dict[str, Any], text: str
) -> Callable[[], Any]:
    def send_one() -> Any:
        try:
            if parsed["kind"] == "issue":
                result = client.create_issue_comment(
                    parsed["owner"], parsed["repo"], parsed["number"], text
                )
            else:
                result = client.reply_review_comment(
                    parsed["owner"],
                    parsed["repo"],
                    parsed["number"],
                    parsed["commentId"],
                    text,
                )
        except tc.GithubApiError as exc:
            prefix = "GitHub rejected send: " if exc.rejected else "GitHub send outcome unknown: "
            raise c.HttpError(prefix + str(exc), rejected=exc.rejected) from None
        if isinstance(result, dict):
            comment_id = result.get("id")
            if isinstance(comment_id, int) and not isinstance(comment_id, bool) and comment_id > 0:
                return {
                    "messageId": str(comment_id),
                    "id": comment_id,
                    "url": str(result.get("html_url") or ""),
                }
            if isinstance(comment_id, str) and comment_id.isdigit():
                return {
                    "messageId": comment_id,
                    "id": int(comment_id),
                    "url": str(result.get("html_url") or ""),
                }
        return result

    return send_one


def _send(
    account: str,
    config: dict[str, Any],
    value: dict[str, Any],
    state: dict[str, Any],
    turn: str | None,
) -> dict[str, Any]:
    client = client_for(account, config)
    value = {**value, "target": c.channel_target(value)}
    target = c.need(str(value.get("target") or ""), "target")
    if value.get("image") is not None:
        raise ValueError("GitHub send supports text only")
    c.content_fields(value, ("text",))
    text = c.need(value.get("text"), "text")
    if len(text) > tc.MAX_COMMENT_CHARS:
        raise ValueError(f"text must be at most {tc.MAX_COMMENT_CHARS} characters")
    client.token()
    parsed = _parse_target(target)
    return c.send_receipt(
        PLUGIN, account, value, state, _send_callable(client, parsed, text), turn=turn
    )


def send(
    account: str,
    config: dict[str, Any],
    peer: str | None,
    message: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    turn: str | None = None,
) -> dict[str, Any]:
    value = dict(message) if isinstance(message, dict) else {}
    if peer and not value.get("target"):
        value["target"] = peer
    if state is None:
        with _state_transaction() as loaded:
            return _send(account, config, value, loaded, turn)
    return _send(account, config, value, state, turn)


def send_job(account: str, config: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    return send(account, config, job.get("peer"), job.get("message") or {})


# ---- followings (bili-aligned delivery defaults) ----------------------------------------------------------------- #
FOLLOWINGS_TTL_MS = 24 * 60 * 60 * 1000
FOLLOWINGS_RETRY_MS = 60 * 60 * 1000
FOLLOWINGS_MAX_PAGES = tc.FOLLOWING_MAX_PAGES


def followings_path(account: str) -> Path | None:
    folder = delivery.chat_folder(PLUGIN, account, state=True)
    return None if folder is None else folder / "followings.json"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _login_entries(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    logins: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        text = item.strip()
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        logins.append(text)
    return logins


def _load_followings_cache(path: Path, account: str, login: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("account") != account:
        return None
    if str(data.get("login") or "").lower() != login.lower() or not login:
        return None
    logins = _login_entries(data.get("logins"))
    fetched = data.get("fetchedAt", 0)
    attempted = data.get("attemptedAt", 0)
    if (
        logins is None
        or not _is_int(fetched)
        or fetched < 0
        or not _is_int(attempted)
        or attempted < 0
    ):
        return None
    return {
        "version": 1,
        "account": account,
        "login": login,
        "logins": logins,
        "fetchedAt": fetched,
        "attemptedAt": attempted,
    }


def _followings_fresh(cache: dict[str, Any], now: int) -> bool:
    fetched = cache.get("fetchedAt")
    return _is_int(fetched) and 0 < fetched <= now and now - fetched < FOLLOWINGS_TTL_MS


def _followings_refresh_throttled(cache: dict[str, Any] | None, now: int) -> bool:
    if cache is None:
        return False
    attempted = cache.get("attemptedAt")
    return _is_int(attempted) and 0 < attempted <= now and now - attempted < FOLLOWINGS_RETRY_MS


@contextmanager
def _followings_lock(path: Path) -> Iterator[bool]:
    lock_path = path.with_name(".followings.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _fetch_followings_page(client: tc.GithubClient, page: int) -> tuple[list[str], bool]:
    return client.list_following_page(page)


def _fetch_followed_logins(client: tc.GithubClient) -> list[str]:
    logins: list[str] = []
    seen: set[str] = set()
    for page in range(1, FOLLOWINGS_MAX_PAGES + 1):
        items, has_more = _fetch_followings_page(client, page)
        for login in items:
            if not isinstance(login, str) or not login.strip():
                continue
            text = login.strip()
            key = text.lower()
            if key not in seen:
                seen.add(key)
                logins.append(text)
        if not has_more:
            break
    return logins


def _save_followings_cache(path: Path, value: dict[str, Any]) -> None:
    tc.write_private_json(path, value)


def _login_set(logins: list[str]) -> set[str]:
    return {item.lower() for item in logins if item}


def _refresh_followings(
    path: Path,
    account: str,
    client: tc.GithubClient,
    login: str,
    cache: dict[str, Any] | None,
    now: int,
) -> set[str]:
    old_logins = list(cache["logins"]) if cache else []
    fetched_at = cache["fetchedAt"] if cache else 0
    try:
        logins = _fetch_followed_logins(client)
    except Exception as exc:  # noqa: BLE001
        _save_followings_cache(
            path,
            {
                "version": 1,
                "account": account,
                "login": login,
                "fetchedAt": fetched_at,
                "attemptedAt": now,
                "logins": old_logins,
            },
        )
        print(f"github followings refresh failed: {exc}", file=sys.stderr, flush=True)
        return _login_set(old_logins)
    _save_followings_cache(
        path,
        {
            "version": 1,
            "account": account,
            "login": login,
            "fetchedAt": now,
            "attemptedAt": now,
            "logins": logins,
        },
    )
    return _login_set(logins)


def _followed_logins(
    account: str, client: tc.GithubClient, now: int | None = None
) -> set[str]:
    path = followings_path(account)
    if path is None:
        return set()
    login = str(client.credentials().get("login") or "").strip()
    if not login:
        return set()
    current_time = c.now_ms() if now is None else now
    cache = _load_followings_cache(path, account, login)
    current = _login_set(cache["logins"]) if cache else set()
    if cache is not None and _followings_fresh(cache, current_time):
        return current
    if _followings_refresh_throttled(cache, current_time):
        return current
    with _followings_lock(path) as acquired:
        if not acquired:
            return current
        cache = _load_followings_cache(path, account, login)
        current = _login_set(cache["logins"]) if cache else set()
        if cache is not None and _followings_fresh(cache, current_time):
            return current
        if _followings_refresh_throttled(cache, current_time):
            return current
        return _refresh_followings(path, account, client, login, cache, current_time)


def _default_delivery(sender: str, followed: set[str]) -> str:
    if sender and sender.lower() in followed:
        return "remind"
    return "queue"


# ---- inbound notification delivery ------------------------------------------------------------------------------- #
def _parse_event(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("event must be an object")
    event_id = raw.get("id")
    peer = raw.get("peer")
    sender = raw.get("sender")
    scope = raw.get("scope")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event is missing id")
    if not isinstance(peer, str) or not peer.strip():
        raise ValueError("event is missing peer")
    _parse_target(peer)
    if sender is None:
        sender = ""
    if not isinstance(sender, str):
        raise ValueError("event sender must be a string")
    if scope not in ("issue", "review"):
        scope = "review" if peer.startswith("review:") else "issue"
    result = dict(raw)
    result["id"] = event_id.strip()
    result["peer"] = peer.strip()
    result["sender"] = sender.strip()
    result["scope"] = scope
    return result


def receive_raw(
    args: dict[str, Any], state: dict[str, Any], account: str, config: dict[str, Any]
) -> Any:
    raw = args.get("event") if isinstance(args.get("event"), dict) else args
    if not isinstance(raw, dict):
        raise ValueError("event must be an object")
    client = client_for(account, config)
    if "subject" in raw and "repository" in raw:
        event = client.enrich_notification(raw)
        if event is None:
            raise ValueError("GitHub notification is not an Issue or PullRequest thread")
        payload = event
    else:
        event = _parse_event(raw)
        payload = raw
    meta = {
        "id": event["id"],
        "target": event["peer"],
        "sender": event["sender"],
        "scope": event["scope"],
    }
    return delivery.receive(
        PLUGIN,
        account,
        meta,
        payload,
        state,
        lambda: _default_delivery(event["sender"], _followed_logins(account, client)),
    )


# ---- incremental notification polling ---------------------------------------------------------------------------- #
def _reasons_filter(poll: dict[str, Any]) -> set[str] | None:
    raw = poll.get("reasons", tc.DEFAULT_REASONS)
    if raw is None:
        raw = tc.DEFAULT_REASONS
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError("poll.reasons must be a list of strings")
    values = {item.strip().lower() for item in raw if item.strip()}
    return values or None


def _repos_filter(poll: dict[str, Any]) -> set[str] | None:
    raw = poll.get("repos", [])
    if raw is None:
        return None
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ValueError("poll.repos must be a list of owner/repo strings")
    values: set[str] = set()
    for item in raw:
        text = item.strip()
        if not text:
            continue
        if not tc.REPO_NAME_RE.fullmatch(text):
            raise ValueError("poll.repos entries must be owner/repo strings")
        values.add(text.lower())
    return values or None


def _poll_interval_s(headers: dict[str, str]) -> int:
    raw = headers.get("x-poll-interval", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _account_login(client: tc.GithubClient) -> str:
    login = str(client.credentials().get("login") or "").strip()
    if login:
        return login
    me = client.whoami()
    if me.get("loggedIn"):
        login = str(me.get("login") or "").strip()
        if login:
            client.store_identity(login, me.get("uid"), me.get("name"), me.get("scopes"))
            return login
    return ""


def _state_cursors(state: dict[str, Any]) -> dict[str, Any]:
    cursors = state.get("cursors")
    if not isinstance(cursors, dict):
        cursors = {}
        state["cursors"] = cursors
    return cursors


def _ensure_cursor(cursors: dict[str, Any], key: str, now: int) -> dict[str, Any]:
    current = cursors.get(key)
    if not isinstance(current, dict):
        current = {"initializedAt": now, "seen": []}
    else:
        current = dict(current)
    raw_seen = current.get("seen")
    current["seen"] = (
        [item for item in raw_seen if isinstance(item, str)] if isinstance(raw_seen, list) else []
    )
    cursors[key] = current
    return current


def _append_seen(seen: list[str], event_id: str) -> list[str]:
    updated = [item for item in seen if item != event_id]
    updated.append(event_id)
    return updated[-500:]


def _later_iso(current: Any, candidate: Any) -> str:
    first = current if isinstance(current, str) else ""
    second = candidate if isinstance(candidate, str) else ""
    if not first:
        return second
    if not second:
        return first
    return second if tc.parse_iso_ms(second) > tc.parse_iso_ms(first) else first


def _baseline_cursor(
    account: str,
    client: tc.GithubClient,
    cursor_key: str,
    tx: Callable[[], Any],
    now: int,
) -> dict[str, Any]:
    items, headers, _status = client.list_notifications(
        all_=True, per_page=tc.NOTIFICATION_PAGE_SIZE, page=1
    )
    items = items or []
    max_updated = max(
        (tc.parse_iso_ms(item.get("updated_at")) for item in items if isinstance(item, dict)),
        default=0,
    )
    if max_updated > 0:
        baseline_iso = tc.ms_iso(max_updated)
    else:
        baseline_iso = (
            tc.header_date_iso(headers, "last-modified")
            or tc.header_date_iso(headers, "date")
            or tc.now_iso()
        )
    seen_ids: list[str] = []
    for item in items:
        event_id = tc.event_id_for(item)
        if event_id and event_id not in seen_ids:
            seen_ids.append(event_id)
    cursor = {
        "lastUpdatedAt": baseline_iso,
        "lastModified": headers.get("last-modified", ""),
        "seen": seen_ids[:500],
        "initializedAt": now,
        "updatedAt": now,
        "lastPolledAt": now,
    }
    with tx() as state:
        _state_cursors(state)[cursor_key] = cursor
    return {
        "baseline": True,
        "count": 0,
        "received": [],
        "pollIntervalS": _poll_interval_s(headers),
    }


def _poll_account(
    account: str,
    config: dict[str, Any],
    *,
    received: list[Any] | None = None,
    outer_state: dict[str, Any] | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    client = client_for(account, config)
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    replay_unread = bool(poll.get("replayUnread"))
    reasons = _reasons_filter(poll)
    repos = _repos_filter(poll)
    ignore_bots = poll.get("ignoreBots", True) is not False
    cursor_key = f"{account}:notifications"

    def tx():
        return _state_transaction(outer_state, locked=locked)

    with tx() as state:
        cursors = state.get("cursors") if isinstance(state.get("cursors"), dict) else {}
        raw_cursor = cursors.get(cursor_key)
    cursor = raw_cursor if isinstance(raw_cursor, dict) else None
    now = c.now_ms()
    if cursor is None and not replay_unread:
        return _baseline_cursor(account, client, cursor_key, tx, now)

    first_replay = cursor is None
    all_flag = False if first_replay else True
    since: str | None = None
    if_modified_since: str | None = None
    cursor_ms = 0
    cursor_last_iso = ""
    seen: list[str] = []
    if cursor is not None:
        cursor_last_iso = str(cursor.get("lastUpdatedAt") or "")
        cursor_ms = tc.parse_iso_ms(cursor_last_iso)
        if cursor_ms > 0:
            since = tc.ms_iso(max(0, cursor_ms - 60_000))
        last_modified = cursor.get("lastModified")
        if isinstance(last_modified, str) and last_modified:
            if_modified_since = last_modified
        raw_seen = cursor.get("seen")
        if isinstance(raw_seen, list):
            seen = [item for item in raw_seen if isinstance(item, str)]
    seen_set = set(seen)

    items: list[dict[str, Any]] = []
    first_headers: dict[str, str] = {}
    page = 1
    while page <= tc.NOTIFICATION_MAX_PAGES:
        data, headers, status = client.list_notifications(
            all_=all_flag,
            since=since,
            page=page,
            per_page=tc.NOTIFICATION_PAGE_SIZE,
            if_modified_since=if_modified_since if page == 1 else None,
        )
        if page == 1:
            first_headers = headers
        if status == 304 or data is None:
            break
        items.extend(data)
        if len(data) < tc.NOTIFICATION_PAGE_SIZE:
            break
        page += 1
    poll_interval = _poll_interval_s(first_headers)

    if not items:
        if cursor is None:
            baseline_iso = (
                tc.header_date_iso(first_headers, "last-modified")
                or tc.header_date_iso(first_headers, "date")
                or tc.now_iso()
            )
            with tx() as state:
                _state_cursors(state)[cursor_key] = {
                    "lastUpdatedAt": baseline_iso,
                    "lastModified": first_headers.get("last-modified", ""),
                    "seen": [],
                    "initializedAt": now,
                    "updatedAt": now,
                    "lastPolledAt": now,
                }
        return {
            "baseline": False,
            "count": 0,
            "received": [],
            "pollIntervalS": poll_interval,
        }

    max_fetched_ms = max(
        (tc.parse_iso_ms(item.get("updated_at")) for item in items if isinstance(item, dict)),
        default=0,
    )
    candidates: list[tuple[int, str, dict[str, Any], str]] = []
    queued: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        thread_id = str(item.get("id") or "").strip()
        if not thread_id:
            continue
        reason = str(item.get("reason") or "").strip().lower()
        if reasons is not None and reason not in reasons:
            continue
        repository = item.get("repository") if isinstance(item.get("repository"), dict) else {}
        repo = str(repository.get("full_name") or "").strip()
        if repos is not None and repo.lower() not in repos:
            continue
        ref = tc.parse_notification_ref(item)
        if ref is None:
            continue
        event_id = tc.event_id_for(item, ref)
        if not event_id or event_id in seen_set or event_id in queued:
            continue
        updated_ms = tc.parse_iso_ms(item.get("updated_at"))
        if cursor_ms > 0 and updated_ms > 0 and updated_ms < cursor_ms:
            continue
        queued.add(event_id)
        candidates.append((updated_ms, thread_id, item, event_id))
    candidates.sort(key=lambda entry: (entry[0], entry[1]))

    my_login = _account_login(client).lower() if candidates else ""
    followed: set[str] | None = None
    results: list[Any] = []
    current_seen = list(seen)
    for updated_ms, _thread_id, item, _expected_id in candidates:
        event = client.enrich_notification(item)
        if event is None:
            continue
        event_id = str(event.get("id") or "")
        if not event_id or event_id in seen_set:
            continue
        sender = str(event.get("sender") or "")
        sender_type = str(event.get("senderType") or "")
        if sender and my_login and sender.lower() == my_login:
            continue
        if ignore_bots and (sender_type.lower() == "bot" or sender.lower().endswith("[bot]")):
            continue
        if followed is None:
            followed = _followed_logins(account, client)
        default_mode = _default_delivery(sender, followed)
        meta = {
            "id": event_id,
            "target": event["peer"],
            "sender": sender,
            "scope": event["scope"],
        }
        with tx() as state:
            result = delivery.receive(
                PLUGIN, account, meta, event, state, lambda mode=default_mode: mode
            )
            cursors = _state_cursors(state)
            current = _ensure_cursor(cursors, cursor_key, now)
            current["seen"] = _append_seen(current_seen, event_id)
            current["lastUpdatedAt"] = _later_iso(
                current.get("lastUpdatedAt"),
                str(event.get("updatedAt") or tc.ms_iso(updated_ms)),
            )
            if first_headers.get("last-modified"):
                current["lastModified"] = first_headers["last-modified"]
            current["updatedAt"] = now
            current["lastPolledAt"] = now
            cursors[cursor_key] = current
        current_seen = current["seen"]
        seen_set.add(event_id)
        if result is not None:
            results.append(result)
            if received is not None:
                received.append(result)

    with tx() as state:
        cursors = _state_cursors(state)
        current = _ensure_cursor(cursors, cursor_key, now)
        if current_seen:
            current["seen"] = current_seen[-500:]
        last_iso = str(current.get("lastUpdatedAt") or "")
        if max_fetched_ms > tc.parse_iso_ms(last_iso):
            current["lastUpdatedAt"] = tc.ms_iso(max_fetched_ms)
        elif not last_iso:
            current["lastUpdatedAt"] = (
                tc.header_date_iso(first_headers, "last-modified")
                or tc.header_date_iso(first_headers, "date")
                or cursor_last_iso
                or tc.now_iso()
            )
        if first_headers.get("last-modified"):
            current["lastModified"] = first_headers["last-modified"]
        current["updatedAt"] = now
        current["lastPolledAt"] = now
        cursors[cursor_key] = current

    return {
        "baseline": False,
        "count": len(results),
        "received": results,
        "pollIntervalS": poll_interval,
    }


def listen(account: str, config: dict[str, Any]) -> None:
    poll = config.get("poll") if isinstance(config.get("poll"), dict) else {}
    if poll.get("enabled") is False:
        return
    stop = threading.Event()

    def on_signal(signum: int, frame: Any) -> None:
        stop.set()

    try:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    except ValueError:
        pass
    interval = max(0.001, float(poll.get("intervalMs", 60000)) / 1000.0)
    next_tick = time.monotonic()
    while not stop.is_set():
        delay = next_tick - time.monotonic()
        if delay > 0 and stop.wait(delay):
            break
        wait_seconds = interval
        try:
            result = _poll_account(account, config)
            advertised = result.get("pollIntervalS") if isinstance(result, dict) else 0
            if isinstance(advertised, int) and not isinstance(advertised, bool) and advertised > 0:
                wait_seconds = max(wait_seconds, float(advertised))
        except Exception as exc:  # noqa: BLE001
            print(f"github poll error: {exc.__class__.__name__}: {exc}", file=sys.stderr, flush=True)
        next_tick = time.monotonic() + wait_seconds


# ---- account and verification ------------------------------------------------------------------------------------ #
def verify(account: str, config: dict[str, Any]) -> dict[str, Any]:
    client = client_for(account, config)
    identity = client.verify_identity()
    return {
        "ok": True,
        "account": account,
        "login": identity["login"],
        "uid": identity["uid"],
        "name": identity["name"],
        "scopes": identity["scopes"],
    }


def account_profile(account: str, config: dict[str, Any]) -> dict[str, Any]:
    client = client_for(account, config)
    credential = client.credentials()
    login = credential.get("login") if isinstance(credential.get("login"), str) else ""
    login = login.strip()
    if not login:
        me = client.whoami()
        if not me.get("loggedIn"):
            raise ValueError(me.get("error") or "GitHub token is required")
        login = str(me.get("login") or "").strip()
        if not login:
            raise ValueError("GitHub token is required")
        client.store_identity(login, me.get("uid"), me.get("name"), me.get("scopes"))
    return c.account_profile("GitHub", login)


def _int_arg(value: Any, label: str, default: int, minimum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be an integer >= {minimum}") from None
    if parsed < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return parsed


def _user_login(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    user = value.get("user")
    return str(user.get("login") or "") if isinstance(user, dict) else ""


def execute(op: str, args: dict[str, Any], state: dict[str, Any], ctx: c.Ctx) -> Any:
    account, config = c.account_of(PLUGIN, args, ctx)
    client = client_for(account, config)
    if op == "whoami":
        return {"account": account, **client.whoami()}
    if op == "verify":
        return verify(account, config)
    if op == "list":
        since = args.get("since")
        if since is not None and (not isinstance(since, str) or not since.strip()):
            raise ValueError("since must be an ISO 8601 timestamp string")
        page = _int_arg(args.get("page"), "page", 1, 1)
        per_page = _int_arg(args.get("perPage"), "perPage", 50, 1)
        if per_page > 50:
            raise ValueError("perPage must be at most 50")
        items, _headers, _status = client.list_notifications(
            all_=bool(args.get("all")),
            participating=bool(args.get("participating")),
            since=since.strip() if isinstance(since, str) else None,
            page=page,
            per_page=per_page,
        )
        threads = [
            summary
            for item in (items or [])
            if (summary := tc.notification_summary(item)) is not None
        ]
        return {"account": account, "count": len(threads), "threads": threads}
    if op == "thread":
        target = c.need(args.get("target"), "target")
        parsed = _parse_target(target, allow_bare=True)
        repo_full = f"{parsed['owner']}/{parsed['repo']}"
        issue = client.get_issue(parsed["owner"], parsed["repo"], parsed["number"])
        comments = client.list_issue_comments(
            parsed["owner"], parsed["repo"], parsed["number"]
        )
        result: dict[str, Any] = {
            "repo": repo_full,
            "number": int(parsed["number"]),
            "kind": (
                "pull"
                if parsed["kind"] == "review" or isinstance(issue.get("pull_request"), dict)
                else "issue"
            ),
            "title": str(issue.get("title") or ""),
            "state": str(issue.get("state") or ""),
            "author": _user_login(issue),
            "body": str(issue.get("body") or ""),
            "url": str(issue.get("html_url") or ""),
            "createdAt": str(issue.get("created_at") or ""),
            "updatedAt": str(issue.get("updated_at") or ""),
            "comments": [
                {
                    "id": str(item.get("id") or ""),
                    "author": _user_login(item),
                    "body": str(item.get("body") or ""),
                    "createdAt": str(item.get("created_at") or ""),
                    "url": str(item.get("html_url") or ""),
                }
                for item in comments
            ],
        }
        if parsed["kind"] == "review" and parsed["commentId"]:
            review = client.get_review_comment(
                parsed["owner"], parsed["repo"], parsed["commentId"]
            )
            if review is not None:
                result["reviewComment"] = {
                    "id": str(review.get("id") or ""),
                    "author": _user_login(review),
                    "body": str(review.get("body") or ""),
                    "path": str(review.get("path") or ""),
                    "line": review.get("line") or review.get("original_line"),
                    "createdAt": str(review.get("created_at") or ""),
                    "url": str(review.get("html_url") or ""),
                }
        return result
    if op == "send":
        return send(account, config, None, args, state=state, turn=ctx.turn)
    if op == "poll":
        return _poll_account(account, config, outer_state=state, locked=True)
    if op == "receive":
        return receive_raw(args, state, account, config) or {"ignored": True}
    raise ValueError(f"Unknown github operation: {op}")


def system(state: dict[str, Any], data: dict[str, Any], _ctx: c.Ctx) -> str:
    return c.channel_system(CLI_HELP)


def main() -> int:
    if sys.argv[1:2] == ["worker"]:
        try:
            return c.worker_entry(
                PLUGIN,
                PDIR,
                listen,
                send_job,
                receive_enabled=lambda config: (config.get("poll") or {}).get("enabled") is not False,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if sys.argv[1:2] == ["_account"]:
        return c.run_account_hook(PLUGIN, PDIR, account_profile)
    return c.run_domain(PLUGIN, PDIR, SEED, OPS, execute, system, extra_help=HELP_EXTRA)


HELP_EXTRA = """Operation details:
  Common:
    Arguments are one JSON object (pass "-" to read it from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on github, otherwise "default".
    Requests go to apiURL (default https://api.github.com) with the stored token only in the Authorization
    header. The token is never placed in logs, prompts, process arguments, or error text.
    Credentials live in plugins/channel/github/state/accounts/<account>.json (0600):
    {token, login?, uid?, name?, scopes?, verified_at?}.
    Rate limit responses (HTTP 429 or 403 with Retry-After / x-ratelimit-remaining: 0) trip a persistent
    cooldown stored in plugins/channel/github/state/cooldown.json; requests (including sends) are refused
    until it expires.

  send
    Post a comment as the signed-in GitHub account. Text is required, supports text only, and is limited to
    65536 characters.
    args:
      target   string (required) - one of:
               issue:<owner>/<repo>#<number>          comment in an issue or pull request conversation
                                                     (POST /repos/{owner}/{repo}/issues/{number}/comments);
               review:<owner>/<repo>#<number>:<comment_id>  reply to an inline pull request review comment
                                                     (POST /repos/{owner}/{repo}/pulls/{number}/comments/{comment_id}/replies).
               A channel address "channel:github:<account>:<target>" is also accepted; its peer is used.
      text     string (required) - comment body, 1-65536 characters.
      idempotencyKey? string - replay protection handled by the send contract.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?,
       "error"?}. sent=false means definitely not posted (validation, cooldown, or platform 4xx rejection);
      sent="unknown" means the outcome is unconfirmed after a transport failure or server error and is never
      retried automatically. The CLI still exits 0 for a receipt, so always inspect sent.
    example: multi-freehand plugin github send '{"target":"issue:octocat/Hello-World#7","text":"hello"}'
    example: multi-freehand plugin github send '{"target":"review:octocat/Hello-World#7:55","text":"hello"}'

  whoami
    Check the stored token live with GET /user.
    returns {"account", "loggedIn": true, "login", "uid", "name", "scopes"} or
    {"account", "loggedIn": false, "error"?}.

  verify
    Verify the stored token with GET /user and GET /notifications?per_page=1, then cache login/uid/name/scopes
    for the Web account hint. The Notifications API requires a classic personal access token with the
    notifications or repo scope; fine-grained personal access tokens are not supported by that endpoint and
    fail with a clear error. args: {"account?": "..."}.
    returns {"ok": true, "account", "login", "uid", "name", "scopes"}.

  list
    List recent GitHub notification threads without enriching them.
    args: all? (boolean, default false, include read notifications), participating? (boolean, default false),
    since? (ISO 8601 timestamp), page? (default 1, >=1), perPage? (default 50, 1-50).
    returns {"account", "count", "threads": [{"id", "repo", "type", "number", "title", "reason", "unread",
    "updatedAt", "url", "apiUrl"}]}.

  thread
    Read an issue or pull request with its conversation comments.
    args: target (required) - issue:<owner>/<repo>#<number>, review:<owner>/<repo>#<number>:<comment_id>,
    or <owner>/<repo>#<number>.
    returns {"repo", "number", "kind", "title", "state", "author", "body", "url", "createdAt", "updatedAt",
    "comments": [{"id", "author", "body", "createdAt", "url"}], "reviewComment"?}.

  poll
    Run one incremental poll of GET /notifications manually. The first poll establishes a cursor without
    replaying existing notifications unless poll.replayUnread is true. Normal polls request all=true with a
    since cursor (60 second overlap), send If-Modified-Since using the stored Last-Modified header (304 keeps
    the cursor unchanged), and honor X-Poll-Interval. Only subject.type Issue and PullRequest threads are
    processed. poll.reasons filters notification reasons (default mention, team_mention, review_requested,
    assign, comment, author; an empty list means all), poll.repos is an optional owner/repo allowlist, and
    poll.ignoreBots (default true) skips Bot accounts; the account's own operations are always skipped.
    returns {"baseline": true|false, "count", "received": [...], "pollIntervalS"}.

  receive
    Runtime operation: deliver one GitHub notification event unchanged to the bound Chat.
    args: account? string; event? object (or top-level fields). The event may be a raw GitHub notification
    thread (enriched with its latest comment/review/issue), or an already normalized event
    {id, peer, sender, scope, ...}. Delivery follows delivery.md rules first, then defaults by whether the
    sender is followed by this account.
    returns the runtime channel_receive response, {"ignored": true} for delivery=none, or {"duplicate": true}.

  Worker polling:
    The worker polls notifications every poll.intervalMs (respecting X-Poll-Interval). Events are enriched
    from the latest comment, review, or issue/pull request and delivered with peer
    "issue:<owner>/<repo>#<number>" or "review:<owner>/<repo>#<number>:<comment_id>", sender = comment/review
    author login (empty for subject-only notifications such as review_requested or assign), and scope
    "issue" or "review". Notification threads are never marked as read on GitHub.

Configuration (plugins/channel/github/state/config.json):
  accounts.<account>: {title, apiURL, poll: {enabled (default true), intervalMs (default 60000),
    replayUnread (default false), requestTimeoutS (default 20, 1-22), reasons (default list above; empty = all),
    repos (default []; owner/repo allowlist), ignoreBots (default true)}}.
  apiURL defaults to https://api.github.com (set it for GitHub Enterprise).

Message tool notes:
  Target channel:github:<account>:<peer> with a structured message map {"text": "..."}; text is required.
  Inbound notifications arrive with peer issue:<owner>/<repo>#<number> or
  review:<owner>/<repo>#<number>:<comment_id>, so replying to the same channel peer comments on the same
  issue/PR or replies to the same inline review comment; to post elsewhere use target issue:... or review:...
  explicitly. A channel target has no expect map; timeout_s waits for any inbound reply from the same peer.

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside AGENT.md). Table columns:
  | peer | sender | mode |. Keys: peer "issue:<owner>/<repo>#<number>" or
  "review:<owner>/<repo>#<number>:<comment_id>" -> sender GitHub login.
  Example row: | issue:octocat/Hello-World#7 | octocat | remind |
  The sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message
  reminder), queue (queue quietly), none (drop without waking).
  Without a rule: the sender is followed by this account -> remind; everyone else -> queue.
  The account following list (GET /user/following) is mirrored locally at
  states/<chat-id>/followings.json inside the bound Chat's state folder and refreshed at most once per
  day (24 hours); failed refreshes keep the previous copy and retry after one hour. Without a bound Chat,
  unconfigured senders default to queue and the list is not refreshed. No recent-sends file is used.
  Changes apply to the next message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound notification event (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written.

Runtime-only operations: system, worker (not agent commands)."""


if __name__ == "__main__":
    raise SystemExit(main())
