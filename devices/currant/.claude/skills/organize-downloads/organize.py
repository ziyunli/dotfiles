"""Hardlink finished downloads into the Jellyfin library.

A JSON plan holds facts about each file: title, year, TMDB ID, season and
episode. The library paths are worked out here, so a plan never names a
destination.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import shlex
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xmlrpc.client
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from xml.parsers.expat import ExpatError

LIBRARY_KINDS = ("anime", "shows", "movies")
SERIES_KINDS = ("anime", "shows")  # both number their titles with TMDB's series IDs
# Video and subtitles in the formats that Jellyfin reads.
VIDEO_EXTENSIONS = frozenset((".mkv .mp4 .m4v .avi .mov .ts .m2ts .webm .wmv .3gp .asf .divx "
                              ".f4v .flv .iso .m2t .m2v .mk3d .mpe .mpeg .mpg .mts .ogm .ogv "
                              ".rm .rmvb .vob").split())
SUBTITLE_EXTENSIONS = frozenset(".ass .ssa .srt .vtt .sub .idx .sup .mks .smi .sami".split())
AUDIO_EXTENSIONS = frozenset((".mka",))  # external audio tracks
# Everything a plan must either link or skip: video, subtitles and external audio.
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS
# The Chinese subtitle tags of release groups, and what each is in the library. Jellyfin
# reads sc as Sardinian, and does not know tc, chs or cht.
LIBRARY_TAGS = {"sc": "zh-Hans", "chs": "zh-Hans", "tc": "zh-Hant", "cht": "zh-Hant"}
# The reason for skipping whose sources a review names, one by one.
NOT_ON_TMDB = "not on TMDB"
BATCH_STATUSES = ("applying", "applied", "undone")
# What became of a recorded link when it was to be removed. The two reasons for
# keeping a file are written for the owner.
REMOVED, GONE = "removed", "gone"
CHANGED, LAST_COPY = "changed since it was linked", "this is the last copy"
# Downloads in these states need nothing more, so list leaves them out unless asked.
HANDLED_STATES = ("organized", "ignored")
# Unicode categories of characters that are invisible or move the cursor: controls,
# formatting, surrogates, private use, unassigned, line and paragraph separators.
ESCAPED_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")
# The keys under which TMDB gives the name, original name and date of each kind it knows.
TMDB_TITLE_KEYS = {"tv": ("name", "original_name", "first_air_date"),
                   "movie": ("title", "original_title", "release_date")}
# The search parameter that keeps only the titles of one year.
TMDB_YEAR_PARAMETERS = {"tv": "first_air_date_year", "movie": "primary_release_year"}
# A date, which TMDB may leave empty, null or out altogether.
TMDB_DATE = (str, type(None))


class OrganizeError(Exception):
    """A problem that stops the run. The message is written for the owner."""


class NotOnTmdb(OrganizeError):
    """TMDB has nothing under the ID asked for."""


@dataclass(frozen=True)
class Config:
    downloads: Path
    libraries: dict[str, Path]
    state: Path
    rtorrent_socket: Path
    tmdb_token: Path
    tmdb_url: str = "https://api.themoviedb.org"
    tmdb_timeout: float = 20  # seconds to wait for TMDB

    @classmethod
    def from_home(cls, home: Path) -> "Config":
        return cls(
            downloads=home / "downloads",
            libraries={kind: home / "watch" / kind for kind in LIBRARY_KINDS},
            state=home / ".local/state/organize-downloads",
            rtorrent_socket=home / ".config/rtorrent/socket",
            tmdb_token=home / ".config/organize-downloads/tmdb-token",
        )


@dataclass(frozen=True)
class MediaFile:
    source: str  # relative to the download; equal to it for a single-file download
    season: int | None  # None for a film, as are episode and episode_end
    episode: int | None
    episode_end: int | None  # last episode, when one file holds several
    suffix: str  # language tag kept in front of the extension, such as ".sc"


@dataclass(frozen=True)
class Title:
    kind: str
    title: str
    year: int
    tmdb_id: int
    files: tuple[MediaFile, ...]


@dataclass(frozen=True)
class Skip:
    reason: str
    sources: tuple[str, ...]  # a trailing slash covers everything under a folder


@dataclass(frozen=True)
class Plan:
    download: str  # a top-level entry of the downloads folder
    titles: tuple[Title, ...]
    skipped: tuple[Skip, ...]
    questions: tuple[str, ...]
    allow_untracked: bool


@dataclass(frozen=True)
class Link:
    source: Path
    destination: Path
    title: Title
    file: MediaFile


@dataclass(frozen=True)
class Torrent:
    path: Path  # the file or folder that holds its data
    complete: bool


@dataclass(frozen=True)
class LinkRecord:
    source: str  # the file itself, never a symlink to it
    destination: str
    inode: int


@dataclass(frozen=True)
class Batch:
    """The record of one run of apply, which is what undo works from."""

    id: str  # when it was applied; names the record's file
    download: str
    status: str  # one of BATCH_STATUSES
    links: tuple[LinkRecord, ...]  # only those this run makes
    created_dirs: tuple[str, ...]


@dataclass(frozen=True)
class Download:
    name: str  # a top-level entry of the downloads folder
    state: str  # ignored, organized, ready, unfinished or untracked
    batch: str | None  # the latest batch of this download that is still applied


def clean_title(text: str) -> str:
    """The title as it can appear in a library file name."""
    spaced = " ".join(re.sub(r'[<>:"/\\|?*]', " ", text).split())
    # Jellyfin 12.4 ignores every path part that starts with a dot.
    return spaced.lstrip(". ")


def _fields(value, where, required, optional=()) -> dict:
    """A JSON object, refused if a key is missing or unknown."""
    if not isinstance(value, dict):
        raise OrganizeError(f"{where} must be an object")
    for key in value:
        if key not in required and key not in optional:
            raise OrganizeError(f"{where} has an unknown key: {key!r}")
    for key in required:
        if key not in value:
            raise OrganizeError(f"{where} is missing {key}")
    return value


def _items(value, where) -> list[tuple[object, str]]:
    """Each item of a JSON list, paired with its name for error messages."""
    if not isinstance(value, list):
        raise OrganizeError(f"{where} must be a list")
    return [(item, f"{where}[{index}]") for index, item in enumerate(value)]


def _text(value, where) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise OrganizeError(f"{where} must be text")
    return value


def _number(value, where, minimum) -> int:
    # An exact type check, because JSON true and false arrive as subclasses of int.
    if type(value) is not int or value < minimum:
        raise OrganizeError(f"{where} must be a whole number, {minimum} or more")
    return value


def _relative_path(value, where) -> str:
    """A path that cannot lead outside the folder it is relative to."""
    if any(part in ("", ".", "..") for part in _text(value, where).split("/")):
        # Quoted by hand, because repr spells out characters that real names hold.
        raise OrganizeError(f"{where} must be a plain relative path, not '{value}'")
    return value


def _media_file(value, where, kind) -> MediaFile:
    episode_keys = ("season", "episode", "episode_end")
    fields = _fields(value, where, ("source",), (*episode_keys, "suffix"))
    season = episode = episode_end = None
    if kind == "movies":
        for key in episode_keys:
            if key in fields:
                raise OrganizeError(f"{where}.{key} does not belong on a film")
    else:
        season = _number(fields.get("season"), f"{where}.season", 0)
        episode = _number(fields.get("episode"), f"{where}.episode", 0)
        if "episode_end" in fields:
            episode_end = _number(fields["episode_end"], f"{where}.episode_end", episode + 1)
    suffix = _text(fields.get("suffix", ""), f"{where}.suffix")
    if not re.fullmatch(r"(\.[A-Za-z0-9-]+)*", suffix):
        raise OrganizeError(f"{where}.suffix must look like .sc or .en.forced, not {suffix!r}")
    source = _relative_path(fields["source"], f"{where}.source")
    return MediaFile(source, season, episode, episode_end, suffix)


def _title(value, where) -> Title:
    fields = _fields(value, where, ("kind", "title", "year", "tmdb_id", "files"))
    kind = fields["kind"]
    if kind not in LIBRARY_KINDS:
        raise OrganizeError(f"{where}.kind must be one of {', '.join(LIBRARY_KINDS)}, not {kind!r}")
    title = _text(fields["title"], f"{where}.title")
    if not clean_title(title):
        raise OrganizeError(f"{where}.title has nothing left to use as a file name: {title!r}")
    return Title(
        kind=kind,
        title=title,
        year=_number(fields["year"], f"{where}.year", 1),
        tmdb_id=_number(fields["tmdb_id"], f"{where}.tmdb_id", 1),
        files=tuple(_media_file(item, name, kind)
                    for item, name in _items(fields["files"], f"{where}.files")),
    )


def _skipped_source(value, where) -> str:
    _relative_path(_text(value, where).removesuffix("/"), where)
    return value


def _skip(value, where) -> Skip:
    fields = _fields(value, where, ("reason", "sources"))
    return Skip(
        reason=_text(fields["reason"], f"{where}.reason"),
        sources=tuple(_skipped_source(item, name)
                      for item, name in _items(fields["sources"], f"{where}.sources")),
    )


def _titles(value) -> tuple[Title, ...]:
    """The plan's titles, each listed once."""
    titles = []
    listed = {}  # the kind each title is listed under
    for item, name in _items(value, "titles"):
        title = _title(item, name)
        # anime and shows share TMDB's series IDs, while films are numbered apart.
        # A series belongs in one library, and a title listed twice would change its
        # folder's name once the folder exists.
        key = (title.kind in SERIES_KINDS, title.tmdb_id)
        if key in listed:
            raise OrganizeError(f"{name}.tmdb_id {title.tmdb_id} is already listed under "
                                f"{listed[key]}; put all its files in one title")
        listed[key] = title.kind
        titles.append(title)
    return tuple(titles)


