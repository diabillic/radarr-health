import json
import copy
from datetime import datetime, timedelta, timezone

import pytest

from radarr.config import Config
from radarr.escalate import _build_tools, _redact, escalate, run_agent
from radarr.importlists import BACKDATED_EXPIRY, check_import_lists, parse_dt
from radarr.queue import check_queue
from radarr.radarr import field_value
from radarr.state import State

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)


class FakeRadarr:
    def __init__(self, queue=(), lists=(), candidates=None, renew_ok=True, test_ok=True):
        self._queue = list(queue)
        self._lists = {l["id"]: l for l in lists}
        self._candidates = candidates or {}
        self.renew_ok = renew_ok
        self.test_ok = test_ok
        self.calls = []
        self.grabbed = {}  # download id -> its grab records
        self.rechecked = []  # files re-evaluated against a named title
        self.recheck = {"rejections": []}

    def queue(self):
        return self._queue

    def grabs(self, dl_id):
        return self.grabbed.get(dl_id, [])

    def recheck_import(self, file):
        self.rechecked.append(file)
        if isinstance(self.recheck, Exception):
            raise self.recheck
        return copy.deepcopy(self.recheck)

    def import_lists(self):
        return list(self._lists.values())

    def import_list(self, list_id):
        return self._lists[list_id]

    def manual_import_candidates(self, dl_id):
        return self._candidates.get(dl_id, [])

    def test_import_list(self, resource):
        return (self.test_ok, [] if self.test_ok else ["401 Unauthorized"])

    def update_import_list(self, resource, force=True):
        self.calls.append(("update_import_list", field_value(resource, "expires"), force))
        self._lists[resource["id"]] = copy.deepcopy(resource)

    def command(self, name, **body):
        self.calls.append(("command", name, body))
        if name == "ImportListSync" and self.renew_ok:
            lst = self._lists[body["definitionId"]]
            for f in lst["fields"]:
                if f["name"] == "expires":
                    f["value"] = (NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z")
            self.test_ok = True
        return {"id": 1}

    def wait_command(self, cid, timeout=180):
        return {"status": "completed"}

    def remove_queue_item(self, qid, **kw):
        self.calls.append(("remove", qid, kw))

    def manual_import(self, files, import_mode="auto"):
        self.calls.append(("manual_import", files))
        return {"id": 2}


def cfg(tmp_path, **kw):
    c = Config(radarr_url="http://radarr:7878", radarr_api_key="k", state_path=str(tmp_path / "s.json"), dry_run=False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def trakt_list(expires, access="at", refresh="rt"):
    return {
        "id": 3, "name": "Trakt Watchlist", "implementation": "TraktUserImport",
        "fields": [
            {"name": "accessToken", "value": access},
            {"name": "refreshToken", "value": refresh},
            {"name": "expires", "value": expires},
        ],
    }


def q(id_, dl, **kw):
    rec = {"id": id_, "downloadId": dl, "title": f"Show {dl}", "status": "downloading",
           "trackedDownloadState": "downloading", "sizeleft": 1000, "movieId": 1}
    rec.update(kw)
    return rec


# --- import lists ---

def test_parse_dt_handles_dotnet_precision():
    assert parse_dt("2026-10-23T12:00:00.1234567Z") == datetime(2026, 10, 23, 12, 0, 0, 123456, tzinfo=timezone.utc)
    assert parse_dt(None) is None


def test_expired_trakt_token_is_backdated_and_resynced(tmp_path):
    s = FakeRadarr(lists=[trakt_list("2026-10-01T00:00:00Z")])
    c = cfg(tmp_path)
    [f] = check_import_lists(s, State(c.state_path), c, [], NOW)
    assert f.resolved and "Renewed" in f.summary
    assert ("update_import_list", BACKDATED_EXPIRY, True) in s.calls
    assert ("command", "ImportListSync", {"definitionId": 3}) in s.calls


def test_flagged_list_with_valid_expiry_but_failing_test_is_renewed(tmp_path):
    s = FakeRadarr(lists=[trakt_list("2027-01-01T00:00:00Z")], test_ok=False)
    c = cfg(tmp_path)
    health = [{"source": "ImportListStatusCheck", "type": "warning", "message": "Lists unavailable due to failures: Trakt Watchlist"}]
    [f] = check_import_lists(s, State(c.state_path), c, health, NOW)
    assert f.resolved


def test_flagged_list_that_passes_test_is_left_alone(tmp_path):
    s = FakeRadarr(lists=[trakt_list("2027-01-01T00:00:00Z")], test_ok=True)
    c = cfg(tmp_path)
    health = [{"source": "ImportListStatusCheck", "type": "warning", "message": "All import lists are unavailable"}]
    assert check_import_lists(s, State(c.state_path), c, health, NOW) == []
    assert s.calls == []


def test_dead_refresh_token_asks_for_reauth_and_backs_off(tmp_path):
    s = FakeRadarr(lists=[trakt_list("2026-10-01T00:00:00Z")], renew_ok=False)
    c = cfg(tmp_path)
    st = State(c.state_path)
    [f] = check_import_lists(s, st, c, [], NOW)
    assert not f.resolved and "Authenticate with Trakt" in f.summary
    s.calls.clear()
    [f2] = check_import_lists(s, st, c, [], NOW + timedelta(hours=1))
    assert "already tried" in f2.summary and s.calls == []


def test_dry_run_makes_no_changes(tmp_path):
    s = FakeRadarr(lists=[trakt_list("2026-10-01T00:00:00Z")], queue=[q(1, "a", trackedDownloadState="failedPending")])
    c = cfg(tmp_path, dry_run=True, failed_pending_minutes=0)
    st = State(c.state_path)
    fs = check_import_lists(s, st, c, [], NOW) + check_queue(s, st, c, [], NOW)
    assert all(f.summary.startswith("[dry run]") for f in fs) and len(fs) == 2
    assert s.calls == []


# --- queue ---

def test_stalled_download_blocklisted_after_threshold(tmp_path):
    c = cfg(tmp_path, stall_minutes=60)
    st = State(c.state_path)
    s = FakeRadarr(queue=[q(1, "a")])
    assert check_queue(s, st, c, [], NOW) == []
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=30)) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.resolved
    assert s.calls == [("remove", 1, {"remove_from_client": True, "blocklist": True, "skip_redownload": False})]


def test_progress_resets_stall_timer(tmp_path):
    c = cfg(tmp_path, stall_minutes=60)
    st = State(c.state_path)
    check_queue(FakeRadarr(queue=[q(1, "a", sizeleft=1000)]), st, c, [], NOW)
    s = FakeRadarr(queue=[q(1, "a", sizeleft=500)])
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=61)) == []


def test_mass_stall_escalates_instead_of_blocklisting(tmp_path):
    c = cfg(tmp_path, stall_minutes=60, mass_stall_threshold=3)
    st = State(c.state_path)
    s = FakeRadarr(queue=[q(i, f"d{i}") for i in range(3)])
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and f.key == "queue:mass-stall"
    assert s.calls == []


def test_records_sharing_a_download_are_handled_once(tmp_path):
    c = cfg(tmp_path, failed_pending_minutes=0)
    recs = [q(i, "pack", trackedDownloadState="failedPending") for i in (1, 2, 3)]
    s = FakeRadarr(queue=recs)
    fs = check_queue(s, State(c.state_path), c, [], NOW)
    assert len(fs) == 1 and [x[0] for x in s.calls] == ["remove"]


def test_import_blocked_with_clean_candidates_is_imported(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/downloads/movies/x/x.mkv", "movie": {"id": 9, "title": "X"},
            "rejections": [], "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}]}
    sample = {"path": "/downloads/movies/x/sample.mkv", "movie": {"id": 9},
              "rejections": [{"reason": "Sample", "type": "permanent"}]}
    s = FakeRadarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")],
                   candidates={"a": [cand, sample]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.resolved and "1 rejected" in f.summary
    [(name, files)] = s.calls
    assert name == "manual_import" and files[0]["movieId"] == 9 and "episodeIds" not in files[0]


def test_import_blocked_not_an_upgrade_is_removed_without_research(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/x.mkv", "movie": {"id": 9},
            "rejections": [{"reason": "Not an upgrade for existing movie file", "type": "permanent"}]}
    s = FakeRadarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.resolved
    assert s.calls == [("remove", 1, {"remove_from_client": True, "blocklist": True, "skip_redownload": True})]


def test_import_blocked_unknown_reason_escalates(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/x.mkv", "movie": None,
            "rejections": [{"reason": "Unable to identify correct movie using release name", "type": "permanent"}]}
    s = FakeRadarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.escalate and not f.resolved and s.calls == []


def test_import_blocked_no_files_escalates_as_path_problem(tmp_path):
    c = cfg(tmp_path)
    s = FakeRadarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")])
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.escalate and "remote path mapping" in f.summary


def test_import_pending_nudged_then_escalated(tmp_path):
    c = cfg(tmp_path, import_pending_minutes=30)
    st = State(c.state_path)
    s = FakeRadarr(queue=[q(1, "a", status="completed", trackedDownloadState="importPending")])
    assert check_queue(s, st, c, [], NOW) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=31))
    assert f.resolved and ("command", "RefreshMonitoredDownloads", {}) in s.calls
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=60)) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=91))
    assert f.escalate


