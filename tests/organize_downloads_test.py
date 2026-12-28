#!/usr/bin/env python3
"""Tests for the script behind the organize-downloads skill."""
import dataclasses
import importlib.util
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
import xmlrpc.client
from pathlib import Path

# install.sh links every file under devices/currant/, so loading the script must
# not leave a __pycache__ beside it.
sys.dont_write_bytecode = True

SCRIPT = (Path(__file__).resolve().parent.parent
          / "devices/currant/.claude/skills/organize-downloads/organize.py")
_spec = importlib.util.spec_from_file_location("organize", SCRIPT)
organize = importlib.util.module_from_spec(_spec)
# dataclasses looks the module up by name while it builds the classes.
sys.modules[_spec.name] = organize
_spec.loader.exec_module(organize)

PLAN = {
    "download": "[Group] Example Saga [01-03]",
    "allow_untracked": False,
    "titles": [
        {"kind": "anime", "title": "Example Saga", "year": 2002, "tmdb_id": 11111, "files": [
            {"source": "[Group] Example Saga [01].mkv", "season": 1, "episode": 1},
            {"source": "[Group] Example Saga [01].sc.ass", "season": 1, "episode": 1, "suffix": ".sc"},
            {"source": "[Group] Example Saga [02-03].mkv", "season": 1, "episode": 2, "episode_end": 3},
            {"source": "SP/特典 01.mkv", "season": 0, "episode": 4}]},
        {"kind": "movies", "title": "Example Saga: Afterglow", "year": 2006, "tmdb_id": 22222, "files": [
            {"source": "Afterglow.mkv"}]},
    ],
    "skipped": [{"reason": "menus", "sources": ["menu/"]}],
    "questions": [],
}
SERIES, FILM = PLAN["titles"]
EPISODE = {"source": "a.mkv", "season": 1, "episode": 1}

# What the download of PLAN holds: everything it plans, a skipped folder, and
# files that are not media and so need no mention.
SAGA_FILES = {source: b"data" for source in (
    "[Group] Example Saga [01].mkv", "[Group] Example Saga [01].sc.ass",
    "[Group] Example Saga [02-03].mkv", "SP/特典 01.mkv", "Afterglow.mkv",
    "menu/menu 01.mkv", "cover.jpg", "fonts.zip", "readme.txt")}
SAGA_FOLDER = "anime/Example Saga (2002) [tmdbid-11111]"
FILM_FOLDER = "movies/Example Saga Afterglow (2006) [tmdbid-22222]"

# A real reply to the d.multicall2 call, with invented names: a finished
# multi-file torrent and an unfinished single-file one.
RECORDED_REPLY = (
    "Status: 200 OK\r\n"
    "Content-Type: text/xml\r\n"
    "Content-Length: 538\r\n"
    "\r\n"
    '<?xml version="1.0"?><methodResponse><params><param><value><array><data>'
    "<value><array><data><value><i8>1</i8></value><value><i8>1</i8></value>"
    "<value><string>/data/downloads/[Group] 例 Saga [01-03]</string></value>"
    "<value><string>[Group] 例 Saga [01-03]</string></value></data></array></value>"
    "<value><array><data><value><i8>0</i8></value><value><i8>0</i8></value>"
    "<value><string>/data/downloads</string></value>"
    "<value><string>Example Film.mkv</string></value></data></array></value>"
    "</data></array></value></param></params></methodResponse>"
).encode("utf-8")


def only(base, **changes):
    """Plan overrides that leave just this title, with these fields changed."""
    return {"titles": [{**base, **changes}]}


def without(fields, key):
    return {name: value for name, value in fields.items() if name != key}