def load_plan(path: Path) -> Plan:
    """Read a plan file, refusing anything that is not a well-formed plan."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise OrganizeError(f"cannot read the plan: {_describe(error)}") from error
    except ValueError as error:
        raise OrganizeError(f"the plan {path} is not valid JSON: {error}") from error

    fields = _fields(data, "plan", ("download", "titles", "skipped", "questions", "allow_untracked"))
    download = _relative_path(fields["download"], "download")
    if "/" in download:
        raise OrganizeError(f"download must be one entry of the downloads folder, not '{download}'")
    allow_untracked = fields["allow_untracked"]
    if not isinstance(allow_untracked, bool):
        raise OrganizeError("allow_untracked must be true or false")
    return Plan(
        download=download,
        titles=_titles(fields["titles"]),
        skipped=tuple(_skip(item, name) for item, name in _items(fields["skipped"], "skipped")),
        questions=tuple(_text(item, name)
                        for item, name in _items(fields["questions"], "questions")),
        allow_untracked=allow_untracked,
    )


def _folder_with_id(library: Path, tmdb_id: int) -> str | None:
    """The name of the library folder that carries this TMDB ID, if there is one."""
    tag = f"[tmdbid-{tmdb_id}]"
    for entry in sorted(library.iterdir()):
        if tag in entry.name and entry.is_dir():
            return entry.name
    return None


def _title_folder(library: Path, title: Title) -> str:
    """The folder this title already has in the library, or the name for a new one."""
    return (_folder_with_id(library, title.tmdb_id)
            or f"{clean_title(title.title)} ({title.year}) [tmdbid-{title.tmdb_id}]")


def _library_ending(file: MediaFile) -> str:
    """The language tag and extension that end a file's library name."""
    tag = ".".join(LIBRARY_TAGS.get(part.lower(), part) for part in file.suffix.split("."))
    return tag + Path(file.source).suffix.lower()


def _library_path(folder: str, file: MediaFile) -> Path:
    """Where a file goes within its library, given the folder of its title."""
    ending = _library_ending(file)
    if file.season is None:
        return Path(folder, folder + ending)
    name = f"S{file.season:02d}E{file.episode:02d}"
    if file.episode_end is not None:
        name += f"-E{file.episode_end:02d}"
    return Path(folder, f"Season {file.season:02d}", name + ending)


def plan_links(plan: Plan, config: Config) -> list[Link]:
    """The link to make for every file in the plan, in plan order."""
    download = config.downloads / plan.download
    links = []
    for title in plan.titles:
        library = config.libraries[title.kind]
        folder = _title_folder(library, title)
        for file in title.files:
            # A single-file download is its own source.
            # os.path, as in _source_problem.
            is_download = file.source == plan.download and not os.path.isdir(download)
            source = download if is_download else download / file.source
            links.append(Link(source, library / _library_path(folder, file), title, file))
    return links


def read_torrents(socket_path: Path) -> list[Torrent]:
    """Every torrent rtorrent knows: where its data is and whether it has all of it."""
    call = xmlrpc.client.dumps(
        ("", "main", "d.complete=", "d.is_multi_file=", "d.directory=", "d.name="),
        "d.multicall2").encode("utf-8")
    header = b"CONTENT_LENGTH\x00%d\x00SCGI\x001\x00" % len(call)
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(20)
            connection.connect(str(socket_path))
            connection.sendall(b"%d:%s,%s" % (len(header), header, call))
            reply = b"".join(iter(lambda: connection.recv(65536), b""))
    except OSError as error:
        raise OrganizeError(f"cannot reach rtorrent at {socket_path}: {error}") from error
    # A name can hold bytes that are not UTF-8. Replacing them keeps that torrent's
    # path from matching anything, and the others can still be read.
    body = reply.partition(b"\r\n\r\n")[2].decode("utf-8", errors="replace")
    try:
        (rows,), _ = xmlrpc.client.loads(body)
        torrents = []
        for complete, multi_file, directory, name in rows:
            # Checked, because anything else, the text "0" included, could read as complete.
            if type(complete) is not int or complete not in (0, 1):
                raise ValueError(f"d.complete is {complete!r}, not 0 or 1")
            # d.base_path would be the path itself, but it is empty for stopped torrents.
            path = Path(directory) if multi_file else Path(directory, name)
            torrents.append(Torrent(path, bool(complete)))
        return torrents
    # LookupError, because the parser raises IndexError on some malformed replies.
    except (ExpatError, xmlrpc.client.Error, LookupError, TypeError, ValueError) as error:
        raise OrganizeError(f"cannot understand the reply from rtorrent: {error!r}") from error


