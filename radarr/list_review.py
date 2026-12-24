"""Interactive Discord review cards for movies added to Radarr via import lists.

Each newly added import-list movie gets one embed in the configured review channel with Add
(monitor and search) and Remove (cancel download, delete with files, add import-list exclusion)
buttons. Set the lists to add unmonitored without searching so nothing downloads first. State persists
in list-review.json beside state.json so buttons keep working across restarts for 14 days.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

import requests

from .config import Config, RadarrInstance
from .importlists import parse_dt
from .notice import AVATAR, Message, Section
from .radarr import Radarr, RadarrError
from .state import State

log = logging.getLogger(__name__)

CUSTOM_ID_PREFIX = "radarr_list"
MAX_PER_CYCLE = 15
KEEP_POSTS = 14 * 86400
DELIVERY_ALERT_AFTER = 3

PURPLE, GREEN, RED = 0x9B59B6, 0x2ECC71, 0xE74C3C


class Chat(Protocol):
    def post(self, pid: str, embed: dict, controls: list[tuple[str, str, str]]) -> str | None: ...

    def edit(self, pid: str, message_id: str, embed: dict, controls: list[tuple[str, str, str]]) -> bool: ...


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_http_url(url: str) -> bool:
    p = urlparse(url)
    return p.scheme in ("http", "https") and bool(p.netloc)


def _poster_url(movie: dict) -> str:
    for img in movie.get("images") or []:
        url = str(img.get("remoteUrl") or "")
        if img.get("coverType") == "poster" and url.startswith("https://"):
            return url
    return ""


def _author_name(record: dict) -> str:
    tag = str(record.get("announce_tag") or "").strip()
    inst = str(record.get("instance_name") or "Radarr").strip()
    if tag:
        return f"[{tag}] Radarr · Added by import list"
    if inst.lower() != "radarr":
        return f"Radarr ({inst}) · Added by import list"
    return "Radarr · Added by import list"


def _status_line(record: dict) -> tuple[str, int]:
    status = record.get("status")
    by = str(record.get("by") or "someone")
    if status == "kept":
        return f"✅ Added by {by}", GREEN
    if status == "removed":
        return f"🗑️ Removed & excluded by {by}", RED
    return "⏳ Waiting for review", PURPLE


def _display_title(record: dict) -> str:
    title = str(record.get("title") or "Untitled")
    year = int(record.get("year") or 0)
    return f"{title} ({year})" if year else title


def buttons_for(record: dict) -> list[tuple[str, str, str]]:
    if record.get("status") == "pending":
        return [("add", "Add", "success"), ("remove", "Remove", "danger")]
    return []


def render_embed(record: dict, avatar: str = AVATAR) -> dict:
    """Build a Discord embed dict from allow-listed fields only."""
    status_text, colour = _status_line(record)
    fields: list[dict[str, Any]] = []
    lists = [str(n) for n in (record.get("lists") or []) if n]
    if lists:
        fields.append({"name": "Import list", "value": _cut(", ".join(lists), 1024), "inline": True})
    studio = str(record.get("studio") or "").strip()
    if studio:
        fields.append({"name": "Studio", "value": _cut(studio, 1024), "inline": True})
    runtime = int(record.get("runtime") or 0)
    if runtime > 0:
        fields.append({"name": "Runtime", "value": f"{runtime} min", "inline": True})
    overview = str(record.get("overview") or "").strip()
    if overview:
        fields.append({"name": "Overview", "value": _cut(overview, 300), "inline": False})
    fields.append({"name": "Status", "value": status_text, "inline": False})

    embed: dict[str, Any] = {
        "author": {"name": _author_name(record)[:256]},
        "title": _cut(f"Added by list: {_display_title(record)}", 256),  # phones only show the title
        "color": colour,
        "fields": fields,
    }
    if avatar and avatar.startswith("https://"):
        embed["author"]["icon_url"] = avatar
    pub = str(record.get("public_url") or "").rstrip("/")
    slug = str(record.get("slug") or "").strip()
    if pub and slug and _is_http_url(pub):
        embed["url"] = f"{pub}/movie/{slug}"
    poster = str(record.get("poster") or "")
    if poster.startswith("https://"):
        embed["thumbnail"] = {"url": poster}
    return embed


def _is_http_status(exc: Exception, code: int) -> bool:
    return f"-> {code}:" in str(exc)


class ListReviewManager:
    def __init__(
        self,
        cfg: Config,
        *,
        path: str | None = None,
        chat: Chat | None = None,
        client_factory: Callable[[str, str], Any] = Radarr,
        report: Callable[[Message], None] = lambda msg: None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.path = path or cfg.list_review_path
        self.chat = chat
        self.client_factory = client_factory
        self.report = report
        self.clock = clock
        self.lock = threading.RLock()
        self._deliver_lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._delivery_failures = 0
        self._delivery_alerted = False
        self._data: dict[str, Any] = {"instances": {}, "posts": {}}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                self._data["instances"] = raw.get("instances") if isinstance(raw.get("instances"), dict) else {}
                self._data["posts"] = raw.get("posts") if isinstance(raw.get("posts"), dict) else {}
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".list-review-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def set_chat(self, chat: Chat) -> None:
        with self.lock:
            self.chat = chat

    def _instance_by_slug(self, slug: str) -> RadarrInstance | None:
        for inst in self.cfg.instances:
            if inst.slug == slug:
                return inst
        return None

    def _new_pid(self) -> str:
        posts = self._data["posts"]
        pid = secrets.token_hex(3)
        while pid in posts:
            pid = secrets.token_hex(3)
        return pid

    def check_instance(self, instance: RadarrInstance, client: Any, state: State, now: datetime) -> int:
        """Scan one Radarr instance for newly added import-list movies, queue cards, and deliver."""
        movies = [m for m in client.library() if m.get("id") is not None]
        list_movies = client.import_list_movies()
        lists_meta = client.import_lists()
        on_lists = {
            int(i["tmdbId"]): [int(lid) for lid in (i.get("lists") or [])]
            for i in list_movies
            if i.get("tmdbId")
        }
        list_names = {int(l["id"]): str(l.get("name") or f"list {l['id']}") for l in lists_meta if l.get("id") is not None}
        lang_done = set((state["languages"].get("done") or {}).keys())

        with self.lock:
            live_ids = {int(m["id"]) for m in movies}
            inst_state = self._data["instances"].setdefault(instance.slug, {})
            if "since" not in inst_state:
                inst_state["since"] = now.isoformat()
                inst_state["known"] = sorted(live_ids)
                self._save()
                log.info("List review baseline recorded for %s (%d movies)", instance.slug, len(live_ids))
                return 0

            since = parse_dt(inst_state["since"])
            known = {int(i) for i in inst_state.get("known") or []}
            candidates: list[tuple[dict, list[str]]] = []
            for m in sorted(movies, key=lambda x: int(x["id"])):
                mid = int(m["id"])
                if mid in known:
                    continue
                added = parse_dt(m.get("added"))
                tmdb = m.get("tmdbId")
                matched_ids = on_lists.get(int(tmdb)) if tmdb else None
                if added and since and added >= since and matched_ids and str(mid) not in lang_done:
                    names = sorted({list_names.get(lid, f"list {lid}") for lid in matched_ids})
                    candidates.append((m, names))
                else:
                    known.add(mid)

            if len(candidates) > MAX_PER_CYCLE:
                for m, _ in candidates:
                    known.add(int(m["id"]))
                inst_state["known"] = sorted(known & live_ids)
                self._prune_locked()
                self._save()
                sample = [f"{m.get('title')} ({m.get('year')})" for m, _ in candidates[:5]]
                more = len(candidates) - len(sample)
                suffix = f" (+{more} more)" if more > 0 else ""
                self.report(Message(
                    title=f"Skipped {len(candidates)} import-list review cards for {instance.name} (over {MAX_PER_CYCLE} at once)",
                    level="warning",
                    sections=[Section("", [
                        f"Movies: {', '.join(sample)}{suffix}",
                        "Too many list additions in a single cycle; review them directly in Radarr.",
                        "Any the lists added unmonitored won't download until you monitor them.",
                    ])],
                    author=f"Radarr ({instance.name}) list review" if len(self.cfg.instances) > 1 else "Radarr list review",
                ))
                return 0

            ts = self.clock()
            for m, names in candidates:
                mid = int(m["id"])
                pid = self._new_pid()
                self._data["posts"][pid] = {
                    "id": pid,
                    "instance": instance.slug,
                    "instance_name": instance.name,
                    "announce_tag": instance.announce_tag,
                    "item_id": mid,
                    "external_id": int(m.get("tmdbId") or 0),
                    "title": str(m.get("title") or ""),
                    "year": int(m.get("year") or 0),
                    "slug": str(m.get("titleSlug") or ""),
                    "public_url": instance.public_url,
                    "poster": _poster_url(m),
                    "studio": str(m.get("studio") or ""),
                    "runtime": int(m.get("runtime") or 0),
                    "overview": str(m.get("overview") or ""),
                    "lists": names,
                    "status": "pending",
                    "msg": "",
                    "by": "",
                    "created": ts,
                }
                known.add(mid)

            inst_state["known"] = sorted(known & live_ids)
            self._prune_locked()
            self._save()

        return self.deliver()

    def _prune_locked(self) -> None:
        cutoff = self.clock() - KEEP_POSTS
        for pid, rec in list(self._data["posts"].items()):
            if rec.get("msg") and float(rec.get("created") or 0) < cutoff:
                del self._data["posts"][pid]

    def _record_delivery_failure_locked(self) -> None:
        self._delivery_failures += 1
        if self._delivery_failures >= DELIVERY_ALERT_AFTER and not self._delivery_alerted:
            self._delivery_alerted = True
            self.report(Message(
                title="Can't post Radarr import-list review cards to Discord; queued cards will retry",
                level="error",
                author="Radarr list review",
            ))

    def deliver(self) -> int:
        """Post any queued review cards oldest-first. Returns count delivered."""
        with self._deliver_lock:
            delivered = 0
            while True:
                with self.lock:
                    pending = sorted(
                        (r for r in self._data["posts"].values() if not r.get("msg")),
                        key=lambda r: (float(r.get("created") or 0), str(r.get("id") or "")),
                    )
                    chat = self.chat
                    if not pending:
                        if self._delivery_alerted:
                            self._delivery_alerted = False
                            self._delivery_failures = 0
                            self.report(Message(
                                title="Recovered: Radarr list-review cards are posting to Discord again",
                                level="ok",
                                author="Radarr list review",
                            ))
                        else:
                            self._delivery_failures = 0
                        return delivered
                    if chat is None:
                        self._record_delivery_failure_locked()
                        return delivered
                    record = dict(pending[0])

                msg_id = chat.post(record["id"], render_embed(record), buttons_for(record))
                if not msg_id:
                    with self.lock:
                        self._record_delivery_failure_locked()
                    return delivered

                with self.lock:
                    if record["id"] in self._data["posts"]:
                        self._data["posts"][record["id"]]["msg"] = msg_id
                        self._save()
                    delivered += 1

    def _settle(self, pid: str, snap: dict, status: str, user_name: str) -> None:
        """Record the outcome and redraw the card without its buttons."""
        with self.lock:
            rec = self._data["posts"].get(pid)
            if rec:
                rec["status"] = status
                rec["by"] = user_name
                self._save()
                updated = dict(rec)
            else:
                updated = {**snap, "status": status, "by": user_name}
            chat = self.chat
        if chat and updated.get("msg"):
            chat.edit(pid, updated["msg"], render_embed(updated), buttons_for(updated))

    def click(self, action: str, pid: str, user_id: int, user_name: str) -> str:
        """Handle an Add or Remove button click; returns ephemeral response text."""
        if not self.cfg.discord_allowed_users:
            return "No users are authorized in DISCORD_ALLOWED_USERS."
        if user_id not in self.cfg.discord_allowed_users:
            return "Only users in DISCORD_ALLOWED_USERS can use these buttons."

        with self.lock:
            record = self._data["posts"].get(pid)
            if not record:
                return "That post is too old to act on."
            if record.get("status") != "pending":
                line, _ = _status_line(record)
                return f"Already done: {line}"
            if pid in self._in_flight:
                return "Already processing this item — wait a moment."
            self._in_flight.add(pid)
            snap = dict(record)

        try:
            title = _display_title(snap)
            inst_name = snap.get("instance_name") or "Radarr"

            if action not in ("add", "remove"):
                return f"Unknown action: {action}"

            if self.cfg.dry_run:
                if action == "add":
                    return f"[dry run] Would monitor {title} in {inst_name} and search for it."
                return f"[dry run] Would remove {title} from {inst_name} and add an import-list exclusion."

            inst = self._instance_by_slug(str(snap.get("instance") or ""))
            if inst is None:
                return f"Instance {inst_name!r} is no longer configured; {action} it manually in Radarr."

            client = self.client_factory(inst.url, inst.api_key)
            item_id = int(snap["item_id"])

            if action == "add":
                try:
                    client.monitor_movie(item_id)
                    client.search_movie(item_id)
                except (requests.RequestException, RadarrError) as exc:
                    if _is_http_status(exc, 404):
                        return f"{title} is no longer in {inst_name}, so there's nothing to add."
                    log.warning("List review add failed for %s (%s): %s", title, inst.slug, type(exc).__name__)
                    return f"Couldn't add {title} in {inst_name} ({type(exc).__name__}); try again."
                self._settle(pid, snap, "kept", user_name)
                return f"Added {title} in {inst_name}: it's monitored and a search has started."

            try:
                for q in client.queue():
                    if q.get("movieId") == item_id:
                        try:
                            client.remove_queue_item(
                                int(q["id"]),
                                remove_from_client=True,
                                blocklist=False,
                                skip_redownload=True,
                            )
                        except RadarrError as exc:
                            if not _is_http_status(exc, 404):
                                raise
                try:
                    client.delete_movie(item_id, delete_files=True, add_exclusion=True)
                except RadarrError as exc:
                    if not _is_http_status(exc, 404):
                        raise
                    ext_id = int(snap.get("external_id") or 0)
                    if ext_id > 0:
                        try:
                            client.add_import_list_exclusion(ext_id, str(snap.get("title") or ""), int(snap.get("year") or 0))
                        except RadarrError as excl_exc:
                            if not _is_http_status(excl_exc, 400):
                                raise
            except (requests.RequestException, RadarrError) as exc:
                log.warning("List review remove failed for %s (%s): %s", title, inst.slug, type(exc).__name__)
                return f"Couldn't remove {title} from {inst_name} ({type(exc).__name__}); try again."

            self._settle(pid, snap, "removed", user_name)
            return f"Removed {title} from {inst_name} and added an import-list exclusion."
        finally:
            with self.lock:
                self._in_flight.discard(pid)
