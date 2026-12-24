import pathlib
import re
from unittest.mock import MagicMock

import pytest

from radarr.config import Config
from radarr.radarr import Radarr


def test_config_list_review_defaults_disabled(monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    for k in ("RADARR_INSTANCES", "DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"):
        monkeypatch.delenv(k, raising=False)
    c = Config.from_env()
    assert not c.list_review_enabled
    assert c.discord_allowed_users == frozenset()
    assert c.list_review_path.endswith("list-review.json")


def test_config_list_review_parses_valid_env(monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.delenv("RADARR_INSTANCES", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-tok")
    monkeypatch.setenv("LIST_REVIEW_CHANNEL_ID", "123456789012345678")
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "111, 222\n333")
    c = Config.from_env()
    assert c.list_review_enabled
    assert c.list_review_channel_id == 123456789012345678
    assert c.discord_allowed_users == frozenset({111, 222, 333})


@pytest.mark.parametrize("var,val", [("LIST_REVIEW_CHANNEL_ID", "not-a-num"), ("DISCORD_ALLOWED_USERS", "111,abc")])
def test_config_list_review_rejects_bad_ids(monkeypatch, var, val):
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.delenv("RADARR_INSTANCES", raising=False)
    monkeypatch.setenv(var, val)
    with pytest.raises(SystemExit):
        Config.from_env()


def test_radarr_add_import_list_exclusion_posts_expected_payload():
    client = Radarr("http://radarr:7878", "key")
    resp = MagicMock(status_code=201, content=b'{"id": 1}')
    resp.json.return_value = {"id": 1}
    client.session.request = MagicMock(return_value=resp)
    out = client.add_import_list_exclusion(550, "Fight Club", 1999)
    assert out == {"id": 1}
    client.session.request.assert_called_once_with(
        "POST",
        "http://radarr:7878/api/v3/exclusions",
        timeout=30.0,
        json={"tmdbId": 550, "movieTitle": "Fight Club", "movieYear": 1999},
    )
    with pytest.raises(ValueError):
        client.add_import_list_exclusion(0, "Bad", 2000)


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_include_list_review_vars_and_canaries(path):
    wf_path = pathlib.Path(__file__).resolve().parent.parent / path
    if not wf_path.exists():
        pytest.skip(f"{path} is not present (e.g. in public mirror)")
    wf = wf_path.read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    for var in ("DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"):
        assert var in given and var in written
    if "sync-public" in wf:
        sync = wf.split("sync-public:", 1)[1]
        canaries = set(re.search(r"CANARY_VARS: (.*)", sync).group(1).split())
        split_vars = set(re.search(r"CANARY_SPLIT_VARS: (.*)", sync).group(1).split())
        assert {"DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"} <= canaries
        assert "DISCORD_ALLOWED_USERS" in split_vars


# --- Task 2: ListReviewManager ---

import threading
from datetime import datetime, timedelta, timezone

from radarr.config import RadarrInstance
from radarr.radarr import RadarrError
from radarr.state import State

ALLOWED_USER = 111111111111111111
OTHER_USER = 999999999999999999
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _movie(mid, tmdb, title="Example Movie", year=2026, added=None, **kw):
    m = {
        "id": mid,
        "tmdbId": tmdb,
        "title": title,
        "year": year,
        "titleSlug": f"{title.lower().replace(' ', '-')}-{year}",
        "added": (added or T0 + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "studio": "A24",
        "runtime": 115,
        "overview": "A great movie.",
        "images": [{"coverType": "poster", "remoteUrl": "https://img.example/poster.jpg"}],
    }
    m.update(kw)
    return m


class FakeRadarrListClient:
    def __init__(self, movies=(), list_movies=(), lists=(), queue=(), delete_err=None, excl_err=None, queue_rm_err=None):
        self._movies = list(movies)
        self._list_movies = list(list_movies)
        self._lists = list(lists)
        self._queue = list(queue)
        self.delete_err = delete_err
        self.excl_err = excl_err
        self.queue_rm_err = queue_rm_err
        self.calls = []
        self.delete_hook = None
        self.monitor_err = None
        self.search_err = None

    def library(self):
        return list(self._movies)

    def import_list_movies(self):
        return list(self._list_movies)

    def import_lists(self):
        return list(self._lists)

    def queue(self):
        return list(self._queue)

    def remove_queue_item(self, qid, **kw):
        self.calls.append(("remove_queue_item", qid, kw))
        if self.queue_rm_err is not None:
            raise self.queue_rm_err

    def delete_movie(self, movie_id, *, delete_files, add_exclusion):
        self.calls.append(("delete_movie", movie_id, delete_files, add_exclusion))
        if self.delete_hook:
            self.delete_hook()
        if self.delete_err is not None:
            raise self.delete_err

    def monitor_movie(self, item_id):
        self.calls.append(("monitor_movie", item_id))
        if self.monitor_err is not None:
            raise self.monitor_err

    def search_movie(self, item_id):
        self.calls.append(("search_movie", item_id))
        if self.search_err is not None:
            raise self.search_err

    def add_import_list_exclusion(self, tmdb_id, title, year):
        self.calls.append(("add_import_list_exclusion", tmdb_id, title, year))
        if self.excl_err is not None:
            raise self.excl_err
        return {"id": 99}


class FakeChat:
    def __init__(self, post_ok=True):
        self.post_ok = post_ok
        self.posted = []
        self.messages = {}

    def post(self, pid, embed, controls):
        if not self.post_ok:
            return None
        msg_id = str(1000 + len(self.posted) + 1)
        self.posted.append((pid, msg_id, embed, controls))
        self.messages[msg_id] = (embed, controls)
        return msg_id

    def edit(self, pid, message_id, embed, controls):
        assert message_id in self.messages
        self.messages[message_id] = (embed, controls)
        return True


def _make_cfg(tmp_path, *, dry_run=False, allowed=frozenset({ALLOWED_USER}), instances=None):
    insts = instances or [
        RadarrInstance(name="Radarr", slug="radarr", url="http://radarr:7878", api_key="k1", public_url="https://radarr.example")
    ]
    return Config(
        instances=insts,
        state_path=str(tmp_path / "state.json"),
        dry_run=dry_run,
        discord_bot_token="tok",
        list_review_channel_id=12345,
        discord_allowed_users=allowed,
    )


def test_first_run_baselines_without_posting(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())
    client = FakeRadarrListClient(
        movies=[_movie(1, 100, added=T0 - timedelta(days=2))],
        list_movies=[{"tmdbId": 100, "lists": [1]}],
        lists=[{"id": 1, "name": "Trakt Popular"}],
    )
    assert mgr.check_instance(cfg.instances[0], client, State(cfg.state_path), T0) == 0
    assert chat.posted == []


def test_detects_list_movie_skips_manual_and_language_removed(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    now = [T0.timestamp()]
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: now[0])
    state = State(cfg.state_path)
    client = FakeRadarrListClient(
        movies=[_movie(1, 100, added=T0 - timedelta(hours=1))],
        list_movies=[{"tmdbId": 100, "lists": [1]}],
        lists=[{"id": 1, "name": "Trakt Popular"}],
    )
    mgr.check_instance(cfg.instances[0], client, state, T0)

    state["languages"]["done"] = {"3": T0.isoformat()}
    client._movies.extend([
        _movie(2, 200, title="List Hit", added=T0 + timedelta(minutes=5)),
        _movie(3, 300, title="Foreign Auto Removed", added=T0 + timedelta(minutes=6)),
        _movie(4, 400, title="Manual Add", added=T0 + timedelta(minutes=7)),
    ])
    client._list_movies.extend([
        {"tmdbId": 200, "lists": [1]},
        {"tmdbId": 300, "lists": [1]},
    ])
    now[0] = (T0 + timedelta(minutes=10)).timestamp()
    assert mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10)) == 1
    assert len(chat.posted) == 1
    pid, msg_id, embed, controls = chat.posted[0]
    assert embed["title"] == "Added by list: List Hit (2026)"
    assert embed["url"] == "https://radarr.example/movie/list-hit-2026"
    assert embed["author"]["name"] == "Radarr · Added by import list"
    assert any(f["name"] == "Import list" and f["value"] == "Trakt Popular" for f in embed["fields"])
    assert controls == [("add", "Add", "success"), ("remove", "Remove", "danger")]
    # Subsequent cycle does not repost
    assert mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=20)) == 0
    assert len(chat.posted) == 1