def torrent_state(name: str, config: Config, torrents: list[Torrent]) -> str:
    """Whether the download of this name is complete, unfinished or untracked by rtorrent."""
    # Resolved, because the home folder may itself be a symlink.
    download = (config.downloads / name).resolve()
    found = [(torrent.path.resolve(), torrent.complete) for torrent in torrents]
    # A torrent further down may still be writing files that the download holds.
    if any(not complete and path.is_relative_to(download) for path, complete in found):
        return "unfinished"
    # A finished one further down says nothing about the files around it.
    if any(path == download for path, _ in found):
        return "complete"
    return "untracked"


def _covers(skip: Skip, source: str) -> bool:
    return any(source.startswith(skipped) if skipped.endswith("/") else source == skipped
               for skipped in skip.sources)


def _is_skipped(source: str, plan: Plan) -> bool:
    return any(_covers(skip, source) for skip in plan.skipped)


def _contents(download: Path) -> tuple[list[str], list[str], list[str]]:
    """The files of a download, its symlinked folders and the folders that cannot be read.

    Each is named as a plan would name it, a folder with a trailing slash, and each
    list is in path order.
    """
    if not download.is_dir():
        return [download.name], [], []
    files, symlinked, unreadable = [], [], []

    def name_of(path: str) -> str:
        # The download has no name inside itself, so it goes by its own.
        inside = Path(path).relative_to(download)
        return inside.as_posix() if inside.parts else download.name

    def cannot_read(folder: str) -> None:
        unreadable.append(name_of(folder) + "/")

    # os.walk, because rglob passes over a folder it cannot read without a word.
    walk = os.walk(download, onerror=lambda error: cannot_read(error.filename))
    for folder, folders, names in walk:
        # A folder that can be listed but not entered shows its names and nothing more.
        if not os.access(folder, os.X_OK):
            cannot_read(folder)
            folders.clear()
            continue
        symlinked += [name_of(path) + "/"
                      for path in (os.path.join(folder, name) for name in folders)
                      if os.path.islink(path)]
        for name in names:
            path = os.path.join(folder, name)
            # A link that leads nowhere counts as a file if it is named like media.
            if os.path.isfile(path) or (os.path.islink(path)
                                        and Path(name).suffix.lower() in MEDIA_EXTENSIONS):
                files.append(name_of(path))
    files, symlinked, unreadable = (sorted(found, key=lambda name: name.split("/"))
                                    for found in (files, symlinked, unreadable))
    return files, symlinked, unreadable


def _planned_sources(plan: Plan) -> list[str]:
    return [file.source for title in plan.titles for file in title.files]


def _unaccounted(plan: Plan, download: Path) -> list[str]:
    """Files of a download that the plan neither links nor skips."""
    planned = set(_planned_sources(plan))
    files, _, _ = _contents(download)
    return [name for name in files if name not in planned and not _is_skipped(name, plan)]


def _coverage_problems(plan: Plan, download: Path) -> list[str]:
    """What the plan leaves out or cannot see, and files it both plans and skips."""
    _, symlinked, unreadable = _contents(download)
    left_out = [name for name in _unaccounted(plan, download)
                if Path(name).suffix.lower() in MEDIA_EXTENSIONS]
    # What is behind a symlinked folder is not looked at, so the folder itself is left out.
    left_out += [folder for folder in symlinked if not _is_skipped(folder, plan)]
    return ([f"{source} is both planned and skipped"
             for source in _planned_sources(plan) if _is_skipped(source, plan)]
            + [f"cannot read the folder: {folder}"
               for folder in unreadable if not _is_skipped(folder, plan)]
            + [f"not in the plan: {name}" for name in left_out])


def _episodes(file: MediaFile) -> range:
    """The episode numbers a file fills. A film has a single place to fill."""
    if file.season is None:
        return range(1)
    return range(file.episode, (file.episode_end or file.episode) + 1)


def _overlap(one: range, other: range) -> bool:
    return max(one.start, other.start) < min(one.stop, other.stop)


def _clash(one: Link, other: Link) -> bool:
    """Whether two planned files would be the same file, episode or film in the library."""
    # A file holding several episodes is planned once, with episode_end.
    if one.source == other.source or one.destination == other.destination:
        return True
    return (one.source.suffix.lower() in VIDEO_EXTENSIONS
            and other.source.suffix.lower() in VIDEO_EXTENSIONS
            and one.title == other.title
            and one.file.season == other.file.season
            and _overlap(_episodes(one.file), _episodes(other.file)))


def _library_has_video(library: Path, link: Link) -> bool:
    """Whether the library has a video for this episode or film, whatever its name."""
    folder = library / link.destination.relative_to(library).parts[0]
    if not folder.is_dir():
        return False
    if link.file.season is None:
        # Videos in subfolders are trailers and extras, not the film.
        return any(entry.suffix.lower() in VIDEO_EXTENSIONS for entry in folder.iterdir())
    for entry in folder.rglob("*"):
        numbers = re.search(r"S(\d+)E(\d+)(?:-?E(\d+))?", entry.name, re.IGNORECASE)
        if numbers and entry.suffix.lower() in VIDEO_EXTENSIONS:
            season, first, last = (int(number or 0) for number in numbers.groups())
            if (season == link.file.season
                    and _overlap(range(first, (last or first) + 1), _episodes(link.file))):
                return True
    return False


def _source_problem(link: Link, download: Path) -> str | None:
    """What is wrong with the file to link from, if anything. download is resolved."""
    name = link.file.source
    if link.source.suffix.lower() not in MEDIA_EXTENSIONS:
        return f"{name} is not a video, subtitle or audio file"
    if not link.source.resolve().is_relative_to(download):
        return f"{name} leads outside the download"
    # os.path, because before Python 3.14 a Path raises on a name that is too long for
    # the filesystem, which a plan can hold.
    if not os.path.isfile(link.source):
        return f"missing from the download: {name}"
    if link.source.stat().st_size == 0:
        return f"{name} is empty"
    return None


def _is_done(link: Link) -> bool:
    """Whether the library already has this very file in its place."""
    # A hardlink of the source is already done. A symlink to it is not.
    return (os.path.lexists(link.destination)
            and os.path.samestat(link.destination.lstat(), link.source.stat()))


def _destination_problem(link: Link, library: Path) -> str | None:
    """What stops the file going to its place in the library, if anything."""
    kind = link.title.kind
    place = link.destination.relative_to(library)
    # Checked first, because the filesystem refuses even to look up a longer name.
    for part in place.parts:
        if len(os.fsencode(part)) > 255:
            return f"this name is too long for the filesystem: {part}"
    root = library.resolve()
    if not link.destination.parent.resolve().is_relative_to(root):
        # The outermost folder is the one at fault, and naming it reports it once.
        folder = next(folder for folder in reversed(place.parents)
                      if not (library / folder).resolve().is_relative_to(root))
        return f"{folder} leads outside the {kind} library"
    if _is_done(link):
        return None
    if os.path.lexists(link.destination):
        return f"{kind}/{place} already exists and is a different file"
    if link.source.suffix.lower() in VIDEO_EXTENSIONS and _library_has_video(library, link):
        return f"the library already has a video for {kind}/{place}"
    existing = next(folder for folder in link.destination.parents if os.path.lexists(folder))
    if not existing.is_dir():
        return f"{kind}/{existing.relative_to(library)} is not a folder"
    if link.source.stat().st_dev != existing.stat().st_dev:
        return f"the {kind} library is not on the same disk as the download"
    return None


