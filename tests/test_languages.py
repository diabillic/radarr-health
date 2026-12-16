from datetime import datetime, timedelta, timezone

from radarr.config import Config
from radarr.languages import check_list_languages
from radarr.state import State

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
EARLIER = (NOW - timedelta(days=2)).isoformat()
LATER = (NOW + timedelta(minutes=5)).isoformat()


def movie(mid, title, lang, added=LATER, tmdb=None):
    return {"id": mid, "title": title, "year": 2026, "tmdbId": tmdb or mid * 10, "added": added,
            "originalLanguage": {"name": lang} if lang else None}


class FakeRadarr:
    def __init__(self, movies, on_lists, queue=()):
        self.movies = {m["id"]: m for m in movies}
        self.on_lists = on_lists  # tmdbId -> list ids
        self._queue = list(queue)
        self.removed_queue, self.deleted = [], []

    def library(self):
        return list(self.movies.values())

    def import_list_movies(self):
        return [{"tmdbId": t, "lists": ids} for t, ids in self.on_lists.items()]

    def import_lists(self):
        return [{"id": 9, "name": "Trakt Top Box Office"}, {"id": 10, "name": "Trakt Trending"}]

    def queue(self):
        return self._queue

    def remove_queue_item(self, queue_id, *, remove_from_client, blocklist, skip_redownload):
        self.removed_queue.append((queue_id, remove_from_client, blocklist, skip_redownload))

    def delete_movie(self, movie_id, *, delete_files, add_exclusion):
        self.deleted.append((movie_id, delete_files, add_exclusion))
        del self.movies[movie_id]


def cfg(**kw):
    c = Config(radarr_url="http://r", radarr_api_key="k", dry_run=False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def run(radarr, state, c=None, now=NOW):
    reports = []
    findings = check_list_languages(radarr, state, c or cfg(), now, reports.append)
    return reports, findings


def started(tmp_path):
    """The first run only notes when the check started: going forward, nothing already there is touched."""
    state = State(str(tmp_path / "s.json"))
    run(FakeRadarr([], {}), state)
    return state


def test_first_run_touches_nothing_already_in_the_library(tmp_path):
    state = State(str(tmp_path / "s.json"))
    r = FakeRadarr([movie(1, "Vrushakarma", "Telugu", added=EARLIER)], {10: [9]})
    assert run(r, state) == ([], []) and r.deleted == []
    assert run(r, state, now=NOW + timedelta(minutes=10)) == ([], []) and r.deleted == []


def test_a_non_english_movie_added_by_a_list_is_removed_with_its_download_and_reported_once(tmp_path):
    state = started(tmp_path)
    q = [{"id": 501, "movieId": 1}, {"id": 502, "movieId": 2}]
    r = FakeRadarr([movie(1, "Vrushakarma", "Telugu"), movie(2, "Behemoth!", "English"),
                    movie(3, "Jailer 3", "Tamil")], {10: [9], 20: [9], 30: [10]}, queue=q)
    reports, findings = run(r, state, now=NOW + timedelta(minutes=10))
    assert r.removed_queue == [(501, True, False, True)]
    assert r.deleted == [(1, True, True), (3, True, True)] and 2 in r.movies
    assert len(reports) == 1 and "Vrushakarma (2026)" in reports[0].title and findings == []
    text = "\n".join(line for s in reports[0].sections for line in s.lines)
    assert "Telugu" in text and "Trakt Top Box Office" in text and "exclusion" in text
    r.movies[4] = movie(4, "Another", "Korean", tmdb=40)
    r.on_lists[40] = [10]
    reports, _ = run(r, state, now=NOW + timedelta(minutes=20))
    assert reports == [] and r.deleted[-1] == (4, True, True)  # only the first removal is reported


def test_japanese_and_manual_adds_and_unknown_languages_stay(tmp_path):
    state = started(tmp_path)
    r = FakeRadarr([movie(1, "Anime Film", "Japanese"), movie(2, "Added by hand", "French"),
                    movie(3, "No language yet", None)], {10: [9], 30: [10]})
    run(r, state, now=NOW + timedelta(minutes=10))
    assert r.deleted == []


def test_the_allowed_languages_are_a_setting(tmp_path):
    state = started(tmp_path)
    r = FakeRadarr([movie(1, "Anime Film", "Japanese")], {10: [9]})
    run(r, state, cfg(list_languages=["English"]), now=NOW + timedelta(minutes=10))
    assert r.deleted == [(1, True, True)]


def test_off_when_the_setting_is_empty(tmp_path):
    state = started(tmp_path)
    r = FakeRadarr([movie(1, "Vrushakarma", "Telugu")], {10: [9]})
    run(r, state, cfg(list_languages=[]), now=NOW + timedelta(minutes=10))
    assert r.deleted == []


def test_dry_run_only_reports_what_it_would_do(tmp_path):
    state = started(tmp_path)
    r = FakeRadarr([movie(1, "Vrushakarma", "Telugu")], {10: [9]}, queue=[{"id": 501, "movieId": 1}])
    reports, _ = run(r, state, cfg(dry_run=True), now=NOW + timedelta(minutes=10))
    assert r.deleted == [] and r.removed_queue == [] and "Would remove" in reports[0].title
    reports, _ = run(r, state, cfg(dry_run=True), now=NOW + timedelta(minutes=20))
    assert reports == []  # not repeated every cycle


def test_too_many_at_once_stops_and_alerts_instead(tmp_path):
    state = started(tmp_path)
    movies = [movie(i, f"Film {i}", "Korean") for i in range(1, 8)]
    r = FakeRadarr(movies, {m["tmdbId"]: [9] for m in movies})
    reports, findings = run(r, state, now=NOW + timedelta(minutes=10))
    assert r.deleted == [] and reports == []
    assert findings and findings[0].severity == "error" and "7" in findings[0].summary