def test_multi_instance_author_tag_and_target_client(tmp_path):
    from radarr.list_review import ListReviewManager

    insts = [
        RadarrInstance(name="Radarr", slug="radarr", url="http://radarr:7878", api_key="k1"),
        RadarrInstance(name="4K", slug="4k", url="http://radarr4k:7879", api_key="k2", announce_tag="4K"),
    ]
    cfg = _make_cfg(tmp_path, instances=insts)
    chat = FakeChat()
    created_for = []
    client_4k = FakeRadarrListClient(
        movies=[],
        list_movies=[{"tmdbId": 555, "lists": [7]}],
        lists=[{"id": 7, "name": "Trakt 4K"}],
    )

    def factory(url, key):
        created_for.append((url, key))
        return client_4k

    mgr = ListReviewManager(cfg, chat=chat, client_factory=factory, clock=lambda: T0.timestamp())
    state = State(cfg.instance_state_path("4k", 1))
    mgr.check_instance(insts[1], client_4k, state, T0)
    client_4k._movies.append(_movie(88, 555, title="Dune 4K", added=T0 + timedelta(minutes=5)))
    mgr.check_instance(insts[1], client_4k, state, T0 + timedelta(minutes=10))

    pid, _, embed, _ = chat.posted[0]
    assert embed["author"]["name"] == "[4K] Radarr · Added by import list"
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Dune 4K (2026)" in ans
    assert created_for == [("http://radarr4k:7879", "k2")]
    assert ("delete_movie", 88, True, True) in client_4k.calls