def _other_library_problems(plan: Plan, config: Config) -> list[str]:
    """Series the plan would split between the anime and shows libraries."""
    problems = []
    for title in plan.titles:
        for kind in SERIES_KINDS:
            library = config.libraries[kind]
            if title.kind in SERIES_KINDS and kind != title.kind and library.is_dir():
                folder = _folder_with_id(library, title.tmdb_id)
                if folder:
                    problems.append(f"{title.title} is already in {kind}, as {folder}")
    return problems


def _interrupted_batch(download: str, config: Config) -> str | None:
    """The id of a batch of this download that never finished, if there is one."""
    return next((batch.id for batch in load_batches(config)
                 if batch.download == download and batch.status == "applying"), None)


def _interrupted_problem(download: str, batch_id: str) -> str:
    return f"an earlier run on {download} was interrupted; undo batch {batch_id} first"


def check_plan(plan: Plan, config: Config) -> list[str]:
    """Why the plan is not safe to apply, one line per problem. Empty when it is safe."""
    # Read first, so that nothing is said about a plan while rtorrent is out of reach.
    torrents = read_torrents(config.rtorrent_socket)
    problems = [f"open question: {question}" for question in plan.questions]
    # Refused, because undoing that run afterwards would take away links made now.
    interrupted = _interrupted_batch(plan.download, config)
    if interrupted:
        problems.append(_interrupted_problem(plan.download, interrupted))
    download = config.downloads / plan.download
    # Either of these makes any complaint about the files in the download noise.
    # os.path, as in _source_problem.
    if not os.path.exists(download):
        return [*problems, f"missing from the downloads folder: {plan.download}"]
    resolved = download.resolve()
    if not resolved.is_relative_to(config.downloads.resolve()):
        return [*problems, f"{plan.download} leads outside the downloads folder"]

    state = torrent_state(plan.download, config, torrents)
    if state == "unfinished":
        problems.append(f"{plan.download} is not finished downloading")
    elif state == "untracked" and not plan.allow_untracked:
        problems.append(f"rtorrent does not know {plan.download}, so it may be incomplete")

    missing = [f"the {title.kind} library is missing: {config.libraries[title.kind]}"
               for title in plan.titles if not config.libraries[title.kind].is_dir()]
    if missing:
        # Without the library there are no destinations to check.
        return list(dict.fromkeys(problems + missing))

    problems += _other_library_problems(plan, config)
    problems += _coverage_problems(plan, download)
    links = plan_links(plan, config)
    for index, link in enumerate(links):
        problem = (_source_problem(link, resolved)
                   or _destination_problem(link, config.libraries[link.title.kind]))
        if problem:
            problems.append(problem)
        if any(_clash(link, earlier) for earlier in links[:index]):
            problems.append(f"{link.file.source} puts the same thing in the library twice")
    # One cause can stop several files, such as a season folder they all share.
    return list(dict.fromkeys(problems))


def _read_token(path: Path) -> str:
    """The TMDB token, refused if others can get at its file or it cannot be sent as it is."""
    try:
        if path.stat().st_mode & 0o077:
            raise OrganizeError(f"the TMDB token file {path} is open to other users; "
                                "make it private with chmod 600")
        token = path.read_text(encoding="ascii", errors="replace").strip()
    except OSError as error:
        raise OrganizeError(f"cannot read the TMDB token: {_describe(error)}") from error
    if not token:
        raise OrganizeError(f"the TMDB token file {path} is empty")
    # Checked before any request, because http.client's complaint about a header it
    # cannot send quotes the whole header, token included.
    if not re.fullmatch(r"[!-~]+", token):
        raise OrganizeError(f"the TMDB token file {path} must hold the token and nothing else")
    return token


def _has_shape(value, shape) -> bool:
    """Whether a value read from JSON has this shape.

    A shape is a type or a tuple of types, a list holding the shape of every item,
    or a dict holding the shape of each key that is relied on.
    """
    if isinstance(shape, dict):
        return (isinstance(value, dict)
                and all(_has_shape(value.get(key), part) for key, part in shape.items()))
    if isinstance(shape, list):
        return isinstance(value, list) and all(_has_shape(item, shape[0]) for item in value)
    return isinstance(value, shape)


def _title_shape(kind: str) -> dict:
    """What is relied on in TMDB's account of a series ("tv") or a film ("movie")."""
    name, _, date = TMDB_TITLE_KEYS[kind]
    return {"id": int, name: str, date: TMDB_DATE}


class Tmdb:
    """Lookups in TMDB's catalogue, with titles in English."""

    def __init__(self, config: Config):
        self._url = config.tmdb_url
        self._timeout = config.tmdb_timeout
        self._token = _read_token(config.tmdb_token)

    def search(self, kind: str, query: str, year: int | None) -> list[dict]:
        """The series ("tv") or films ("movie") that match a name."""
        # A command line can hold other bytes, which cannot be put in a request.
        try:
            query.encode("utf-8")
        except UnicodeEncodeError:
            raise OrganizeError(f"the search query is not UTF-8: {query}") from None
        parameters = {"query": query}
        if year is not None:
            parameters[TMDB_YEAR_PARAMETERS[kind]] = year
        shape = {"results": [_title_shape(kind)]}
        return self._get(f"/3/search/{kind}", f"{kind} titles for {query}", shape,
                         parameters)["results"]

    def series(self, tmdb_id: int) -> dict:
        shape = {**_title_shape("tv"), "seasons": [{"season_number": int, "episode_count": int}]}
        return self._get(f"/3/tv/{tmdb_id}", f"series {tmdb_id}", shape)

    def season(self, tmdb_id: int, number: int) -> dict:
        return self._get(f"/3/tv/{tmdb_id}/season/{number}",
                         f"season {number} of series {tmdb_id}",
                         {"episodes": [{"episode_number": int}]})

    def movie(self, tmdb_id: int) -> dict:
        return self._get(f"/3/movie/{tmdb_id}", f"film {tmdb_id}", _title_shape("movie"))

    def _get(self, path: str, what: str, shape: dict, parameters: dict | None = None) -> dict:
        """The reply to one lookup, refused unless it has the shape relied on."""
        failed = f"TMDB lookup of {what} failed"
        query = urllib.parse.urlencode({**(parameters or {}), "language": "en-US"})
        request = urllib.request.Request(f"{self._url}{path}?{query}")
        # Not carried over by a redirect, so the token goes to no other address.
        request.add_unredirected_header("Authorization", f"Bearer {self._token}")
        # No error below keeps its cause, which can quote what the server sent, and a
        # server can send the token back.
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                reply = json.load(response)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 401:
                raise OrganizeError("TMDB rejected the token") from None
            if error.code == 404:
                raise NotOnTmdb(f"{failed}: not on TMDB") from None
            reason = ("too many requests, try again later" if error.code == 429
                      else f"TMDB answered with HTTP status {error.code}")
            raise OrganizeError(f"{failed}: {reason}") from None
        except OSError as error:
            # URLError wraps what went wrong; a failure while the reply is read comes bare.
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            raise OrganizeError(f"{failed}: {reason}") from None
        except http.client.HTTPException:
            raise OrganizeError(f"{failed}: the reply was cut short or garbled") from None
        except ValueError:
            reply = None  # not JSON, or not text
        if not _has_shape(reply, shape):
            raise OrganizeError(f"{failed}: the reply was not the JSON expected")
        return reply