class Sandbox(unittest.TestCase):
    """A throwaway home folder with empty libraries, which is also the working folder."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        self.home = Path(temp.name)
        # Unix socket paths are limited to 107 bytes and TMPDIR can be long, so
        # the socket is addressed relative to the working folder.
        self.config = dataclasses.replace(
            organize.Config.from_home(self.home), rtorrent_socket=Path("rt.sock"))
        for library in self.config.libraries.values():
            library.mkdir(parents=True)

    def write_plan(self, **overrides) -> Path:
        path = self.home / "plan.json"
        path.write_text(json.dumps({**PLAN, **overrides}, ensure_ascii=False), encoding="utf-8")
        return path

    def links(self, **overrides) -> list:
        return organize.plan_links(organize.load_plan(self.write_plan(**overrides)), self.config)

    def names(self, links) -> list[str]:
        return [str(link.destination.relative_to(self.home / "watch")) for link in links]


class RtorrentSandbox(Sandbox):
    """A sandbox with a server on the rtorrent socket that knows the downloads added to it."""

    def setUp(self):
        super().setUp()
        self.torrents = []  # one row of the reply for each torrent
        self.requests = []
        self.reply = None  # set to answer with these bytes instead of the torrents
        sandbox = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                request = b""
                while b"</methodCall>" not in request:
                    chunk = self.request.recv(65536)
                    if not chunk:
                        break
                    request += chunk
                sandbox.requests.append(request)
                self.request.sendall(
                    sandbox.torrent_reply() if sandbox.reply is None else sandbox.reply)

        server = socketserver.UnixStreamServer(str(self.config.rtorrent_socket), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def torrent_reply(self) -> bytes:
        body = xmlrpc.client.dumps((self.torrents,), methodresponse=True)
        return ("Status: 200 OK\r\nContent-Type: text/xml\r\n\r\n" + body).encode("utf-8")

    def add_download(self, name, files: dict[str, bytes], complete=True, tracked=True):
        """Put a download on disk and, if tracked, tell rtorrent about it.

        A single file named like the download is a single-file download.
        """
        multi_file = list(files) != [name]
        folder = self.config.downloads / name if multi_file else self.config.downloads
        for source, content in files.items():
            (folder / source).parent.mkdir(parents=True, exist_ok=True)
            (folder / source).write_bytes(content)
        if tracked:
            self.torrents.append([int(complete), int(multi_file), str(folder), name])


class ConfigTest(unittest.TestCase):
    def test_everything_is_found_under_the_home_folder(self):
        home = Path("/home/example")
        self.assertEqual(organize.Config.from_home(home), organize.Config(
            downloads=home / "downloads",
            libraries={kind: home / "watch" / kind for kind in ("anime", "shows", "movies")},
            state=home / ".local/state/organize-downloads",
            rtorrent_socket=home / ".config/rtorrent/socket",
            tmdb_token=home / ".config/organize-downloads/tmdb-token",
            tmdb_url="https://api.themoviedb.org"))


class NamingTest(Sandbox):
    def test_titles_drop_characters_jellyfin_rejects(self):
        for raw, clean in {
            "Example Saga: Afterglow": "Example Saga Afterglow",
            "Example/strange Saga": "Example strange Saga",
            'A <b> "c" \\ d | e? f*': "A b c d e f",
            "  Example   Saga ": "Example Saga",
        }.items():
            self.assertEqual(organize.clean_title(raw), clean)

    def test_destinations(self):
        saga = "anime/Example Saga (2002) [tmdbid-11111]"
        film = "Example Saga Afterglow (2006) [tmdbid-22222]"
        links = organize.plan_links(organize.load_plan(self.write_plan()), self.config)
        self.assertEqual(self.names(links), [
            f"{saga}/Season 01/S01E01.mkv", f"{saga}/Season 01/S01E01.sc.ass",
            f"{saga}/Season 01/S01E02-E03.mkv", f"{saga}/Season 00/S00E04.mkv",
            f"movies/{film}/{film}.mkv"])

    def test_numbers_grow_past_two_digits_and_extensions_are_lowercased(self):
        links = self.links(**only(SERIES, files=[
            {"source": "A.SC.ASS", "season": 1, "episode": 99, "episode_end": 100, "suffix": ".SC"}]))
        self.assertEqual(self.names(links), [
            "anime/Example Saga (2002) [tmdbid-11111]/Season 01/S01E99-E100.SC.ass"])

    def test_film_subtitles_take_the_film_name(self):
        film = "movies/Example Saga Afterglow (2006) [tmdbid-22222]/Example Saga Afterglow (2006) [tmdbid-22222]"
        links = self.links(**only(FILM, files=[
            {"source": "Afterglow.mkv"}, {"source": "Afterglow.tc.ass", "suffix": ".tc"}]))
        self.assertEqual(self.names(links), [f"{film}.mkv", f"{film}.tc.ass"])

    def test_existing_folder_with_same_tmdb_id_is_reused(self):
        (self.config.libraries["movies"] / "Afterglow Old Name (2006) [tmdbid-22222]").mkdir()
        links = organize.plan_links(organize.load_plan(self.write_plan()), self.config)
        self.assertEqual(self.names(links)[-1],
            "movies/Afterglow Old Name (2006) [tmdbid-22222]/Afterglow Old Name (2006) [tmdbid-22222].mkv")

    def test_existing_folder_is_only_reused_within_its_own_library(self):
        (self.config.libraries["shows"] / "Elsewhere (2002) [tmdbid-11111]").mkdir()
        self.assertEqual(self.names(self.links())[0],
            "anime/Example Saga (2002) [tmdbid-11111]/Season 01/S01E01.mkv")

    def test_only_a_folder_carrying_the_exact_tmdb_id_is_reused(self):
        movies = self.config.libraries["movies"]
        (movies / "Longer Id (2006) [tmdbid-222220]").mkdir()
        # A glob would read the brackets as "ends in one of these characters".
        (movies / "Sequel 2").mkdir()
        (movies / "Stray File [tmdbid-22222]").touch()
        film = "Example Saga Afterglow (2006) [tmdbid-22222]"
        self.assertEqual(self.names(self.links())[-1], f"movies/{film}/{film}.mkv")


class SourceTest(Sandbox):
    def test_sources_are_inside_the_download(self):
        plan = organize.load_plan(self.write_plan())
        links = organize.plan_links(plan, self.config)
        download = self.home / "downloads/[Group] Example Saga [01-03]"
        self.assertEqual(links[3].source, download / "SP/特典 01.mkv")
        self.assertEqual(links[3].title, plan.titles[0])
        self.assertEqual(links[3].file, plan.titles[0].files[3])

    def test_a_single_file_download_is_its_own_source(self):
        links = self.links(download="Afterglow.mkv", **only(FILM))
        self.assertEqual(links[0].source, self.home / "downloads/Afterglow.mkv")

    def test_a_folder_download_may_hold_a_file_of_its_own_name(self):
        (self.home / "downloads/Afterglow.mkv").mkdir(parents=True)
        links = self.links(download="Afterglow.mkv", **only(FILM))
        self.assertEqual(links[0].source, self.home / "downloads/Afterglow.mkv/Afterglow.mkv")


class PlanFileTest(Sandbox):
    def assert_refused(self, path: Path, message: str):
        with self.assertRaises(organize.OrganizeError) as caught:
            organize.load_plan(path)
        self.assertIn(message, str(caught.exception))

    def test_plan_is_read_as_written(self):
        plan = organize.load_plan(self.write_plan(questions=["Special or film?"]))
        self.assertEqual(plan.download, "[Group] Example Saga [01-03]")
        self.assertIs(plan.allow_untracked, False)
        self.assertEqual(plan.titles[1], organize.Title(
            "movies", "Example Saga: Afterglow", 2006, 22222,
            (organize.MediaFile("Afterglow.mkv", None, None, None, ""),)))
        self.assertEqual(plan.titles[0].files[2], organize.MediaFile(
            "[Group] Example Saga [02-03].mkv", 1, 2, 3, ""))
        self.assertEqual(plan.skipped, (organize.Skip("menus", ("menu/",)),))
        self.assertEqual(plan.questions, ("Special or film?",))

    def test_invalid_plans_are_refused(self):
        def episode(**changes):
            return only(SERIES, files=[{**EPISODE, **changes}])

        cases = {
            "unknown key": ({"destination": "x"}, "unknown key: 'destination'"),
            "unknown title key": (only(SERIES, path="x"), "titles[0] has an unknown key"),
            "unknown file key": (episode(destination="x"), "titles[0].files[0] has an unknown key"),
            "unknown skip key": ({"skipped": [{"reason": "r", "sources": [], "x": 1}]},
                                 "skipped[0] has an unknown key"),
            "skipped not a list": ({"skipped": None}, "skipped must be a list"),
            "missing tmdb_id": ({"titles": [without(SERIES, "tmdb_id")]},
                                "titles[0] is missing tmdb_id"),
            "title not an object": ({"titles": ["x"]}, "titles[0] must be an object"),
            "kind of music": (only(SERIES, kind="music"), "titles[0].kind"),
            "download outside": ({"download": "../x"}, "download"),
            "download below a folder": ({"download": "a/b"}, "download"),
            "empty download": ({"download": ""}, "download"),
            "source outside": (episode(source="../x"), "titles[0].files[0].source"),
            "absolute source": (episode(source="/etc/x"), "titles[0].files[0].source"),
            "source that is a folder": (episode(source="x/"), "titles[0].files[0].source"),
            "source with a NUL": (episode(source="a\0.mkv"), "titles[0].files[0].source"),
            "skipped source outside": ({"skipped": [{"reason": "r", "sources": ["../x/"]}]},
                                       "skipped[0].sources[0]"),
            "absolute skipped source": ({"skipped": [{"reason": "r", "sources": ["/etc/x/"]}]},
                                        "skipped[0].sources[0]"),
            "suffix with a slash": (episode(suffix="/x"), "titles[0].files[0].suffix"),
            "suffix without a dot": (episode(suffix="sc"), "titles[0].files[0].suffix"),
            "series file without season": (only(SERIES, files=[without(EPISODE, "season")]),
                                           "titles[0].files[0].season"),
            "series file without episode": (only(SERIES, files=[without(EPISODE, "episode")]),
                                            "titles[0].files[0].episode"),
            "film file with season": (only(FILM, files=[{"source": "a.mkv", "season": 1}]),
                                      "titles[0].files[0].season"),
            "film file with episode": (only(FILM, files=[{"source": "a.mkv", "episode": 1}]),
                                       "titles[0].files[0].episode"),
            "negative season": (episode(season=-1), "titles[0].files[0].season"),
            "boolean season": (episode(season=True), "titles[0].files[0].season"),
            "boolean episode": (episode(episode=True), "titles[0].files[0].episode"),
            "boolean year": (only(SERIES, year=True), "titles[0].year"),
            "boolean tmdb_id": (only(SERIES, tmdb_id=True), "titles[0].tmdb_id"),
            "year as text": (only(SERIES, year="2002"), "titles[0].year"),
            "episode_end equal to episode": (episode(episode_end=1), "titles[0].files[0].episode_end"),
            "title empty once cleaned": (only(SERIES, title=" :?* "), "titles[0].title"),
            "title not text": (only(SERIES, title=7), "titles[0].title"),
            "allow_untracked as text": ({"allow_untracked": "false"}, "allow_untracked"),
            "question not text": ({"questions": [1]}, "questions[0]"),
            "same title twice": ({"titles": [SERIES, FILM, SERIES]}, "titles[2].tmdb_id"),
            "series in both libraries": ({"titles": [SERIES, {**SERIES, "kind": "shows"}]},
                                         "titles[1].tmdb_id"),
        }
        for case, (overrides, message) in cases.items():
            with self.subTest(case):
                self.assert_refused(self.write_plan(**overrides), message)

    def test_a_film_and_a_series_may_share_a_tmdb_id(self):
        plan = organize.load_plan(self.write_plan(titles=[SERIES, {**FILM, "tmdb_id": 11111}]))
        self.assertEqual([title.tmdb_id for title in plan.titles], [11111, 11111])

    def test_unreadable_plans_are_refused(self):
        path = self.home / "plan.json"
        self.assert_refused(path, "cannot read the plan")
        for text, message in (("{", "not valid JSON"), ("[]", "plan must be an object"),
                              ("{}", "plan is missing download")):
            with self.subTest(text):
                path.write_text(text, encoding="utf-8")
                self.assert_refused(path, message)


class RtorrentTest(RtorrentSandbox):
    def read(self) -> list:
        return organize.read_torrents(self.config.rtorrent_socket)

    def test_reads_paths_of_stopped_torrents(self):
        self.reply = RECORDED_REPLY
        self.assertEqual(self.read(), [
            organize.Torrent(Path("/data/downloads/[Group] 例 Saga [01-03]"), True),
            organize.Torrent(Path("/data/downloads/Example Film.mkv"), False)])

    def test_asks_for_every_torrent_over_scgi(self):
        self.read()
        length, netstring = self.requests[0].split(b":", 1)
        headers, rest = netstring[:int(length)], netstring[int(length):]
        comma, body = rest[:1], rest[1:]
        self.assertEqual(headers, b"CONTENT_LENGTH\x00%d\x00SCGI\x001\x00" % len(body))
        self.assertEqual(comma, b",")
        self.assertEqual(xmlrpc.client.loads(body), (
            ("", "main", "d.complete=", "d.is_multi_file=", "d.directory=", "d.name="),
            "d.multicall2"))

    def test_unreachable_rtorrent_stops(self):
        with self.assertRaisesRegex(organize.OrganizeError, "rtorrent"):
            organize.read_torrents(Path("missing.sock"))

    def test_replies_that_cannot_be_used_stop(self):
        def response(value):
            return b"Status: 200 OK\r\n\r\n" + xmlrpc.client.dumps(
                (value,), methodresponse=True).encode()

        fault = xmlrpc.client.dumps(xmlrpc.client.Fault(-506, "Method not defined")).encode()
        for case, reply in {
            "nothing": b"",
            "not XML": b"Status: 200 OK\r\n\r\nnot xml",
            "not XML-RPC": b"Status: 200 OK\r\n\r\n<html/>",
            "a fault": b"Status: 200 OK\r\n\r\n" + fault,
            "not a list": response(5),
            "rows of the wrong shape": response([["only one column"]]),
        }.items():
            with self.subTest(case):
                self.reply = reply
                with self.assertRaisesRegex(organize.OrganizeError, "rtorrent"):
                    self.read()


class TorrentStateTest(Sandbox):
    def state(self, *torrents) -> str:
        return organize.torrent_state("Saga", self.config, [
            organize.Torrent(path, complete) for path, complete in torrents])

    def test_state_is_that_of_the_torrent_at_the_download(self):
        saga = self.config.downloads / "Saga"
        self.assertEqual(self.state((saga, True)), "complete")
        self.assertEqual(self.state((saga, False)), "unfinished")
        self.assertEqual(self.state((self.config.downloads / "Other", True)), "untracked")
        self.assertEqual(self.state(), "untracked")

    def test_one_unfinished_torrent_sharing_the_data_makes_it_unfinished(self):
        saga = self.config.downloads / "Saga"
        self.assertEqual(self.state((saga, True), (saga, False)), "unfinished")

    def test_an_unfinished_torrent_inside_the_download_makes_it_unfinished(self):
        saga = self.config.downloads / "Saga"
        self.assertEqual(self.state((saga / "Extras", False)), "unfinished")
        self.assertEqual(self.state((saga, True), (saga / "Season 2/Extras", False)), "unfinished")

    def test_finished_torrents_inside_the_download_say_nothing_about_the_rest(self):
        saga = self.config.downloads / "Saga"
        self.assertEqual(self.state((saga / "Extras", True)), "untracked")
        self.assertEqual(self.state((saga, True), (saga / "Extras", True)), "complete")

    def test_a_neighbour_whose_name_starts_the_same_is_not_inside(self):
        saga = self.config.downloads / "Saga"
        neighbour = self.config.downloads / "Saga 2"
        self.assertEqual(self.state((neighbour, False)), "untracked")
        self.assertEqual(self.state((saga, True), (neighbour, False)), "complete")

    def test_paths_match_through_a_symlinked_home(self):
        (self.config.downloads / "Saga").mkdir(parents=True)
        (self.home / "alias").symlink_to(self.home)
        self.assertEqual(self.state((self.home / "alias/downloads/Saga", True)), "complete")
        self.config = dataclasses.replace(self.config, downloads=self.home / "alias/downloads")
        self.assertEqual(self.state((self.home / "downloads/Saga", True)), "complete")


class CheckSandbox(RtorrentSandbox):
    """The download of PLAN, finished and on disk."""

    def setUp(self):
        super().setUp()
        self.saga = self.config.downloads / PLAN["download"]
        self.add_saga()

    def add_saga(self, **state):
        self.torrents.clear()
        self.add_download(PLAN["download"], SAGA_FILES, **state)

    def add_library_file(self, relative, content=b"older copy") -> Path:
        path = self.home / "watch" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def check(self, **overrides) -> list[str]:
        return organize.check_plan(organize.load_plan(self.write_plan(**overrides)), self.config)

    def assert_problem(self, text, **overrides) -> str:
        """The only problem with the plan, which must contain this text."""
        problems = self.check(**overrides)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(text, problems[0])
        return problems[0]

    def assert_files_refused(self, text, title, files):
        """Check a download of just these files, all planned under one title."""
        name = f"download {len(self.torrents)}"
        self.add_download(name, {file["source"]: b"data" for file in files})
        self.assert_problem(text, download=name, skipped=[], **only(title, files=files))


class CheckDownloadTest(CheckSandbox):
    def test_good_plan_has_no_problems(self):
        self.assertEqual(self.check(), [])

    def test_a_single_file_download_is_checked(self):
        self.add_download("Afterglow.mkv", {"Afterglow.mkv": b"data"})
        plan = {"download": "Afterglow.mkv", "skipped": [], **only(FILM)}
        self.assertEqual(self.check(**plan), [])
        self.assert_problem("not in the plan", **{**plan, "titles": []})

    def test_an_unfinished_torrent_is_refused(self):
        self.add_saga(complete=False)
        self.assert_problem("not finished")

    def test_an_unfinished_torrent_is_refused_even_when_untracked_is_allowed(self):
        self.add_saga(complete=False)
        self.assert_problem("not finished", allow_untracked=True)

    def test_an_unfinished_torrent_in_a_subfolder_is_refused(self):
        self.add_saga(tracked=False)
        self.add_download(f"{PLAN['download']}/SP", {"特典 01.mkv": b"data"}, complete=False)
        self.assert_problem("not finished", allow_untracked=True)

    def test_a_download_rtorrent_does_not_know_needs_allowing(self):
        self.add_saga(tracked=False)
        self.assert_problem("rtorrent does not know")
        self.assertEqual(self.check(allow_untracked=True), [])

    def test_unreachable_rtorrent_stops_the_check(self):
        self.config = dataclasses.replace(self.config, rtorrent_socket=Path("missing.sock"))
        with self.assertRaisesRegex(organize.OrganizeError, "rtorrent"):
            self.check(allow_untracked=True)

    def test_open_questions_are_refused(self):
        self.assert_problem("open question", questions=["Special or film?"])

    def test_a_download_that_is_not_there_is_refused(self):
        self.assert_problem("missing", download="Mistyped")

    def test_a_download_leading_outside_the_downloads_folder_is_refused(self):
        elsewhere = self.home / "elsewhere"
        self.saga.rename(elsewhere)
        self.saga.symlink_to(elsewhere)
        self.assert_problem("outside")

    def test_a_missing_source_is_refused(self):
        (self.saga / "SP/特典 01.mkv").unlink()
        self.assert_problem("missing")

    def test_an_empty_source_is_refused(self):
        (self.saga / "SP/特典 01.mkv").write_bytes(b"")
        self.assert_problem("empty")

    def test_a_source_leading_outside_the_download_is_refused(self):
        outside = self.config.downloads / "other.mkv"
        outside.write_bytes(b"data")
        (self.saga / "SP/特典 01.mkv").unlink()
        (self.saga / "SP/特典 01.mkv").symlink_to(outside)
        self.assert_problem("outside")

    def test_a_planned_file_that_is_not_media_is_refused(self):
        files = [*SERIES["files"], {"source": "readme.txt", "season": 1, "episode": 5}]
        self.assert_problem("not a video", titles=[{**SERIES, "files": files}, FILM])

    def test_every_video_subtitle_and_audio_file_must_be_accounted_for(self):
        extensions = "mkv mp4 m4v avi mov ts m2ts webm wmv ass ssa srt vtt sub idx sup mka".split()
        for name in [*(f"extra.{extension}" for extension in extensions), "SP/extra.ASS"]:
            with self.subTest(name):
                (self.saga / name).write_bytes(b"data")
                self.assertIn(name, self.assert_problem("not in the plan"))
                (self.saga / name).unlink()

    def test_a_file_both_planned_and_skipped_is_refused(self):
        for skipped in ("SP/特典 01.mkv", "SP/"):
            with self.subTest(skipped):
                self.assert_problem("both", skipped=[
                    *PLAN["skipped"], {"reason": "extras", "sources": [skipped]}])


class CheckLibraryTest(CheckSandbox):
    def test_a_missing_library_is_refused(self):
        self.config.libraries["anime"].rmdir()
        self.assertIn("anime", self.assert_problem("missing"))

    def test_a_library_the_plan_does_not_use_may_be_missing(self):
        self.config.libraries["shows"].rmdir()
        self.assertEqual(self.check(), [])

    def assert_symlinked_folder_refused(self, folder):
        """The plan's one problem is this folder of the anime library, named by itself."""
        (self.home / "elsewhere").mkdir()
        symlink = self.config.libraries["anime"] / folder
        symlink.parent.mkdir(exist_ok=True)
        symlink.symlink_to(self.home / "elsewhere")
        self.assert_problem(f"{folder} leads outside")

    def test_a_season_folder_leading_outside_is_refused(self):
        self.assert_symlinked_folder_refused(f"{SAGA_FOLDER.removeprefix('anime/')}/Season 01")

    def test_a_title_folder_leading_outside_is_refused_once(self):
        # The plan has files in two of this title's seasons, and both are behind it.
        self.assert_symlinked_folder_refused(SAGA_FOLDER.removeprefix("anime/"))

    def test_a_different_file_at_the_destination_is_refused(self):
        self.add_library_file(f"{SAGA_FOLDER}/Season 01/S01E01.mkv")
        self.assert_problem("already exists")

    def test_a_symlink_at_the_destination_is_refused(self):
        folder = self.home / "watch" / SAGA_FOLDER / "Season 01"
        folder.mkdir(parents=True)
        (folder / "S01E01.sc.ass").symlink_to(self.saga / "[Group] Example Saga [01].sc.ass")
        self.assert_problem("already exists")

    def test_a_destination_already_linked_to_the_source_counts_as_done(self):
        folder = self.home / "watch" / SAGA_FOLDER / "Season 01"
        folder.mkdir(parents=True)
        os.link(self.saga / "[Group] Example Saga [01].mkv", folder / "S01E01.mkv")
        self.assertEqual(self.check(), [])

    def test_an_episode_or_film_the_library_has_in_another_file_is_refused(self):
        for existing in (f"{SAGA_FOLDER}/Season 01/S01E01.mp4",
                         f"{SAGA_FOLDER}/Season 1/Example Saga - s01e01 [1080p].MP4",
                         f"{SAGA_FOLDER}/Season 01/S01E03.mkv",  # the plan adds S01E02-E03
                         f"{SAGA_FOLDER}/S00E04.avi",
                         f"{FILM_FOLDER}/Afterglow.mp4"):
            with self.subTest(existing):
                path = self.add_library_file(existing)
                self.assert_problem("already has")
                path.unlink()

    def test_other_library_files_do_not_count_as_the_same_episode(self):
        for existing in (f"{SAGA_FOLDER}/Season 01/S01E10.mkv",
                         f"{SAGA_FOLDER}/Season 01/S01E00-720p.mkv",
                         f"{SAGA_FOLDER}/Season 02/S02E01.mkv",
                         f"{SAGA_FOLDER}/Season 01/S01E01.nfo",
                         f"{SAGA_FOLDER}/Season 01/S01E01.en.srt",
                         f"{FILM_FOLDER}/trailers/teaser.mp4",
                         f"{FILM_FOLDER}/poster.jpg"):
            self.add_library_file(existing)
        self.assertEqual(self.check(), [])

    def test_subtitles_can_join_an_episode_the_library_has(self):
        self.add_library_file(f"{SAGA_FOLDER}/Season 01/S01E01.mkv")
        self.add_download("subtitles", {"a.sc.ass": b"data"})
        files = [{"source": "a.sc.ass", "season": 1, "episode": 1, "suffix": ".sc"}]
        self.assertEqual(
            self.check(download="subtitles", skipped=[], **only(SERIES, files=files)), [])

    def test_two_videos_for_one_episode_or_film_are_refused(self):
        def episode(source, **numbers):
            return {"source": source, "season": 1, **numbers}

        for case, title, files in (
            ("same name", SERIES, [episode("a.mkv", episode=1), episode("b.mkv", episode=1)]),
            ("other extension", SERIES,
             [episode("a.mkv", episode=1), episode("b.mp4", episode=1)]),
            ("overlapping ranges", SERIES,
             [episode("a.mkv", episode=2, episode_end=3), episode("b.mkv", episode=3)]),
            ("film", FILM, [{"source": "a.mkv"}, {"source": "b.mp4"}]),
        ):
            with self.subTest(case):
                self.assert_files_refused("twice", title, files)

    def test_one_file_planned_twice_is_refused(self):
        def episode(number):
            return {"source": "a.mkv", "season": 1, "episode": number}

        for case, files in (("two episodes", [episode(1), episode(2)]),
                            ("one episode", [episode(1), episode(1)])):
            with self.subTest(case):
                self.assert_files_refused("twice", SERIES, files)
        with self.subTest("a series and a film"):
            self.add_download("both", {"a.mkv": b"data"})
            self.assert_problem("twice", download="both", skipped=[], titles=[
                {**SERIES, "files": [episode(1)]}, {**FILM, "files": [{"source": "a.mkv"}]}])

    def test_two_subtitles_with_one_destination_are_refused(self):
        self.assert_files_refused("twice", SERIES, [
            {"source": "a.ass", "season": 1, "episode": 1, "suffix": ".sc"},
            {"source": "b.ass", "season": 1, "episode": 1, "suffix": ".sc"}])

    def test_a_series_already_in_the_other_series_library_is_refused(self):
        for kind, other in (("anime", "shows"), ("shows", "anime")):
            with self.subTest(kind):
                folder = self.config.libraries[other] / "Elsewhere (2002) [tmdbid-11111]"
                folder.mkdir()
                self.assert_problem(f"already in {other}", titles=[{**SERIES, "kind": kind}, FILM])
                folder.rmdir()

    def test_films_and_series_number_their_tmdb_ids_separately(self):
        (self.config.libraries["movies"] / "Other Film (2002) [tmdbid-11111]").mkdir()
        (self.config.libraries["shows"] / "Other Show (2006) [tmdbid-22222]").mkdir()
        self.assertEqual(self.check(), [])

    def test_a_name_too_long_for_the_filesystem_is_refused(self):
        for case, titles in (
            # 90 characters, but 270 bytes.
            ("folder", [{**SERIES, "title": "长" * 90}, FILM]),
            # The film's folder fits in 255 bytes; the file named after it does not.
            ("file", [SERIES, {**FILM, "title": "长" * 77}]),
        ):
            with self.subTest(case):
                self.assert_problem("too long", titles=titles)

    def test_a_library_on_another_disk_is_refused(self):
        if not os.path.isdir("/dev/shm"):
            self.skipTest("there is no /dev/shm to stand in for another disk")
        other_disk = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(other_disk.cleanup)
        if os.stat(other_disk.name).st_dev == os.stat(self.home).st_dev:
            self.skipTest("/dev/shm is on the same disk as the temporary folder")
        self.config = dataclasses.replace(self.config, libraries={
            **self.config.libraries, "anime": Path(other_disk.name)})
        self.assert_problem("same disk")


if __name__ == "__main__":
    unittest.main(testRunner=unittest.TextTestRunner(stream=sys.stdout))
