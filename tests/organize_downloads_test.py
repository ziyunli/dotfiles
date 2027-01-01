#!/usr/bin/env python3
"""Tests for the script behind the organize-downloads skill."""
import contextlib
import dataclasses
import errno
import fcntl
import http.server
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import traceback
import unittest
import urllib.parse
import xmlrpc.client
from datetime import datetime, timedelta
from pathlib import Path

# install.sh links every file under devices/currant/, so loading the script must
# not leave a __pycache__ beside it.
sys.dont_write_bytecode = True
# The stand-in for TMDB is on this machine, so no proxy must be asked for it.
os.environ["no_proxy"] = "127.0.0.1"

SCRIPT = (Path(__file__).resolve().parent.parent
          / "devices/currant/.claude/skills/organize-downloads/organize.py")
SKILL = SCRIPT.with_name("SKILL.md")
_spec = importlib.util.spec_from_file_location("organize", SCRIPT)
organize = importlib.util.module_from_spec(_spec)
# dataclasses looks the module up by name while it builds the classes.
sys.modules[_spec.name] = organize
_spec.loader.exec_module(organize)

# What to do just before a hardlink is made, a file is renamed into place or opened,
# or a lock is asked for, so a test can change the disk, interrupt part way through a
# run, see what is being read or see a thread about to wait. Audit hooks cannot be
# removed, so there is one for the whole run and a test fills these in.
BEFORE = {"os.link": [], "os.rename": [], "fcntl.flock": [], "open": []}


def _audit(event, args):
    for action in BEFORE.get(event, ()):
        # An action is given what is being opened, what flock is to do, or where a
        # link or rename goes.
        if event == "open":
            action(args[0])
        elif event == "fcntl.flock":
            action(args[1])
        else:
            action(Path(args[1]))


sys.addaudithook(_audit)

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
# Where applying PLAN puts its five files, in plan order, and the folders it makes.
SAGA_LINKS = (
    f"{SAGA_FOLDER}/Season 01/S01E01.mkv",
    f"{SAGA_FOLDER}/Season 01/S01E01.zh-Hans.ass",
    f"{SAGA_FOLDER}/Season 01/S01E02-E03.mkv",
    f"{SAGA_FOLDER}/Season 00/S00E04.mkv",
    f"{FILM_FOLDER}/Example Saga Afterglow (2006) [tmdbid-22222].mkv")
SAGA_FOLDERS = (SAGA_FOLDER, f"{SAGA_FOLDER}/Season 00", f"{SAGA_FOLDER}/Season 01", FILM_FOLDER)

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


# The video and subtitle formats a download may bring, all of which Jellyfin reads.
VIDEO_FORMATS = ("mkv mp4 m4v avi mov ts m2ts webm wmv 3gp asf divx f4v flv iso m2t m2v mk3d "
                 "mpe mpeg mpg mts ogm ogv rm rmvb vob").split()
SUBTITLE_FORMATS = "ass ssa srt vtt sub idx sup mks smi sami".split()

TOKEN = "test-token"  # invented, and the only token any test uses

# What the stand-in for TMDB holds, which agrees with PLAN.
SERIES_REPLY = {
    "id": 11111, "name": "Example Saga", "original_name": "例 Saga", "first_air_date": "2002-10-05",
    "seasons": [{"season_number": 0, "episode_count": 4}, {"season_number": 1, "episode_count": 3}]}
FILM_REPLY = {
    "id": 22222, "title": "Example Saga: Afterglow", "original_title": "例 Saga 残照",
    "release_date": "2006-03-04", "runtime": 95}


def season_reply(count) -> dict:
    return {"episodes": [
        {"episode_number": number, "name": f"Part {number}", "air_date": "2002-10-05", "runtime": 24}
        for number in range(1, count + 1)]}


def http_reply(status, body, length=None) -> bytes:
    """The bytes of an HTTP reply, claiming a body of this length if one is given."""
    data = body.encode("utf-8")
    head = f"HTTP/1.0 {status}\r\nContent-Length: {len(data) if length is None else length}\r\n\r\n"
    return head.encode("latin-1") + data


def only(base, **changes):
    """Plan overrides that leave just this title, with these fields changed."""
    return {"titles": [{**base, **changes}]}


def without(fields, key):
    return {name: value for name, value in fields.items() if name != key}


# A download of twelve episodes, each with two subtitles, a film, and files to leave out.
LONG_DOWNLOAD = "[Group] Example Saga [01-12]"


def long_name(number) -> str:
    return f"[Group] Example Saga [{number:02d}]"


def long_files(numbers=range(1, 13)) -> list[dict]:
    """The long download's episodes, each as its video and then its two subtitles.

    numbers says which numbered file episodes 1, 2, 3 and so on come from.
    """
    return [{"source": f"{long_name(number)}{suffix}{extension}", "season": 1, "episode": episode,
             "suffix": suffix}
            for episode, number in enumerate(numbers, 1)
            for suffix, extension in (("", ".mkv"), (".sc", ".ass"), (".tc", ".ass"))]


LONG_FILES = {source: b"data" for source in (
    *(file["source"] for file in long_files()), "Afterglow.mkv", "menu/menu 01.mkv",
    "menu/menu 02.mkv", "SP/特典 02.mkv", "cover.jpg", "fonts.zip", "readme.txt",
    "scans/01.jpg", "scans/02.jpg")}
LONG_PLAN = {
    "download": LONG_DOWNLOAD,
    "titles": [{**SERIES, "files": long_files()}, FILM],
    "skipped": [{"reason": "menus", "sources": ["menu/"]},
                {"reason": "not on TMDB", "sources": ["SP/特典 02.mkv"]}],
}
# What the owner reads before approving that plan.
LONG_REVIEW = """\
[Group] Example Saga [01-12]  ->  2 titles

anime/Example Saga (2002) [tmdbid-11111]/Season 01/    12 episodes, 24 subtitles
  S01E01.mkv  <-  [Group] Example Saga [01].mkv
  ...
  S01E12.mkv  <-  [Group] Example Saga [12].mkv
  .zh-Hans.ass  <-  .sc.ass    12 files
  .zh-Hant.ass  <-  .tc.ass    12 files

movies/Example Saga Afterglow (2006) [tmdbid-22222]/    1 film
  Example Saga Afterglow (2006) [tmdbid-22222].mkv  <-  Afterglow.mkv

Skipped (3): 2 menus, 1 not on TMDB
  not on TMDB: SP/特典 02.mkv
Other files not added: 5

Review code: {code}
"""
UNCONFIRMED = "allow_untracked is set, so this download is not confirmed finished"


def retagged(simplified, traditional) -> list[str]:
    """What a listing says of this many of the long download's subtitles left out."""
    return [f".zh-Hans.ass  <-  .sc.ass    {simplified} files",
            f".zh-Hant.ass  <-  .tc.ass    {traditional} files"]


def numbered(*sources) -> list[dict]:
    """Plan entries that make these files episodes 1, 2, 3 and so on of season 1."""
    return [{"source": source, "season": 1, "episode": number}
            for number, source in enumerate(sources, 1)]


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
            tmdb_url="https://api.themoviedb.org",
            tmdb_timeout=20))


