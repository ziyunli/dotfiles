#!/usr/bin/env python3
"""Tests for the script behind the organize-downloads skill."""
import dataclasses
import importlib.util
import json
import os
import sys
import tempfile
import unittest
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
        }
        for case, (overrides, message) in cases.items():
            with self.subTest(case):
                self.assert_refused(self.write_plan(**overrides), message)

    def test_unreadable_plans_are_refused(self):
        path = self.home / "plan.json"
        self.assert_refused(path, "cannot read the plan")
        for text, message in (("{", "not valid JSON"), ("[]", "plan must be an object"),
                              ("{}", "plan is missing download")):
            with self.subTest(text):
                path.write_text(text, encoding="utf-8")
                self.assert_refused(path, message)


if __name__ == "__main__":
    unittest.main(testRunner=unittest.TextTestRunner(stream=sys.stdout))