def orphan(id_, dl, **kw):
    """A finished download whose movie is no longer in Radarr (as the API returns it: movieId and movie both null)."""
    return q(id_, dl, status="completed", trackedDownloadState="importBlocked", sizeleft=0, movieId=None, movie=None,
             statusMessages=[{"title": "x", "messages": ["Movie title mismatch, automatic import is not possible."]}], **kw)


def unmatched(*dls):
    """Manual-import candidates that Radarr can't map to any movie in the library."""
    return {dl: [{"path": f"/d/{dl}.mkv", "movie": None,
                  "rejections": [{"reason": "Unable to identify correct movie using release name", "type": "permanent"}]}]
            for dl in dls}


REMOVE_ONLY = {"remove_from_client": True, "blocklist": False, "skip_redownload": True}


def test_orphan_removed_after_grace_without_blocklist(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeRadarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    assert check_queue(s, st, c, [], NOW) == []
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=59)) == []
    assert s.calls == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.resolved and not f.escalate and "not in Radarr" in f.summary
    assert s.calls == [("remove", 1, REMOVE_ONLY)]


def test_no_movie_in_queue_but_files_match_a_library_movie_is_imported(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/x.mkv", "movie": {"id": 9}, "rejections": []}
    s = FakeRadarr(queue=[orphan(1, "a")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW + timedelta(minutes=61))
    assert f.resolved and "manual import" in f.summary
    assert not any(call[0] == "remove" for call in s.calls)


def test_downloading_item_without_movie_is_not_removed_as_orphan(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeRadarr(queue=[q(1, "a", movieId=None, movie=None, sizeleft=500)])
    for minutes in (0, 30, 61):
        s._queue[0]["sizeleft"] -= 100  # still making progress
        assert check_queue(s, st, c, [], NOW + timedelta(minutes=minutes)) == []
    assert s.calls == []


def test_many_orphans_escalate_instead_of_removing(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    dls = [f"d{i}" for i in range(4)]
    s = FakeRadarr(queue=[orphan(i, d) for i, d in enumerate(dls)], candidates=unmatched(*dls))
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and not f.resolved and "4" in f.summary
    assert s.calls == []


def test_three_orphans_are_still_removed(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    dls = [f"d{i}" for i in range(3)]
    s = FakeRadarr(queue=[orphan(i, d) for i, d in enumerate(dls)], candidates=unmatched(*dls))
    check_queue(s, st, c, [], NOW)
    fs = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert len(fs) == 3 and all(f.resolved for f in fs) and len(s.calls) == 3


def test_orphan_dry_run_reports_only(tmp_path):
    c = cfg(tmp_path, dry_run=True)
    st = State(c.state_path)
    s = FakeRadarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.summary.startswith("[dry run]") and s.calls == []


def test_orphan_grace_restarts_if_download_leaves_and_returns(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    check_queue(FakeRadarr(queue=[orphan(1, "a")], candidates=unmatched("a")), st, c, [], NOW)
    check_queue(FakeRadarr(queue=[]), st, c, [], NOW + timedelta(minutes=30))
    s = FakeRadarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=61)) == [] and s.calls == []


def grab(movie=6843):
    return {"eventType": "grabbed", "movieId": movie, "movie": {"id": movie, "title": "Known Movie"}}


def lost(*grabs, files=1):
    """A finished download Radarr no longer matches by name (a foreign title, say), with what it was grabbed for."""
    s = FakeRadarr(queue=[orphan(1, "a")], candidates={"a": [dict(unmatched("a")["a"][0], path=f"/d/{i}.mkv") for i in range(files)]})
    s.grabbed = {"a": list(grabs)}
    return s


def test_download_grabbed_for_a_library_movie_is_imported_not_removed(tmp_path):
    c = cfg(tmp_path)
    s = lost(grab())
    [f] = check_queue(s, State(c.state_path), c, [], NOW)  # no need to wait out the orphan hour
    assert f.resolved and "manual import" in f.summary
    [(name, [file])] = s.calls
    assert name == "manual_import" and (file["movieId"], file["path"], file["downloadId"]) == (6843, "/d/0.mkv", "a")
    [asked] = s.rechecked  # Radarr judged the file against that movie first
    assert (asked["movieId"], asked["downloadId"]) == (6843, "a")


def test_lost_match_radarr_rejects_is_handled_like_any_other(tmp_path):
    c = cfg(tmp_path)
    s = lost(grab())
    s.recheck = {"rejections": [{"reason": "Not enough free space", "type": "permanent"}]}
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.escalate and "Not enough free space" in f.summary and s.calls == []


@pytest.mark.parametrize("files,movies", [(2, 1), (1, 2)])
def test_lost_match_that_isnt_one_file_for_one_movie_alerts_and_keeps_it(tmp_path, files, movies):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(*[grab(i) for i in range(1, movies + 1)], files=files)
    for minutes in (0, 61, 300):
        [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=minutes))
        assert f.escalate and "Known Movie" in f.summary and s.calls == []


@pytest.mark.parametrize("broken", [True, False])
def test_lost_match_that_cant_be_rechecked_alerts_and_keeps_it(tmp_path, broken):
    from radarr.radarr import RadarrError
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(grab())
    s.recheck = RadarrError("POST /manualimport -> 500") if broken else {}  # no verdict isn't a yes
    for minutes in (0, 61):
        [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=minutes))
        assert f.escalate and s.calls == []


def test_lost_match_still_there_after_the_import_alerts_and_keeps_it(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(grab())
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and "still import-blocked" in f.summary and [call[0] for call in s.calls] == ["manual_import"]


def test_lost_match_being_imported_is_left_alone(tmp_path):
    c = cfg(tmp_path)
    s = lost(grab())
    s._queue[0]["trackedDownloadState"] = "importing"
    assert check_queue(s, State(c.state_path), c, [], NOW) == [] and s.calls == []


def test_grab_of_a_movie_since_deleted_is_still_an_orphan(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost({"eventType": "grabbed", "movieId": 5, "movie": None})
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert "not in Radarr" in f.summary and s.calls == [("remove", 1, REMOVE_ONLY)]


def test_grabs_keeps_only_this_downloads_grabs():
    from radarr.radarr import Radarr
    s = Radarr("http://radarr:7878", "k")
    asked = []

    def req(method, path, **kw):
        asked.append((method, path, kw["params"]))
        return {"records": [{"eventType": "grabbed", "downloadId": "A", "movieId": 1},
                            {"eventType": "downloadFailed", "downloadId": "a", "movieId": 1},
                            {"eventType": "grabbed", "downloadId": "other", "movieId": 2}]}

    s._req = req
    assert [r["movieId"] for r in s.grabs("a")] == [1]
    assert asked[0][:2] == ("GET", "/history") and asked[0][2]["downloadId"] == "a"
    s._req = lambda method, path, **kw: [{"path": "/d/0.mkv", "rejections": []}] if kw["json"] == [{"id": 1, "path": "/d/0.mkv"}] else None
    assert s.recheck_import({"path": "/d/0.mkv"}) == {"path": "/d/0.mkv", "rejections": []}


def test_state_pruned_when_download_leaves_queue(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    check_queue(FakeRadarr(queue=[q(1, "a")]), st, c, [], NOW)
    assert "a" in st["progress"]
    check_queue(FakeRadarr(queue=[]), st, c, [], NOW)
    assert st["progress"] == {}


# --- escalation plumbing ---

def test_redact_masks_secrets():
    out = _redact({"msg": "GET http://sab:8080/api?apikey=abc123&mode=queue", "password": "hunter2"})
    assert "abc123" not in out and "hunter2" not in out


@pytest.mark.parametrize("actions,expected", [(False, 6), (True, 9)])
def test_tool_schemas_build(tmp_path, actions, expected):
    tools = _build_tools(FakeRadarr(), cfg(tmp_path, llm_actions=actions))
    assert len(tools) == expected
    for t in tools:
        fn = t.spec()["function"]
        assert fn["name"] and fn["parameters"]["type"] == "object"
        # every required param must exist as a real function argument
        assert set(fn["parameters"]["required"]) <= set(t.fn.__code__.co_varnames)


class ScriptedLLM:
    """Plays back chat-completions responses and records what was sent."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def complete(self, messages, tools):
        self.sent.append(copy.deepcopy(messages))
        return {"choices": [self.replies.pop(0)]}


def test_agent_loop_runs_tools_and_returns_text(tmp_path):
    s = FakeRadarr(candidates={"a": [{"path": "/d/x.mkv", "movie": None,
                                      "rejections": [{"reason": "Unknown Movie", "type": "permanent"}]}]})
    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_manual_import_candidates", "arguments": '{"download_id": "a"}'}},
            {"id": "c2", "type": "function", "function": {"name": "nope", "arguments": "{}"}},
        ]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "1. Fix the movie match."}},
    ])
    out = run_agent(llm, _build_tools(s, cfg(tmp_path)), "problems")
    assert out == "1. Fix the movie match."
    tool_msgs = [m for m in llm.sent[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]
    assert "Unknown Movie" in tool_msgs[0]["content"] and "unknown tool" in tool_msgs[1]["content"]
    assert llm.sent[1][2]["tool_calls"][0]["id"] == "c1"  # assistant turn echoed back before results


def test_agent_loop_survives_bad_arguments(tmp_path):
    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_recent_logs", "arguments": "{not json"}}]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}},
    ])
    assert run_agent(llm, _build_tools(FakeRadarr(), cfg(tmp_path)), "p") == "done"
    assert "invalid arguments" in llm.sent[1][-1]["content"]


def test_get_health_tool_hides_ignored_sources(tmp_path):
    s = FakeRadarr()
    s.health = lambda: [{"source": "AllowedHostsCheck", "type": "warning", "message": "a"},
                        {"source": "IndexerStatusCheck", "type": "error", "message": "b"}]
    tools = {t.name: t for t in _build_tools(s, cfg(tmp_path, health_ignore=["AllowedHostsCheck"]))}
    out = tools["get_health"].fn()
    assert "IndexerStatusCheck" in out and "AllowedHostsCheck" not in out


def test_escalation_disabled_without_key(tmp_path):
    from radarr.findings import Finding
    c = cfg(tmp_path)
    assert escalate(FakeRadarr(), State(c.state_path), c, [Finding("k", "x", escalate=True)]) is None


# --- agent bus (MCP endpoint for the Discord bot, alert hand-off) ---

class FakeOutbox:
    def __init__(self, sent, ok=True):
        self.sent, self.ok = sent, ok

    def __len__(self):
        return 1

    def send(self, msg):
        self.sent.append((msg.title, msg.markdown()))
        return self.ok


def test_approvals_codes_attempts_expiry_and_fail_closed():
    from radarr.bus import Approvals, BusTool, schema
    ran = []
    tool = BusTool("remove_queue_item", "remove", schema(), lambda queue_id: ran.append(queue_id) or "removed", read_only=False)
    sent = []
    ap = Approvals("radarr", [])
    assert ap.request(tool, {"queue_id": 1})["status"] == "refused"  # no approval channel: no actions
    ap.outbox = FakeOutbox(sent)
    req = ap.request(tool, {"queue_id": 1})
    code = sent[-1][0].split()[-1]
    assert len(code) == 6 and code.isdigit() and code not in json.dumps(req) and ran == []
    wrong = "000000" if code != "000000" else "111111"
    assert "2 attempt(s) left" in ap.confirm(req["action_id"], wrong)["reason"]
    assert "1 attempt(s) left" in ap.confirm(req["action_id"], wrong)["reason"]
    assert "cancelled" in ap.confirm(req["action_id"], wrong)["reason"] and "cancelled" in sent[-1][0]
    assert ap.confirm(req["action_id"], code)["status"] == "refused" and ran == []  # gone after 3 misses
    req = ap.request(tool, {"queue_id": 2})
    ap._pending[req["action_id"]].expires = 0  # expired
    assert ap.confirm(req["action_id"], sent[-1][0].split()[-1])["status"] == "refused" and ran == []
    req = ap.request(tool, {"queue_id": 3})
    assert ap.cancel(req["action_id"])["status"] == "cancelled"
    ap.outbox = FakeOutbox(sent, ok=False)  # code can't be delivered: nothing is queued
    assert ap.request(tool, {"queue_id": 4})["status"] == "refused" and not ap._pending


def _rpc(url, token, method, params=None, id_=1):
    import requests
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id_ is not None:
        body["id"] = id_
    return requests.post(url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=5)


def test_bus_mcp_endpoint_end_to_end(tmp_path):
    from radarr.__main__ import ACTION_TOOLS
    from radarr.bus import Approvals, BusTool, Runtime, schema, serve_mcp
    from radarr.findings import Finding

    rt = Runtime("radarr", revision="abc123")
    rt.record([Finding("dl:x", "'Show' removed and blocklisted.", "info", resolved=True)], "1. do the thing")
    tools = rt.common_tools(check_is_destructive=True) + [
        BusTool("get_queue", "queue", schema(), lambda: [{"id": 1}]),
        BusTool("remove_queue_item", "remove", schema({"queue_id": {"type": "integer"}}, ["queue_id"]),
                lambda queue_id: f"removed {queue_id}", read_only=False),
        BusTool("boom", "fails", schema(), lambda: 1 / 0),
    ]
    approvals, sent = Approvals("radarr", []), []
    approvals.outbox = FakeOutbox(sent)
    server = serve_mcp("127.0.0.1", 0, "s3cret", tools, "radarr", approvals)
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    try:
        assert _rpc(url, "wrong", "tools/list").status_code == 401
        init = _rpc(url, "s3cret", "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
        assert init["serverInfo"]["name"] == "radarr" and "tools" in init["capabilities"]
        assert _rpc(url, "s3cret", "notifications/initialized", id_=None).status_code == 202
        listed = {t["name"]: t["annotations"] for t in _rpc(url, "s3cret", "tools/list").json()["result"]["tools"]}
        assert listed["get_queue"]["readOnlyHint"] and listed["remove_queue_item"]["destructiveHint"]
        assert listed["agent_run_check"]["destructiveHint"]  # radarr checks can apply fixes when not in dry run
        status = _rpc(url, "s3cret", "tools/call", {"name": "agent_status", "arguments": {}}).json()["result"]
        assert '"dl:x"' in status["content"][0]["text"] and not status["isError"]
        # A destructive call only queues the action; the code goes out of band, never to the caller.
        res = _rpc(url, "s3cret", "tools/call", {"name": "remove_queue_item", "arguments": {"queue_id": 7}}).json()["result"]
        pending = json.loads(res["content"][0]["text"])
        code = sent[-1][0].split()[-1]
        assert pending["status"] == "approval_required" and code not in res["content"][0]["text"]
        assert listed["confirm_action"]["destructiveHint"] and "cancel_action" in listed
        confirm = {"name": "confirm_action", "arguments": {"action_id": pending["action_id"], "code": code}}
        done = json.loads(_rpc(url, "s3cret", "tools/call", confirm).json()["result"]["content"][0]["text"])
        assert done == {"status": "approved", "action": "remove_queue_item(queue_id=7)", "result": "removed 7"}
        again = json.loads(_rpc(url, "s3cret", "tools/call", confirm).json()["result"]["content"][0]["text"])
        assert again["status"] == "refused"  # single use
        assert _rpc(url, "s3cret", "tools/call", {"name": "boom", "arguments": {}}).json()["result"]["isError"]
        assert _rpc(url, "s3cret", "tools/call", {"name": "get_queue", "arguments": {"x": 1}}).json()["result"]["isError"]
        assert _rpc(url, "s3cret", "tools/call", {"name": "remove_queue_item", "arguments": {"queue_id": "7"}}).json()["result"]["isError"]
        assert not approvals._pending
        import requests
        assert requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                             headers={"Authorization": "s3cret"}, timeout=5).status_code == 401
        assert "error" in _rpc(url, "s3cret", "tools/call", {"name": "nope"}).json()
        assert _rpc(url, "s3cret", "agent_run_check").json()["error"]["code"] == -32601
        _rpc(url, "s3cret", "tools/call", {"name": "agent_run_check", "arguments": {}})
        assert not rt.wake.is_set()  # a check that can apply fixes is gated too
    finally:
        server.shutdown()
    assert ACTION_TOOLS == {"remove_queue_item", "import_files", "run_command"}


def test_bus_tools_mark_radarr_actions_destructive(tmp_path):
    from radarr.__main__ import bus_tools
    from radarr.bus import Runtime
    tools = {t.name: t for t in bus_tools(cfg(tmp_path), Runtime("radarr"))}
    assert not tools["remove_queue_item"].read_only and not tools["import_files"].read_only
    assert tools["get_queue"].read_only and tools["agent_status"].read_only


def test_alerts_go_to_bot_first_then_fall_back(tmp_path, monkeypatch):
    from radarr import notify
    from radarr.findings import Finding
    sent, pushed = [], []
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st, bot_url="http://bot:8766/alert", bot_token="t")
    n.outbox = type("O", (), {"send": lambda s, msg: sent.append(msg.title) or True, "__len__": lambda s: 1})()
    monkeypatch.setattr(notify, "push_alert", lambda *a: pushed.append(a[2:5]) or True)
    n.send([Finding("k1", "broken", "error")])
    assert len(pushed) == 1 and pushed[0][0] == "radarr" and sent == []
    monkeypatch.setattr(notify, "push_alert", lambda *a: False)  # bot down: webhook fallback
    n.send([Finding("k2", "also broken", "error")])
    assert len(sent) == 1


def test_deploy_renders_every_setting_it_is_given():
    """Every variable/secret passed to the 'Render agent.env' step must be written to agent.env.

    Guards against adding a setting to the step's env block but not to the loop, which silently
    drops it from the deployed config.
    """
    import pathlib
    import re
    wf = (pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    loop = re.search(r"for v in (.*?); do", run_block, re.S).group(1)
    written = set(re.findall(r"[A-Z_]+", loop))
    assert given - written == set(), f"passed to the step but never written to agent.env: {sorted(given - written)}"


def test_client_approval_mode_runs_audited_and_fails_closed():
    from radarr.bus import Approvals, BusTool, schema
    events = []
    tool = BusTool("remove_queue_item", "remove", schema(), lambda queue_id: events.append(("ran", queue_id)) or "removed",
                   read_only=False)

    class Recorder(FakeOutbox):
        def send(self, msg):
            events.append(("notice", msg.title))
            return self.ok

    ap = Approvals("radarr", [], mode="client")
    assert ap.handle(tool, {"queue_id": 1})["status"] == "refused" and events == []  # no audit channel: no action
    ap.outbox = Recorder([])
    out = ap.handle(tool, {"queue_id": 2})
    assert out == {"status": "done", "action": "remove_queue_item(queue_id=2)", "result": "removed"}
    assert [e[0] for e in events] == ["notice", "ran", "notice"]  # announced BEFORE it runs, result after
    assert ap.tools() == []  # no code tools in client mode
    events.clear()
    ap.outbox = Recorder([], ok=False)  # can't announce: refuse without running
    assert ap.handle(tool, {"queue_id": 3})["status"] == "refused" and ("ran", 3) not in events
    boom = BusTool("run_command", "x", schema(), lambda: 1 / 0, read_only=False)
    ap.outbox = Recorder([])
    with pytest.raises(ZeroDivisionError):
        ap.handle(boom, {})
    assert "failed" in events[-1][1]
    with pytest.raises(ValueError):
        Approvals("radarr", [], mode="yolo")


def test_health_fails_when_a_loop_is_overdue_or_an_endpoint_is_down(tmp_path, monkeypatch):
    from radarr import health

    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    assert health.check()[0] == ["nothing has checked in yet"]
    health.beat("main", 60)
    problems, fine = health.check()
    assert not problems and fine[0].startswith("main ran")
    health.beat("slow", -5)
    assert health.check()[0][0].startswith("slow: overdue by 5s")
    health.reset()
    health.beat("main", 60)
    health.endpoint("bus", "http://127.0.0.1:9/health")  # nothing listens on the discard port
    problems, _ = health.check(timeout=2)
    assert len(problems) == 1 and problems[0].startswith("bus: ")


def test_discord_posts_are_sent_under_the_agents_own_name(monkeypatch):
    from radarr import notice

    posted = []
    monkeypatch.setattr(notice, "_post_webhook", lambda url, payload: posted.append(payload) or True)
    url = "https://discord.com/api/webhooks/" + "1/fake-TOKEN"  # split so secret scanners don't flag it
    assert notice.Outbox([url]).send(notice.Message("hi"))
    notice.Outbox([url], username="Someone else").send(notice.Message("hi"))
    assert [p["username"] for p in posted] == ["radarr", "Someone else"]
    assert posted[0]["avatar_url"].endswith("/png/radarr.png")


def test_undelivered_digest_is_retried(tmp_path):
    from radarr import notify
    from radarr.findings import Finding
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st)
    sent, ok = [], [False]
    n.outbox = type("O", (), {"send": lambda s, msg: sent.append(msg.markdown()) or ok[0]})()
    stuck = Finding("queue:1", "stuck download", "warning")
    fixed = Finding("queue:2", "removed a stalled download", "info", resolved=True)
    n.send([stuck, fixed], "diagnosis text")  # the post fails
    assert st["notified"] == {}
    ok[0] = True
    n.send([stuck])  # the fix isn't found again, but it's still owed
    assert len(sent) == 2 and "removed a stalled download" in sent[1] and "diagnosis text" in sent[1]
    n.send([stuck])
    assert len(sent) == 2  # delivered: nothing is repeated


# --- P0 security hardening tests ---

def test_remove_queue_item_rejects_path_traversal_and_bool(tmp_path):
    from radarr.radarr import Radarr

    calls = []

    class FakeResp:
        status_code = 200
        content = b'{"status": "completed"}'

        def json(self):
            return {"status": "completed"}

    client = Radarr("http://radarr:7878", "k")

    def spy_request(method, url, **kw):
        calls.append((method, url, kw))
        return FakeResp()

    client.session.request = spy_request

    for bad_id in ("../movie/1?deleteFiles=true", "1", 0, -5, True, False, 1.5, None):
        with pytest.raises(ValueError):
            client.remove_queue_item(bad_id, remove_from_client=True, blocklist=False, skip_redownload=True)
        with pytest.raises(ValueError):
            client.import_list(bad_id)
        with pytest.raises(ValueError):
            client.update_import_list({"id": bad_id, "fields": []})
        with pytest.raises(ValueError):
            client.wait_command(bad_id)

    for bad_kw in (
        {"remove_from_client": "true", "blocklist": False, "skip_redownload": True},
        {"remove_from_client": True, "blocklist": "false", "skip_redownload": True},
        {"remove_from_client": True, "blocklist": 1, "skip_redownload": True},
        {"remove_from_client": True, "blocklist": False, "skip_redownload": 0},
    ):
        with pytest.raises(ValueError):
            client.remove_queue_item(7, **bad_kw)

    assert calls == []

    client.remove_queue_item(7, remove_from_client=True, blocklist=False, skip_redownload=True)
    client.import_list(3)
    client.update_import_list({"id": 3, "fields": []})
    client.wait_command(5)
    assert [c[0] for c in calls] == ["DELETE", "GET", "PUT", "GET"]
    assert calls[0][1] == "http://radarr:7878/api/v3/queue/7"

    calls.clear()
    for dry in (True, False):
        tools = {t.name: t for t in _build_tools(client, cfg(tmp_path, llm_actions=True, dry_run=dry))}
        for bad_id in ("../movie/1?deleteFiles=true", 0, -5, True):
            with pytest.raises(ValueError):
                tools["remove_queue_item"].fn(bad_id, False, True)
        with pytest.raises(ValueError):
            tools["remove_queue_item"].fn(7, "false", True)
        with pytest.raises(ValueError):
            tools["remove_queue_item"].fn(7, False, "true")
        with pytest.raises(ValueError):
            tools["get_recent_logs"].fn(level="warn", count=True)
        with pytest.raises(ValueError):
            tools["get_recent_logs"].fn(level="warn", count=0)
    assert calls == []

    tools = {t.name: t for t in _build_tools(client, cfg(tmp_path, llm_actions=True, dry_run=False))}
    out = tools["remove_queue_item"].fn(7, False, True)
    assert "Done:" in out and len(calls) == 1

    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function", "function": {
                "name": "remove_queue_item",
                "arguments": '{"queue_id": "../movie/1", "blocklist": false, "search_again": true}',
            }},
        ]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "aborted"}},
    ])
    assert run_agent(llm, list(tools.values()), "p") == "aborted"
    assert "invalid arguments" in llm.sent[1][-1]["content"]


def test_bus_rejects_negative_content_length_and_wrong_arg_types():
    import io
    from radarr.bus import Approvals, BusTool, MAX_BODY, make_handler, schema

    class _Buf(io.BytesIO):
        def close(self):
            pass

    class FakeSock:
        def __init__(self, raw: bytes):
            self._r = io.BytesIO(raw)
            self._w = _Buf()
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

        def makefile(self, mode, *a, **kw):
            return self._r if "r" in mode else self._w

        def sendall(self, data):
            self._w.write(data)

    def call_handler(handler_cls, raw_req: bytes):
        sock = FakeSock(raw_req)
        handler_cls(sock, ("127.0.0.1", 12345), None)
        raw_resp = sock._w.getvalue().decode("utf-8")
        head, _, body = raw_resp.partition("\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        return status, (json.loads(body) if body else None), sock.timeouts

    def post_req(body_bytes: bytes, *, auth: str = "Bearer s3cret", content_length: str | None = None):
        cl = str(len(body_bytes)) if content_length is None else content_length
        headers = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: localhost\r\n"
            f"Connection: close\r\n"
            f"Authorization: {auth}\r\n"
            f"Content-Length: {cl}\r\n\r\n"
        ).encode("utf-8")
        return headers + body_bytes

    ran = []
    sent = []
    approvals = Approvals("radarr", [])
    approvals.outbox = FakeOutbox(sent)

    remove_tool = BusTool(
        "remove_queue_item",
        "remove",
        schema({"queue_id": {"type": "integer"}, "blocklist": {"type": "boolean"}}, ["queue_id", "blocklist"]),
        lambda queue_id, blocklist: ran.append(("remove", queue_id, blocklist)) or "removed",
        read_only=False,
    )
    typed_tool = BusTool(
        "typed_read",
        "check all schema types",
        schema(
            {
                "i": {"type": "integer"},
                "b": {"type": "boolean"},
                "s": {"type": "string"},
                "a": {"type": "array", "items": {"type": "string"}},
                "o": {"type": "object"},
            },
            ["i", "b", "s", "a", "o"],
        ),
        lambda i, b, s, a, o: ran.append(("typed", i, b, s, a, o)) or "ok",
        read_only=True,
    )
    tools = {t.name: t for t in (remove_tool, typed_tool)}
    H = make_handler("s3cret", tools, "radarr", "1.0", approvals)

    status, _, timeouts = call_handler(H, post_req(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()))
    assert status == 200 and timeouts == [30]

    for bad_auth in ("s3cret", "Basic s3cret", "Token s3cret"):
        status, _, _ = call_handler(H, post_req(b"{}", auth=bad_auth))
        assert status == 401

    for bad_cl in ("-1", "abc"):
        status, body, _ = call_handler(H, post_req(b"{}", content_length=bad_cl))
        assert status == 400 and "error" in body
    status, _, _ = call_handler(H, post_req(b"", content_length=str(MAX_BODY + 1)))
    assert status == 413

    status, body, _ = call_handler(H, post_req(b"[]"))
    assert status == 400 and "error" in body

    status, body, _ = call_handler(
        H, post_req(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "remove_queue_item", "arguments": []}}).encode())
    )
    assert status == 200 and "error" in body
    assert not approvals._pending and not sent and not ran

    for bad_args in (
        {"queue_id": "7", "blocklist": False},
        {"queue_id": True, "blocklist": False},
        {"queue_id": 7, "blocklist": "false"},
        {"queue_id": 7},
    ):
        status, body, _ = call_handler(
            H, post_req(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "remove_queue_item", "arguments": bad_args}}).encode())
        )
        assert status == 200 and body["result"]["isError"] is True
        assert not approvals._pending and not sent and not ran

    for bad_args in ({"queue_id": "7", "blocklist": False}, {"queue_id": True, "blocklist": False}):
        with pytest.raises(ValueError):
            approvals.handle(remove_tool, bad_args)
        with pytest.raises(ValueError):
            approvals.request(remove_tool, bad_args)
    assert not approvals._pending and not sent and not ran

    valid_args = {"i": 1, "b": True, "s": "dl1", "a": ["x"], "o": {"k": 1}}
    for field, bad_val in [("i", "1"), ("i", True), ("b", 1), ("s", 123), ("a", "x"), ("a", [1]), ("o", [])]:
        bad = dict(valid_args, **{field: bad_val})
        status, body, _ = call_handler(
            H, post_req(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "typed_read", "arguments": bad}}).encode())
        )
        assert status == 200 and body["result"]["isError"] is True
    assert ran == []

    status, body, _ = call_handler(
        H, post_req(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "typed_read", "arguments": valid_args}}).encode())
    )
    assert status == 200 and body["result"]["isError"] is False and len(ran) == 1

    lock_free_during_notify = []

    class LockCheckOutbox(FakeOutbox):
        def send(self, msg):
            acquired = approvals._lock.acquire(blocking=False)
            lock_free_during_notify.append(acquired)
            if acquired:
                approvals._lock.release()
            return super().send(msg)

    approvals.outbox = LockCheckOutbox(sent)
    req = approvals.request(remove_tool, {"queue_id": 7, "blocklist": True})
    code = sent[-1][0].split()[-1]
    wrong = "000000" if code != "000000" else "111111"
    approvals.confirm(req["action_id"], wrong)
    approvals.confirm(req["action_id"], wrong)
    res = approvals.confirm(req["action_id"], wrong)
    assert "cancelled" in res["reason"] and lock_free_during_notify[-1] is True

    approvals.outbox = FakeOutbox(sent)
    sent.clear()
    for n in range(1, 51):
        r = approvals.request(remove_tool, {"queue_id": n, "blocklist": False})
        assert r["status"] == "approval_required"
    assert len(approvals._pending) == 50 and len(sent) == 50
    overflow = approvals.request(remove_tool, {"queue_id": 51, "blocklist": False})
    assert overflow["status"] == "refused" and len(approvals._pending) == 50 and len(sent) == 50
    first_id = next(iter(approvals._pending))
    approvals._pending[first_id].expires = 0
    repl = approvals.request(remove_tool, {"queue_id": 52, "blocklist": False})
    assert repl["status"] == "approval_required" and len(approvals._pending) == 50


# --- P1 hardening: escalation marking, deadline, error wrapper, notify fallback, prompt ---

def test_escalate_marks_only_when_diagnosis_returned(tmp_path, monkeypatch):
    from radarr import escalate as esc
    from radarr.findings import Finding
    c = cfg(tmp_path, opencode_api_key="k")
    st = State(c.state_path)
    pending = [Finding("k", "x", escalate=True)]
    fp = esc._fingerprint(pending)
    monkeypatch.setattr(esc, "OpenCodeGo", lambda c: None)
    monkeypatch.setattr(esc, "run_agent", lambda *a: None)
    assert esc.escalate(object(), st, c, pending) is None
    assert not st.within("escalated", fp, 24)
    monkeypatch.setattr(esc, "run_agent", lambda *a: "diagnosis")
    assert esc.escalate(object(), st, c, pending) == "diagnosis"
    assert st.within("escalated", fp, 24)


def test_run_agent_stops_at_deadline(monkeypatch):
    from radarr import escalate as esc
    monkeypatch.setattr(esc, "DEADLINE_SECONDS", -1)
    llm = ScriptedLLM([{"finish_reason": "stop", "message": {"role": "assistant", "content": "late"}}])
    assert esc.run_agent(llm, [], "p") is None
    assert llm.sent == []


def test_tool_call_wrapper_survives_network_errors(tmp_path):
    import requests

    class Down:
        def health(self):
            raise requests.ConnectionError("boom")

    tools = {t.name: t for t in _build_tools(Down(), cfg(tmp_path))}
    assert tools["get_health"].fn().startswith("Error:")


def test_failed_bot_with_no_fallback_targets_is_not_delivered(tmp_path, monkeypatch):
    from radarr import notify
    from radarr.findings import Finding
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st, bot_url="http://bot:8766/alert", bot_token="t")
    monkeypatch.setattr(notify, "push_alert", lambda *a: False)
    n.send([Finding("k", "broken", "error")], diagnosis="why")
    assert n.unsent_diagnosis == "why"
    assert not st.within("notified", "k", 12)


def test_system_prompt_marks_tool_output_untrusted():
    from radarr import escalate as esc
    assert "untrusted" in esc.SYSTEM_PROMPT


def test_history_page_and_library_requests():
    from radarr.radarr import Radarr

    class Resp:
        status_code, content = 200, b"[]"

        def json(self):
            return []

    client, asked = Radarr("http://radarr:7878", "k"), []
    client.session.request = lambda method, url, **kw: asked.append((method, url, kw.get("params"))) or Resp()
    client.history_page(3, 50)
    client.library()
    client.media_file(55)
    assert asked[2][:2] == ("GET", "http://radarr:7878/api/v3/moviefile/55")
    assert asked[0] == ("GET", "http://radarr:7878/api/v3/history",
                        {"page": 3, "pageSize": 50, "sortKey": "id", "sortDirection": "descending",
                         "includeMovie": "true"})
    assert asked[1][:2] == ("GET", "http://radarr:7878/api/v3/movie")


def test_quality_ranks_are_the_apps_order(monkeypatch):
    from radarr.radarr import Radarr

    client = Radarr("http://radarr:1", "k")
    found = [{"quality": {"name": "CAM"}, "weight": 3}, {"quality": {"name": "HDTV-1080p"}, "weight": 17}]
    monkeypatch.setattr(client, "_req", lambda method, path, **kw: {("GET", "/qualitydefinition"): found}[method, path])
    assert client.quality_ranks() == {"CAM": 3, "HDTV-1080p": 17}


HOOK = "https://discord.com/api/webhooks/" + "1/t"  # split so secret scanners don't flag it
ANNOUNCE_SETTINGS = ("ANNOUNCE_WEBHOOK_URL", "ANNOUNCE_SECONDS", "ANNOUNCE_MAX_AGE_HOURS", "ANNOUNCE_NAME")


def test_config_announce_defaults(monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://radarr:7878")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    for name in ANNOUNCE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    cfg = Config.from_env()
    assert (cfg.announce_webhook_url, cfg.announce_seconds, cfg.announce_max_age_hours, cfg.announce_name) == ("", 60, 24, "")
    monkeypatch.setenv("ANNOUNCE_SECONDS", "10")
    monkeypatch.setenv("ANNOUNCE_NAME", " Shows ")
    cfg = Config.from_env()
    assert cfg.announce_seconds == 30 and cfg.announce_name == "Shows"


def test_make_announcer(tmp_path, monkeypatch):
    from radarr.__main__ import make_announcer
    cfg = Config(radarr_url="http://radarr:7878", radarr_api_key="k", state_path=str(tmp_path / "state.json"),
                 announce_webhook_url=HOOK)
    a = make_announcer(cfg, client=object())
    assert (a.flavour, a.name, a.public_url, a.max_age) == ("radarr", "Release Bot", "", 24 * 3600)
    from radarr.notice import AVATAR as _icon
    assert a.avatar == _icon and a.icon == _icon  # posts show the app's icon, not Tux
    assert a.path == str(tmp_path / "announce.json") and a.webhook.url == HOOK
    cfg.radarr_public_url, cfg.announce_name = "https://media.example.invalid/", "Shows"
    a = make_announcer(cfg, client=object())
    assert (a.name, a.public_url) == ("Shows", "https://media.example.invalid")


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_render_announce(path):
    import pathlib
    import re
    wf = (pathlib.Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    assert set(ANNOUNCE_SETTINGS) <= given and given <= written
    if "sync-public" in wf:  # the private workflow: the publish scan must refuse the webhook's value
        sync = wf.split("sync-public:", 1)[1]
        assert "ANNOUNCE_WEBHOOK_URL" in re.search(r"CANARY_VARS: (.*)", sync).group(1).split()
        assert "ANNOUNCE_WEBHOOK_URL: ${{ secrets.ANNOUNCE_WEBHOOK_URL }}" in sync


# --- multi-instance config, notifier, escalate ---

def test_config_parses_multi_instance_env(tmp_path, monkeypatch):
    from radarr.config import RadarrInstance

    monkeypatch.delenv("RADARR_URL", raising=False)
    monkeypatch.delenv("RADARR_API_KEY", raising=False)
    monkeypatch.delenv("RADARR_PUBLIC_URL", raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv(
        "RADARR_INSTANCES",
        "Radarr | http://radarr:7878/ | key-main | https://radarr.example.invalid/\n"
        "Radarr 4K | http://radarr4k:7878 | key-4k | | 4K ; "
        "Anime | https://anime.example.invalid:7878/ | key-anime",
    )

    c = Config.from_env()
    assert len(c.instances) == 3
    assert isinstance(c.instances[0], RadarrInstance)

    i0, i1, i2 = c.instances
    assert (i0.name, i0.slug, i0.url, i0.public_url, i0.announce_tag) == (
        "Radarr", "radarr", "http://radarr:7878", "https://radarr.example.invalid", ""
    )
    assert i0.link_base == "https://radarr.example.invalid"

    assert (i1.name, i1.slug, i1.url, i1.public_url, i1.announce_tag) == (
        "Radarr 4K", "radarr-4k", "http://radarr4k:7878", "", "4K"
    )
    assert i1.link_base == "http://radarr4k:7878"

    assert (i2.name, i2.slug, i2.url, i2.public_url, i2.announce_tag) == (
        "Anime", "anime", "https://anime.example.invalid:7878", "", ""
    )

    assert "key-main" not in repr(i0)
    assert "key-4k" not in repr(i1)
    assert (c.radarr_url, c.radarr_api_key, c.radarr_public_url) == (
        "http://radarr:7878", "key-main", "https://radarr.example.invalid"
    )

    assert c.instance_state_path(i0.slug, 0) == str(tmp_path / "state.json")
    assert c.instance_state_path(i1.slug, 1) == str(tmp_path / "state-radarr-4k.json")
    assert c.instance_announce_path(i0.slug, 0) == str(tmp_path / "announce.json")
    assert c.instance_announce_path(i1.slug, 1) == str(tmp_path / "announce-radarr-4k.json")


def test_config_instances_placeholder_falls_back_to_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("RADARR_URL", "http://legacy:7878/")
    monkeypatch.setenv("RADARR_API_KEY", "legacy-key")
    monkeypatch.setenv("RADARR_PUBLIC_URL", "https://legacy.example.invalid/")

    for placeholder in ("REPLACE_ME", "UNSET", "  ; \n "):
        monkeypatch.setenv("RADARR_INSTANCES", placeholder)
        c = Config.from_env()
        assert len(c.instances) == 1
        inst = c.instances[0]
        assert (inst.name, inst.slug, inst.url, inst.api_key, inst.public_url) == (
            "Radarr", "radarr", "http://legacy:7878", "legacy-key", "https://legacy.example.invalid"
        )

    monkeypatch.delenv("RADARR_URL", raising=False)
    monkeypatch.delenv("RADARR_API_KEY", raising=False)
    monkeypatch.setenv("RADARR_INSTANCES", "REPLACE_ME")
    with pytest.raises(SystemExit) as exc:
        Config.from_env()
    assert "RADARR_INSTANCES" in str(exc.value)


def test_config_instances_validation_never_leaks_api_key():
    from radarr.config import parse_instances

    secret = "super-secret-key-99999"
    bad_configs = [
        f"Radarr | http://radarr:7878",
        f"Radarr | http://radarr:7878 | {secret} | https://pub.example.invalid | 4K | extra",
        f" | http://radarr:7878 | {secret}",
        f"Radarr | ftp://radarr:7878 | {secret}",
        f"Radarr | http://radarr:7878 | ",
        f"Radarr | http://radarr:7878 | {secret} | not-a-url",
        f"!!! | http://radarr:7878 | {secret}",
        f"Radarr 4K | http://a:7878 | {secret}\nRadarr-4K | http://b:7878 | {secret}-2",
    ]
    for raw in bad_configs:
        with pytest.raises(SystemExit) as exc:
            parse_instances(raw)
        msg = str(exc.value)
        assert secret not in msg
        assert raw not in msg


def test_notifier_uses_custom_author_and_agent_id(tmp_path, monkeypatch):
    from radarr import notify
    from radarr.findings import Finding

    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier(
        [],
        12,
        st,
        bot_url="http://bot:8766/alert",
        bot_token="tok",
        author="Radarr 4K agent",
        agent_id="radarr-4k",
    )
    pushed = []
    monkeypatch.setattr(notify, "push_alert", lambda url, tok, agent, title, body, fresh, diag: pushed.append((agent, title, body, diag)) or True)
    digested = []
    real_digest = notify.digest
    def spy_digest(author, *args, **kwargs):
        digested.append(author)
        return real_digest(author, *args, **kwargs)
    monkeypatch.setattr(notify, "digest", spy_digest)

    n.send([Finding("k", "broken", "error")], diagnosis="diag")
    assert digested == ["Radarr 4K agent"]
    assert len(pushed) == 1 and pushed[0][0] == "radarr-4k"


def test_escalate_includes_instance_name_in_prompt(tmp_path, monkeypatch):
    from radarr import escalate as esc
    from radarr.findings import Finding

    c = cfg(tmp_path, opencode_api_key="k")
    pending = [Finding("k", "x", escalate=True)]
    seen = []
    monkeypatch.setattr(esc, "OpenCodeGo", lambda cfg_: None)
    monkeypatch.setattr(esc, "run_agent", lambda client, tools, problems: seen.append(problems) or "ok")

    st1 = State(str(tmp_path / "s1.json"))
    assert esc.escalate(object(), st1, c, pending, instance_name="Radarr 4K") == "ok"
    assert seen[-1].startswith("Instance: Radarr 4K\n")

    st2 = State(str(tmp_path / "s2.json"))
    assert esc.escalate(object(), st2, c, pending, instance_name="   ") == "ok"
    assert not seen[-1].startswith("Instance:")

    st3 = State(str(tmp_path / "s3.json"))
    assert esc.escalate(object(), st3, c, pending) == "ok"
    assert not seen[-1].startswith("Instance:")


# --- multi-instance runtime, #announce tagging, and MCP routing ---

def test_tagged_webhook_prefixes_post_and_edit_without_mutating_or_doubling():
    from radarr.__main__ import _TaggedWebhook

    calls = []

    class FakeWebhook:
        url = HOOK
        problem = ""

        def post(self, payload):
            calls.append(("post", None, payload))
            return "msg-42"

        def edit(self, message_id, payload):
            calls.append(("edit", message_id, payload))

        def delete(self, message_id):
            calls.append(("delete", message_id, None))

    wh = _TaggedWebhook(FakeWebhook(), "  4K  ")
    assert wh.url == HOOK and wh.problem == "" and wh.tag == "4K"

    payload = {
        "username": "Release Bot",
        "embeds": [
            {"author": {"name": "Grabbed", "icon_url": "https://example.invalid/icon.png"}, "title": "Movie"},
            {"author": {"name": ""}, "title": "Blank author"},
            {"title": "No author"},
        ],
    }
    orig_snapshot = copy.deepcopy(payload)

    msg_id = wh.post(payload)
    assert msg_id == "msg-42"
    assert payload == orig_snapshot  # caller's payload must never be mutated
    posted = calls[0][2]
    assert posted["embeds"][0]["author"] == {"name": "[4K] Grabbed", "icon_url": "https://example.invalid/icon.png"}
    assert posted["embeds"][1]["author"] == {"name": ""}
    assert "author" not in posted["embeds"][2]

    already_tagged = {"embeds": [{"author": {"name": "[4K] New movie available"}}]}
    wh.edit("msg-42", already_tagged)
    assert calls[1][0] == "edit" and calls[1][1] == "msg-42"
    assert calls[1][2]["embeds"][0]["author"]["name"] == "[4K] New movie available"

    fresh_edit = {"embeds": [{"author": {"name": "Download failed"}}]}
    wh.edit("msg-42", fresh_edit)
    assert calls[2][2]["embeds"][0]["author"]["name"] == "[4K] Download failed"
    assert fresh_edit["embeds"][0]["author"]["name"] == "Download failed"

    wh.delete("msg-42")
    assert calls[3] == ("delete", "msg-42", None)

    titled = {"embeds": [{"title": "Imported: Movie: Part Two (2026)"}, {"title": "Imported: " + "T" * 246}]}
    wh.post(titled)
    once = calls[4][2]
    assert once["embeds"][0]["title"] == "Imported: [4K] Movie: Part Two (2026)"  # where a notification shows it
    assert len(once["embeds"][1]["title"]) == 256  # Discord rejects a longer one
    wh.edit("msg-42", once)
    assert calls[5][2]["embeds"][0]["title"] == once["embeds"][0]["title"]


def test_multi_announcer_isolates_instance_failures():
    from radarr import announce
    from radarr.__main__ import _MultiAnnouncer

    events = []

    class FailingAnnouncer:
        name = "Release Bot"

        def __init__(self):
            self.beat = None

        def poll(self, now=None):
            raise RuntimeError("boom poll")

        def check_library(self, now=None):
            raise ValueError("boom library")

    class HealthyAnnouncer:
        name = "Release Bot"

        def __init__(self):
            self.beat = None

        def poll(self, now=None):
            events.append(("poll", now))
            return 3

        def check_library(self, now=None):
            events.append(("library", now))
            return 2

    a1, a2 = FailingAnnouncer(), HealthyAnnouncer()
    multi = _MultiAnnouncer([a1, a2])
    cb = lambda: events.append(("beat", None))
    multi.beat = cb
    assert multi.beat is cb and a1.beat is cb and a2.beat is cb
    assert multi.name == "Release Bot"
    assert _MultiAnnouncer([]).name == announce.BOT_NAME

    assert multi.poll(100.0) == 3
    assert multi.check_library(200.0) == 2
    assert events == [("poll", 100.0), ("library", 200.0)]


def test_make_announcer_for_secondary_tagged_instance(tmp_path, monkeypatch):
    from radarr.__main__ import _TaggedWebhook, make_announcer
    from radarr.config import RadarrInstance

    alerts = []

    class RecordingOutbox:
        def __init__(self, urls):
            self.urls = urls

        def send(self, msg):
            alerts.append((self.urls, msg))
            return True

    monkeypatch.setattr("radarr.__main__.Outbox", RecordingOutbox)

    c = Config(
        instances=[
            RadarrInstance("Main Movies", "main-movies", "http://radarr-main:7878", "k1", "https://movies.example.invalid/"),
            RadarrInstance("Radarr 4K", "radarr-4k", "http://radarr-4k:7879", "k2", "", "4K"),
        ],
        state_path=str(tmp_path / "state.json"),
        notify_urls=["ntfy://ntfy.local/alerts"],
        announce_webhook_url=HOOK,
    )

    a0 = make_announcer(c, client=object(), instance=c.instances[0], index=0)
    assert a0.flavour == "radarr"
    assert a0.path == str(tmp_path / "announce.json")
    assert a0.public_url == "https://movies.example.invalid"
    assert not isinstance(a0.webhook, _TaggedWebhook)
    assert a0.webhook.url == HOOK
    a0.alert("warning", "disk full")
    assert alerts[-1][1].author == "Radarr (Main Movies) #announce"

    a1 = make_announcer(c, client=object(), instance=c.instances[1], index=1)
    assert a1.flavour == "radarr"
    assert a1.path == str(tmp_path / "announce-radarr-4k.json")
    assert a1.public_url == ""
    assert isinstance(a1.webhook, _TaggedWebhook)
    assert a1.webhook.tag == "4K" and a1.webhook.url == HOOK
    a1.alert("error", "webhook gone")
    assert alerts[-1][1].author == "Radarr (Radarr 4K) #announce"

    # Primary explicitly named "Radarr" keeps the unsuffixed author label
    c_default_name = Config(
        instances=[RadarrInstance("Radarr", "radarr", "http://radarr:7878", "k1")],
        state_path=str(tmp_path / "state2.json"),
        announce_webhook_url=HOOK,
    )
    a_primary = make_announcer(c_default_name, client=object(), instance=c_default_name.instances[0], index=0)
    a_primary.alert("info", "ok")
    assert alerts[-1][1].author == "Radarr #announce"


def test_bus_tools_multi_instance_routing_and_single_instance_compat(tmp_path):
    import io
    from radarr.__main__ import ACTION_TOOLS, bus_tools
    from radarr.bus import Approvals, Runtime, make_handler
    from radarr.config import RadarrInstance

    # Single-instance compatibility: no "instance" property added
    single_cfg = cfg(tmp_path)
    single_tools = {t.name: t for t in bus_tools(single_cfg, Runtime("radarr"))}
    assert "instance" not in single_tools["get_queue"].input_schema["properties"]
    assert "instance" not in single_tools["remove_queue_item"].input_schema["properties"]

    # Multi-instance routing
    r_main = FakeRadarr(queue=[q(1, "dl-main")])
    r_4k = FakeRadarr(queue=[q(2, "dl-4k")])
    r_main.health = lambda: [{"source": "MainHealth", "type": "warning", "message": "main warn"}]
    r_4k.health = lambda: [{"source": "FourKHealth", "type": "error", "message": "4k err"}]

    multi_cfg = Config(
        instances=[
            RadarrInstance("Main Movies", "main-movies", "http://radarr-main:7878", "k1"),
            RadarrInstance("Radarr 4K", "radarr-4k", "http://radarr-4k:7879", "k2"),
        ],
        state_path=str(tmp_path / "state.json"),
        dry_run=False,
    )
    tools = {
        t.name: t
        for t in bus_tools(multi_cfg, Runtime("radarr"), clients={"main-movies": r_main, "radarr-4k": r_4k})
    }

    assert "instance" not in tools["agent_status"].input_schema["properties"]
    assert "instance" not in tools["agent_last_diagnosis"].input_schema["properties"]
    assert "instance" not in tools["agent_run_check"].input_schema["properties"]

    expected_domain = {
        "get_health", "get_queue", "get_manual_import_candidates", "get_recent_logs",
        "get_import_lists", "get_paths_and_storage", "remove_queue_item", "import_files", "run_command",
    }
    for name in expected_domain:
        sch = tools[name].input_schema
        assert sch["properties"]["instance"] == {
            "type": "string",
            "enum": ["main-movies", "radarr-4k"],
            "description": "Radarr instance to query (default: main-movies).",
        }
        assert "instance" not in sch["required"]
        assert tools[name].read_only is (name not in ACTION_TOOLS)

    # Default routes to first instance; explicit instance routes to target
    default_q = json.loads(tools["get_queue"].fn())
    assert [r["downloadId"] for r in default_q] == ["dl-main"]

    none_q = json.loads(tools["get_queue"].fn(instance=None))
    assert [r["downloadId"] for r in none_q] == ["dl-main"]

    fourk_q = json.loads(tools["get_queue"].fn(instance="radarr-4k"))
    assert [r["downloadId"] for r in fourk_q] == ["dl-4k"]

    res_act = tools["remove_queue_item"].fn(queue_id=9, blocklist=True, search_again=False, instance="radarr-4k")
    assert res_act.startswith("Done:")
    assert r_main.calls == []
    assert r_4k.calls == [("remove", 9, {"remove_from_client": True, "blocklist": True, "skip_redownload": True})]

    err = tools["get_queue"].fn(instance="unknown-slug")
    assert err == "Error: unknown instance 'unknown-slug' (valid: main-movies, radarr-4k)"

    # Verify via MCP JSON-RPC handler (without loopback socket)
    class _Buf(io.BytesIO):
        def close(self):
            pass

    class FakeSock:
        def __init__(self, raw: bytes):
            self._r = io.BytesIO(raw)
            self._w = _Buf()

        def settimeout(self, t):
            pass

        def makefile(self, mode, *a, **kw):
            return self._r if "r" in mode else self._w

        def sendall(self, data):
            self._w.write(data)

    handler = make_handler("tok", tools, "radarr", "1.0", Approvals("radarr", []))
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_health", "arguments": {"instance": "radarr-4k"}},
    }).encode("utf-8")
    req = (
        f"POST /mcp HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        f"Authorization: Bearer tok\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode("utf-8") + body
    sock = FakeSock(req)
    handler(sock, ("127.0.0.1", 12345), None)
    resp_json = json.loads(sock._w.getvalue().decode("utf-8").partition("\r\n\r\n")[2])
    assert resp_json["result"]["isError"] is False
    assert "FourKHealth" in resp_json["result"]["content"][0]["text"]


def test_multi_instance_cycle_and_runtime_snapshot(tmp_path, monkeypatch):
    import requests
    from radarr import __main__ as main_mod
    from radarr.bus import Runtime
    from radarr.config import RadarrInstance
    from radarr.findings import Finding

    secret_1 = "SECRET_API_KEY_ONE_999"
    secret_2 = "SECRET_API_KEY_TWO_888"

    c = Config(
        instances=[
            RadarrInstance("Main Movies", "main-movies", "http://radarr-main:7878", secret_1),
            RadarrInstance("Radarr 4K", "radarr-4k", "http://radarr-4k:7879", secret_2),
        ],
        state_path=str(tmp_path / "state.json"),
        dry_run=False,
    )

    class DownClient(FakeRadarr):
        def status(self):
            raise requests.ConnectionError("refused")

    class HealthyClient(FakeRadarr):
        def __init__(self):
            super().__init__(lists=[{"id": 9, "name": "TMDB Popular", "implementation": "TMDbPopularImport", "fields": []}])
            self.deleted = []

        def status(self):
            return {"version": "5.0"}

        def health(self):
            return [{"source": "IndexerStatusCheck", "type": "error", "message": "4k indexer down"}]

        def import_list_movies(self):
            return [{"tmdbId": 100, "lists": [9]}]

        def library(self):
            return [{
                "id": 42,
                "title": "Seoul Station",
                "year": 2026,
                "tmdbId": 100,
                "added": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
                "originalLanguage": {"name": "Korean"},
            }]

        def delete_movie(self, movie_id, *, delete_files, add_exclusion):
            self.deleted.append((movie_id, delete_files, add_exclusion))

    clients = {
        "http://radarr-main:7878": DownClient(),
        "http://radarr-4k:7879": HealthyClient(),
    }
    runners = main_mod.build_runners(c, client_factory=lambda url, key: clients[url])
    assert len(runners) == 2
    assert runners[0].state.path == str(tmp_path / "state.json")
    assert runners[1].state.path == str(tmp_path / "state-radarr-4k.json")
    assert runners[0].notifier.author == "Radarr agent (Main Movies)" and runners[0].notifier.agent_id == "radarr"
    assert runners[1].notifier.author == "Radarr agent (Radarr 4K)" and runners[1].notifier.agent_id == "radarr-radarr-4k"

    # Primary explicitly named "Radarr" in multi-instance keeps unsuffixed "Radarr agent"
    named_primary_runners = main_mod.build_runners(
        Config(
            instances=[
                RadarrInstance("Radarr", "radarr", "http://radarr-main:7878", secret_1),
                RadarrInstance("Radarr 4K", "radarr-4k", "http://radarr-4k:7879", secret_2),
            ],
            state_path=str(tmp_path / "named.json"),
        ),
        client_factory=lambda url, key: HealthyClient(),
    )
    assert named_primary_runners[0].notifier.author == "Radarr agent"
    assert named_primary_runners[0].notifier.agent_id == "radarr"
    assert named_primary_runners[1].notifier.author == "Radarr agent (Radarr 4K)"
    assert named_primary_runners[1].notifier.agent_id == "radarr-radarr-4k"

    # Single-instance runner keeps default author & agent_id
    single_runners = main_mod.build_runners(
        Config(instances=[RadarrInstance("Radarr 4K", "radarr-4k", "http://radarr-4k:7879", secret_2)],
               state_path=str(tmp_path / "s1.json")),
        client_factory=lambda url, key: HealthyClient(),
    )
    assert single_runners[0].notifier.author == "Radarr agent" and single_runners[0].notifier.agent_id == "radarr"

    # Pre-seed languages "since" on runner 1 so check_list_languages exercises delete + report forwarding
    runners[1].state["languages"]["since"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    escalations = []
    monkeypatch.setattr(
        main_mod,
        "escalate",
        lambda radarr, state, cfg, findings, instance_name="": escalations.append((instance_name, [f.key for f in findings])) or (
            "Check 4k indexer" if findings else None
        ),
    )

    reports = []
    rt = Runtime("radarr", revision="abcdef1234567890")
    all_findings = main_mod.run_all_cycles(c, runners, rt, report=reports.append)
    # Main Movies returned [] (down, logged/notified/recorded), Radarr 4K returned 1 finding + language report
    assert len(all_findings) == 1 and all_findings[0].key.startswith("health:IndexerStatusCheck")
    assert escalations == [("Radarr 4K", [all_findings[0].key])]
    assert clients["http://radarr-4k:7879"].deleted == [(42, True, True)]
    assert len(reports) == 1 and "Seoul Station (2026)" in reports[0].title

    snap = rt.snapshot()
    assert snap["agent"] == "radarr" and snap["revision"] == "abcdef123456"
    assert snap["lastCycleSecondsAgo"] is not None
    assert [f["instance"] for f in snap["openFindings"]] == ["main-movies", "radarr-4k"]
    assert snap["openFindings"][0]["summary"] == "Main Movies is unreachable at http://radarr-main:7878: refused"
    assert secret_1 not in json.dumps(snap) and secret_2 not in json.dumps(snap)
    assert set(snap["instances"]) == {"main-movies", "radarr-4k"}
    assert snap["instances"]["main-movies"]["openFindings"][0]["key"] == "radarr:down"
    assert snap["instances"]["radarr-4k"]["openFindings"][0]["key"] == all_findings[0].key

    diag = rt.diagnosis()
    assert diag["diagnosis"] == "Check 4k indexer" and diag["secondsAgo"] is not None
    assert diag["instances"]["main-movies"] == {"diagnosis": None, "secondsAgo": None}
    assert diag["instances"]["radarr-4k"]["diagnosis"] == "Check 4k indexer"
    assert diag["instances"]["radarr-4k"]["secondsAgo"] is not None

    # A subsequent record with diagnosis=None preserves prior diagnosis for that instance
    rt.record([], None, instance="radarr-4k")
    diag_after = rt.diagnosis()
    assert diag_after["instances"]["radarr-4k"]["diagnosis"] == "Check 4k indexer"

    # Unhandled crash in one runner must not prevent subsequent runners from executing
    class CrashingClient(HealthyClient):
        def status(self):
            raise RuntimeError("unexpected crash")

    runners[0].radarr = CrashingClient()
    escalations.clear()
    res_after_crash = main_mod.run_all_cycles(c, runners, rt, report=reports.append)
    assert len(res_after_crash) == 1 and escalations == [("Radarr 4K", [all_findings[0].key])]

    # Single-instance Runtime.record and 4-arg escalate backwards compatibility
    rt_single = Runtime("radarr")
    rt_single.record([Finding("k", "broken")], "fix it")
    assert "instances" not in rt_single.snapshot()
    assert "instances" not in rt_single.diagnosis()
    assert "instance" not in rt_single.snapshot()["openFindings"][0]

    from radarr.notify import Notifier
    monkeypatch.setattr(main_mod, "escalate", lambda r, st, c_, fs: "4-arg ok" if fs else None)
    single_c = cfg(tmp_path)
    single_st = State(single_c.state_path)
    single_rt = Runtime("radarr")
    single_findings = main_mod.run_cycle(
        single_c,
        HealthyClient(),
        single_st,
        Notifier([], 12, single_st, dry_run=True),
        single_rt,
        report=lambda msg: None,
    )
    assert len(single_findings) == 1
    assert "instances" not in single_rt.snapshot()
    assert single_rt.diagnosis()["diagnosis"] == "4-arg ok"


def test_main_once_runs_all_instances_without_logging_secrets(tmp_path, monkeypatch, caplog):
    import logging
    import sys
    from radarr import __main__ as main_mod

    secret_1 = "SECRET_MAIN_API_KEY_111"
    secret_2 = "SECRET_4K_API_KEY_222"
    seen_urls = []

    class StubRadarr(FakeRadarr):
        def __init__(self, url, api_key):
            super().__init__()
            seen_urls.append((url, api_key))

        def status(self):
            return {"version": "5.0"}

        def health(self):
            return []

        def import_list_movies(self):
            return []

        def library(self):
            return []

    monkeypatch.setenv(
        "RADARR_INSTANCES",
        f"Main Movies | http://radarr-main:7878 | {secret_1}; Radarr 4K | http://radarr-4k:7879 | {secret_2} | | 4K",
    )
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("LIST_LANGUAGES", "English,Japanese")
    monkeypatch.delenv("ANNOUNCE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AGENT_BUS_TOKEN", raising=False)
    monkeypatch.setattr(main_mod, "Radarr", StubRadarr)
    monkeypatch.setattr(sys, "argv", ["radarr", "--once"])

    with caplog.at_level(logging.INFO):
        main_mod.main()

    assert [u for u, _ in seen_urls] == ["http://radarr-main:7878", "http://radarr-4k:7879"]
    assert "Starting: 2 instance(s)" in caplog.text
    assert "main-movies=http://radarr-main:7878" in caplog.text
    assert "radarr-4k=http://radarr-4k:7879" in caplog.text
    assert "list_languages=English,Japanese" in caplog.text
    assert secret_1 not in caplog.text
    assert secret_2 not in caplog.text


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_render_radarr_instances(path):
    import pathlib
    import re

    wf_path = pathlib.Path(__file__).resolve().parent.parent / path
    if not wf_path.exists():
        pytest.skip(f"{path} is not present (e.g. in public mirror)")
    wf = wf_path.read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    assert "RADARR_INSTANCES" in given
    assert "RADARR_INSTANCES" in written
    assert given <= written
    assert "RADARR_INSTANCES=$(printf '%s' \"$RADARR_INSTANCES\" | tr '\\r\\n' ';;')" in run_block
    assert "REPLACE_ME" in run_block and "UNSET" in run_block
    if "sync-public" in wf:
        sync = wf.split("sync-public:", 1)[1]
        assert "RADARR_INSTANCES: ${{ secrets.RADARR_INSTANCES }}" in sync
        assert "RADARR_INSTANCES" in re.search(r"CANARY_VARS: (.*)", sync).group(1).split()
        assert "RADARR_INSTANCES" in re.search(r"CANARY_SPLIT_VARS: (.*)", sync).group(1).split()


def test_public_scan_splits_pipe_and_semicolon_canaries(monkeypatch):
    import importlib.util
    import pathlib

    scan_path = pathlib.Path(__file__).resolve().parent.parent / ".public" / "scan.py"
    if not scan_path.exists():
        pytest.skip(".public/scan.py is not present (e.g. in public mirror)")
    spec = importlib.util.spec_from_file_location("public_scan", scan_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("CANARY_VARS", "RADARR_INSTANCES")
    monkeypatch.setenv("CANARY_SPLIT_VARS", "RADARR_INSTANCES")
    monkeypatch.setenv(
        "RADARR_INSTANCES",
        "Radarr | http://radarr.internal:7878 | secretkey1234567890;4K | http://radarr4k.internal:7879 | otherkey1234567890 | 4K",
    )
    vals = {val for name, val in mod.canaries() if name == "RADARR_INSTANCES"}
    assert "http://radarr.internal:7878" in vals
    assert "http://radarr4k.internal:7879" in vals
    assert "secretkey1234567890" in vals
    assert "otherkey1234567890" in vals
    assert "Radarr" not in vals
    assert "4K" not in vals