def _year(date: str | None) -> str:
    """The year of a TMDB date, or nothing if there is no date."""
    return (date or "")[:4]


def _episode_problems(title: Title, label: str, tmdb: Tmdb) -> Iterator[str]:
    """Episodes the plan uses that TMDB does not list. A range is checked at both ends."""
    used = {}  # the episode numbers the plan uses, by season
    for file in title.files:
        numbers = _episodes(file)
        used.setdefault(file.season, set()).update((numbers[0], numbers[-1]))
    for season, numbers in used.items():
        try:
            episodes = tmdb.season(title.tmdb_id, season)["episodes"]
        except NotOnTmdb:
            yield f"{label}: season {season} is not on TMDB"
            continue
        missing = numbers - {episode["episode_number"] for episode in episodes}
        for number in sorted(missing):
            yield f"{label}: S{season:02d}E{number:02d} is not on TMDB"


def _title_problems(title: Title, tmdb: Tmdb) -> Iterator[str]:
    """Where one title of a plan differs from TMDB's account of its ID."""
    label = f"{title.title} ({title.year}) [tmdbid-{title.tmdb_id}]"
    kind = "tv" if title.kind in SERIES_KINDS else "movie"
    try:
        found = tmdb.series(title.tmdb_id) if kind == "tv" else tmdb.movie(title.tmdb_id)
    except NotOnTmdb:
        yield f"{label}: the ID is not on TMDB"
        return
    name_key, _, date_key = TMDB_TITLE_KEYS[kind]
    if clean_title(found[name_key]) != clean_title(title.title):
        yield f"{label}: the title on TMDB is {_printable(found[name_key])}"
    year = _year(found.get(date_key))
    if year != str(title.year):
        yield f"{label}: the year on TMDB is {_printable(year) or '-'}"
    if kind == "tv":
        yield from _episode_problems(title, label, tmdb)


def check_names(plan: Plan, tmdb: Tmdb) -> Iterator[str]:
    """Where the plan's titles, years and episode numbers differ from TMDB's.

    Each is given as it is found, so that a lookup that fails loses none before it.
    """
    for title in plan.titles:
        yield from _title_problems(title, tmdb)


def review_code(plan: Plan, links: list[Link]) -> str:
    """A short code for a plan and what it would link, so only what was reviewed is applied."""
    reviewed = [asdict(plan), [[str(link.source.resolve()), str(link.destination.resolve())]
                               for link in links]]
    return hashlib.sha256(json.dumps(reviewed).encode("ascii")).hexdigest()[:8]


