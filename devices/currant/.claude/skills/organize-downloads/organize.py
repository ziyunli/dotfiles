"""Hardlink finished downloads into the Jellyfin library.

A JSON plan holds facts about each file: title, year, TMDB ID, season and
episode. The library paths are worked out here, so a plan never names a
destination.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path

LIBRARY_KINDS = ("anime", "shows", "movies")


class OrganizeError(Exception):
    """A problem that stops the run. The message is written for the owner."""


@dataclass(frozen=True)
class Config:
    downloads: Path
    libraries: dict[str, Path]
    state: Path
    rtorrent_socket: Path
    tmdb_token: Path
    tmdb_url: str = "https://api.themoviedb.org"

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


def clean_title(text: str) -> str:
    """The title as it can appear in a library file name."""
    return " ".join(re.sub(r'[<>:"/\\|?*]', " ", text).split())


def _fields(value, where, required, optional=()) -> dict:
    """A plan object, refused if a key is missing or unknown."""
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
    """Each item of a plan list, paired with its name for error messages."""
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
        raise OrganizeError(f"{where} must be a plain relative path, not {value!r}")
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


def load_plan(path: Path) -> Plan:
    """Read a plan file, refusing anything that is not a well-formed plan."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise OrganizeError(f"cannot read the plan: {error}") from error
    except ValueError as error:
        raise OrganizeError(f"the plan {path} is not valid JSON: {error}") from error

    fields = _fields(data, "plan", ("download", "titles", "skipped", "questions", "allow_untracked"))
    download = _relative_path(fields["download"], "download")
    if "/" in download:
        raise OrganizeError(f"download must be one entry of the downloads folder, not {download!r}")
    allow_untracked = fields["allow_untracked"]
    if not isinstance(allow_untracked, bool):
        raise OrganizeError("allow_untracked must be true or false")
    return Plan(
        download=download,
        titles=tuple(_title(item, name) for item, name in _items(fields["titles"], "titles")),
        skipped=tuple(_skip(item, name) for item, name in _items(fields["skipped"], "skipped")),
        questions=tuple(_text(item, name)
                        for item, name in _items(fields["questions"], "questions")),
        allow_untracked=allow_untracked,
    )


def _title_folder(library: Path, title: Title) -> str:
    """The folder this title already has in the library, or the name for a new one."""
    tag = f"[tmdbid-{title.tmdb_id}]"
    for entry in sorted(library.iterdir()):
        if tag in entry.name and entry.is_dir():
            return entry.name
    return f"{clean_title(title.title)} ({title.year}) {tag}"


def _library_path(folder: str, file: MediaFile) -> Path:
    """Where a file goes within its library, given the folder of its title."""
    ending = file.suffix + Path(file.source).suffix.lower()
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
            is_download = file.source == plan.download and not download.is_dir()
            source = download if is_download else download / file.source
            links.append(Link(source, library / _library_path(folder, file), title, file))
    return links