def test_bulk_safety_cap_alerts_once_without_flooding(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    alerts = []
    mgr = ListReviewManager(cfg, chat=chat, report=alerts.append, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Huge List"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)

    client._movies = [_movie(i, 1000 + i, title=f"Movie {i}", added=T0 + timedelta(minutes=5)) for i in range(1, 17)]
    client._list_movies = [{"tmdbId": 1000 + i, "lists": [1]} for i in range(1, 17)]
    assert mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10)) == 0
    assert chat.posted == []
    assert len(alerts) == 1 and "16" in alerts[0].title
    # Marked known: next cycle doesn't re-alert
    assert mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=20)) == 0
    assert len(alerts) == 1


def test_delivery_retry_and_alert_after_three_failures_then_recovery(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat(post_ok=False)
    alerts = []
    mgr = ListReviewManager(cfg, chat=chat, report=alerts.append, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)

    client._movies = [_movie(2, 200, title="Retry Me", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))
    assert alerts == []  # 1st failure
    mgr.deliver()
    assert alerts == []  # 2nd failure
    mgr.deliver()
    assert len(alerts) == 1 and alerts[0].level == "error"  # 3rd failure alerts once
    mgr.deliver()
    assert len(alerts) == 1  # doesn't spam

    chat.post_ok = True
    assert mgr.deliver() == 1
    assert len(chat.posted) == 1
    assert len(alerts) == 2 and alerts[1].level == "ok"


def test_add_button_monitors_searches_and_clears_buttons(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Keep Me", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert "Added Keep Me (2026)" in ans
    embed, controls = chat.messages[msg_id]
    assert embed["color"] == 0x2ECC71
    assert any(f["name"] == "Status" and "Added by Bill" in f["value"] for f in embed["fields"])
    assert controls == []
    assert mgr.click("add", pid, ALLOWED_USER, "Bill").startswith("Already done:")
    assert client.calls == [("monitor_movie", 2), ("search_movie", 2)]


def _pending_card(tmp_path, client, **cfg_kw):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path, **cfg_kw)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Pick Me", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))
    pid, msg_id, _, _ = chat.posted[0]
    return mgr, chat, pid, msg_id


def test_monitor_and_search_requests():
    client = Radarr("http://radarr:7878", "key")
    client.session.request = MagicMock(return_value=MagicMock(status_code=200, content=b""))
    client.monitor_movie(12)
    client.search_movie(12)
    base = "http://radarr:7878/api/v3"
    assert [(c.args, c.kwargs.get("json")) for c in client.session.request.call_args_list] == [
        (("GET", f"{base}/movie/12"), None),
        (("PUT", f"{base}/movie/editor"), {"movieIds": [12], "monitored": True}),
        (("POST", f"{base}/command"), {"name": "MoviesSearch", "movieIds": [12]}),
    ]
    with pytest.raises(ValueError):
        client.monitor_movie(0)
    with pytest.raises(ValueError):
        client.search_movie(0)


@pytest.mark.parametrize("step", ["monitor_err", "search_err"])
def test_add_keeps_card_pending_on_error_then_retries(tmp_path, step):
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client)
    setattr(client, step, RadarrError("POST /x -> 500: boom"))
    assert "try again" in mgr.click("add", pid, ALLOWED_USER, "Bill").lower()
    assert len(chat.messages[msg_id][1]) == 2
    setattr(client, step, None)
    assert "Added Pick Me (2026)" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert chat.messages[msg_id][1] == []