def _counted(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _count_distinct(ranges: Iterable[range]) -> int:
    """How many numbers the ranges hold between them, however long or overlapping."""
    count = end = 0
    for numbers in sorted(ranges, key=lambda numbers: numbers.start):
        count += max(0, numbers.stop - max(numbers.start, end))
        end = max(end, numbers.stop)
    return count


def _section_counts(links: list[Link]) -> str:
    """What one library folder gains, such as "12 episodes, 24 subtitles"."""
    extensions = [link.source.suffix.lower() for link in links]
    counts = (
        # A film fills one place, as an episode does.
        (_count_distinct(_episodes(link.file) for link in links
                         if link.source.suffix.lower() in VIDEO_EXTENSIONS),
         "film" if links[0].file.season is None else "episode"),
        (sum(extension in SUBTITLE_EXTENSIONS for extension in extensions), "subtitle"),
        (sum(extension in AUDIO_EXTENSIONS for extension in extensions), "audio file"))
    return ", ".join(_counted(number, noun) for number, noun in counts if number)


def _number_parts(source: str) -> tuple[list[str], list[int]]:
    """A source as the text around its numbers, and the numbers."""
    # Checksum tags are left out, because they differ from file to file.
    parts = re.split(r"(\d+)", re.sub(r"\[[0-9A-Fa-f]{8}\]", "", source))
    return parts[::2], [int(part) for part in parts[1::2]]


def _rising_numbers(last: Link, link: Link) -> set[int]:
    """Which numbers of the source rise by one from a video to the next episode's.

    The numbers are told apart by their place in the name. None rise when the second
    video does not follow on from the first.
    """
    earlier, later = last.file, link.file
    # A film has no episode number to follow on from, and a file holding several
    # episodes is always shown.
    if (earlier.season is None or earlier.season != later.season
            or earlier.episode_end is not None or later.episode_end is not None
            or later.episode != earlier.episode + 1
            # The two must get the same ending in the library.
            or (earlier.suffix, last.source.suffix) != (later.suffix, link.source.suffix)):
        return set()
    try:
        text, numbers = _number_parts(earlier.source)
        later_text, later_numbers = _number_parts(later.source)
    except ValueError:  # a number too long for int to read, as no real file name has
        return set()
    steps = [new - old for old, new in zip(numbers, later_numbers)]
    if text != later_text or not set(steps) <= {0, 1}:
        return set()
    return {place for place, step in enumerate(steps) if step}


def _continues_run(run: list[Link], link: Link) -> bool:
    """Whether a video carries on a run of videos."""
    rising = _rising_numbers(run[-1], link)
    # The same numbers must rise all through a run. Were that to change part way, as
    # in 1-01, 1-02, 2-02, the lines left out could not be guessed from the two shown.
    return bool(rising) and (len(run) == 1 or rising == _rising_numbers(run[0], run[1]))


def _named_after(link: Link, videos: list[Link]) -> bool:
    """Whether a subtitle or audio file is named after the video for its episodes."""
    # With two videos for the same episodes, neither line can speak for it.
    if (len(videos) != 1
            or link.source.suffix.lower() not in SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS):
        return False
    video, source = videos[0].file.source, link.file.source
    name = video.removesuffix(Path(video).suffix)
    # The line goes only if the video's name is followed by just the planned suffix and
    # the extension. A renamed, added or dropped tag could hide swapped languages or
    # another video's subtitle. A digit may belong to another episode, as in the half
    # episode 05.5 beside 05, so a tag holding one is always shown.
    return (source.startswith(name)
            and source.removeprefix(name).lower() == (link.file.suffix + Path(source).suffix).lower()
            and not re.search(r"\d", link.file.suffix))


def _retagged_lines(unlisted: list[Link]) -> list[str]:
    """How the library writes the tags of files that have no line of their own.

    There is one line for each pair of endings that differ, the library's and the
    source's, with the number of files.
    """
    pairs = Counter()
    for link in unlisted:
        source, ending = link.file.source, _library_ending(link.file)
        # Such a source ends in its planned suffix and extension, in whatever case.
        written = source[-len(link.file.suffix + Path(source).suffix):]
        # A difference in case alone is no change of tag.
        if ending.lower() != written.lower():
            pairs[ending, written] += 1
    return [f"  {ending}  <-  {written}    {_counted(number, 'file')}"
            for (ending, written), number in sorted(pairs.items())]


def _file_lines(links: list[Link], full: bool) -> list[str]:
    """The lines for the files of one library folder, in episode order.

    Unless full, a subtitle or audio file named after its video and its planned
    suffix has no line of its own, and three or more videos that follow one another
    are cut to the first and the last. The last lines say which tags the library
    writes differently among the files that have no line.
    """
    episodes = {}  # the links for the same episodes, videos first
    for link in sorted(links, key=lambda link: (
            _episodes(link.file).start, _episodes(link.file).stop,
            link.source.suffix.lower() not in VIDEO_EXTENSIONS)):
        episodes.setdefault(_episodes(link.file), []).append(link)
    runs = []
    unlisted = []  # the files that get no line of their own
    open_run = False  # whether the last run can take another video
    for group in episodes.values():
        videos = [link for link in group if link.source.suffix.lower() in VIDEO_EXTENSIONS]
        shown = [link for link in group if full or not _named_after(link, videos)]
        unlisted += [link for link in group if link not in shown]
        # A video with a line below it is in no run, so that none passes over it.
        alone = not full and len(videos) == len(shown) == 1
        if open_run and alone and _continues_run(runs[-1], shown[0]):
            runs[-1].append(shown[0])
        else:
            runs += [[link] for link in shown]
        open_run = alone
    lines = []
    for run in runs:
        run_lines = [f"  {link.destination.name}  <-  {link.file.source}" for link in run]
        lines += [run_lines[0], "  ...", run_lines[-1]] if len(run) > 2 else run_lines
    return lines + _retagged_lines(unlisted)


def _sections(plan: Plan, links: list[Link], config: Config, full: bool) -> list[list[str]]:
    """The lines for each library folder the plan adds to.

    Titles come in plan order, and the seasons of each in rising order.
    """
    folders = {}
    for link in sorted(links, key=lambda link: (plan.titles.index(link.title),
                                                link.file.season or 0)):
        folders.setdefault(link.destination.parent, []).append(link)
    sections = []
    for folder, added in folders.items():
        kind = added[0].title.kind
        heading = f"{kind}/{folder.relative_to(config.libraries[kind])}/"
        counts = _section_counts(added)
        sections.append([f"{heading}    {counts}" if counts else heading,
                         *_file_lines(added, full)])
    return sections


def _left_out_lines(plan: Plan, download: Path, full: bool) -> list[str]:
    """What of the download is not added: the files the plan skips, then all the others."""
    skipped = {skip.reason: [] for skip in plan.skipped}  # in plan order, equal reasons merged
    files, _, _ = _contents(download)
    for name in files:
        # A file that is covered twice is counted once, under the first reason.
        skip = next((skip for skip in plan.skipped if _covers(skip, name)), None)
        if skip:
            skipped[skip.reason].append(name)
    lines = []
    total = sum(map(len, skipped.values()))
    if total:
        counts = ", ".join(f"{len(names)} {reason}" for reason, names in skipped.items() if names)
        lines.append(f"Skipped ({total}): {counts}")
    if full:
        lines += [f"  {reason}: {name}" for reason, names in skipped.items() for name in names]
    else:
        lines += [f"  {NOT_ON_TMDB}: {source}" for skip in plan.skipped
                  if skip.reason == NOT_ON_TMDB for source in skip.sources]
    others = _unaccounted(plan, download)
    if others:
        lines.append(f"Other files not added: {len(others)}")
        if full:
            lines += [f"  {name}" for name in others]
    return lines


def render_review(plan: Plan, config: Config, problems: list[str], full: bool) -> str:
    """What the owner reads before approving a plan.

    It ends with the code that apply asks for, or with the problems that keep the
    plan from having one.
    """
    titles = f"  ->  {_counted(len(plan.titles), 'title')}" if plan.titles else ""
    header = [plan.download + titles]
    if plan.allow_untracked:
        header.append("allow_untracked is set, so this download is not confirmed finished")
    blocks = [header]
    download = config.downloads / plan.download
    links = []
    # Without the download or a library there is nothing to make a listing from.
    # os.path, as in _source_problem.
    if os.path.exists(download) and all(config.libraries[title.kind].is_dir()
                                        for title in plan.titles):
        links = plan_links(plan, config)
        blocks += _sections(plan, links, config, full)
        blocks.append(_left_out_lines(plan, download, full))
    ending = [f"? {question}" for question in plan.questions]
    if problems:
        ending += ["Cannot apply yet:", *(f"- {problem}" for problem in problems)]
    else:
        ending.append(f"Review code: {review_code(plan, links)}")
    blocks.append(ending)
    # Escaped line by line, so that no name can start a line or drive the terminal.
    return "\n\n".join("\n".join(map(_printable, block)) for block in blocks if block)


def _record_path(batch_id: str, config: Config) -> Path:
    return config.state / "batches" / f"{batch_id}.json"


def _new_batch_id(config: Config) -> str:
    """The time now, with a number after it if another batch has the same second."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    batch_id, number = stamp, 1
    while _record_path(batch_id, config).exists():
        number += 1
        batch_id = f"{stamp}-{number}"
    return batch_id


def _write_json(path: Path, value) -> None:
    """Put a file in place in one step, so a killed run cannot leave half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".tmp")
    with draft.open("w", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        # On disk before it takes the old file's place, or a power cut could leave
        # the file empty.
        file.flush()
        os.fsync(file.fileno())
    os.replace(draft, path)


def _save_batch(batch: Batch, config: Config) -> None:
    record = asdict(batch)
    del record["id"]  # the file's name holds it
    _write_json(_record_path(batch.id, config), record)


@contextlib.contextmanager
def _locked(config: Config) -> Iterator[None]:
    """Wait until no other command holds the lock on the saved state, then hold it."""
    config.state.mkdir(parents=True, exist_ok=True)
    with (config.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # closing the file releases it
        yield


def _link_record(value, where) -> LinkRecord:
    fields = _fields(value, where, ("source", "destination", "inode"))
    return LinkRecord(source=_text(fields["source"], f"{where}.source"),
                      destination=_text(fields["destination"], f"{where}.destination"),
                      inode=_number(fields["inode"], f"{where}.inode", 1))


def _read_batch(path: Path) -> Batch:
    try:
        fields = _fields(json.loads(path.read_text(encoding="utf-8")), "record",
                         ("download", "status", "links", "created_dirs"))
        if fields["status"] not in BATCH_STATUSES:
            raise OrganizeError(f"status must be one of {', '.join(BATCH_STATUSES)}")
        return Batch(
            id=path.stem,
            download=_text(fields["download"], "download"),
            status=fields["status"],
            links=tuple(_link_record(item, name)
                        for item, name in _items(fields["links"], "links")),
            created_dirs=tuple(_text(item, name)
                               for item, name in _items(fields["created_dirs"], "created_dirs")),
        )
    except (OSError, ValueError, OrganizeError) as error:
        raise OrganizeError(f"cannot use the batch record {path}: {error}") from error


def load_batches(config: Config) -> list[Batch]:
    """Every batch on record, oldest first."""
    batches = [_read_batch(path) for path in (config.state / "batches").glob("*.json")]
    # An id is a time, then a number if that second was taken. Going by length
    # within a second puts -2 before -10.
    return sorted(batches, key=lambda batch: (batch.id[:15], len(batch.id), batch.id))


@contextlib.contextmanager
def _noting(made: list, item: Path | LinkRecord) -> Iterator[None]:
    """Note a folder or link before making it, so that an interrupt cannot leave it unnoted."""
    made.append(item)
    try:
        yield
    except OSError:
        made.pop()  # it was not made, so whatever is in its place is someone else's
        raise


def _remove_empty_folders(folders: Iterable[Path]) -> None:
    """Remove these folders, deepest first, leaving any that hold something."""
    # Backwards by path, every folder comes before the one that holds it.
    for folder in sorted(folders, reverse=True):
        if folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir()):
            folder.rmdir()


def _remove_link(record: LinkRecord) -> str:
    """Remove a recorded link, unless something else is there now or it is the last copy."""
    destination = Path(record.destination)
    try:
        found = destination.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return GONE
    if found.st_ino != record.inode:
        return CHANGED
    if found.st_nlink < 2:
        return LAST_COPY
    destination.unlink()
    return REMOVED


def _record_of(link: Link) -> LinkRecord:
    """The record of a link about to be made."""
    # Linked from the resolved source, because whether a hardlink of a symlink
    # follows it differs between versions and platforms.
    source = link.source.resolve()
    return LinkRecord(str(source), str(link.destination), source.stat().st_ino)


def apply_plan(plan: Plan, config: Config, code: str) -> Batch:
    """Apply a plan that is safe and as it was reviewed, making all of its links or none."""
    with _locked(config):
        links = plan_links(plan, config)
        if code != review_code(plan, links):
            raise OrganizeError("the plan or its files changed since it was reviewed; "
                                "review it again")
        problems = check_plan(plan, config)
        if problems:
            raise OrganizeError("; ".join(problems))

        new = [link for link in links if not _is_done(link)]
        records = tuple(_record_of(link) for link in new)
        # In path order, a folder comes before the folders inside it.
        folders = sorted({folder for link in new for folder in link.destination.parents
                          if not folder.exists()})
        batch = Batch(_new_batch_id(config), plan.download, "applying", records,
                      tuple(str(folder) for folder in folders))
        if not records and any(earlier.download == plan.download and earlier.status == "applied"
                               for earlier in load_batches(config)):
            # Recording it would leave the download applied after the batch that linked is undone.
            return replace(batch, status="applied")
        # On record before anything is made, so that a run killed part way can be undone.
        _save_batch(batch, config)

        made_folders, made_links = [], []
        try:
            for folder in folders:
                with _noting(made_folders, folder):
                    folder.mkdir()
            for record in records:
                with _noting(made_links, record):
                    os.link(record.source, record.destination)
            _save_batch(replace(batch, status="applied"), config)
        except BaseException:
            # The interrupt may have landed just after the batch was recorded as applied.
            # Saved apart from the rollback, which must go ahead even if this fails.
            with contextlib.suppress(OSError):
                _save_batch(batch, config)
            # A rollback that cannot finish, or that has to keep a last copy, leaves
            # the record for undo to work from.
            with contextlib.suppress(OSError):
                outcomes = [_remove_link(record) for record in made_links]
                _remove_empty_folders(made_folders)
                if LAST_COPY not in outcomes:
                    _record_path(batch.id, config).unlink()
            raise
        return replace(batch, status="applied")


def undo_batch(batch_id: str, config: Config) -> tuple[list[str], list[str], list[str]]:
    """Take a batch's links out of the library.

    Returns the files removed, those kept with the reason for each, and those that
    were not where the batch put them.
    """
    with _locked(config):
        batch = next((batch for batch in load_batches(config) if batch.id == batch_id), None)
        if batch is None:
            raise OrganizeError(f"there is no batch {batch_id!r}")
        if batch.status == "undone":
            raise OrganizeError(f"batch {batch_id} is already undone")
        # A library that is away, on a disk that is not mounted for one, hides its
        # files without their being gone, so the batch is left for later.
        for kind, library in config.libraries.items():
            if not library.is_dir() and any(Path(record.destination).is_relative_to(library)
                                            for record in batch.links):
                raise OrganizeError(f"the {kind} library is missing: {library}")
        removed, kept, missing = [], [], []
        for record in batch.links:
            outcome = _remove_link(record)
            if outcome == REMOVED:
                removed.append(record.destination)
            elif outcome != GONE:
                kept.append(f"{record.destination}: {outcome}")
            # The record of an interrupted run names links that were never made.
            elif batch.status == "applied":
                missing.append(record.destination)
        _remove_empty_folders(Path(folder) for folder in batch.created_dirs)
        _save_batch(replace(batch, status="undone"), config)
        return removed, kept, missing


def _ignored_path(config: Config) -> Path:
    return config.state / "ignored.json"


def _load_ignored(config: Config) -> set[str]:
    """The names of the downloads the owner does not want added."""
    path = _ignored_path(config)
    try:
        names = json.loads(path.read_text(encoding="utf-8"))
        return {_text(name, where) for name, where in _items(names, "ignored")}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, OrganizeError) as error:
        raise OrganizeError(f"cannot use the list of ignored downloads {path}: {error}") from error