class NamingTest(Sandbox):
    def test_titles_drop_characters_jellyfin_rejects(self):
        for raw, clean in {
            "Example Saga: Afterglow": "Example Saga Afterglow",
            "Example/strange Saga": "Example strange Saga",
            'A <b> "c" \\ d | e? f*': "A b c d e f",
            "  Example   Saga ": "Example Saga",
        }.items():
            self.assertEqual(organize.clean_title(raw), clean)

    def test_a_title_never_starts_with_a_dot(self):
        for raw, clean in {
            ".example//Saga": "example Saga",
            "...Example Saga": "Example Saga",
            ". . Example Saga": "Example Saga",
            ": .Example": "Example",
            "Example Saga...": "Example Saga...",
        }.items():
            with self.subTest(raw):
                self.assertEqual(organize.clean_title(raw), clean)
        links = self.links(**only(SERIES, title=".example//Saga", files=[EPISODE]))
        self.assertEqual(self.names(links),
                         ["anime/example Saga (2002) [tmdbid-11111]/Season 01/S01E01.mkv"])

    def test_destinations(self):
        saga = "anime/Example Saga (2002) [tmdbid-11111]"
        film = "Example Saga Afterglow (2006) [tmdbid-22222]"
        links = organize.plan_links(organize.load_plan(self.write_plan()), self.config)
        self.assertEqual(self.names(links), [
            f"{saga}/Season 01/S01E01.mkv", f"{saga}/Season 01/S01E01.zh-Hans.ass",
            f"{saga}/Season 01/S01E02-E03.mkv", f"{saga}/Season 00/S00E04.mkv",
            f"movies/{film}/{film}.mkv"])

    def test_numbers_grow_past_two_digits_and_extensions_are_lowercased(self):
        links = self.links(**only(SERIES, files=[
            {"source": "A.SC.ASS", "season": 1, "episode": 99, "episode_end": 100, "suffix": ".SC"}]))
        self.assertEqual(self.names(links), [
            "anime/Example Saga (2002) [tmdbid-11111]/Season 01/S01E99-E100.zh-Hans.ass"])

    def test_film_subtitles_take_the_film_name(self):
        film = "movies/Example Saga Afterglow (2006) [tmdbid-22222]/Example Saga Afterglow (2006) [tmdbid-22222]"
        links = self.links(**only(FILM, files=[
            {"source": "Afterglow.mkv"}, {"source": "Afterglow.tc.ass", "suffix": ".tc"}]))
        self.assertEqual(self.names(links), [f"{film}.mkv", f"{film}.zh-Hant.ass"])

    def test_chinese_subtitle_tags_are_written_as_jellyfin_knows_them(self):
        for source, suffix, ending in (
            ("a.ass", ".sc", ".zh-Hans.ass"),
            ("a.ass", ".chs", ".zh-Hans.ass"),
            ("a.ass", ".tc", ".zh-Hant.ass"),
            ("a.ass", ".cht", ".zh-Hant.ass"),
            ("a.ass", ".CHS", ".zh-Hans.ass"),
            ("a.ass", ".Tc", ".zh-Hant.ass"),
            ("a.ass", ".sc.forced", ".zh-Hans.forced.ass"),
            ("a.ass", ".default.cht", ".default.zh-Hant.ass"),
            ("a.mka", ".chs", ".zh-Hans.mka"),
            # Only a whole part between dots is one of these tags.
            ("a.ass", ".chs-jpn", ".chs-jpn.ass"),
            ("a.ass", ".scc", ".scc.ass"),
            ("a.ass", ".EN.forced", ".EN.forced.ass"),
            ("a.ass", "", ".ass"),
        ):
            with self.subTest(source=source, suffix=suffix):
                links = self.links(**only(SERIES, files=[
                    {"source": source, "season": 1, "episode": 1, "suffix": suffix}]))
                self.assertEqual(self.names(links), [f"{SAGA_FOLDER}/Season 01/S01E01{ending}"])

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

    def test_the_plan_in_the_skill_is_accepted(self):
        [example] = re.findall(r"^```json\n(.*?)^```$", SKILL.read_text(encoding="utf-8"),
                               re.MULTILINE | re.DOTALL)
        path = self.home / "plan.json"
        path.write_text(example, encoding="utf-8")
        # One series and one film, so that both shapes of a file are shown.
        self.assertEqual([title.kind for title in organize.load_plan(path).titles],
                         ["anime", "movies"])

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

    def test_a_name_that_is_not_utf_8_spoils_only_its_own_path(self):
        self.reply = RECORDED_REPLY.replace(b"Example Film.mkv", b"Example \xff.mkv")
        self.assertEqual(self.read(), [
            organize.Torrent(Path("/data/downloads/[Group] 例 Saga [01-03]"), True),
            organize.Torrent(Path("/data/downloads/Example \ufffd.mkv"), False)])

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

        def completion(value):
            return response([[value, 0, "/data", "Example Film.mkv"]])

        fault = xmlrpc.client.dumps(xmlrpc.client.Fault(-506, "Method not defined")).encode()
        for case, reply in {
            "nothing": b"",
            "not XML": b"Status: 200 OK\r\n\r\nnot xml",
            "neither XML nor text": b"Status: 200 OK\r\n\r\n\xff\xfe\xff",
            "not XML-RPC": b"Status: 200 OK\r\n\r\n<html/>",
            "a fault": b"Status: 200 OK\r\n\r\n" + fault,
            "not a list": response(5),
            "rows of the wrong shape": response([["only one column"]]),
            "completion as text, which would read as complete": completion("0"),
            "completion that is neither 0 nor 1": completion(2),
            "completion as a boolean": completion(True),
            "a struct member with no value": (
                b"Status: 200 OK\r\n\r\n<methodResponse><params><param><value><struct>"
                b"<member><name>x</name></member></struct></value></param></params></methodResponse>"),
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

    def skip_if_root(self):
        if os.geteuid() == 0:
            self.skipTest("root is held back by no file permissions")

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
        extensions = [*VIDEO_FORMATS, *SUBTITLE_FORMATS, "mka"]
        for name in [*(f"extra.{extension}" for extension in extensions), "SP/extra.ASS"]:
            with self.subTest(name):
                (self.saga / name).write_bytes(b"data")
                self.assertIn(name, self.assert_problem("not in the plan"))
                (self.saga / name).unlink()

    def test_a_planned_file_of_every_format_is_accepted(self):
        files = [{"source": f"{number}.{extension}", "season": 1, "episode": number}
                 for number, extension in enumerate(VIDEO_FORMATS, 1)]
        files += [{"source": f"1 subtitle.{extension}", "season": 1, "episode": 1}
                  for extension in [*SUBTITLE_FORMATS, "mka"]]
        self.add_download("formats", {file["source"]: b"data" for file in files})
        self.assertEqual(
            self.check(download="formats", skipped=[], **only(SERIES, files=files)), [])

    def skipping(self, *sources) -> list[dict]:
        """PLAN's skips, and these sources with them."""
        return [*PLAN["skipped"], {"reason": "extras", "sources": list(sources)}]

    def test_a_symlinked_folder_is_not_in_the_plan_unless_skipped(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "extra.mkv").write_bytes(b"data")
        (self.saga / "menu/linked").symlink_to(elsewhere)  # in a folder the plan skips
        self.assertEqual(self.check(), [])
        for name, target in (("extras", elsewhere), ("again", "SP")):
            with self.subTest(name):
                (self.saga / name).symlink_to(target)
                self.assertEqual(self.check(), [f"not in the plan: {name}/"])
                self.assertEqual(self.check(skipped=self.skipping(f"{name}/")), [])
                (self.saga / name).unlink()

    def test_a_link_that_leads_nowhere_and_is_named_like_media_is_not_in_the_plan(self):
        (self.saga / "extra.MKV").symlink_to("gone")
        (self.saga / "notes.txt").symlink_to("gone")
        self.assertEqual(self.check(), ["not in the plan: extra.MKV"])
        self.assertEqual(self.check(skipped=self.skipping("extra.MKV")), [])

    def test_a_folder_that_cannot_be_read_is_refused_unless_skipped(self):
        self.skip_if_root()
        folder = self.saga / "extras"
        (folder / "more").mkdir(parents=True)
        (folder / "extra.mkv").write_bytes(b"data")
        self.addCleanup(folder.chmod, 0o755)
        # Closed altogether, open to listing only, and open to entering only.
        for mode in (0o000, 0o444, 0o111):
            with self.subTest(oct(mode)):
                folder.chmod(mode)
                self.assertEqual(self.check(), ["cannot read the folder: extras/"])
                self.assertEqual(self.check(skipped=self.skipping("extras/")), [])

    def test_a_download_that_cannot_be_read_is_named(self):
        self.skip_if_root()
        self.addCleanup(self.saga.chmod, 0o755)
        self.saga.chmod(0o000)
        self.assertEqual(self.check()[0], f"cannot read the folder: {PLAN['download']}/")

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
        (folder / "S01E01.zh-Hans.ass").symlink_to(self.saga / "[Group] Example Saga [01].sc.ass")
        self.assert_problem("already exists")

    def test_a_destination_already_linked_to_the_source_counts_as_done(self):
        folder = self.home / "watch" / SAGA_FOLDER / "Season 01"
        folder.mkdir(parents=True)
        os.link(self.saga / "[Group] Example Saga [01].mkv", folder / "S01E01.mkv")
        self.assertEqual(self.check(), [])

    def test_a_file_where_a_folder_is_needed_is_refused_once(self):
        # Several files of the plan need each of the first two.
        for blocked in (SAGA_FOLDER, f"{SAGA_FOLDER}/Season 01", FILM_FOLDER):
            with self.subTest(blocked):
                path = self.add_library_file(blocked)
                self.assertEqual(self.assert_problem("not a folder"), f"{blocked} is not a folder")
                path.unlink()

    def test_a_dangling_symlink_where_a_folder_is_needed_is_refused(self):
        (self.home / "watch" / SAGA_FOLDER).symlink_to("gone")
        self.assert_problem("not a folder")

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

    def test_a_library_video_of_any_format_is_the_episode_or_film(self):
        for extension in VIDEO_FORMATS:
            for existing in (f"{SAGA_FOLDER}/Season 01/S01E01 older.{extension}",
                             f"{FILM_FOLDER}/Afterglow.{extension}"):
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

    def test_two_tags_that_get_one_library_name_are_refused(self):
        for tags in ((".sc", ".chs"), (".tc", ".cht")):
            with self.subTest(tags):
                self.assert_files_refused("twice", SERIES, [
                    {"source": f"a{tag}.ass", "season": 1, "episode": 1, "suffix": tag}
                    for tag in tags])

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


class ApplySandbox(CheckSandbox):
    """The download of PLAN, ready to be applied."""

    def setUp(self):
        super().setUp()
        self.plan = self.load()

    def load(self, **overrides):
        return organize.load_plan(self.write_plan(**overrides))

    def apply(self, **overrides):
        plan = self.load(**overrides)
        code = organize.review_code(plan, organize.plan_links(plan, self.config))
        return organize.apply_plan(plan, self.config, code)

    def before_each(self, event, action):
        """Have action called just before each real event of this kind, as BEFORE describes."""
        BEFORE[event].append(action)
        self.addCleanup(BEFORE[event].clear)

    def library_files(self) -> list[str]:
        """Everything in the libraries, folders included, so nothing is left behind unseen."""
        return sorted(path.relative_to(self.home / "watch").as_posix()
                      for library in self.config.libraries.values()
                      for path in library.rglob("*"))

    def downloads_snapshot(self) -> dict:
        return {path: (path.lstat().st_ino, path.read_bytes())
                for path in self.config.downloads.rglob("*") if path.is_file()}

    def record_path(self, batch_id) -> Path:
        return self.config.state / "batches" / f"{batch_id}.json"

    def write_record(self, batch_id, **changes) -> Path:
        path = self.record_path(batch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"download": "Other", "status": "applied", "links": [], "created_dirs": []}
        path.write_text(json.dumps({**record, **changes}), encoding="utf-8")
        return path

    def set_status(self, batch_id, status):
        path = self.record_path(batch_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "status": status}), encoding="utf-8")

    def statuses(self) -> list[str]:
        return [batch.status for batch in organize.load_batches(self.config)]

    def lock_is_taken(self) -> bool:
        with (self.config.state / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False


class ReviewCodeTest(ApplySandbox):
    def code(self) -> str:
        return organize.review_code(self.plan, organize.plan_links(self.plan, self.config))

    def test_code_is_eight_hex_digits_that_last_until_something_changes(self):
        code = self.code()
        self.assertRegex(code, r"\A[0-9a-f]{8}\Z")
        self.assertEqual(self.code(), code)

    def test_code_covers_where_files_go(self):
        code = self.code()
        (self.config.libraries["movies"] / "Afterglow Old Name (2006) [tmdbid-22222]").mkdir()
        self.assertNotEqual(self.code(), code)

    def test_code_covers_the_folder_behind_a_destination(self):
        library = self.config.libraries["movies"]
        folder = self.home / "watch" / FILM_FOLDER
        for name in ("one", "two"):
            (library / name).mkdir()
        folder.symlink_to("one")
        code = self.code()
        folder.unlink()
        folder.symlink_to("two")
        self.assertNotEqual(self.code(), code)

    def test_code_covers_the_file_behind_a_source(self):
        source = self.saga / "Afterglow.mkv"
        for name in ("one.bin", "two.bin"):
            (self.saga / name).write_bytes(b"data")
        source.unlink()
        source.symlink_to("one.bin")
        code = self.code()
        source.unlink()
        source.symlink_to("two.bin")
        self.assertNotEqual(self.code(), code)


class ApplyTest(ApplySandbox):
    def test_apply_links_and_leaves_sources_alone(self):
        sources = self.downloads_snapshot()
        batch = self.apply()
        for record in batch.links:
            self.assertTrue(os.path.samefile(record.source, record.destination))
            self.assertEqual(record.inode, os.stat(record.source).st_ino)
        self.assertEqual(batch.status, "applied")
        self.assertEqual(batch.download, PLAN["download"])
        self.assertEqual([record.destination for record in batch.links],
                         [str(self.home / "watch" / name) for name in SAGA_LINKS])
        self.assertEqual(batch.created_dirs,
                         tuple(str(self.home / "watch" / name) for name in SAGA_FOLDERS))
        self.assertRegex(batch.id, r"\A\d{8}-\d{6}\Z")
        self.assertEqual(organize.load_batches(self.config), [batch])
        self.assertEqual(self.downloads_snapshot(), sources)

    def test_record_lists_every_link_and_folder_before_the_first_link(self):
        seen = []
        self.before_each("os.link", lambda destination: seen.append(organize.load_batches(self.config)))
        batch = self.apply()
        self.assertEqual(seen[0], [dataclasses.replace(batch, status="applying")])

    def test_plan_changed_after_review_is_refused(self):
        code = organize.review_code(self.plan, organize.plan_links(self.plan, self.config))
        changed = dataclasses.replace(self.plan, skipped=())
        with self.assertRaisesRegex(organize.OrganizeError, "changed since"):
            organize.apply_plan(changed, self.config, code)
        self.assertEqual(self.library_files(), [])

    def test_problems_block_apply(self):
        self.add_saga(complete=False)
        with self.assertRaisesRegex(organize.OrganizeError, "not finished"):
            self.apply()
        self.assertEqual(self.library_files(), [])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_every_problem_is_given_on_one_line(self):
        self.add_saga(complete=False)
        with self.assertRaises(organize.OrganizeError) as caught:
            self.apply(questions=["Special or film?"])
        self.assertEqual(
            str(caught.exception),
            f"open question: Special or film?; {PLAN['download']} is not finished downloading")

    def test_a_symlinked_source_is_linked_as_the_file_it_points_to(self):
        source = self.saga / "SP/特典 01.mkv"
        original = self.saga / "originals/01.mkv"
        original.parent.mkdir()
        source.rename(original)
        source.symlink_to("../originals/01.mkv")
        batch = self.apply(skipped=[*PLAN["skipped"], {"reason": "x", "sources": ["originals/"]}])
        record = batch.links[3]
        self.assertFalse(Path(record.destination).is_symlink())
        self.assertTrue(os.path.samefile(record.destination, original))
        self.assertEqual(record.source, str(original.resolve()))

    def test_reapplying_records_no_new_links(self):
        first = self.apply()
        again = self.apply()
        self.assertEqual(again.links, ())
        self.assertEqual(again.status, "applied")
        self.assertEqual(organize.load_batches(self.config), [first])

    def test_only_links_made_by_the_run_are_recorded(self):
        destination = self.home / "watch" / SAGA_LINKS[0]
        destination.parent.mkdir(parents=True)
        os.link(self.saga / "[Group] Example Saga [01].mkv", destination)
        batch = self.apply()
        self.assertEqual([record.destination for record in batch.links],
                         [str(self.home / "watch" / name) for name in SAGA_LINKS[1:]])
        organize.undo_batch(batch.id, self.config)
        self.assertTrue(destination.exists())

    def test_nothing_to_link_is_recorded_if_no_applied_batch_has_the_download(self):
        # Neither an applied batch of another download nor an undone one of this counts.
        self.add_download("Other.mkv", {"Other.mkv": b"data"})
        self.apply(download="Other.mkv", skipped=[],
                   **only(FILM, tmdb_id=33333, files=[{"source": "Other.mkv"}]))
        organize.undo_batch(self.apply().id, self.config)
        links = organize.plan_links(self.plan, self.config)
        for link in links:
            link.destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(link.source, link.destination)
        batch = self.apply()
        self.assertEqual((batch.links, batch.created_dirs, batch.status), ((), (), "applied"))
        self.assertEqual(organize.load_batches(self.config)[-1], batch)
        self.assertEqual(organize.undo_batch(batch.id, self.config), ([], [], []))
        for link in links:
            self.assertTrue(link.destination.exists())

    def test_a_batch_id_already_taken_gets_a_number(self):
        now = datetime.now()
        # From the second before, because the clock behind a batch id can lag this one
        # by a few milliseconds and still give that second.
        taken = [f"{now + timedelta(seconds=later):%Y%m%d-%H%M%S}" for later in range(-1, 60)]
        for batch_id in taken:
            self.write_record(batch_id)
        batch = self.apply()
        stamp, number = batch.id.rsplit("-", 1)
        self.assertIn(stamp, taken)
        self.assertEqual(number, "2")
        self.assertEqual(len(organize.load_batches(self.config)), len(taken) + 1)


class RollbackTest(ApplySandbox):
    def assert_nothing_applied(self):
        self.assertEqual(self.library_files(), [])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_failure_partway_removes_everything_from_this_run(self):
        self.skip_if_root()
        movies = self.config.libraries["movies"]
        movies.chmod(0o555)
        self.addCleanup(movies.chmod, 0o755)
        sources = self.downloads_snapshot()
        with self.assertRaises(PermissionError):
            self.apply()
        self.assert_nothing_applied()
        self.assertEqual(self.downloads_snapshot(), sources)

    def test_a_failed_link_removes_earlier_ones_but_no_folder_the_run_did_not_make(self):
        self.skip_if_root()
        film = self.home / "watch" / FILM_FOLDER
        film.mkdir()
        film.chmod(0o555)
        self.addCleanup(film.chmod, 0o755)
        with self.assertRaises(PermissionError):
            self.apply()
        self.assertEqual(self.library_files(), [FILM_FOLDER])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_a_file_that_appears_at_a_destination_survives(self):
        film = self.home / "watch" / SAGA_LINKS[-1]

        def someone_else(destination):
            if destination == film:
                film.write_bytes(b"theirs")

        self.before_each("os.link", someone_else)
        with self.assertRaises(FileExistsError):
            self.apply()
        self.assertEqual(film.read_bytes(), b"theirs")
        self.assertEqual(self.library_files(), [FILM_FOLDER, SAGA_LINKS[-1]])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_a_link_someone_else_made_first_survives(self):
        film = self.home / "watch" / SAGA_LINKS[-1]

        def someone_else(destination):
            if destination == film:
                BEFORE["os.link"].clear()
                os.link(self.saga / "Afterglow.mkv", film)

        self.before_each("os.link", someone_else)
        with self.assertRaises(FileExistsError):
            self.apply()
        self.assertEqual(self.library_files(), [FILM_FOLDER, SAGA_LINKS[-1]])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_ctrl_c_spares_a_file_that_appeared_where_a_link_was_about_to_go(self):
        film = self.home / "watch" / SAGA_LINKS[-1]

        def appear_then_interrupt(destination):
            if destination == film:
                film.write_bytes(b"theirs")
                raise KeyboardInterrupt

        self.before_each("os.link", appear_then_interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertEqual(film.read_bytes(), b"theirs")
        self.assertEqual(self.library_files(), [FILM_FOLDER, SAGA_LINKS[-1]])
        self.assertEqual(organize.load_batches(self.config), [])

    def test_a_file_that_replaced_a_link_survives_the_rollback(self):
        first = self.home / "watch" / SAGA_LINKS[0]
        film = self.home / "watch" / SAGA_LINKS[-1]

        def replace_the_first_then_break_the_last(destination):
            if destination == film:
                first.unlink()
                first.write_bytes(b"theirs")
                (self.saga / "Afterglow.mkv").unlink()

        self.before_each("os.link", replace_the_first_then_break_the_last)
        with self.assertRaises(FileNotFoundError):
            self.apply()
        self.assertEqual(first.read_bytes(), b"theirs")
        self.assertEqual(self.library_files(),
                         [SAGA_FOLDER, f"{SAGA_FOLDER}/Season 01", SAGA_LINKS[0]])
        # The file is not the run's, so there is nothing left for the record to undo.
        self.assertEqual(organize.load_batches(self.config), [])

    def test_links_that_become_the_last_copies_are_kept_for_undo_to_report(self):
        film = self.home / "watch" / SAGA_LINKS[-1]
        made = [self.home / "watch" / name for name in SAGA_LINKS[:-1]]

        def delete_the_download(destination):
            if destination == film:
                shutil.rmtree(self.saga)

        self.before_each("os.link", delete_the_download)
        with self.assertRaises(FileNotFoundError):
            self.apply()
        for path in made:
            self.assertEqual(path.read_bytes(), b"data")
        [batch] = organize.load_batches(self.config)
        self.assertEqual(batch.status, "applying")

        removed, kept, missing = organize.undo_batch(batch.id, self.config)
        self.assertEqual((removed, missing), ([], []))
        self.assertEqual(kept, [f"{path}: this is the last copy" for path in made])
        for path in made:
            self.assertTrue(path.is_file())
        self.assertEqual(self.statuses(), ["undone"])

    def test_last_copies_kept_after_the_batch_was_marked_applied_leave_it_interrupted(self):
        replaced = []

        def interrupt(frame, event, function):
            if event == "c_return" and function is os.replace:
                replaced.append(function)
                if len(replaced) == 2:  # the batch has just been recorded as applied
                    shutil.rmtree(self.saga)
                    raise KeyboardInterrupt

        self.addCleanup(sys.setprofile, None)
        with self.assertRaises(KeyboardInterrupt):
            sys.setprofile(interrupt)
            self.apply()
        self.assertEqual(self.statuses(), ["applying"])
        for name in SAGA_LINKS:
            self.assertTrue((self.home / "watch" / name).is_file())

    def test_rollback_goes_ahead_when_the_batch_cannot_be_marked_again(self):
        saves = []

        def fail_the_second_save(destination):
            saves.append(destination)
            if len(saves) == 2:  # the first put the batch on record
                raise OSError("no room to save")

        def break_the_last_link(destination):
            if destination == self.home / "watch" / SAGA_LINKS[-1]:
                (self.saga / "Afterglow.mkv").unlink()

        self.before_each("os.rename", fail_the_second_save)
        self.before_each("os.link", break_the_last_link)
        with self.assertRaises(FileNotFoundError):
            self.apply()
        self.assert_nothing_applied()

    def test_ctrl_c_before_a_link_removes_everything_from_this_run(self):
        def interrupt(destination):
            if destination.name == "S01E02-E03.mkv":
                raise KeyboardInterrupt

        self.before_each("os.link", interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assert_nothing_applied()

    def test_ctrl_c_just_after_a_link_removes_that_link_too(self):
        made = []

        def interrupt(frame, event, function):
            if event == "c_return" and function is os.link:
                made.extend(self.library_files())
                raise KeyboardInterrupt

        self.addCleanup(sys.setprofile, None)
        with self.assertRaises(KeyboardInterrupt):
            sys.setprofile(interrupt)
            self.apply()
        self.assertIn(SAGA_LINKS[0], made)
        self.assert_nothing_applied()

    def test_a_rollback_that_cannot_finish_keeps_the_batch_for_undo(self):
        self.skip_if_root()
        season = self.home / "watch" / SAGA_FOLDER / "Season 01"
        film = self.home / "watch" / SAGA_LINKS[-1]

        def lock_folders(destination):
            if destination == film:
                season.chmod(0o555)
                film.parent.chmod(0o555)

        self.before_each("os.link", lock_folders)
        with self.assertRaises(PermissionError) as caught:
            self.apply()
        # The failure that started it, not the one met while rolling back.
        self.assertEqual(Path(caught.exception.filename2), film)
        season.chmod(0o755)
        film.parent.chmod(0o755)
        self.assertTrue((season / "S01E01.mkv").exists())
        [batch] = organize.load_batches(self.config)
        self.assertEqual(batch.status, "applying")
        organize.undo_batch(batch.id, self.config)
        self.assertEqual(self.library_files(), [])


class UndoTest(ApplySandbox):
    def setUp(self):
        super().setUp()
        self.batch = self.apply()
        self.destinations = [self.home / "watch" / name for name in SAGA_LINKS]

    def undo(self):
        return organize.undo_batch(self.batch.id, self.config)

    def test_undo_removes_links_and_empty_folders(self):
        sources = self.downloads_snapshot()
        removed, kept, missing = self.undo()
        self.assertEqual(removed, [str(path) for path in self.destinations])
        self.assertEqual((kept, missing), ([], []))
        self.assertEqual(self.library_files(), [])
        self.assertEqual(self.downloads_snapshot(), sources)
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_keeps_last_copy(self):
        shutil.rmtree(self.saga)
        removed, kept, missing = self.undo()
        self.assertEqual((removed, missing), ([], []))
        self.assertEqual(len(kept), 5)
        for line, path in zip(kept, self.destinations):
            self.assertIn(str(path), line)
            self.assertIn("last copy", line)
            self.assertTrue(path.is_file())
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_keeps_replaced_file(self):
        replaced = self.destinations[0]
        replaced.unlink()
        replaced.write_bytes(b"a better copy")
        removed, kept, missing = self.undo()
        self.assertEqual(removed, [str(path) for path in self.destinations[1:]])
        self.assertEqual(missing, [])
        [line] = kept
        self.assertIn(str(replaced), line)
        self.assertIn("changed", line)
        self.assertEqual(replaced.read_bytes(), b"a better copy")
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_keeps_folder_with_other_files(self):
        self.destinations[0].with_name("S01E01.nfo").write_bytes(b"details")
        self.undo()
        self.assertEqual(self.library_files(), [
            SAGA_FOLDER, f"{SAGA_FOLDER}/Season 01", f"{SAGA_FOLDER}/Season 01/S01E01.nfo"])

    def test_undo_passes_over_files_already_gone(self):
        self.destinations[0].unlink()
        # A file where the folder was leaves nothing at the path inside it either.
        season = self.destinations[3].parent
        shutil.rmtree(season)
        season.write_bytes(b"not a folder")
        removed, kept, missing = self.undo()
        self.assertEqual(removed, [str(self.destinations[index]) for index in (1, 2, 4)])
        self.assertEqual(kept, [])
        self.assertEqual(missing, [str(self.destinations[index]) for index in (0, 3)])
        self.assertEqual(season.read_bytes(), b"not a folder")
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_lists_the_files_of_a_renamed_title_folder_as_not_found(self):
        title = self.home / "watch" / SAGA_FOLDER
        title.rename(title.with_name("Renamed"))
        removed, kept, missing = self.undo()
        self.assertEqual((removed, kept), ([str(self.destinations[4])], []))
        self.assertEqual(missing, [str(path) for path in self.destinations[:4]])
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_changes_nothing_while_a_library_of_the_batch_is_missing(self):
        # The film is the batch's last link, so the others come before it is reached.
        library = self.config.libraries["movies"]
        library.rename(self.home / "away")
        for status in ("applied", "applying"):
            with self.subTest(status):
                self.set_status(self.batch.id, status)
                with self.assertRaisesRegex(organize.OrganizeError,
                                            f"the movies library is missing: {library}"):
                    self.undo()
                self.assertEqual(self.statuses(), [status])
                self.assertTrue(self.destinations[0].is_file())
        (self.home / "away").rename(library)
        self.undo()
        self.assertEqual(self.library_files(), [])
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_does_not_need_a_library_the_batch_did_not_use(self):
        self.config.libraries["shows"].rmdir()
        self.undo()
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_leaves_a_folder_that_has_become_a_symlink(self):
        title = self.home / "watch" / SAGA_FOLDER
        title.rename(self.home / "moved")
        title.symlink_to(self.home / "moved")
        removed, kept, missing = self.undo()
        self.assertEqual((len(removed), kept, missing), (5, [], []))
        self.assertTrue(title.is_symlink())
        self.assertEqual(self.statuses(), ["undone"])

    def test_interrupted_batch_can_be_undone(self):
        self.set_status(self.batch.id, "applying")
        self.destinations[1].unlink()
        removed, kept, missing = self.undo()
        # The run may never have made the link that is not there.
        self.assertEqual((len(removed), kept, missing), (4, [], []))
        self.assertEqual(self.library_files(), [])
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_that_stops_on_an_error_can_be_run_again(self):
        self.skip_if_root()
        season = self.destinations[3].parent
        season.chmod(0o555)
        with self.assertRaises(PermissionError):
            self.undo()
        self.assertEqual(self.statuses(), ["applied"])
        season.chmod(0o755)
        self.undo()
        self.assertEqual(self.library_files(), [])
        self.assertEqual(self.statuses(), ["undone"])

    def test_undo_unknown_or_undone_batch_is_refused(self):
        # A path to a real record is not an id.
        for batch_id in ("20000101-000000", f"../batches/{self.batch.id}"):
            with self.subTest(batch_id), self.assertRaisesRegex(organize.OrganizeError, "no batch"):
                organize.undo_batch(batch_id, self.config)
        self.assertEqual(self.statuses(), ["applied"])
        self.undo()
        with self.assertRaisesRegex(organize.OrganizeError, "already undone"):
            self.undo()


class InterruptedBatchTest(ApplySandbox):
    def killed_after_one_link(self) -> str:
        """The id of a batch whose run was killed after its first link."""
        batch = self.apply()
        for record in batch.links[1:]:
            os.unlink(record.destination)
        self.set_status(batch.id, "applying")
        return batch.id

    def records_on_disk(self) -> dict:
        return {path.name: path.read_bytes()
                for path in (self.config.state / "batches").iterdir()}

    def test_the_check_says_to_undo_an_interrupted_batch_first(self):
        batch_id = self.killed_after_one_link()
        self.assertIn(f"undo batch {batch_id} first", self.assert_problem("interrupted"))

    def test_applying_over_an_interrupted_batch_is_refused_and_changes_nothing(self):
        self.killed_after_one_link()
        library, records = self.library_files(), self.records_on_disk()
        with self.assertRaisesRegex(organize.OrganizeError, "interrupted"):
            self.apply()
        self.assertEqual(self.library_files(), library)
        self.assertEqual(self.records_on_disk(), records)

    def test_the_plan_applies_once_the_interrupted_batch_is_undone(self):
        organize.undo_batch(self.killed_after_one_link(), self.config)
        batch = self.apply()
        self.assertEqual(batch.status, "applied")
        self.assertEqual([record.destination for record in batch.links],
                         [str(self.home / "watch" / name) for name in SAGA_LINKS])
        for record in batch.links:
            self.assertTrue(os.path.samefile(record.source, record.destination))

    def test_an_interrupted_batch_of_another_download_does_not_block(self):
        self.write_record("20261227-093000", status="applying")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.apply().status, "applied")


class BatchRecordTest(ApplySandbox):
    def test_there_are_no_batches_before_the_first_apply(self):
        self.assertEqual(organize.load_batches(self.config), [])

    def test_batches_are_listed_oldest_first(self):
        ids = ["20261227-093000", "20261227-093000-2", "20261227-093000-10", "20261227-093001"]
        for batch_id in reversed(ids):
            self.write_record(batch_id)
        self.assertEqual([batch.id for batch in organize.load_batches(self.config)], ids)

    def test_a_record_that_never_reached_its_place_is_ignored(self):
        def die(destination):
            raise KeyboardInterrupt

        self.before_each("os.rename", die)
        with self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertEqual(len(list((self.config.state / "batches").iterdir())), 1)
        self.assertEqual(organize.load_batches(self.config), [])
        self.assertEqual(self.library_files(), [])

    def test_an_unusable_record_stops_and_is_named(self):
        record = {"download": "Other", "status": "applied", "links": [], "created_dirs": []}
        link = {"source": "/a", "destination": "/b", "inode": 5}
        path = self.write_record("20261227-093000")
        for case, content in {
            "not JSON": "{",
            "not an object": "[]",
            "a key missing": without(record, "status"),
            "an unknown key": {**record, "extra": 1},
            "an unknown status": {**record, "status": "done"},
            "links that are not a list": {**record, "links": None},
            "a link with a key missing": {**record, "links": [without(link, "inode")]},
            "an inode that is not a number": {**record, "links": [{**link, "inode": "5"}]},
            "a folder that is not text": {**record, "created_dirs": [1]},
        }.items():
            with self.subTest(case):
                path.write_text(content if isinstance(content, str) else json.dumps(content),
                                encoding="utf-8")
                with self.assertRaisesRegex(organize.OrganizeError, path.name):
                    organize.load_batches(self.config)
        with self.subTest("unreadable"):
            path.unlink()
            path.mkdir()
            with self.assertRaisesRegex(organize.OrganizeError, path.name):
                organize.load_batches(self.config)


class DownloadSandbox(ApplySandbox):
    """The download of PLAN, beside whatever else a test adds."""

    def apply_film(self, name, tmdb_id=33333, **download):
        """Add a download of one film and apply it, giving the batch."""
        self.add_download(name, {name: b"data"}, **download)
        return self.apply(download=name, skipped=[],
                          allow_untracked=not download.get("tracked", True),
                          **only(FILM, tmdb_id=tmdb_id, files=[{"source": name}]))

    def downloads(self) -> list:
        return organize.list_downloads(self.config)


class StatesTest(DownloadSandbox):
    def test_states(self):
        self.add_download("unfinished.mkv", {"unfinished.mkv": b"data"}, complete=False)
        self.add_download("untracked.mkv", {"untracked.mkv": b"data"}, tracked=False)
        applied = self.apply_film("applied.mkv", 1)
        emptied = self.apply_film("emptied.mkv", 2)
        for record in emptied.links:
            os.unlink(record.destination)
        organize.undo_batch(self.apply_film("undone.mkv", 3).id, self.config)
        orphan = self.apply_film("orphan.mkv", 4, tracked=False)
        self.add_download("ignored.mkv", {"ignored.mkv": b"data"})
        organize.set_ignored("ignored.mkv", True, self.config)
        # Magnet links leave files of this kind; a folder is a download whatever its name.
        (self.config.downloads / "0123ABCD.meta").write_bytes(b"data")
        self.add_download("folder.meta", {"a.mkv": b"data"})

        self.assertEqual(self.downloads(), [
            organize.Download(PLAN["download"], "ready", None),
            organize.Download("applied.mkv", "organized", applied.id),
            organize.Download("emptied.mkv", "organized", emptied.id),
            organize.Download("folder.meta", "ready", None),
            organize.Download("ignored.mkv", "ignored", None),
            organize.Download("orphan.mkv", "organized", orphan.id),
            organize.Download("undone.mkv", "ready", None),
            organize.Download("unfinished.mkv", "unfinished", None),
            organize.Download("untracked.mkv", "untracked", None)])

    def test_a_torrent_name_that_is_not_utf_8_leaves_only_its_download_untracked(self):
        name = "odd\udcff.mkv"  # how Python names a file whose name holds the byte 0xff
        try:
            (self.config.downloads / name).write_bytes(b"data")
        except OSError:
            self.skipTest("this filesystem only takes names that are UTF-8")
        self.torrents.append([1, 0, str(self.config.downloads), "odd.mkv"])
        self.reply = self.torrent_reply().replace(b"odd.mkv", b"odd\xff.mkv")
        self.assertEqual(self.downloads(), [
            organize.Download(PLAN["download"], "ready", None),
            organize.Download(name, "untracked", None)])

    def test_ignored_comes_before_organized_which_comes_before_rtorrent(self):
        batch = self.apply_film("film.mkv")
        self.torrents[-1][0] = 0  # incomplete again
        organize.set_ignored("film.mkv", True, self.config)
        self.assertEqual(self.downloads()[-1], organize.Download("film.mkv", "ignored", batch.id))
        organize.set_ignored("film.mkv", False, self.config)
        self.assertEqual(self.downloads()[-1], organize.Download("film.mkv", "organized", batch.id))

    def test_the_batch_is_the_latest_one_still_applied(self):
        for batch_id, status in (("20261227-093000", "applied"),
                                 ("20261227-093000-2", "applied"),
                                 ("20261227-093000-10", "applied"),
                                 ("20261227-093001", "undone"),
                                 ("20261227-093002", "applying")):
            self.write_record(batch_id, download=PLAN["download"], status=status)
        self.assertEqual(self.downloads(), [
            organize.Download(PLAN["download"], "organized", "20261227-093000-10")])

    def test_an_unfinished_run_does_not_change_the_state(self):
        self.write_record("20261227-093000", download=PLAN["download"], status="applying")
        self.assertEqual(self.downloads(), [organize.Download(PLAN["download"], "ready", None)])


class IgnoreTest(DownloadSandbox):
    def state(self) -> str:
        [download] = self.downloads()
        return download.state

    def ignore(self, name=PLAN["download"], ignored=True):
        organize.set_ignored(name, ignored, self.config)

    def test_a_download_stays_ignored_until_unignored(self):
        self.ignore()
        self.ignore()
        self.assertEqual(self.state(), "ignored")
        self.ignore(ignored=False)
        self.assertEqual(self.state(), "ready")

    def test_only_a_download_that_is_there_can_be_ignored(self):
        for name in ("Mistyped", "", ".", "..", f"{PLAN['download']}/SP"):
            with self.subTest(name), self.assertRaisesRegex(organize.OrganizeError, "no download"):
                self.ignore(name)
        self.assertFalse((self.config.state / "ignored.json").exists())

    def test_unignoring_a_name_that_is_not_ignored_is_refused(self):
        with self.assertRaisesRegex(organize.OrganizeError, "not ignored"):
            self.ignore(ignored=False)

    def test_a_download_that_has_gone_can_be_unignored(self):
        self.ignore()
        shutil.rmtree(self.saga)
        self.ignore(ignored=False)
        self.add_saga()
        self.assertEqual(self.state(), "ready")

    def test_a_list_that_never_reached_its_place_changes_nothing(self):
        def die(destination):
            raise KeyboardInterrupt

        self.ignore()
        self.before_each("os.rename", die)
        with self.assertRaises(KeyboardInterrupt):
            self.ignore(ignored=False)
        self.assertEqual(self.state(), "ignored")

    def test_an_unusable_list_stops_and_is_named(self):
        path = self.config.state / "ignored.json"
        path.parent.mkdir(parents=True)
        for content in ("{", "{}", "[1]"):
            path.write_text(content, encoding="utf-8")
            for use in (self.downloads, self.ignore):
                with self.subTest(content=content, use=use.__name__):
                    with self.assertRaisesRegex(organize.OrganizeError, "ignored.json"):
                        use()
                    self.assertEqual(path.read_text(encoding="utf-8"), content)
        with self.subTest("unreadable"):
            path.unlink()
            path.mkdir()
            with self.assertRaisesRegex(organize.OrganizeError, "ignored.json"):
                self.downloads()


class CommandSandbox(DownloadSandbox):
    """Runs commands as main does for the command line, keeping what they print."""

    SAGA_LINE = f"ready        {PLAN['download']}"

    def run_command(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = organize.main(list(argv), self.config)
        return status, out.getvalue(), err.getvalue()

    def output_of(self, *argv) -> list[str]:
        """The lines printed by a command that works."""
        status, out, err = self.run_command(*argv)
        self.assertEqual((status, err), (0, ""))
        return out.splitlines()

    def error_of(self, *argv) -> str:
        """The one line printed by a command that meets a problem."""
        status, out, err = self.run_command(*argv)
        self.assertEqual((status, out), (1, ""))
        self.assertEqual(err.splitlines(keepends=True), [err])
        self.assertRegex(err, r"\Aerror: .*\n\Z")
        return err

    def undo_command(self, batch_id) -> str:
        return f"python3 -I {shlex.quote(str(SCRIPT))} undo {batch_id}"

    def apply_arguments(self, **overrides) -> tuple[str, str, str]:
        path = self.write_plan(**overrides)
        plan = organize.load_plan(path)
        code = organize.review_code(plan, organize.plan_links(plan, self.config))
        return "apply", str(path), code


class ListCommandTest(CommandSandbox):
    def test_list_hides_handled_downloads(self):
        batch = self.apply_film("applied.mkv")
        self.add_download("ignored.mkv", {"ignored.mkv": b"data"})
        organize.set_ignored("ignored.mkv", True, self.config)
        self.assertEqual(self.output_of("list"),
                         [self.SAGA_LINE, "1 organized, 1 ignored (--all to show)"])
        self.assertEqual(self.output_of("list", "--all"), [
            self.SAGA_LINE,
            f"organized    applied.mkv  (batch {batch.id})",
            "ignored      ignored.mkv"])

    def test_list_counts_only_what_it_hides(self):
        organize.set_ignored(PLAN["download"], True, self.config)
        self.assertEqual(self.output_of("list"), ["1 ignored (--all to show)"])

    def test_list_reports_interrupted_batch(self):
        # The download is no longer in the folder, and its batch is still reported.
        self.write_record("20261227-093000", download="Gone", status="applying")
        interrupted = ("interrupted  Gone  (batch 20261227-093000), "
                       f"to undo: {self.undo_command('20261227-093000')}")
        for command in (("list",), ("list", "--all")):
            with self.subTest(command):
                self.assertEqual(self.output_of(*command), [self.SAGA_LINE, interrupted])


class ApplyCommandTest(CommandSandbox):
    def test_apply_says_what_it_did_and_how_to_undo_it(self):
        lines = self.output_of(*self.apply_arguments())
        [batch] = organize.load_batches(self.config)
        self.assertEqual(lines, [f"files linked: 5 (batch {batch.id})",
                                 f"to undo: {self.undo_command(batch.id)}"])

    def test_apply_with_nothing_new_to_link_offers_no_undo(self):
        self.apply()
        self.assertEqual(self.output_of(*self.apply_arguments()), ["nothing new to link"])

    def test_undo_says_what_it_removed_and_kept(self):
        batch = self.apply()
        replaced = self.home / "watch" / SAGA_LINKS[0]
        replaced.unlink()
        replaced.write_bytes(b"a better copy")
        self.assertEqual(self.output_of("undo", batch.id), [
            "files removed: 4", f"kept {replaced}: changed since it was linked"])
        self.assertIn("already undone", self.error_of("undo", batch.id))

    def test_undo_lists_the_files_it_did_not_find_after_those_it_kept(self):
        batch = self.apply()
        replaced, *gone = [self.home / "watch" / name for name in SAGA_LINKS[:3]]
        replaced.unlink()
        replaced.write_bytes(b"a better copy")
        for path in gone:
            path.unlink()
        self.assertEqual(self.output_of("undo", batch.id), [
            "files removed: 2", f"kept {replaced}: changed since it was linked",
            "not found, moved or deleted since: 2", *(f"  {path}" for path in gone)])

    def test_a_failed_apply_names_the_batch_it_left_behind(self):
        def delete_the_download(destination):
            if destination == self.home / "watch" / SAGA_LINKS[-1]:
                shutil.rmtree(self.saga)

        arguments = self.apply_arguments()
        self.before_each("os.link", delete_the_download)
        line = self.error_of(*arguments)
        [batch] = organize.load_batches(self.config)
        self.assertIn("No such file or directory", line)
        self.assertIn(f"batch {batch.id} was interrupted, to undo: {self.undo_command(batch.id)}",
                      line)

    def test_a_refusal_before_the_check_still_names_the_interrupted_batch(self):
        self.write_record("20261227-093000", download=PLAN["download"], status="applying")
        line = self.error_of("apply", str(self.write_plan()), "00000000")
        self.assertIn("changed since", line)
        self.assertIn(f"to undo: {self.undo_command('20261227-093000')}", line)

    def test_the_interrupted_batch_is_not_named_twice(self):
        self.write_record("20261227-093000", download=PLAN["download"], status="applying")
        line = self.error_of(*self.apply_arguments())
        self.assertIn("undo batch 20261227-093000 first", line)
        self.assertEqual(line.count("20261227-093000"), 1, line)

    def test_a_failed_apply_holds_the_lock_while_it_looks_for_what_was_left(self):
        self.write_record("20261227-093000", download=PLAN["download"], status="applying")
        held = []

        def note(opened):
            if os.path.basename(str(opened)) == "20261227-093000.json":
                held.append(self.lock_is_taken())

        self.before_each("open", note)
        # The code is wrong, so apply stops before it reads any record itself.
        self.error_of("apply", str(self.write_plan()), "00000000")
        self.assertEqual(held, [True])

    def test_a_record_that_cannot_be_used_does_not_replace_why_an_apply_failed(self):
        self.write_record("20261227-093000", status="done")
        line = self.error_of("apply", str(self.write_plan()), "00000000")
        self.assertIn("changed since it was reviewed", line)

    def test_a_failed_apply_mentions_no_other_downloads_batch(self):
        self.write_record("20261227-093000", download="Other", status="applying")
        line = self.error_of("apply", str(self.write_plan()), "00000000")
        self.assertNotIn("20261227-093000", line)


class CommandTest(CommandSandbox):
    def test_ignore_and_unignore_say_what_they_did(self):
        name = PLAN["download"]
        self.assertEqual(self.output_of("ignore", name), [f"ignored: {name}"])
        self.assertEqual(self.output_of("list"), ["1 ignored (--all to show)"])
        self.assertEqual(self.output_of("unignore", name), [f"no longer ignored: {name}"])
        self.assertEqual(self.output_of("list"), [self.SAGA_LINE])

    def test_ignore_unknown_name_is_refused(self):
        self.assertIn("Mistyped", self.error_of("ignore", "Mistyped"))
        self.assertEqual(self.output_of("list"), [self.SAGA_LINE])

    def test_errors_are_one_line(self):
        with self.subTest("a problem the script found"):
            working = self.config
            self.config = dataclasses.replace(working, rtorrent_socket=Path("missing.sock"))
            self.assertIn("rtorrent", self.error_of("list"))
            self.config = working
        with self.subTest("a problem the filesystem found"):
            shutil.rmtree(self.config.downloads)
            self.assertIn(f"No such file or directory: {self.config.downloads}",
                          self.error_of("list"))

    def test_a_bug_still_shows_a_traceback(self):
        self.config = dataclasses.replace(self.config, state=None)
        with self.assertRaises(AttributeError):
            self.run_command("undo", "20261227-093000")


class EscapingTest(CommandSandbox):
    def test_names_from_strangers_are_escaped(self):
        for name in ("a\nready        b", "c\x1b[2Jd", "e\u202egpj.mkv", "例 Saga\u3000第一季"):
            self.add_download(name, {name: b"data"}, tracked=False)
        self.assertEqual(self.output_of("list"), [
            self.SAGA_LINE,
            r"untracked    a\nready        b",
            r"untracked    c\x1b[2Jd",
            r"untracked    e\u202egpj.mkv",
            "untracked    例 Saga\u3000第一季"])

    def test_every_kind_of_invisible_character_is_escaped(self):
        # A tab, a C1 control, a tag character, the line and paragraph separators,
        # a private use character and an unassigned one.
        self.write_record("20261227-093000", status="applying",
                          download="x\t\x9b\U000e0001\u2028\u2029\ue000\u0378y")
        self.assertIn(r"x\t\x9b\U000e0001\u2028\u2029\ue000\u0378y  (batch",
                      self.output_of("list")[-1])

    def test_a_name_that_is_not_text_is_escaped(self):
        name = "bad\udcff.mkv"  # how Python names a file whose name holds the byte 0xff
        try:
            (self.config.downloads / name).write_bytes(b"data")
        except OSError:
            self.skipTest("this filesystem only takes names that are UTF-8")
        self.assertEqual(self.output_of("list")[-1], r"untracked    bad\udcff.mkv")
        self.assertEqual(self.output_of("ignore", name), [r"ignored: bad\udcff.mkv"])
        self.assertEqual(self.output_of("list", "--all")[-1], r"ignored      bad\udcff.mkv")

    def test_kept_files_and_errors_are_escaped(self):
        odd = self.config.libraries["movies"] / "a\x1bb.mkv"
        odd.write_bytes(b"data")
        self.write_record("20261227-093000", links=[
            {"source": "/gone", "destination": str(odd), "inode": 1}])
        self.assertEqual(self.output_of("undo", "20261227-093000")[-1],
                         f"kept {odd.parent}/a\\x1bb.mkv: changed since it was linked")
        self.assertIn(r"c\x1b[2Jd", self.error_of("ignore", "c\x1b[2Jd"))

    def test_files_that_undo_did_not_find_are_escaped(self):
        odd = self.config.libraries["movies"] / "a\x1bb.mkv"
        self.write_record("20261227-093000", links=[
            {"source": "/gone", "destination": str(odd), "inode": 1}])
        self.assertEqual(self.output_of("undo", "20261227-093000")[-1],
                         f"  {odd.parent}/a\\x1bb.mkv")

    def test_a_filesystem_error_keeps_names_readable(self):
        self.skip_if_root()
        name = "例\u3000Film.mkv"
        self.add_download(name, {name: b"data"})
        folder = self.home / "watch" / FILM_FOLDER
        folder.mkdir()
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        line = self.error_of(*self.apply_arguments(
            download=name, skipped=[], **only(FILM, files=[{"source": name}])))
        source = (self.config.downloads / name).resolve()
        self.assertIn(f"Permission denied: {source} -> {folder}", line)

    def test_a_refused_plan_keeps_names_readable(self):
        outside, below = "例\u3000Saga/..", "例\u3000Saga/SP"
        for name, plan in ((outside, {"download": outside}), (below, {"download": below}),
                           (outside, only(SERIES, files=[{**EPISODE, "source": outside}]))):
            with self.subTest(plan):
                self.assertIn(f"'{name}'",
                              self.error_of("apply", str(self.write_plan(**plan)), "00000000"))

    def test_a_missing_plan_file_is_named_as_it_is(self):
        path = self.home / "例\u3000Saga.json"
        self.assertEqual(self.error_of("apply", str(path), "00000000"),
                         f"error: cannot read the plan: No such file or directory: {path}\n")


class UsageTest(Sandbox):
    COMMANDS = {
        "list": "show the downloads that still need organizing",
        "review": "check a plan and show what it would link",
        "apply": "link the files of a reviewed plan into the library",
        "undo": "take a batch's links out of the library",
        "ignore": "leave a download out of the list",
        "unignore": "list an ignored download again",
        "tmdb": "look up titles on TMDB",
    }
    LOOKUPS = {
        "search-tv": "find series by name",
        "search-movie": "find films by name",
        "series": "show the seasons of a series",
        "season": "show the episodes of a season",
        "movie": "show a film",
    }

    def exit_of(self, *argv) -> tuple[int, str, str]:
        """The status argparse exits with, and what it printed, without any colour."""
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                organize.main(list(argv), self.config)
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", stream.getvalue()) for stream in (out, err)]
        return caught.exception.code, *plain

    def assert_help_describes(self, commands, *group):
        status, out, _ = self.exit_of(*group, "--help")
        self.assertEqual(status, 0)
        for command, description in commands.items():
            with self.subTest(command):
                self.assertIn(f"{command} {description}", " ".join(out.split()))
                status, own_help, _ = self.exit_of(*group, command, "--help")
                self.assertEqual(status, 0)
                self.assertIn(description, " ".join(own_help.split()))

    def test_help_describes_every_command(self):
        self.assert_help_describes(self.COMMANDS)
        self.assert_help_describes(self.LOOKUPS, "tmdb")

    def test_skill_only_mentions_real_commands(self):
        skill = SKILL.read_text(encoding="utf-8")
        self.assertRegex(skill, r"\A---\nname: organize-downloads\n")
        # The word after the script's name, and the next one too for a lookup.
        commands = set(re.findall(r"organize\.py (tmdb [a-z-]+|[a-z-]+)", skill))
        self.assertTrue(commands, "SKILL.md names no command")
        for command in sorted(commands):
            with self.subTest(command):
                self.assertEqual(self.exit_of(*command.split(), "--help")[0], 0)

    def test_usage_errors_exit_with_2(self):
        for argv in ((), ("nonsense",), ("review",), ("apply",), ("apply", "plan.json"), ("undo",), ("tmdb",),
                     ("tmdb", "nonsense"), ("tmdb", "search-tv"), ("tmdb", "series", "one"),
                     ("tmdb", "season", "1"), ("tmdb", "search-movie", "Saga", "--year", "last")):
            with self.subTest(argv):
                self.assertEqual(self.exit_of(*argv)[0], 2)

    def test_usage_errors_are_escaped(self):
        status, _, err = self.exit_of("ignore", "one", "two\x1b[2J")
        self.assertEqual(status, 2)
        self.assertIn(r"two\x1b[2J", err)
        self.assertNotIn("\x1b[2J", err)


class LockTest(ApplySandbox):
    """Commands that run at the same time."""

    def setUp(self):
        super().setUp()
        self.add_download("Film.mkv", {"Film.mkv": b"data"})

    def prepare_apply(self, **overrides):
        """An apply that is reviewed now and run when called."""
        plan = self.load(**overrides)
        code = organize.review_code(plan, organize.plan_links(plan, self.config))
        return lambda: organize.apply_plan(plan, self.config, code)

    def start(self, name, operation) -> tuple[threading.Thread, list]:
        """Call operation on a thread of this name, collecting what it returns or raises."""
        outcome = []

        def run():
            try:
                outcome.append(operation())
            except Exception as error:
                outcome.append(error)

        thread = threading.Thread(target=run, name=name)
        thread.start()
        self.addCleanup(thread.join)
        return thread, outcome

    def stop_at(self, event, operation):
        """Run operation on another thread as far as its first `event`, and hold it there.

        Returns what lets it carry on, the thread and its outcome.
        """
        reached, release = threading.Event(), threading.Event()

        def hold(argument):
            if threading.current_thread().name == "first" and not reached.is_set():
                reached.set()
                release.wait(10)

        self.before_each(event, hold)
        thread, outcome = self.start("first", operation)
        self.addCleanup(release.set)
        self.assertTrue(reached.wait(10), outcome)
        return release, thread, outcome

    def start_waiter(self, operation) -> tuple[threading.Thread, list]:
        """Run operation on another thread while the lock is taken, and see that it waits."""
        asked = threading.Event()

        def ask(argument):
            if threading.current_thread().name == "waiter":
                asked.set()

        def run():
            try:
                return operation()
            finally:
                asked.set()  # so that one that never asks for the lock does not hang the test

        self.before_each("fcntl.flock", ask)
        thread, outcome = self.start("waiter", run)
        self.assertTrue(asked.wait(10))
        # It cannot end while the lock is taken, so only one that ignores the lock
        # is over within this time.
        thread.join(0.5)
        self.assertTrue(thread.is_alive(), f"did not wait for the lock: {outcome}")
        return thread, outcome

    @contextlib.contextmanager
    def lock_taken(self):
        """Hold the lock as another command would."""
        self.config.state.mkdir(parents=True, exist_ok=True)
        with (self.config.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def test_two_applies_at_once_leave_two_complete_records(self):
        saga = self.prepare_apply()
        film = self.prepare_apply(download="Film.mkv", skipped=[],
                                  **only(FILM, tmdb_id=33333, files=[{"source": "Film.mkv"}]))
        # Stopped with its batch id chosen and its record not yet in place.
        release, first, first_outcome = self.stop_at("os.rename", saga)
        second, second_outcome = self.start_waiter(film)
        release.set()
        first.join(10)
        second.join(10)
        batches = organize.load_batches(self.config)
        self.assertEqual(batches, [*first_outcome, *second_outcome])
        self.assertEqual([(batch.status, len(batch.links)) for batch in batches],
                         [("applied", 5), ("applied", 1)])

    def test_an_apply_that_waits_does_not_take_the_running_one_for_interrupted(self):
        apply = self.prepare_apply()
        release, first, _ = self.stop_at("os.link", apply)  # its record says applying
        second, outcome = self.start_waiter(apply)
        release.set()
        first.join(10)
        second.join(10)
        [again] = outcome
        self.assertIsInstance(again, organize.Batch, again)
        self.assertEqual(again.links, ())
        self.assertEqual(self.statuses(), ["applied"])

    def test_undo_reads_the_batch_once_it_has_the_lock(self):
        batch = self.apply()
        with self.lock_taken():
            thread, outcome = self.start_waiter(
                lambda: organize.undo_batch(batch.id, self.config))
            self.set_status(batch.id, "undone")  # as whoever holds the lock might
        thread.join(10)
        self.assertIn("already undone", str(outcome[0]))
        for record in batch.links:
            self.assertTrue(os.path.exists(record.destination))

    def test_ignoring_keeps_what_was_ignored_while_it_waited(self):
        path = self.config.state / "ignored.json"
        with self.lock_taken():
            thread, outcome = self.start_waiter(
                lambda: organize.set_ignored(PLAN["download"], True, self.config))
            path.write_text(json.dumps(["Film.mkv"]), encoding="utf-8")
        thread.join(10)
        self.assertEqual(outcome, [None])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                         ["Film.mkv", PLAN["download"]])

    def test_list_waits_for_a_running_apply_and_calls_nothing_interrupted(self):
        release, first, _ = self.stop_at("os.link", self.prepare_apply())  # its record says applying
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            second, outcome = self.start_waiter(lambda: organize.main(["list"], self.config))
            release.set()
            first.join(10)
            second.join(10)
        self.assertEqual(outcome, [0])
        self.assertEqual(out.getvalue().splitlines(),
                         ["ready        Film.mkv", "1 organized (--all to show)"])

    def test_list_holds_the_lock_over_all_the_saved_state_it_reads(self):
        organize.set_ignored("Film.mkv", True, self.config)
        self.write_record("20261227-093000", status="applying")
        reads = set()

        def note(opened):
            name = os.path.basename(str(opened))
            if name in ("ignored.json", "20261227-093000.json"):
                reads.add((name, self.lock_is_taken()))

        self.before_each("open", note)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(organize.main(["list"], self.config), 0)
        self.assertEqual(reads, {("ignored.json", True), ("20261227-093000.json", True)})


class EntryPointTest(CommandSandbox):
    def run_in_sandbox(self, command, **options) -> subprocess.CompletedProcess:
        # HOME is the sandbox, which is also the working folder. Calling it "." keeps
        # the socket's path short enough, and nothing can reach the real rtorrent.
        return subprocess.run(command, env={**os.environ, "HOME": "."}, cwd=self.home,
                              capture_output=True, encoding="utf-8", timeout=60, **options)

    def run_script(self, *argv, script=SCRIPT) -> subprocess.CompletedProcess:
        return self.run_in_sandbox([sys.executable, "-I", str(script), *argv])

    def link_rtorrent_socket(self):
        """Put the sandbox's rtorrent where the script looks for it."""
        link = self.home / ".config/rtorrent/socket"
        link.parent.mkdir(parents=True)
        link.symlink_to("../../rt.sock")

    def paste(self, line):
        """Run the command that ends a printed line, as a shell would when it is pasted."""
        command = line.partition("to undo: ")[2]
        ran = self.run_in_sandbox(command, shell=True)
        self.assertEqual((ran.returncode, ran.stderr), (0, ""), command)

    def test_the_printed_undo_command_runs_when_pasted_into_a_shell(self):
        self.link_rtorrent_socket()
        # Started through a link in a folder with a space, much as it is installed.
        script = self.home / "skill folder/organize.py"
        script.parent.mkdir()
        script.symlink_to(SCRIPT)
        command = f"python3 -I {shlex.quote(str(script))} undo "
        with self.subTest("printed by apply"):
            applied = self.run_script(*self.apply_arguments(), script=script)
            self.assertEqual((applied.returncode, applied.stderr), (0, ""))
            line = applied.stdout.splitlines()[-1]
            self.assertIn(f"to undo: {command}", line)
            self.paste(line)
            self.assertEqual(self.statuses(), ["undone"])
            self.assertEqual(self.library_files(), [])
        with self.subTest("printed by list"):
            self.set_status(self.apply().id, "applying")
            listed = self.run_script("list", script=script)
            [line] = [line for line in listed.stdout.splitlines() if line.startswith("interrupted")]
            self.assertIn(f"to undo: {command}", line)
            self.paste(line)
            self.assertEqual(self.statuses(), ["undone", "undone"])
            self.assertEqual(self.library_files(), [])

    def test_the_script_lists_the_downloads_of_the_home_folder(self):
        self.link_rtorrent_socket()
        ran = self.run_script("list")
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr),
                         (0, f"ready        {PLAN['download']}\n", ""))

    def test_the_exit_status_reaches_the_shell(self):
        ran = self.run_script("undo", "20261227-093000")
        self.assertEqual((ran.returncode, ran.stdout), (1, ""))
        self.assertEqual(ran.stderr, "error: there is no batch '20261227-093000'\n")
        self.assertEqual(self.run_script().returncode, 2)
        self.assertEqual(self.run_script("--help").returncode, 0)


class TmdbSandbox(CommandSandbox):
    """A sandbox with a saved token and a stand-in for TMDB on this machine."""

    def setUp(self):
        super().setUp()
        # What is served at each path: a value sent as JSON, a status to fail with, or
        # a function that is given the Authorization header and returns the raw reply.
        self.replies = {
            "/3/search/tv": {"results": [SERIES_REPLY]},
            "/3/search/movie": {"results": [FILM_REPLY]},
            "/3/tv/11111": SERIES_REPLY,
            "/3/tv/11111/season/0": season_reply(4),
            "/3/tv/11111/season/1": season_reply(3),
            "/3/movie/22222": FILM_REPLY,
        }
        self.asked = []  # the path, parameters and Authorization header of each request
        sandbox = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                sent = self.headers["Authorization"]
                sandbox.asked.append((url.path, dict(urllib.parse.parse_qsl(url.query)), sent))
                reply = sandbox.replies.get(url.path, 404)
                if isinstance(reply, int):
                    # The token comes back, as from a careless server.
                    self.wfile.write(http_reply(f"{reply} {sent}", f"refused: {sent}"))
                elif callable(reply):
                    self.wfile.write(reply(sent))
                else:
                    self.wfile.write(http_reply("200 OK", json.dumps(reply)))

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.config = dataclasses.replace(
            self.config, tmdb_url=f"http://127.0.0.1:{server.server_port}")
        self.save_token(f"{TOKEN}\n")

    def save_token(self, content, mode=0o600):
        path = self.config.tmdb_token
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", errors="surrogateescape")
        path.chmod(mode)

    def assert_no_token(self, error):
        """Neither the message nor a traceback, causes included, may hold the token."""
        self.assertNotIn(TOKEN, "".join(
            traceback.format_exception(type(error), error, error.__traceback__)))


class TmdbLookupTest(TmdbSandbox):
    def test_sends_bearer_token_and_english(self):
        tmdb = organize.Tmdb(self.config)
        query = "例 Saga & Co #1?"
        tmdb.search("tv", query, None)
        tmdb.search("movie", query, None)
        tmdb.series(11111)
        tmdb.season(11111, 1)
        tmdb.movie(22222)
        self.assertEqual([path for path, _, _ in self.asked], [
            "/3/search/tv", "/3/search/movie", "/3/tv/11111", "/3/tv/11111/season/1",
            "/3/movie/22222"])
        for path, parameters, sent in self.asked:
            with self.subTest(path):
                self.assertEqual(sent, f"Bearer {TOKEN}")
                self.assertEqual(parameters["language"], "en-US")
        self.assertEqual(self.asked[0][1], {"query": query, "language": "en-US"})

    def test_lookups_return_what_tmdb_sent(self):
        tmdb = organize.Tmdb(self.config)
        self.assertEqual(tmdb.search("tv", "Saga", None), [SERIES_REPLY])
        self.assertEqual(tmdb.search("movie", "Saga", None), [FILM_REPLY])
        self.assertEqual(tmdb.series(11111), SERIES_REPLY)
        self.assertEqual(tmdb.season(11111, 0), season_reply(4))
        self.assertEqual(tmdb.movie(22222), FILM_REPLY)

    def test_year_filter(self):
        tmdb = organize.Tmdb(self.config)
        for kind, year, narrowed in (("tv", 2002, {"first_air_date_year": "2002"}),
                                     ("movie", 2006, {"primary_release_year": "2006"}),
                                     ("tv", None, {}), ("movie", None, {})):
            with self.subTest(kind=kind, year=year):
                tmdb.search(kind, "Saga", year)
                self.assertEqual(self.asked[-1][1],
                                 {"query": "Saga", "language": "en-US", **narrowed})

    def test_token_problems(self):
        path = self.config.tmdb_token

        def assert_refused(reason):
            with self.assertRaises(organize.OrganizeError) as caught:
                organize.Tmdb(self.config)
            self.assertIn(str(path), str(caught.exception))
            self.assertIn(reason, str(caught.exception))
            self.assert_no_token(caught.exception)

        with self.subTest("missing"):
            path.unlink()
            assert_refused("No such file")
        line = f"{TOKEN}\n"
        for case, content, mode, reason in (
            ("empty", "", 0o600, "is empty"),
            ("only blank space", " \n\n", 0o600, "is empty"),
            ("readable by all", line, 0o644, "other users"),
            ("readable by the group", line, 0o640, "other users"),
            ("writable by the group", line, 0o620, "other users"),
            ("readable by others", line, 0o604, "other users"),
            ("writable by others", line, 0o602, "other users"),
            ("run by others", line, 0o601, "other users"),
            ("two lines", line * 2, 0o600, "nothing else"),
            ("a space inside", f"Bearer {line}", 0o600, "nothing else"),
            ("a control character", f"{TOKEN}\x7f", 0o600, "nothing else"),
            ("a NUL", f"{TOKEN}\0", 0o600, "nothing else"),
            ("not ASCII", f"{TOKEN}é", 0o600, "nothing else"),
            ("not text", f"{TOKEN}\udcff", 0o600, "nothing else"),
        ):
            with self.subTest(case):
                self.save_token(content, mode)
                assert_refused(reason)
        self.assertEqual(self.asked, [])

    def test_space_around_the_token_is_not_part_of_it(self):
        self.save_token(f"  {TOKEN} \r\n\n", 0o400)
        organize.Tmdb(self.config).series(11111)
        self.assertEqual(self.asked[-1][2], f"Bearer {TOKEN}")

    def test_a_rejected_token(self):
        self.replies["/3/tv/11111"] = 401
        with self.assertRaises(organize.OrganizeError) as caught:
            organize.Tmdb(self.config).series(11111)
        self.assertEqual(str(caught.exception), "TMDB rejected the token")
        self.assert_no_token(caught.exception)

    def test_missing_id_and_rate_limit(self):
        self.replies["/3/movie/2"] = 429
        tmdb = organize.Tmdb(self.config)
        with self.assertRaises(organize.NotOnTmdb) as missing:
            tmdb.movie(1)
        with self.assertRaises(organize.OrganizeError) as limited:
            tmdb.movie(2)
        self.assertEqual(str(missing.exception), "TMDB lookup of film 1 failed: not on TMDB")
        self.assertEqual(str(limited.exception),
                         "TMDB lookup of film 2 failed: too many requests, try again later")
        self.assertNotIsInstance(limited.exception, organize.NotOnTmdb)

    def test_a_redirect_does_not_take_the_token_with_it(self):
        self.replies["/3/tv/11111"] = lambda sent: b"HTTP/1.0 302 Found\r\nLocation: /moved\r\n\r\n"
        self.replies["/moved"] = SERIES_REPLY
        organize.Tmdb(self.config).series(11111)
        self.assertEqual([(path, sent) for path, _, sent in self.asked],
                         [("/3/tv/11111", f"Bearer {TOKEN}"), ("/moved", None)])


class TmdbFailureTest(TmdbSandbox):
    def assert_failure(self, reason):
        """A series lookup fails with one line that gives the reason and never the token."""
        line = self.error_of("tmdb", "series", "11111")
        self.assertIn(f"TMDB lookup of series 11111 failed: {reason}", line)
        self.assertNotIn(TOKEN, line)
        with self.assertRaises(organize.OrganizeError) as caught:
            organize.Tmdb(self.config).series(11111)
        self.assert_no_token(caught.exception)

    def test_each_bad_reply_is_one_line_without_the_token(self):
        garbled = "the reply was cut short or garbled"
        unexpected = "the reply was not the JSON expected"
        for case, reply, reason in (
            ("no such ID", 404, "not on TMDB"),
            ("rate limit", 429, "too many requests"),
            ("another status", 500, "TMDB answered with HTTP status 500"),
            ("nothing", lambda sent: b"", "Remote end closed connection without response"),
            ("not HTTP", lambda sent: sent.encode(), garbled),
            ("cut short", lambda sent: http_reply("200 OK", sent, length=1000), garbled),
            ("not JSON", lambda sent: http_reply("200 OK", f"<html>{sent}"), unexpected),
            ("not text", lambda sent: b"HTTP/1.0 200 OK\r\n\r\n\xff\xfe\xff", unexpected),
            ("not an object", [f"Bearer {TOKEN}"], unexpected),
            ("another object", {"status_message": f"Bearer {TOKEN}"}, unexpected),
        ):
            with self.subTest(case):
                self.replies["/3/tv/11111"] = reply
                self.assert_failure(reason)

    def test_a_rejected_token_is_one_line(self):
        self.replies["/3/tv/11111"] = 401
        self.assertEqual(self.error_of("tmdb", "series", "11111"),
                         "error: TMDB rejected the token\n")

    def test_replies_missing_what_is_needed_are_refused(self):
        episode = season_reply(1)["episodes"][0]
        for case, path, argv, reply in (
            ("search without results", "/3/search/tv", ("search-tv", "Saga"), {}),
            ("result without a name", "/3/search/movie", ("search-movie", "Saga"),
             {"results": [without(FILM_REPLY, "title")]}),
            ("series without seasons", "/3/tv/11111", ("series", "11111"),
             without(SERIES_REPLY, "seasons")),
            ("season without a number", "/3/tv/11111", ("series", "11111"),
             {**SERIES_REPLY, "seasons": [{"episode_count": 1}]}),
            ("season without episodes", "/3/tv/11111/season/1", ("season", "11111", "1"), {}),
            ("episode without a number", "/3/tv/11111/season/1", ("season", "11111", "1"),
             {"episodes": [without(episode, "episode_number")]}),
            ("film without a title", "/3/movie/22222", ("movie", "22222"),
             {**FILM_REPLY, "title": None}),
            ("date that is not text", "/3/movie/22222", ("movie", "22222"),
             {**FILM_REPLY, "release_date": 2006}),
        ):
            with self.subTest(case):
                self.replies[path] = reply
                self.assertIn("the reply was not the JSON expected", self.error_of("tmdb", *argv))

    def test_no_connection(self):
        closed = socket.socket()
        self.addCleanup(closed.close)
        closed.bind(("127.0.0.1", 0))  # held but not listening, so connecting is refused
        self.config = dataclasses.replace(
            self.config, tmdb_url=f"http://127.0.0.1:{closed.getsockname()[1]}")
        self.assert_failure(f"[Errno {errno.ECONNREFUSED}] Connection refused")

    def test_a_reply_that_never_comes_times_out(self):
        silent = socket.create_server(("127.0.0.1", 0))  # takes a connection and never answers
        self.addCleanup(silent.close)
        self.config = dataclasses.replace(
            self.config, tmdb_url=f"http://127.0.0.1:{silent.getsockname()[1]}", tmdb_timeout=0.2)
        self.assert_failure("timed out")


class CheckNamesTest(TmdbSandbox):
    SAGA = "Example Saga (2002) [tmdbid-11111]"

    def names_problems(self, **overrides) -> list[str]:
        plan = organize.load_plan(self.write_plan(**overrides))
        return list(organize.check_names(plan, organize.Tmdb(self.config)))

    def episodes(self, *numbers) -> list[str]:
        """The problems with the series when its files hold these episodes of season 1."""
        files = [{**EPISODE, "source": f"{index}.mkv", **number}
                 for index, number in enumerate(numbers)]
        return self.names_problems(**only(SERIES, files=files))

    def test_check_names(self):
        self.assertEqual(self.names_problems(), [])
        for case, overrides, problem in (
            ("wrong title", only(SERIES, title="Example Sage"),
             "Example Sage (2002) [tmdbid-11111]: the title on TMDB is Example Saga"),
            ("wrong year", only(SERIES, year=2003),
             "Example Saga (2003) [tmdbid-11111]: the year on TMDB is 2002"),
            ("wrong film title", only(FILM, title="Other Film"),
             "Other Film (2006) [tmdbid-22222]: the title on TMDB is Example Saga: Afterglow"),
            ("wrong film year", only(FILM, year=2007),
             "Example Saga: Afterglow (2007) [tmdbid-22222]: the year on TMDB is 2006"),
        ):
            with self.subTest(case):
                self.assertEqual(self.names_problems(**overrides), [problem])

    def test_episodes_tmdb_does_not_list(self):
        for case, numbers, missing in (
            ("one episode", {"episode": 4}, ["S01E04"]),
            ("end of a range", {"episode": 3, "episode_end": 4}, ["S01E04"]),
            ("start of a range", {"episode": 0, "episode_end": 1}, ["S01E00"]),
            ("both ends of a range", {"episode": 4, "episode_end": 5}, ["S01E04", "S01E05"]),
        ):
            with self.subTest(case):
                self.assertEqual(self.episodes(numbers), [
                    f"{self.SAGA}: {episode} is not on TMDB" for episode in missing])

    def test_an_episode_is_reported_once_however_many_files_it_has(self):
        self.assertEqual(self.episodes({"episode": 4}, {"episode": 4}),
                         [f"{self.SAGA}: S01E04 is not on TMDB"])

    def test_titles_are_compared_as_they_would_be_in_file_names(self):
        self.assertEqual(self.names_problems(**only(FILM, title=" Example  Saga Afterglow ")), [])

    def test_each_season_is_fetched_once(self):
        # Three files of the plan are in season 1, and season 00 is TMDB's season 0.
        self.names_problems()
        self.assertEqual(sorted(path for path, _, _ in self.asked), [
            "/3/movie/22222", "/3/tv/11111", "/3/tv/11111/season/0", "/3/tv/11111/season/1"])

    def test_an_id_tmdb_does_not_have_leaves_the_other_titles_checked(self):
        self.assertEqual(
            self.names_problems(titles=[{**SERIES, "tmdb_id": 999}, {**FILM, "year": 2007}]), [
                "Example Saga (2002) [tmdbid-999]: the ID is not on TMDB",
                "Example Saga: Afterglow (2007) [tmdbid-22222]: the year on TMDB is 2006"])
        self.assertEqual(
            self.names_problems(titles=[{**FILM, "tmdb_id": 999}, {**SERIES, "year": 2003}]), [
                "Example Saga: Afterglow (2006) [tmdbid-999]: the ID is not on TMDB",
                "Example Saga (2003) [tmdbid-11111]: the year on TMDB is 2002"])

    def test_a_season_tmdb_does_not_have_leaves_the_other_seasons_checked(self):
        del self.replies["/3/tv/11111/season/1"]
        self.replies["/3/tv/11111/season/0"] = season_reply(3)
        self.assertEqual(self.names_problems(), [
            f"{self.SAGA}: season 1 is not on TMDB",
            f"{self.SAGA}: S00E04 is not on TMDB"])

    def test_a_lookup_that_fails_stops_the_check(self):
        working = dict(self.replies)
        for path in ("/3/tv/11111", "/3/tv/11111/season/1", "/3/movie/22222"):
            for status, message in ((401, "rejected"), (429, "too many"), (500, "status 500")):
                with self.subTest(path=path, status=status):
                    self.replies = {**working, path: status}
                    with self.assertRaisesRegex(organize.OrganizeError, message):
                        self.names_problems()

    def test_a_year_tmdb_does_not_give_never_matches(self):
        for case, reply in (("empty", {**SERIES_REPLY, "first_air_date": ""}),
                            ("null", {**SERIES_REPLY, "first_air_date": None}),
                            ("absent", without(SERIES_REPLY, "first_air_date"))):
            with self.subTest(case):
                self.replies["/3/tv/11111"] = reply
                self.assertEqual(self.names_problems(),
                                 [f"{self.SAGA}: the year on TMDB is -"])

    def test_a_title_from_tmdb_stays_on_one_line(self):
        self.replies["/3/tv/11111"] = {**SERIES_REPLY, "name": "Other\nSaga\x1b[2J"}
        self.assertEqual(self.names_problems(),
                         [f"{self.SAGA}: the title on TMDB is Other\\nSaga\\x1b[2J"])


class TmdbCommandTest(TmdbSandbox):
    def test_search_prints_a_line_for_each_title(self):
        self.assertEqual(self.output_of("tmdb", "search-tv", "Saga"),
                         ["11111  Example Saga  例 Saga  2002"])
        self.assertEqual(self.output_of("tmdb", "search-movie", "Saga", "--year", "2006"),
                         ["22222  Example Saga: Afterglow  例 Saga 残照  2006"])
        self.assertEqual(self.asked[-1][1]["primary_release_year"], "2006")
        self.replies["/3/search/tv"] = {"results": [SERIES_REPLY, {**SERIES_REPLY, "id": 33333}]}
        self.assertEqual(self.output_of("tmdb", "search-tv", "Saga", "--year", "2002"), [
            "11111  Example Saga  例 Saga  2002", "33333  Example Saga  例 Saga  2002"])
        self.assertEqual(self.asked[-1][1]["first_air_date_year"], "2002")

    def test_a_search_that_finds_nothing_says_so(self):
        self.replies["/3/search/tv"] = {"results": []}
        self.assertEqual(self.output_of("tmdb", "search-tv", "Nothing"), ["no results"])

    def test_a_query_that_is_not_utf_8_is_refused_before_any_request(self):
        # \udcff is how Python passes on the byte 0xff of a command line.
        for lookup in ("search-tv", "search-movie"):
            with self.subTest(lookup):
                self.assertEqual(self.error_of("tmdb", lookup, "Saga \udcff"),
                                 "error: the search query is not UTF-8: Saga \\udcff\n")
        self.assertEqual(self.asked, [])

    def test_series_prints_its_title_then_each_season_with_its_episode_count(self):
        [found] = self.output_of("tmdb", "search-tv", "Saga")
        self.assertEqual(self.output_of("tmdb", "series", "11111"),
                         [found, "season 0  episodes: 4", "season 1  episodes: 3"])
        self.replies["/3/tv/11111"] = {**SERIES_REPLY, "seasons": []}
        self.assertEqual(self.output_of("tmdb", "series", "11111"), [found])

    def test_season_prints_each_episode(self):
        self.replies["/3/tv/11111/season/1"] = season_reply(2)
        self.assertEqual(self.output_of("tmdb", "season", "11111", "1"),
                         ["1  Part 1  2002-10-05  24", "2  Part 2  2002-10-05  24"])

    def test_movie_prints_the_film(self):
        self.assertEqual(self.output_of("tmdb", "movie", "22222"),
                         ["22222  Example Saga: Afterglow  例 Saga 残照  2006"])

    def test_what_tmdb_leaves_empty_is_a_dash(self):
        self.replies["/3/tv/11111/season/0"] = {"episodes": [
            {"episode_number": 0, "name": "", "air_date": "", "runtime": None},
            {"episode_number": 1}]}
        self.assertEqual(self.output_of("tmdb", "season", "11111", "0"),
                         ["0  -  -  -", "1  -  -  -"])
        self.replies["/3/movie/22222"] = {
            "id": 22222, "title": "Example Film", "original_title": "", "release_date": ""}
        self.assertEqual(self.output_of("tmdb", "movie", "22222"), ["22222  Example Film  -  -"])

    def test_values_from_tmdb_are_escaped(self):
        self.replies["/3/movie/22222"] = {
            **FILM_REPLY, "title": "a\n22222  b", "original_title": "c\x1b[2J",
            "release_date": "\u202e006"}
        self.assertEqual(self.output_of("tmdb", "movie", "22222"),
                         [r"22222  a\n22222  b  c\x1b[2J  \u202e006"])

    def test_a_token_problem_is_one_line(self):
        self.save_token(f"{TOKEN}\n", 0o644)
        line = self.error_of("tmdb", "movie", "22222")
        self.assertIn(str(self.config.tmdb_token), line)
        self.assertNotIn(TOKEN, line)

    def test_lookups_leave_the_saved_state_alone(self):
        for argv in (("search-tv", "Saga"), ("search-movie", "Saga"), ("series", "11111"),
                     ("season", "11111", "1"), ("movie", "22222")):
            self.output_of("tmdb", *argv)
        self.assertFalse(self.config.state.exists())

    def test_the_skills_form_for_a_name_that_starts_with_a_dash(self):
        ignoring, searching = map(shlex.split, re.findall(
            r"^organize\.py (.* -- '.*')$", SKILL.read_text(encoding="utf-8"), re.MULTILINE))
        name, query = ignoring[-1], searching[-1]
        self.assertEqual((name[0], query[0]), ("-", "-"))
        self.add_download(name, {name: b"data"})
        self.assertEqual(self.output_of(*ignoring), [f"ignored: {name}"])
        self.assertIn(f"ignored      {name}", self.output_of("list", "--all"))
        self.output_of(*searching)
        route, parameters, _ = self.asked[-1]
        self.assertEqual((route, parameters["query"], parameters["first_air_date_year"]),
                         ("/3/search/tv", query, searching[searching.index("--year") + 1]))


class ListingSandbox(ApplySandbox):
    """Renders reviews with no problems to report."""

    def review(self, full=False, **overrides) -> str:
        return organize.render_review(self.load(**overrides), self.config, [], full)

    def code(self, **overrides) -> str:
        plan = self.load(**overrides)
        return organize.review_code(plan, organize.plan_links(plan, self.config))


class CollapsingTest(ListingSandbox):
    """Which lines of a season a review prints, and which it leaves to their neighbours."""

    def lines(self, files, full=False) -> list[str]:
        """The file lines of a review of one series, from a download of just these files."""
        name = f"season {len(self.torrents)}"
        self.add_download(name, {file["source"]: b"data" for file in files})
        review = self.review(full, download=name, skipped=[], **only(SERIES, files=files))
        return [line.removeprefix("  ") for line in review.splitlines() if line.startswith("  ")]

    def assert_listed(self, files, *expected):
        self.assertEqual(self.lines(files), list(expected))

    def test_a_run_of_three_or_more_shows_its_ends(self):
        self.assert_listed(numbered("Show 01.mkv", "Show 02.mkv"),
                           "S01E01.mkv  <-  Show 01.mkv", "S01E02.mkv  <-  Show 02.mkv")
        self.assert_listed(numbered("Show 01.mkv", "Show 02.mkv", "Show 03.mkv"),
                           "S01E01.mkv  <-  Show 01.mkv", "...", "S01E03.mkv  <-  Show 03.mkv")

    def test_full_collapses_no_run(self):
        self.assertEqual(self.lines(numbered("Show 1.mkv", "Show 2.mkv", "Show 3.mkv"), full=True), [
            "S01E01.mkv  <-  Show 1.mkv", "S01E02.mkv  <-  Show 2.mkv",
            "S01E03.mkv  <-  Show 3.mkv"])

    def test_every_number_stays_the_same_or_rises_by_one(self):
        for case, sources in {
            "digits that roll over": ("Show 09.mkv", "Show 10.mkv", "Show 11.mkv"),
            "no leading zero": ("Show 9.mkv", "Show 10.mkv", "Show 11.mkv"),
            "a number that stays": ("Show 2 - 01.mkv", "Show 2 - 02.mkv", "Show 2 - 03.mkv"),
            "two numbers that rise": ("Disc 1 - 01.mkv", "Disc 2 - 02.mkv", "Disc 3 - 03.mkv"),
            "folders that count along": ("1/Show 01.mkv", "2/Show 02.mkv", "3/Show 03.mkv"),
        }.items():
            with self.subTest(case):
                self.assert_listed(numbered(*sources), f"S01E01.mkv  <-  {sources[0]}", "...",
                                   f"S01E03.mkv  <-  {sources[2]}")

    def test_the_same_numbers_rise_all_through_a_run(self):
        # Else the lines left out could not be guessed from the two that are printed.
        for case, sources in {
            "another number takes over": ("1-01.mkv", "1-02.mkv", "2-02.mkv"),
            "one of two stops": ("Disc 1 - 01.mkv", "Disc 2 - 02.mkv", "Disc 2 - 03.mkv"),
            "a second one joins": ("Disc 1 - 01.mkv", "Disc 1 - 02.mkv", "Disc 2 - 03.mkv"),
        }.items():
            with self.subTest(case):
                self.assert_listed(numbered(*sources), *(
                    f"S01E0{number}.mkv  <-  {source}"
                    for number, source in enumerate(sources, 1)))
        with self.subTest("the files after the change make a run of their own"):
            self.assert_listed(
                numbered("1-01.mkv", "1-02.mkv", "2-02.mkv", "3-02.mkv", "4-02.mkv"),
                "S01E01.mkv  <-  1-01.mkv", "S01E02.mkv  <-  1-02.mkv",
                "S01E03.mkv  <-  2-02.mkv", "...", "S01E05.mkv  <-  4-02.mkv")

    def test_a_number_that_jumps_by_two_is_printed(self):
        self.assert_listed(
            numbered("Show 01.mkv", "Show 02.mkv", "Show 03.mkv", "Show 05.mkv", "Show 06.mkv",
                     "Show 07.mkv"),
            "S01E01.mkv  <-  Show 01.mkv", "...", "S01E03.mkv  <-  Show 03.mkv",
            "S01E04.mkv  <-  Show 05.mkv", "...", "S01E06.mkv  <-  Show 07.mkv")
        self.assert_listed(
            numbered("Disc 1 - 01.mkv", "Disc 3 - 02.mkv", "Disc 5 - 03.mkv"),
            "S01E01.mkv  <-  Disc 1 - 01.mkv", "S01E02.mkv  <-  Disc 3 - 02.mkv",
            "S01E03.mkv  <-  Disc 5 - 03.mkv")

    def test_a_gap_in_the_episodes_is_printed(self):
        files = [{"source": f"Show {index}.mkv", "season": 1, "episode": episode}
                 for index, episode in enumerate((1, 2, 3, 5, 6, 7), 1)]
        self.assert_listed(
            files,
            "S01E01.mkv  <-  Show 1.mkv", "...", "S01E03.mkv  <-  Show 3.mkv",
            "S01E05.mkv  <-  Show 4.mkv", "...", "S01E07.mkv  <-  Show 6.mkv")

    def test_a_changed_extension_is_printed(self):
        self.assert_listed(
            numbered("Show 1.mkv", "Show 2.mkv", "Show 3.mkv", "Show 4.mp4", "Show 5.mp4",
                     "Show 6.mp4"),
            "S01E01.mkv  <-  Show 1.mkv", "...", "S01E03.mkv  <-  Show 3.mkv",
            "S01E04.mp4  <-  Show 4.mp4", "...", "S01E06.mp4  <-  Show 6.mp4")

    def test_a_language_tag_on_one_video_is_printed(self):
        files = numbered(*(f"Show {number}.mkv" for number in range(1, 6)))
        files[2]["suffix"] = ".en"
        self.assert_listed(
            files,
            "S01E01.mkv  <-  Show 1.mkv", "S01E02.mkv  <-  Show 2.mkv",
            "S01E03.en.mkv  <-  Show 3.mkv",
            "S01E04.mkv  <-  Show 4.mkv", "S01E05.mkv  <-  Show 5.mkv")

    def test_a_file_holding_two_episodes_never_collapses(self):
        files = [{"source": f"Show {index}.mkv", "season": 1, "episode": episode}
                 for index, episode in enumerate((1, 2, 3, 4, 6, 7, 8), 1)]
        files[3]["episode_end"] = 5
        self.assert_listed(
            files,
            "S01E01.mkv  <-  Show 1.mkv", "...", "S01E03.mkv  <-  Show 3.mkv",
            "S01E04-E05.mkv  <-  Show 4.mkv",
            "S01E06.mkv  <-  Show 5.mkv", "...", "S01E08.mkv  <-  Show 7.mkv")

    def test_names_that_differ_in_more_than_numbers_are_printed(self):
        self.assert_listed(
            numbered("Show 01.mkv", "Show 02.mkv", "Show 03v2.mkv", "Show 04.mkv", "Show 05.mkv",
                     "Show 06.mkv"),
            "S01E01.mkv  <-  Show 01.mkv", "S01E02.mkv  <-  Show 02.mkv",
            "S01E03.mkv  <-  Show 03v2.mkv",
            "S01E04.mkv  <-  Show 04.mkv", "...", "S01E06.mkv  <-  Show 06.mkv")

    def test_names_in_which_no_number_rises_are_all_printed(self):
        self.assert_listed(
            numbered("Show [1A2B3C4D].mkv", "Show [2B3C4D5E].mkv", "Show [3C4D5E6F].mkv"),
            "S01E01.mkv  <-  Show [1A2B3C4D].mkv", "S01E02.mkv  <-  Show [2B3C4D5E].mkv",
            "S01E03.mkv  <-  Show [3C4D5E6F].mkv")

    def test_checksum_tags_still_collapse(self):
        self.assert_listed(
            numbered("Show 01 [8F2C11AA].mkv", "Show 02 [00000000].mkv", "Show 03 [9e1d42b7].mkv"),
            "S01E01.mkv  <-  Show 01 [8F2C11AA].mkv", "...",
            "S01E03.mkv  <-  Show 03 [9e1d42b7].mkv")

    def test_break_in_run_is_printed(self):
        # Episodes 6 and 7 are swapped, subtitles and all.
        files = long_files([1, 2, 3, 4, 5, 7, 6, 8, 9, 10, 11, 12])
        self.assert_listed(
            files,
            f"S01E01.mkv  <-  {long_name(1)}.mkv", "...", f"S01E05.mkv  <-  {long_name(5)}.mkv",
            f"S01E06.mkv  <-  {long_name(7)}.mkv", f"S01E07.mkv  <-  {long_name(6)}.mkv",
            f"S01E08.mkv  <-  {long_name(8)}.mkv", "...", f"S01E12.mkv  <-  {long_name(12)}.mkv",
            *retagged(12, 12))

    def test_mismatched_subtitle_is_printed(self):
        files = long_files()
        files[7] = {**files[7], "source": f"{long_name(4)}.sc.ass"}  # episode 3's
        self.assert_listed(
            files,
            f"S01E01.mkv  <-  {long_name(1)}.mkv", f"S01E02.mkv  <-  {long_name(2)}.mkv",
            f"S01E03.mkv  <-  {long_name(3)}.mkv",
            f"S01E03.zh-Hans.ass  <-  {long_name(4)}.sc.ass",
            f"S01E04.mkv  <-  {long_name(4)}.mkv", "...", f"S01E12.mkv  <-  {long_name(12)}.mkv",
            *retagged(11, 12))

    def test_no_run_passes_over_a_video_with_a_line_below_it(self):
        files = long_files()
        files[16] = {**files[16], "source": f"{long_name(7)}.sc.ass"}  # episode 6's
        self.assert_listed(
            files,
            f"S01E01.mkv  <-  {long_name(1)}.mkv", "...", f"S01E05.mkv  <-  {long_name(5)}.mkv",
            f"S01E06.mkv  <-  {long_name(6)}.mkv",
            f"S01E06.zh-Hans.ass  <-  {long_name(7)}.sc.ass",
            f"S01E07.mkv  <-  {long_name(7)}.mkv", "...", f"S01E12.mkv  <-  {long_name(12)}.mkv",
            *retagged(11, 12))

    def test_a_subtitle_or_audio_line_is_left_out_only_if_named_after_its_video(self):
        for case, video, other, suffix, printed in (
            ("the same name", "Show 1.mkv", "Show 1.ass", "", False),
            ("with a tag", "Show 1.mkv", "Show 1.sc.ass", ".sc", False),
            ("a tag in another case", "Show 1.mkv", "Show 1.SC.ass", ".sc", False),
            ("in the same folder", "SP/Show 1.mkv", "SP/Show 1.ass", "", False),
            ("audio", "Show 1.mkv", "Show 1.mka", "", False),
            # A tag the plan does not keep as it is can hide a mix up.
            ("a dropped tag", "Show 1.mkv", "Show 1.sc.ass", "", True),
            ("an added tag", "Show 1.mkv", "Show 1.ass", ".sc", True),
            ("a renamed tag", "Show 1.mkv", "Show 1.chs.ass", ".sc", True),
            ("a longer number", "Show 1.mkv", "Show 10.ass", "", True),
            ("the video's name in another case", "Show 1.mkv", "show 1.ass", "", True),
            ("in another folder", "Show 1.mkv", "Subs/Show 1.ass", "", True),
            ("outside the video's folder", "SP/Show 1.mkv", "Show 1.ass", "", True),
            ("part of the name", "Show 1.x.mkv", "Show 1.ass", "", True),
            ("audio of another file", "Show 1.mkv", "Show 2.mka", "", True),
            ("a tag naming a script", "Show 05.mkv", "Show 05.zh-Hans.ass", ".zh-Hans", False),
            ("after a video extension with a digit", "Show 05.mp4", "Show 05.ass", "", False),
            # A half episode such as 05.5 is not a tag on episode 05, so any digit
            # after the video's name keeps the line, at the price of a tag like es-419.
            ("a half episode", "Show 05.mkv", "Show 05.5.ass", "", True),
            ("a half episode with a tag", "Show 05.mkv", "Show 05.5.sc.ass", "", True),
            ("a half episode's audio", "Show 05.mkv", "Show 05.5.mka", "", True),
            ("a number after the tag", "Show 05.mkv", "Show 05.sc.2.ass", "", True),
            ("a tag holding a digit", "Show 05.mkv", "Show 05.es-419.ass", "", True),
            ("a half episode planned as a tag", "Show 05.mkv", "Show 05.5.ass", ".5", True),
            ("a planned tag holding a digit", "Show 05.mkv", "Show 05.es-419.ass", ".es-419", True),
        ):
            with self.subTest(case):
                extension = Path(other).suffix
                tag = suffix.replace(".sc", ".zh-Hans")  # as the library writes it
                if printed:
                    after_video = [f"S01E01{tag}{extension}  <-  {other}"]
                elif tag != suffix:
                    after_video = [f"{tag}{extension}  <-  {other.removeprefix('Show 1')}    1 file"]
                else:
                    after_video = []
                self.assert_listed(
                    [*numbered(video),
                     {"source": other, "season": 1, "episode": 1, "suffix": suffix}],
                    f"S01E01{Path(video).suffix}  <-  {video}", *after_video)

    def test_swapped_subtitle_languages_are_printed(self):
        files = long_files(range(1, 5))
        sc, tc = files[4], files[5]  # episode 2's
        files[4:6] = {**sc, "source": tc["source"]}, {**tc, "source": sc["source"]}
        self.assert_listed(
            files,
            f"S01E01.mkv  <-  {long_name(1)}.mkv", f"S01E02.mkv  <-  {long_name(2)}.mkv",
            f"S01E02.zh-Hans.ass  <-  {long_name(2)}.tc.ass",
            f"S01E02.zh-Hant.ass  <-  {long_name(2)}.sc.ass",
            f"S01E03.mkv  <-  {long_name(3)}.mkv", f"S01E04.mkv  <-  {long_name(4)}.mkv",
            *retagged(3, 3))

    def test_another_videos_subtitle_is_printed(self):
        self.assert_listed(
            [*numbered("Saga.mkv", "Saga.Afterglow.mkv"),
             {"source": "Saga.Afterglow.ass", "season": 1, "episode": 1}],
            "S01E01.mkv  <-  Saga.mkv", "S01E01.ass  <-  Saga.Afterglow.ass",
            "S01E02.mkv  <-  Saga.Afterglow.mkv")

    def test_a_subtitle_of_other_episodes_than_the_video_is_printed(self):
        # Named after the video, so only the numbers tell them apart.
        video = {"source": "Show.mkv", "season": 1, "episode": 2, "episode_end": 3}
        video_line = "S01E02-E03.mkv  <-  Show.mkv"
        for numbers, expected in (
            ({"season": 1, "episode": 2}, ["S01E02.ass  <-  Show.ass", video_line]),
            ({"season": 1, "episode": 3}, [video_line, "S01E03.ass  <-  Show.ass"]),
            ({"season": 2, "episode": 2, "episode_end": 3},
             [video_line, "S02E02-E03.ass  <-  Show.ass"]),
        ):
            with self.subTest(numbers):
                self.assert_listed([video, {"source": "Show.ass", **numbers}], *expected)

    def test_subtitles_without_a_video_never_collapse(self):
        self.assert_listed(
            numbered("Show 1.ass", "Show 2.ass", "Show 3.ass"),
            "S01E01.ass  <-  Show 1.ass", "S01E02.ass  <-  Show 2.ass",
            "S01E03.ass  <-  Show 3.ass")

    def test_every_line_is_printed_when_two_videos_share_an_episode(self):
        files = [{"source": source, "season": 1, "episode": 1}
                 for source in ("a.mkv", "a.ass", "b.mkv")]
        self.assert_listed(
            files,
            "S01E01.mkv  <-  a.mkv", "S01E01.mkv  <-  b.mkv", "S01E01.ass  <-  a.ass")

    def test_a_planned_file_of_another_kind_is_printed(self):
        files = [{"source": source, "season": 1, "episode": 1}
                 for source in ("Show.mkv", "Show.nfo")]
        self.assert_listed(files, "S01E01.mkv  <-  Show.mkv", "S01E01.nfo  <-  Show.nfo")

    def test_tags_written_differently_are_summed_up_under_the_files(self):
        self.assert_listed(
            long_files(range(1, 4)),
            f"S01E01.mkv  <-  {long_name(1)}.mkv", "...", f"S01E03.mkv  <-  {long_name(3)}.mkv",
            ".zh-Hans.ass  <-  .sc.ass    3 files", ".zh-Hant.ass  <-  .tc.ass    3 files")

    def test_there_is_a_line_for_each_pair_of_endings_in_order(self):
        files = [
            *numbered("Show 1.mkv", "Show 2.mkv"),
            {"source": "Show 1.tc.ass", "season": 1, "episode": 1, "suffix": ".tc"},
            {"source": "Show 1.chs.mka", "season": 1, "episode": 1, "suffix": ".chs"},
            {"source": "Show 2.SC.ASS", "season": 1, "episode": 2, "suffix": ".sc"},
            {"source": "Show 2.sc.forced.ass", "season": 1, "episode": 2, "suffix": ".sc.forced"}]
        self.assert_listed(
            files,
            "S01E01.mkv  <-  Show 1.mkv", "S01E02.mkv  <-  Show 2.mkv",
            ".zh-Hans.ass  <-  .SC.ASS    1 file",
            ".zh-Hans.forced.ass  <-  .sc.forced.ass    1 file",
            ".zh-Hans.mka  <-  .chs.mka    1 file",
            ".zh-Hant.ass  <-  .tc.ass    1 file")

    def test_a_tag_the_plan_renames_keeps_its_line_and_is_not_summed_up(self):
        self.assert_listed(
            [*numbered("Show 1.mkv"),
             {"source": "Show 1.chs.ass", "season": 1, "episode": 1, "suffix": ".sc"},
             {"source": "Show 1.tc.ass", "season": 1, "episode": 1, "suffix": ".tc"}],
            "S01E01.mkv  <-  Show 1.mkv", "S01E01.zh-Hans.ass  <-  Show 1.chs.ass",
            ".zh-Hant.ass  <-  .tc.ass    1 file")

    def test_a_file_that_keeps_its_ending_is_not_summed_up(self):
        # A difference in case alone is no change of tag.
        for case, suffix, ending in (("an English season", ".en", ".en.srt"),
                                     ("a tag in another case", ".en", ".EN.srt"),
                                     ("an extension in another case", "", ".SRT")):
            with self.subTest(case):
                files = [file for number in (1, 2, 3) for file in (
                    {"source": f"Show {number}.mkv", "season": 1, "episode": number},
                    {"source": f"Show {number}{ending}", "season": 1, "episode": number,
                     "suffix": suffix})]
                self.assert_listed(
                    files, "S01E01.mkv  <-  Show 1.mkv", "...", "S01E03.mkv  <-  Show 3.mkv")

    def test_a_full_review_gives_every_file_its_line_and_sums_up_nothing(self):
        self.assertEqual(self.lines(long_files(range(1, 4)), full=True), [
            line for number in (1, 2, 3) for line in (
                f"S01E0{number}.mkv  <-  {long_name(number)}.mkv",
                f"S01E0{number}.zh-Hans.ass  <-  {long_name(number)}.sc.ass",
                f"S01E0{number}.zh-Hant.ass  <-  {long_name(number)}.tc.ass")])


class ReviewLayoutTest(ListingSandbox):
    """What a review says besides which file becomes which."""

    def test_sections_follow_the_plan_then_the_seasons_then_the_episodes(self):
        self.add_download("mixed", {name: b"data" for name in ("f.mkv", "a.mkv", "b.mkv", "s.mkv")})
        (self.config.libraries["movies"] / "Old Name (2006) [tmdbid-22222]").mkdir()
        overrides = {"download": "mixed", "skipped": [], "titles": [
            {**FILM, "files": [{"source": "f.mkv"}]},
            {**SERIES, "files": [{"source": "b.mkv", "season": 1, "episode": 2},
                                 {"source": "s.mkv", "season": 0, "episode": 1},
                                 {"source": "a.mkv", "season": 1, "episode": 1}]}]}
        self.assertEqual(self.review(**overrides), "\n".join([
            "mixed  ->  2 titles",
            "",
            "movies/Old Name (2006) [tmdbid-22222]/    1 film",
            "  Old Name (2006) [tmdbid-22222].mkv  <-  f.mkv",
            "",
            f"{SAGA_FOLDER}/Season 00/    1 episode",
            "  S00E01.mkv  <-  s.mkv",
            "",
            f"{SAGA_FOLDER}/Season 01/    2 episodes",
            "  S01E01.mkv  <-  a.mkv",
            "  S01E02.mkv  <-  b.mkv",
            "",
            f"Review code: {self.code(**overrides)}"]))

    def heading(self, title, *files) -> str:
        """The heading of the only section of a review of these files."""
        name = f"counted {len(self.torrents)}"
        self.add_download(name, {file["source"]: b"data" for file in files})
        review = self.review(download=name, skipped=[], **only(title, files=list(files)))
        self.assertEqual(review.splitlines()[0], f"{name}  ->  1 title")
        return review.splitlines()[2]

    def test_counts_say_what_each_section_adds(self):
        def of(source, episode=1, **more):
            return {"source": source, "season": 1, "episode": episode, **more}

        season = f"{SAGA_FOLDER}/Season 01/"
        for files, counts in (
            ([of("a.mkv")], "    1 episode"),
            ([of("a.mkv", episode_end=2)], "    2 episodes"),
            ([of("a.mkv"), of("a.ass"), of("a.mka")], "    1 episode, 1 subtitle, 1 audio file"),
            ([of("a.mkv"), of("b.mkv", 2, episode_end=3), of("a.ssa"), of("b.SRT", 2),
              of("a.mka"), of("b.MKA", 2)], "    3 episodes, 2 subtitles, 2 audio files"),
            ([of("a.ass"), of("b.ass", 2)], "    2 subtitles"),
            # An episode two videos would fill is one episode, however they overlap.
            ([of("a.mkv"), of("b.mkv")], "    1 episode"),
            ([of("a.mkv", episode_end=3), of("b.mkv", 2), of("c.mkv", 3, episode_end=4)],
             "    4 episodes"),
            ([of("a.nfo")], ""),
        ):
            with self.subTest(counts):
                self.assertEqual(self.heading(SERIES, *files), season + counts)
        self.assertEqual(self.heading(FILM, {"source": "a.mkv"}, {"source": "a.ass"}),
                         f"{FILM_FOLDER}/    1 film, 1 subtitle")

    def test_a_plan_with_no_titles_counts_none(self):
        review = self.review(titles=[], skipped=[])
        self.assertEqual(review.splitlines()[:3],
                         [PLAN["download"], "", "Other files not added: 9"])

    def test_skipped_files_are_counted_once_and_by_reason(self):
        self.add_download("extras", {name: b"data" for name in (
            "a.mkv", "menu/1.mkv", "menu/notes.txt", "menu/art/2.jpg", "x/特典.mkv", "x/other.mkv",
            "pv.mkv", "cover.jpg")})
        review = self.review(download="extras", **only(SERIES, files=[EPISODE]), skipped=[
            {"reason": "menus", "sources": ["menu/"]},
            {"reason": "not on TMDB", "sources": ["x/"]},
            {"reason": "previews", "sources": ["pv.mkv"]},
            {"reason": "menus", "sources": ["menu/1.mkv", "menu/art/"]},
            {"reason": "not on TMDB", "sources": ["pv.mkv"]}])
        self.assertEqual(review.split("\n\n")[2].splitlines(), [
            "Skipped (6): 3 menus, 2 not on TMDB, 1 previews",
            "  not on TMDB: x/",
            "  not on TMDB: pv.mkv",
            "Other files not added: 1"])

    def test_links_that_lead_nowhere_are_counted_and_symlinked_folders_are_not(self):
        self.add_download("links", {name: b"data" for name in ("a.mkv", "menu/1.mkv")})
        folder = self.config.downloads / "links"
        (self.home / "elsewhere").mkdir()
        for name in ("menu/2.mkv", "extra.mkv"):
            (folder / name).symlink_to("gone")
        for name in ("menu/art", "art"):
            (folder / name).symlink_to(self.home / "elsewhere")
        review = self.review(True, download="links", **only(SERIES, files=[EPISODE]),
                             skipped=[{"reason": "menus", "sources": ["menu/"]}])
        self.assertEqual(review.split("\n\n")[2].splitlines(), [
            "Skipped (2): 2 menus",
            "  menus: menu/1.mkv",
            "  menus: menu/2.mkv",
            "Other files not added: 1",
            "  extra.mkv"])

    def test_nothing_skipped_or_left_over_is_not_mentioned(self):
        self.add_download("Afterglow.mkv", {"Afterglow.mkv": b"data"})
        overrides = {"download": "Afterglow.mkv", "skipped": [], **only(FILM)}
        self.assertEqual(self.review(**overrides), "\n".join([
            "Afterglow.mkv  ->  1 title",
            "",
            f"{FILM_FOLDER}/    1 film",
            "  Example Saga Afterglow (2006) [tmdbid-22222].mkv  <-  Afterglow.mkv",
            "",
            f"Review code: {self.code(**overrides)}"]))

    def test_each_section_sums_up_its_own_tags(self):
        self.add_download("tagged", {name: b"data" for name in (
            "f.mkv", "f.cht.ass", "s.mkv", "s.chs.ass")})
        overrides = {"download": "tagged", "skipped": [], "titles": [
            {**FILM, "files": [{"source": "f.mkv"}, {"source": "f.cht.ass", "suffix": ".cht"}]},
            {**SERIES, "files": [
                {"source": "s.mkv", "season": 1, "episode": 1},
                {"source": "s.chs.ass", "season": 1, "episode": 1, "suffix": ".chs"}]}]}
        self.assertEqual(self.review(**overrides), "\n".join([
            "tagged  ->  2 titles",
            "",
            f"{FILM_FOLDER}/    1 film, 1 subtitle",
            "  Example Saga Afterglow (2006) [tmdbid-22222].mkv  <-  f.mkv",
            "  .zh-Hant.ass  <-  .cht.ass    1 file",
            "",
            f"{SAGA_FOLDER}/Season 01/    1 episode, 1 subtitle",
            "  S01E01.mkv  <-  s.mkv",
            "  .zh-Hans.ass  <-  .chs.ass    1 file",
            "",
            f"Review code: {self.code(**overrides)}"]))


class ReviewCommandTest(TmdbSandbox):
    def review_arguments(self, *flags, **overrides) -> tuple[str, ...]:
        return ("review", str(self.write_plan(**overrides)), *flags)

    def refused(self, *flags, **overrides) -> list[str]:
        """The lines of a review that finds problems, and so gives no code."""
        status, out, err = self.run_command(*self.review_arguments(*flags, **overrides))
        self.assertEqual((status, err), (1, ""), out)
        lines = out.splitlines()
        self.assertIn("Cannot apply yet:", lines)
        self.assertEqual([line for line in lines if line.startswith("Review code")], [])
        return lines

    def test_review_matches_sample(self):
        self.add_download(LONG_DOWNLOAD, LONG_FILES)
        self.replies["/3/tv/11111/season/1"] = season_reply(12)
        arguments = self.review_arguments(**LONG_PLAN)
        plan = organize.load_plan(Path(arguments[1]))
        code = organize.review_code(plan, organize.plan_links(plan, self.config))
        self.assertEqual(self.run_command(*arguments), (0, LONG_REVIEW.format(code=code), ""))

    def test_review_code_is_accepted_by_apply(self):
        path = str(self.write_plan())
        code = self.output_of("review", path)[-1].removeprefix("Review code: ")
        self.assertRegex(code, r"\A[0-9a-f]{8}\Z")
        self.output_of("apply", path, code)
        sources = [file["source"] for title in PLAN["titles"] for file in title["files"]]
        for source, destination in zip(sources, SAGA_LINKS, strict=True):
            self.assertTrue(os.path.samefile(self.saga / source, self.home / "watch" / destination))

    def test_full_prints_every_file(self):
        arguments = self.review_arguments("--full")
        code = self.apply_arguments()[2]
        self.assertEqual(self.output_of(*arguments), [
            f"{PLAN['download']}  ->  2 titles",
            "",
            f"{SAGA_FOLDER}/Season 00/    1 episode",
            "  S00E04.mkv  <-  SP/特典 01.mkv",
            "",
            f"{SAGA_FOLDER}/Season 01/    3 episodes, 1 subtitle",
            "  S01E01.mkv  <-  [Group] Example Saga [01].mkv",
            "  S01E01.zh-Hans.ass  <-  [Group] Example Saga [01].sc.ass",
            "  S01E02-E03.mkv  <-  [Group] Example Saga [02-03].mkv",
            "",
            f"{FILM_FOLDER}/    1 film",
            "  Example Saga Afterglow (2006) [tmdbid-22222].mkv  <-  Afterglow.mkv",
            "",
            "Skipped (1): 1 menus",
            "  menus: menu/menu 01.mkv",
            "Other files not added: 3",
            "  cover.jpg",
            "  fonts.zip",
            "  readme.txt",
            "",
            f"Review code: {code}"])

    def test_full_leaves_no_run_collapsed(self):
        self.add_download(LONG_DOWNLOAD, LONG_FILES)
        self.replies["/3/tv/11111/season/1"] = season_reply(12)
        lines = self.output_of(*self.review_arguments("--full", **LONG_PLAN))
        self.assertNotIn("  ...", lines)
        planned = [line.partition("  <-  ")[2] for line in lines if "  <-  " in line]
        self.assertEqual(planned, [*(file["source"] for file in long_files()), "Afterglow.mkv"])
        for line in ("  menus: menu/menu 01.mkv", "  menus: menu/menu 02.mkv",
                     "  not on TMDB: SP/特典 02.mkv", "  scans/02.jpg"):
            self.assertIn(line, lines)

    def test_problems_replace_the_code(self):
        self.add_saga(complete=False)
        arguments = self.review_arguments(questions=["Special or film?"])
        status, out, err = self.run_command(*arguments)
        self.assertEqual((status, err), (1, ""))
        self.assertNotIn("Review code", out)
        self.assertNotIn(self.apply_arguments(questions=["Special or film?"])[2], out)
        lines = out.splitlines()
        self.assertIn("  S00E04.mkv  <-  SP/特典 01.mkv", lines)
        self.assertEqual(lines[-6:], [
            "Other files not added: 3",
            "",
            "? Special or film?",
            "Cannot apply yet:",
            "- open question: Special or film?",
            f"- {PLAN['download']} is not finished downloading"])

    def test_problems_with_the_files_and_with_the_names_are_joined(self):
        self.add_saga(complete=False)
        lines = self.refused(titles=[SERIES, {**FILM, "year": 2007}])
        self.assertEqual(lines[-3:], [
            "Cannot apply yet:",
            f"- {PLAN['download']} is not finished downloading",
            "- Example Saga: Afterglow (2007) [tmdbid-22222]: the year on TMDB is 2006"])

    def test_a_tmdb_failure_is_one_more_problem(self):
        self.add_saga(complete=False)
        closed = socket.socket()
        self.addCleanup(closed.close)
        closed.bind(("127.0.0.1", 0))  # held but not listening, so connecting is refused
        working, config = dict(self.replies), self.config
        refused_url = f"http://127.0.0.1:{closed.getsockname()[1]}"

        def break_the_token():
            self.save_token(f"{TOKEN}\n", 0o644)

        def reject_the_token():
            self.replies["/3/tv/11111"] = 401

        def limit_the_rate():
            self.replies["/3/movie/22222"] = 429

        def cut_the_network():
            self.config = dataclasses.replace(config, tmdb_url=refused_url)

        for break_tmdb, problem in (
            (break_the_token, "is open to other users"),
            (reject_the_token, "TMDB rejected the token"),
            (limit_the_rate, "TMDB lookup of film 22222 failed: too many requests"),
            (cut_the_network, "Connection refused"),
        ):
            with self.subTest(break_tmdb.__name__):
                self.replies, self.config = dict(working), config
                self.save_token(f"{TOKEN}\n")
                break_tmdb()
                lines = self.refused()
                self.assertIn("  S00E04.mkv  <-  SP/特典 01.mkv", lines)
                header = lines.index("Cannot apply yet:")
                unfinished, failure = lines[header + 1:]
                self.assertEqual(unfinished, f"- {PLAN['download']} is not finished downloading")
                self.assertIn(problem, failure)
                self.assertTrue(failure.startswith("- "), failure)
                self.assertNotIn(TOKEN, "\n".join(lines))

    def test_name_problems_found_before_a_failed_lookup_are_kept(self):
        wrong_year = "- Example Saga (2003) [tmdbid-11111]: the year on TMDB is 2002"
        limited = "failed: too many requests, try again later"
        titles = [{**SERIES, "year": 2003}, FILM]
        with self.subTest("a later title"):
            self.replies["/3/movie/22222"] = 429
            self.assertEqual(self.refused(titles=titles)[-3:], [
                "Cannot apply yet:", wrong_year, f"- TMDB lookup of film 22222 {limited}"])
        with self.subTest("a later season of the same title"):
            # Season 1 is looked up before season 0, as the plan names it first.
            self.replies["/3/tv/11111/season/1"] = season_reply(2)
            self.replies["/3/tv/11111/season/0"] = 429
            self.assertEqual(self.refused(titles=titles)[-4:], [
                "Cannot apply yet:", wrong_year,
                "- Example Saga (2003) [tmdbid-11111]: S01E03 is not on TMDB",
                f"- TMDB lookup of season 0 of series 11111 {limited}"])

    def test_unreachable_rtorrent_stops_the_review(self):
        self.config = dataclasses.replace(self.config, rtorrent_socket=Path("missing.sock"))
        self.assertIn("rtorrent", self.error_of(*self.review_arguments()))

    def test_without_the_download_or_a_library_there_is_no_listing(self):
        self.assertEqual(self.refused(download="Mistyped", questions=["Which?"]), [
            "Mistyped  ->  2 titles",
            "",
            "? Which?",
            "Cannot apply yet:",
            "- open question: Which?",
            "- missing from the downloads folder: Mistyped"])
        self.config.libraries["movies"].rmdir()
        for flags in ((), ("--full",)):
            with self.subTest(flags):
                self.assertEqual(self.refused(*flags, allow_untracked=True), [
                    f"{PLAN['download']}  ->  2 titles",
                    UNCONFIRMED,
                    "",
                    "Cannot apply yet:",
                    f"- the movies library is missing: {self.config.libraries['movies']}"])

    def test_a_plan_with_problem_files_is_still_listed(self):
        for case, files in {
            "a source that is not there": [{**EPISODE, "source": "gone.mkv"}],
            "a source too long for a name": [{**EPISODE, "source": f"{'a' * 300}.mkv"}],
            "far more episodes than there are": [
                {**EPISODE, "source": "Afterglow.mkv", "episode_end": 10**20}],
        }.items():
            with self.subTest(case):
                lines = self.refused(**only(SERIES, files=files))
                self.assertIn(f"  <-  {files[0]['source']}", "\n".join(lines))
        with self.subTest("a title too long for the filesystem"):
            lines = self.refused(**only(SERIES, title="长" * 90))
            self.assertIn("  S00E04.mkv  <-  SP/特典 01.mkv", lines)

    def test_a_download_name_too_long_for_the_filesystem_is_missing(self):
        name = "a" * 300
        plan = {"download": name, "skipped": [], **only(FILM, files=[{"source": name}])}
        self.assertIn(f"- missing from the downloads folder: {name}", self.refused(**plan))
        # apply works out the links before it checks the plan.
        self.assertIn("changed since",
                      self.error_of("apply", str(self.write_plan(**plan)), "00000000"))

    def test_numbers_too_long_to_read_do_not_continue_a_run(self):
        # No file can have such a name, so only a broken plan does. int() reads no more
        # than 4300 digits.
        sources = [f"Show {'1' * 4300}{number}.mkv" for number in (1, 2, 3)]
        lines = self.refused(**only(SERIES, files=numbered(*sources)))
        for number, source in enumerate(sources, 1):
            self.assertIn(f"  S01E0{number}.mkv  <-  {source}", lines)

    def test_allowed_untracked_download_is_flagged(self):
        self.add_saga(tracked=False)
        self.assertEqual(self.output_of(*self.review_arguments(allow_untracked=True))[1], UNCONFIRMED)
        # It is said whenever the plan allows it, and only then.
        self.add_saga()
        self.assertEqual(self.output_of(*self.review_arguments(allow_untracked=True))[1], UNCONFIRMED)
        self.assertNotIn(UNCONFIRMED, self.output_of(*self.review_arguments()))

    def test_control_characters_are_escaped(self):
        name = "a\nReview code: 00000000\x1b[2J.mkv"
        (self.saga / name).write_bytes(b"data")
        files = [*SERIES["files"], {"source": name, "season": 0, "episode": 1}]
        status, out, err = self.run_command(
            *self.review_arguments(titles=[{**SERIES, "files": files}, FILM]))
        self.assertEqual((status, err), (0, ""), out)
        self.assertNotIn("\x1b", out)
        self.assertIn("  S00E01.mkv  <-  a\\nReview code: 00000000\\x1b[2J.mkv\n", out)
        self.assertEqual(
            len([line for line in out.splitlines() if line.startswith("Review code")]), 1)

    def test_every_line_of_a_review_is_escaped(self):
        text = "x\nReview code: 00000000\x1b[2J"
        shown = r"x\nReview code: 00000000\x1b[2J"
        (self.saga / f"{text}.txt").write_bytes(b"data")
        lines = self.refused(
            "--full", questions=[text],
            titles=[{**SERIES, "title": f"Saga {text}",
                     "files": [{**EPISODE, "source": f"{text}.mkv"}]}, FILM],
            skipped=[{"reason": text, "sources": ["menu/"]}])
        self.assertNotIn("\x1b", "".join(lines))
        for line in (f"  S01E01.mkv  <-  {shown}.mkv", f"Skipped (1): 1 {shown}",
                     f"  {shown}: menu/menu 01.mkv", f"  {shown}.txt", f"? {shown}",
                     f"- open question: {shown}", f"- missing from the download: {shown}.mkv"):
            self.assertIn(line, lines)
        lines = self.refused(download=text, skipped=[{"reason": "not on TMDB", "sources": [text]}])
        self.assertEqual(lines[0], f"{shown}  ->  2 titles")
        self.assertIn(f"- missing from the downloads folder: {shown}", lines)
        (self.config.downloads / text).write_bytes(b"data")
        lines = self.refused(download=text, skipped=[{"reason": "not on TMDB", "sources": [text]}])
        self.assertIn(f"  not on TMDB: {shown}", lines)

    def test_only_the_check_holds_the_lock(self):
        self.write_record("20261227-093000", status="applying")
        held = []

        def note(opened):
            if os.path.basename(str(opened)) == "20261227-093000.json":
                held.append(("record read", self.lock_is_taken()))

        def film(sent):
            held.append(("TMDB asked", self.lock_is_taken()))
            return http_reply("200 OK", json.dumps(FILM_REPLY))

        self.before_each("open", note)
        self.replies["/3/movie/22222"] = film
        self.output_of(*self.review_arguments())
        self.assertEqual(held, [("record read", True), ("TMDB asked", False)])


if __name__ == "__main__":
    # A failure message can hold a file name that is not text.
    sys.stdout.reconfigure(errors="backslashreplace")
    unittest.main(testRunner=unittest.TextTestRunner(stream=sys.stdout))
