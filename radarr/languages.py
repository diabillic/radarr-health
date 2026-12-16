"""Import lists add only movies in the languages wanted (LIST_LANGUAGES, by TMDb's original language).

A movie an import list adds after this check first ran, in another original language, is removed: its
downloads are cancelled in the download client, then the movie is deleted with an import-list exclusion,
so the list can't add it back. Movies added by hand, or before the check started, are never touched.
The first removal is reported to NOTIFY_URLS so it can be confirmed; later ones are logged.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable

from .config import Config
from .findings import Finding
from .importlists import parse_dt
from .notice import Message, Section
from .radarr import Radarr
from .state import State

log = logging.getLogger(__name__)

SECTION = "languages"
MAX_PER_CYCLE = 5  # more than this at once looks like bad data, not a list update: stop and alert


def check_list_languages(radarr: Radarr, state: State, cfg: Config, now: datetime,
                         report: Callable[[Message], None]) -> list[Finding]:
    if not cfg.list_languages:
        return []
    mine = state[SECTION]
    if "since" not in mine:  # going forward only
        mine["since"] = now.isoformat()
        log.info("List language check starts now; movies already in Radarr are left alone")
        return []
    since = parse_dt(mine["since"])
    allowed = {lang.lower() for lang in cfg.list_languages}
    on_lists = {i["tmdbId"]: i.get("lists") or [] for i in radarr.import_list_movies() if i.get("tmdbId")}
    names = {l["id"]: l.get("name", f"list {l['id']}") for l in radarr.import_lists()}
    unwanted = []
    for m in radarr.library():
        added = parse_dt(m.get("added"))
        lang = ((m.get("originalLanguage") or {}).get("name") or "").strip()
        if (added and since and added >= since and on_lists.get(m.get("tmdbId")) and lang
                and lang.lower() not in allowed and str(m["id"]) not in mine.get("done", {})):
            unwanted.append((m, lang, [names.get(i, f"list {i}") for i in on_lists[m["tmdbId"]]]))
    if len(unwanted) > MAX_PER_CYCLE:
        return [Finding("languages:too-many",
                        f"{len(unwanted)} movies from import lists aren't in {', '.join(cfg.list_languages)}: "
                        f"too many at once, so none were removed. Check the lists, then remove them by hand.",
                        "error", details={"movies": [f"{m['title']} ({lang})" for m, lang, _ in unwanted]})]
    queue = radarr.queue() if unwanted and not cfg.dry_run else []
    for m, lang, lists in unwanted:
        title = f"{m['title']} ({m.get('year')})"
        if not cfg.dry_run:
            for q in [q for q in queue if q.get("movieId") == m["id"]]:
                radarr.remove_queue_item(q["id"], remove_from_client=True, blocklist=False, skip_redownload=True)
            radarr.delete_movie(m["id"], delete_files=True, add_exclusion=True)
        mine.setdefault("done", {})[str(m["id"])] = now.isoformat()
        log.info("%s %s: original language %s, added by %s", "Would remove" if cfg.dry_run else "Removed",
                 title, lang, ", ".join(lists))
        if not mine.get("reported"):
            mine["reported"] = now.isoformat()
            report(Message(
                title=f"{'Would remove' if cfg.dry_run else 'Removed'} {title}: a list added a {lang} movie",
                level="info",
                sections=[Section("", [
                    f"Original language: {lang} (only {', '.join(cfg.list_languages)} are kept from lists)",
                    f"Added by: {', '.join(lists)}",
                    "Cancelled its download, deleted it and added an import-list exclusion so it isn't re-added"
                    if not cfg.dry_run else "DRY_RUN is on, so nothing was changed",
                    "This is the first one, to confirm the check works; later removals are only logged."])],
                author="radarr list languages"))
    return []