def set_ignored(name: str, ignored: bool, config: Config) -> None:
    """Put a download on the list of those to leave alone, or take it off."""
    with _locked(config):
        names = _load_ignored(config)
        if ignored:
            if name not in os.listdir(config.downloads):
                raise OrganizeError(f"there is no download named {name} in the downloads folder")
            names.add(name)
        elif name in names:
            names.remove(name)
        else:
            raise OrganizeError(f"{name} is not ignored")
        _write_json(_ignored_path(config), sorted(names))


def list_downloads(config: Config) -> list[Download]:
    """What state everything in the downloads folder is in, sorted by name."""
    torrents = read_torrents(config.rtorrent_socket)
    ignored = _load_ignored(config)
    # Batches come oldest first, so the latest one of each download is what stays.
    applied = {batch.download: batch.id
               for batch in load_batches(config) if batch.status == "applied"}
    downloads = []
    for name in sorted(os.listdir(config.downloads)):
        # Magnet links leave these files behind.
        if name.endswith(".meta") and (config.downloads / name).is_file():
            continue
        if name in ignored:
            state = "ignored"
        elif name in applied:
            state = "organized"
        else:
            state = torrent_state(name, config, torrents)
            if state == "complete":
                state = "ready"
        downloads.append(Download(name, state, applied.get(name)))
    return downloads


def _printable(text: str) -> str:
    """The text with invisible and control characters spelled out, as in \\x1b or \\u202e.

    Names come from strangers, and could otherwise drive the terminal, fake extra
    lines or disguise what a file is called.
    """
    return "".join(ascii(character)[1:-1]
                   if unicodedata.category(character) in ESCAPED_CATEGORIES else character
                   for character in text)


def _describe(error: Exception) -> str:
    """The message of an error, with any file names in it left as they are."""
    # An OSError's own message writes names as Python literals, which spells out
    # characters such as the wide space of Chinese and Japanese names.
    if isinstance(error, OSError) and error.filename is not None:
        names = [str(name) for name in (error.filename, error.filename2) if name is not None]
        return f"{error.strerror}: {' -> '.join(names)}"
    return str(error)


def _undo_command(batch_id: str) -> str:
    """The command that undoes a batch, ready to be pasted into a shell."""
    # __file__ is the path the script was started by, made absolute, with any link
    # on the way left as it is.
    return f"python3 -I {shlex.quote(__file__)} undo {batch_id}"