def test_add_says_so_when_item_is_gone_and_never_searches(tmp_path):
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client)
    client.monitor_err = RadarrError("GET /movie/2 -> 404: NotFound")
    assert "no longer in Radarr" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert client.calls == [("monitor_movie", 2)]
    assert len(chat.messages[msg_id][1]) == 2


def test_add_under_dry_run_changes_nothing(tmp_path):
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client, dry_run=True)
    assert "[dry run]" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert client.calls == []
    assert len(chat.messages[msg_id][1]) == 2


def test_remove_button_cancels_queue_deletes_with_exclusion_and_clears_buttons(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeRadarrListClient(
        lists=[{"id": 1, "name": "Trakt"}],
        queue=[{"id": 9, "movieId": 2}, {"id": 10, "movieId": 99}],
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Drop Me", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Drop Me (2026)" in ans
    assert ("remove_queue_item", 9, {"remove_from_client": True, "blocklist": False, "skip_redownload": True}) in client.calls
    assert all(c[1] != 10 for c in client.calls if c[0] == "remove_queue_item")
    assert ("delete_movie", 2, True, True) in client.calls
    embed, controls = chat.messages[msg_id]
    assert embed["color"] == 0xE74C3C
    assert any(f["name"] == "Status" and "Removed & excluded by Bill" in f["value"] for f in embed["fields"])
    assert controls == []


def test_remove_ignores_404_on_queue_item_and_still_deletes(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeRadarrListClient(
        lists=[{"id": 1, "name": "Trakt"}],
        queue=[{"id": 9, "movieId": 2}],
        queue_rm_err=RadarrError("DELETE /queue/9 -> 404: Not Found"),
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Fast DL", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid = chat.posted[0][0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Fast DL (2026)" in ans
    assert ("delete_movie", 2, True, True) in client.calls


def test_remove_falls_back_to_exclusion_on_404_and_ignores_400_duplicate(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeRadarrListClient(
        lists=[{"id": 1, "name": "Trakt"}],
        delete_err=RadarrError("DELETE /movie/2 -> 404: Not Found"),
        excl_err=RadarrError("POST /exclusions -> 400: Movie has already been excluded"),
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Already Gone", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Already Gone (2026)" in ans
    assert ("add_import_list_exclusion", 200, "Already Gone", 2026) in client.calls
    assert chat.messages[msg_id][1] == []


def test_remove_keeps_card_pending_on_transient_error(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeRadarrListClient(
        lists=[{"id": 1, "name": "Trakt"}],
        delete_err=RadarrError("DELETE /movie/2 -> 500: Internal Server Error"),
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Flaky", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "try again" in ans.lower()
    assert len(chat.messages[msg_id][1]) == 2  # buttons remain active
    client.delete_err = None
    assert "Removed Flaky (2026)" in mgr.click("remove", pid, ALLOWED_USER, "Bill")


def test_remove_under_dry_run_does_not_mutate_or_resolve(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path, dry_run=True)
    chat = FakeChat()
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Dry Movie", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "[dry run]" in ans
    assert client.calls == []
    assert len(chat.messages[msg_id][1]) == 2


def test_authorization_fails_closed_and_rejects_unknown_users(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg_empty = _make_cfg(tmp_path, allowed=frozenset())
    mgr_empty = ListReviewManager(cfg_empty, chat=FakeChat(), clock=lambda: T0.timestamp())
    assert "No users are authorized" in mgr_empty.click("add", "abcdef", ALLOWED_USER, "Bill")

    cfg = _make_cfg(tmp_path, allowed=frozenset({ALLOWED_USER}))
    mgr = ListReviewManager(cfg, chat=FakeChat(), clock=lambda: T0.timestamp())
    assert "DISCORD_ALLOWED_USERS" in mgr.click("add", "abcdef", OTHER_USER, "Stranger")


def test_concurrent_click_rejected_while_in_flight(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    entered = threading.Event()
    release = threading.Event()
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])

    def hook():
        entered.set()
        release.wait(timeout=5)

    client.delete_hook = hook
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Race", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    pid = chat.posted[0][0]
    results = []
    t = threading.Thread(target=lambda: results.append(mgr.click("remove", pid, ALLOWED_USER, "Bill")))
    t.start()
    assert entered.wait(timeout=5)
    second = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Already processing" in second
    release.set()
    t.join(timeout=5)
    assert "Removed Race (2026)" in results[0]
    assert sum(1 for c in client.calls if c[0] == "delete_movie") == 1


def test_card_title_says_added_by_list():
    from radarr.list_review import render_embed

    assert render_embed({"title": "Dune", "year": 2026})["title"] == "Added by list: Dune (2026)"
    long = render_embed({"title": "x" * 300, "year": 2026})["title"]
    assert long.startswith("Added by list: x") and len(long) == 256


def test_embed_sanitizes_urls_and_truncates_overview():
    from radarr.list_review import render_embed

    embed = render_embed({
        "instance": "radarr",
        "instance_name": "Radarr",
        "announce_tag": "",
        "title": "Long Overview",
        "year": 2026,
        "slug": "long-overview-2026",
        "public_url": "javascript:alert(1)",
        "poster": "http://insecure.example/poster.jpg",
        "studio": "",
        "runtime": 0,
        "overview": "x" * 600,
        "lists": ["Trakt"],
        "status": "pending",
        "by": "",
    })
    assert "url" not in embed
    assert "thumbnail" not in embed
    ov = next(f["value"] for f in embed["fields"] if f["name"] == "Overview")
    assert len(ov) <= 300 and ov.endswith("…")


def test_state_survives_restart_and_prunes_after_14_days(tmp_path):
    from radarr.list_review import KEEP_POSTS, ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    now = [T0.timestamp()]
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: now[0])
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Persistent", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))
    pid = chat.posted[0][0]

    # Restart with a fresh manager pointing at the same list-review.json
    mgr2 = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: now[0])
    assert "Added Persistent (2026)" in mgr2.click("add", pid, ALLOWED_USER, "Bill")

    # Advance past 14 days and run a check -> pruned
    now[0] = T0.timestamp() + KEEP_POSTS + 10
    mgr2.check_instance(cfg.instances[0], client, state, T0 + timedelta(seconds=KEEP_POSTS + 10))
    assert "too old" in mgr2.click("add", pid, ALLOWED_USER, "Bill").lower()


# --- Task 3: Release Bot adapter and __main__ wiring ---

import asyncio
import logging
import sys
from types import SimpleNamespace


def test_parse_custom_id_matches_only_radarr_list_prefix():
    from radarr.list_bot import parse_custom_id

    assert parse_custom_id("radarr_list:add:a1b2c3") == ("add", "a1b2c3")
    assert parse_custom_id("radarr_list:remove:00ff99") == ("remove", "00ff99")
    for other in (
        "rss:keep:a1b2c3",
        "rss:replace:a1b2c3",
        "sonarr_list:remove:a1b2c3",
        "nzb:discard:a1b2c3",
        "radarr_list:other:a1b2c3",
        "radarr_list:add:short",
        "",
    ):
        assert parse_custom_id(other) is None


def test_handle_interaction_ignores_other_prefixes_and_routes_matching_clicks():
    from radarr.list_bot import handle_component_interaction

    calls = []

    class FakeMgr:
        def click(self, action, pid, uid, name):
            calls.append((action, pid, uid, name))
            return "Kept Example (2026) in Radarr."

    class FakeResponse:
        def __init__(self):
            self.deferred = []

        async def defer(self, *, ephemeral, thinking):
            self.deferred.append((ephemeral, thinking))

    class FakeFollowup:
        def __init__(self):
            self.sent = []

        async def send(self, content, *, ephemeral):
            self.sent.append((content, ephemeral))

    def make_interaction(custom_id):
        return SimpleNamespace(
            data={"custom_id": custom_id},
            user=SimpleNamespace(id=ALLOWED_USER, display_name="Bill"),
            response=FakeResponse(),
            followup=FakeFollowup(),
        )

    def _run_coro(coro):
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        raise AssertionError("Coroutine yielded unexpectedly")

    async def _run_sync(fn, *args):
        return fn(*args)

    other = make_interaction("rss:keep:a1b2c3")
    _run_coro(handle_component_interaction(other, FakeMgr(), run_sync=_run_sync))
    assert other.response.deferred == []
    assert other.followup.sent == []
    assert calls == []

    mine = make_interaction("radarr_list:add:a1b2c3")
    _run_coro(handle_component_interaction(mine, FakeMgr(), run_sync=_run_sync))
    assert mine.response.deferred == [(True, True)]
    assert mine.followup.sent == [("Kept Example (2026) in Radarr.", True)]
    assert calls == [("add", "a1b2c3", ALLOWED_USER, "Bill")]


def test_run_cycle_invokes_list_review_after_languages(tmp_path):
    from radarr.__main__ import run_cycle
    from radarr.list_review import ListReviewManager
    from radarr.notify import Notifier

    cfg = _make_cfg(tmp_path, dry_run=False)
    cfg.list_languages = ["English"]
    state = State(cfg.state_path)
    state["languages"]["since"] = (T0 - timedelta(hours=1)).isoformat()

    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())

    class CycleClient(FakeRadarrListClient):
        def status(self):
            return {"version": "6.0"}

        def health(self):
            return []

        def delete_movie(self, movie_id, *, delete_files, add_exclusion):
            super().delete_movie(movie_id, delete_files=delete_files, add_exclusion=add_exclusion)
            self._movies = [m for m in self._movies if m["id"] != movie_id]

    client = CycleClient(lists=[{"id": 1, "name": "Trakt"}])
    notifier = Notifier([], 12, state, dry_run=True)
    # First cycle baselines list_review
    run_cycle(cfg, client, state, notifier, instance=cfg.instances[0], list_review=mgr)

    now_added = datetime.now(timezone.utc) + timedelta(seconds=1)
    client._movies = [
        _movie(10, 1010, title="French Film", added=now_added, originalLanguage={"name": "French"}),
        _movie(11, 1011, title="English Film", added=now_added, originalLanguage={"name": "English"}),
    ]
    client._list_movies = [{"tmdbId": 1010, "lists": [1]}, {"tmdbId": 1011, "lists": [1]}]

    run_cycle(cfg, client, state, notifier, instance=cfg.instances[0], list_review=mgr)
    assert [embed["title"] for _, _, embed, _ in chat.posted] == ["Added by list: English Film (2026)"]


def test_main_once_does_not_start_list_review_bot_and_never_logs_token(tmp_path, monkeypatch, caplog):
    from radarr import __main__ as main_mod
    from radarr import list_bot

    started = []
    monkeypatch.setattr(list_bot, "start_bot_thread", lambda *a, **kw: started.append(a))

    class StubRadarr:
        def __init__(self, url, api_key):
            pass

        def status(self):
            return {"version": "6.0"}

        def health(self):
            return []

        def queue(self):
            return []

        def import_lists(self):
            return []

        def import_list_movies(self):
            return []

        def library(self):
            return []

    secret_token = "SUPER_SECRET_BOT_TOKEN_123456"
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "api-key-123")
    monkeypatch.delenv("RADARR_INSTANCES", raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", secret_token)
    monkeypatch.setenv("LIST_REVIEW_CHANNEL_ID", "123456789012345678")
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", str(ALLOWED_USER))
    monkeypatch.delenv("ANNOUNCE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AGENT_BUS_TOKEN", raising=False)
    monkeypatch.setattr(main_mod, "Radarr", StubRadarr)
    monkeypatch.setattr(sys, "argv", ["radarr", "--once"])

    with caplog.at_level(logging.INFO):
        main_mod.main()

    assert started == []
    assert secret_token not in caplog.text
    assert "list_review=False" in caplog.text


# --- Final review fixes ---

def test_concurrent_deliver_does_not_post_duplicate_cards(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    entered, release = threading.Event(), threading.Event()
    posted = []

    class BlockingChat:
        def post(self, pid, embed, controls):
            posted.append(pid)
            entered.set()
            release.wait(timeout=5)
            return "9001"

        def edit(self, pid, msg_id, embed, controls):
            return True

    mgr = ListReviewManager(cfg, chat=None, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="Once Only", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))

    mgr.set_chat(BlockingChat())
    t1 = threading.Thread(target=mgr.deliver)
    t2 = threading.Thread(target=mgr.deliver)
    t1.start()
    assert entered.wait(timeout=5)
    t2.start()
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(posted) == 1


def test_deliver_alerts_after_three_cycles_when_chat_is_none(tmp_path):
    from radarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    alerts = []
    mgr = ListReviewManager(cfg, chat=None, report=alerts.append, clock=lambda: T0.timestamp())
    state = State(cfg.state_path)
    client = FakeRadarrListClient(lists=[{"id": 1, "name": "Trakt"}])
    mgr.check_instance(cfg.instances[0], client, state, T0)
    client._movies = [_movie(2, 200, title="No Bot", added=T0 + timedelta(minutes=5))]
    client._list_movies = [{"tmdbId": 200, "lists": [1]}]
    mgr.check_instance(cfg.instances[0], client, state, T0 + timedelta(minutes=10))  # 1
    mgr.deliver()  # 2
    assert alerts == []
    mgr.deliver()  # 3
    assert len(alerts) == 1 and alerts[0].level == "error"


def test_bot_runner_retries_transient_errors_and_alerts_on_login_failure():
    from radarr.list_bot import run_bot_with_backoff

    class FakeLoginFailure(Exception):
        pass

    attempts = []
    sleeps = []
    login_errors = []

    def start_once():
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("temporary DNS failure")
        raise FakeLoginFailure("bad token")

    run_bot_with_backoff(
        start_once,
        is_login_failure=lambda exc: isinstance(exc, FakeLoginFailure),
        on_login_failure=lambda exc: login_errors.append(exc),
        sleep=sleeps.append,
    )
    assert len(attempts) == 3
    assert sleeps == [5, 10]
    assert len(login_errors) == 1