def _run_list(args: argparse.Namespace, config: Config) -> None:
    # Read under the lock, so that a run still going is never shown as interrupted.
    with _locked(config):
        downloads = list_downloads(config)
        interrupted = [batch for batch in load_batches(config) if batch.status == "applying"]
    for download in downloads:
        if args.all or download.state not in HANDLED_STATES:
            batch = f"  (batch {download.batch})" if download.batch else ""
            print(_printable(f"{download.state:<11}  {download.name}{batch}"))
    for batch in interrupted:
        # The command comes last, so that pasting to the end of the line runs it.
        print(_printable(f"interrupted  {batch.download}  (batch {batch.id}), "
                         f"to undo: {_undo_command(batch.id)}"))
    if not args.all:
        counts = Counter(download.state for download in downloads)
        hidden = ", ".join(f"{counts[state]} {state}" for state in HANDLED_STATES if counts[state])
        if hidden:
            print(f"{hidden} (--all to show)")


def _run_review(args: argparse.Namespace, config: Config) -> int:
    plan = load_plan(args.plan)
    # Under the lock, so that an apply still going is not taken for an interrupted one.
    # Released before TMDB is asked, which can be slow.
    with _locked(config):
        problems = check_plan(plan, config)
    try:
        # Added one at a time, so that those found before a lookup fails stay.
        for problem in check_names(plan, Tmdb(config)):
            problems.append(problem)
    except OrganizeError as error:
        # One more problem, so that the rest of the review can still be read.
        problems.append(str(error))
    print(render_review(plan, config, problems, args.full))
    return 1 if problems else 0


def _run_apply(args: argparse.Namespace, config: Config) -> None:
    plan = load_plan(args.plan)
    try:
        batch = apply_plan(plan, config, args.code)
    except (OrganizeError, OSError) as error:
        left = None
        # If the records cannot be looked through, the apply's own error is the one to
        # give. The lock keeps an apply still going from being taken for an interrupted one.
        with contextlib.suppress(OrganizeError, OSError), _locked(config):
            left = _interrupted_batch(plan.download, config)
        if left is None or _interrupted_problem(plan.download, left) in str(error):
            raise
        raise OrganizeError(f"{_describe(error)}; batch {left} was interrupted, "
                            f"to undo: {_undo_command(left)}") from error
    if not batch.links:
        # There may be no record under this id, and there is nothing to undo.
        print("nothing new to link")
        return
    print(f"files linked: {len(batch.links)} (batch {batch.id})")
    print(f"to undo: {_undo_command(batch.id)}")


def _run_undo(args: argparse.Namespace, config: Config) -> None:
    removed, kept, missing = undo_batch(args.batch, config)
    print(f"files removed: {len(removed)}")
    for line in kept:
        print(_printable(f"kept {line}"))
    if missing:
        print(f"not found, moved or deleted since: {len(missing)}")
        for path in missing:
            print(_printable(f"  {path}"))


def _run_ignore(args: argparse.Namespace, config: Config) -> None:
    ignored = args.command == "ignore"
    set_ignored(args.name, ignored, config)
    print(_printable(f"{'ignored' if ignored else 'no longer ignored'}: {args.name}"))


def _result_line(*values) -> str:
    """One result on one line, with - for anything TMDB leaves empty."""
    return _printable("  ".join("-" if value in (None, "") else str(value) for value in values))


def _title_line(kind: str, found: dict) -> str:
    name_key, original_key, date_key = TMDB_TITLE_KEYS[kind]
    return _result_line(found["id"], found[name_key], found.get(original_key),
                        _year(found.get(date_key)))


def _print_results(lines: Iterable[str]) -> None:
    print("\n".join(lines) or "no results")


def _run_search(args: argparse.Namespace, config: Config) -> None:
    results = Tmdb(config).search(args.kind, args.query, args.year)
    _print_results(_title_line(args.kind, found) for found in results)


def _run_series(args: argparse.Namespace, config: Config) -> None:
    series = Tmdb(config).series(args.id)
    # The title first, so that a mistyped ID is seen before its numbers are used.
    _print_results([_title_line("tv", series),
                    *(_result_line(f"season {season['season_number']}",
                                   f"episodes: {season['episode_count']}")
                      for season in series["seasons"])])


def _run_season(args: argparse.Namespace, config: Config) -> None:
    episodes = Tmdb(config).season(args.id, args.number)["episodes"]
    _print_results(_result_line(episode["episode_number"], episode.get("name"),
                                episode.get("air_date"), episode.get("runtime"))
                   for episode in episodes)


def _run_movie(args: argparse.Namespace, config: Config) -> None:
    _print_results([_title_line("movie", Tmdb(config).movie(args.id))])


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # A usage message can repeat a name, such as one typed without quotes.
        super().error(_printable(message))


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="organize.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def command(name, run, summary, group=commands):
        subparser = group.add_parser(name, help=summary, description=summary)
        subparser.set_defaults(run=run)
        return subparser

    listing = command("list", _run_list, "show the downloads that still need organizing")
    listing.add_argument("--all", action="store_true", help="show organized and ignored ones too")
    reviewing = command("review", _run_review, "check a plan and show what it would link")
    reviewing.add_argument("plan", metavar="PLAN", type=Path, help="the plan file")
    reviewing.add_argument("--full", action="store_true",
                           help="give every file its own line, those not added too")
    applying = command("apply", _run_apply, "link the files of a reviewed plan into the library")
    applying.add_argument("plan", metavar="PLAN", type=Path, help="the plan file")
    applying.add_argument("code", metavar="CODE", help="the code that came with its review")
    undoing = command("undo", _run_undo, "take a batch's links out of the library")
    undoing.add_argument("batch", metavar="BATCH", help="the batch id")
    for name, summary in (("ignore", "leave a download out of the list"),
                          ("unignore", "list an ignored download again")):
        command(name, _run_ignore, summary).add_argument(
            "name", metavar="NAME", help="its name in the downloads folder")
    summary = "look up titles on TMDB"
    tmdb = commands.add_parser("tmdb", help=summary, description=summary)
    lookups = tmdb.add_subparsers(dest="lookup", metavar="LOOKUP", required=True)
    for name, kind, summary in (("search-tv", "tv", "find series by name"),
                                ("search-movie", "movie", "find films by name")):
        search = command(name, _run_search, summary, lookups)
        search.set_defaults(kind=kind)
        search.add_argument("query", metavar="QUERY", help="the name to look for")
        search.add_argument("--year", metavar="Y", type=int, help="only titles of this year")
    series = command("series", _run_series, "show the seasons of a series", lookups)
    series.add_argument("id", metavar="ID", type=int, help="the series' TMDB ID")
    season = command("season", _run_season, "show the episodes of a season", lookups)
    season.add_argument("id", metavar="ID", type=int, help="the series' TMDB ID")
    season.add_argument("number", metavar="N", type=int, help="the season number, 0 for specials")
    movie = command("movie", _run_movie, "show a film", lookups)
    movie.add_argument("id", metavar="ID", type=int, help="the film's TMDB ID")
    return parser


def main(argv: list[str], config: Config | None = None) -> int:
    """Run one command: 0 when it works, 1 on a problem. argparse exits with 2 on misuse."""
    args = _parser().parse_args(argv)
    try:
        # A command that returns nothing has simply worked.
        return args.run(args, config or Config.from_home(Path.home())) or 0
    except (OrganizeError, OSError) as error:
        print(_printable(f"error: {_describe(error)}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
