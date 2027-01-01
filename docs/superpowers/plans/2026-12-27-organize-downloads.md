# Organize Downloads Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/organize-downloads` proposes Jellyfin names for finished downloads and, once approved, hardlinks them into the library.

**Architecture:** Claude identifies files and writes a JSON plan holding facts only (title, year, TMDB ID, season, episode). `organize.py` turns those facts into paths, checks every safety rule, prints the review, makes the links and logs them for undo. Claude never writes a destination path.

**Tech Stack:** Python 3 standard library, `unittest`, rtorrent XML-RPC over SCGI, TMDB v3 API, a Claude Code skill.

**Spec:** `docs/superpowers/specs/2026-12-27-organize-downloads-design.md`

## Global Constraints

- Standard library only. Run everything with `python3 -I`.
- This repo is public: no real titles, torrent names, tokens or home paths in code, tests, docs or commits. Use the invented titles below.
- Sources are never moved, copied, changed or deleted. Library files are never overwritten.
- `run-tests.sh` fails any test that writes to stderr. `unittest` does by default, so end the test file with `unittest.main(testRunner=unittest.TextTestRunner(stream=sys.stdout))`.
- `install.sh` links every file under `devices/currant/`. Set `sys.dont_write_bytecode = True` before the tests load `organize.py`, so no `__pycache__` gets linked.
- Tests use real files, hardlinks, sockets and HTTP on localhost. No `unittest.mock`.
- Replace `< > : " / \ | ? *` with a space in titles, then collapse repeated spaces.
- Work on branch `wip/organize-downloads`. Do not push. Run `./run-tests.sh` before each commit. End commit messages with the session's attribution line.
- Implementation is baseline-model work. Give each implementer subagent an explicit baseline model, and keep frontier models for review.
- All tasks edit the same two files, so run them one at a time, never in parallel.

## Review Focus

1. The library already has the episode in another container (`S01E01.mp4` exists, the plan adds `S01E01.mkv`): refuse instead of creating a duplicate episode. (Task 2)
2. The plan forgets a video or subtitle that is in the download: refuse and name the file, so nothing is silently dropped. (Task 2)
3. A completed torrent whose file is now missing or empty: refuse instead of linking a dud. (Task 2)
4. A long title pushes a name past the 255-byte limit: report it in the review, not halfway through linking. (Task 2)
5. A file name containing a newline or terminal escape: show it escaped, so it cannot fake a line of the review. (Task 6)

## Files

| File | Responsibility |
|---|---|
| `devices/currant/.claude/skills/organize-downloads/organize.py` | Everything exact: naming, checks, links, undo, listing, TMDB lookups |
| `devices/currant/.claude/skills/organize-downloads/SKILL.md` | The workflow and judgment rules Claude follows |
| `tests/organize_downloads_test.py` | Tests for both |
| `tests/dotfiles_bootstrap_test.sh` | Gains one check that install links the skill |
| `README.md` | Setup and usage, in the Whatbox section |

`organize.py` stays one file because `install.sh` links files one by one and `python3 -I` does not import neighbours.

---

### Task 1: Plan file and naming

**Files:** Create `organize.py` and `tests/organize_downloads_test.py`.

**Interfaces (produces):**

```python
class OrganizeError(Exception): ...            # message is written for the owner

@dataclass(frozen=True)
class Config:
    downloads: Path                            # ~/downloads
    libraries: dict[str, Path]                 # "anime" | "shows" | "movies" -> ~/watch/<kind>
    state: Path                                # ~/.local/state/organize-downloads
    rtorrent_socket: Path                      # ~/.config/rtorrent/socket
    tmdb_token: Path                           # ~/.config/organize-downloads/tmdb-token
    tmdb_url: str = "https://api.themoviedb.org"
    @classmethod
    def from_home(cls, home: Path) -> "Config": ...

# All frozen dataclasses; sequences are tuples.
MediaFile(source: str, season: int | None, episode: int | None, episode_end: int | None, suffix: str)
Title(kind: str, title: str, year: int, tmdb_id: int, files: tuple[MediaFile, ...])
Skip(reason: str, sources: tuple[str, ...])
Plan(download: str, titles: tuple[Title, ...], skipped: tuple[Skip, ...],
     questions: tuple[str, ...], allow_untracked: bool)
Link(source: Path, destination: Path, title: Title, file: MediaFile)

def clean_title(text: str) -> str
def load_plan(path: Path) -> Plan
def plan_links(plan: Plan, config: Config) -> list[Link]
```

Plan file, which is also the test fixture:

```json
{
  "download": "[Group] Example Saga [01-03]",
  "allow_untracked": false,
  "titles": [
    {"kind": "anime", "title": "Example Saga", "year": 2002, "tmdb_id": 11111, "files": [
      {"source": "[Group] Example Saga [01].mkv", "season": 1, "episode": 1},
      {"source": "[Group] Example Saga [01].sc.ass", "season": 1, "episode": 1, "suffix": ".sc"},
      {"source": "[Group] Example Saga [02-03].mkv", "season": 1, "episode": 2, "episode_end": 3},
      {"source": "SP/特典 01.mkv", "season": 0, "episode": 4}]},
    {"kind": "movies", "title": "Example Saga: Afterglow", "year": 2006, "tmdb_id": 22222, "files": [
      {"source": "Afterglow.mkv"}]}
  ],
  "skipped": [{"reason": "menus", "sources": ["menu/"]}],
  "questions": []
}
```

`source` is relative to the download. When the download is a single file, `source` equals `download`. A skipped source ending in `/` covers everything under it.

- [ ] **Step 1: Write the test harness.** `class Sandbox(unittest.TestCase)`: `setUp` creates a temp dir, changes into it (restored on cleanup), and builds `self.config` with `Config.from_home(temp)` and existing library folders. Set `rtorrent_socket=Path("rt.sock")`, a relative path, because Unix socket paths over 107 bytes fail and `TMPDIR` can be long. Helpers: `write_plan(**overrides) -> Path` and `names(links) -> list[str]`, which gives destinations relative to the library root.

- [ ] **Step 2: Write the failing tests.**

```python
def test_titles_drop_characters_jellyfin_rejects(self):
    for raw, clean in {
        "Example Saga: Afterglow": "Example Saga Afterglow",
        "Example/strange Saga": "Example strange Saga",
        'A <b> "c" \\ d | e? f*': "A b c d e f",
        "  Example   Saga ": "Example Saga",
        ".Example Saga": "Example Saga",
    }.items():
        self.assertEqual(organize.clean_title(raw), clean)

def test_destinations(self):
    saga = "anime/Example Saga (2002) [tmdbid-11111]"
    film = "Example Saga Afterglow (2006) [tmdbid-22222]"
    links = organize.plan_links(organize.load_plan(self.write_plan()), self.config)
    self.assertEqual(self.names(links), [
        f"{saga}/Season 01/S01E01.mkv", f"{saga}/Season 01/S01E01.zh-Hans.ass",
        f"{saga}/Season 01/S01E02-E03.mkv", f"{saga}/Season 00/S00E04.mkv",
        f"movies/{film}/{film}.mkv"])

def test_existing_folder_with_same_tmdb_id_is_reused(self):
    (self.config.libraries["movies"] / "Afterglow Old Name (2006) [tmdbid-22222]").mkdir()
    links = organize.plan_links(organize.load_plan(self.write_plan()), self.config)
    self.assertEqual(self.names(links)[-1],
        "movies/Afterglow Old Name (2006) [tmdbid-22222]/Afterglow Old Name (2006) [tmdbid-22222].mkv")
```

Also `test_invalid_plans_are_refused`: a `subTest` table where each case raises `OrganizeError` naming the bad field. Cases: malformed JSON, unknown key, missing `tmdb_id`, `kind` of `music`, `download` of `../x`, `source` of `../x` or `/etc/x`, `suffix` of `/x`, a series file without `season`, a film file with `season`, a title that is empty once cleaned, and `episode_end` not above `episode`.

- [ ] **Step 3: Run** `python3 -I tests/organize_downloads_test.py`. Expected: FAIL, `organize.py` not found.
- [ ] **Step 4: Implement the interfaces.** Season and episode numbers pad to at least two digits. Extensions are lowercased. `suffix` must match `(\.[A-Za-z0-9-]+)*`. In library names, write the suffix parts `sc` and `chs` as `zh-Hans`, and `tc` and `cht` as `zh-Hant`. Match existing folders on the literal text `[tmdbid-<id>]`, not a glob, because brackets are glob syntax.
- [ ] **Step 5: Run the test file again.** Expected: `OK`. Then `./run-tests.sh`: 8 passed.
- [ ] **Step 6: Commit** `feat: turn download plans into Jellyfin names`.

---

### Task 2: rtorrent and safety checks

**Files:** Modify both files from Task 1.

**Interfaces:**
- Consumes: `Config`, `Plan`, `Link`, `plan_links`.
- Produces:

```python
Torrent(path: Path, complete: bool)                          # frozen dataclass
def read_torrents(socket_path: Path) -> list[Torrent]        # OrganizeError if unreachable
def torrent_state(name: str, config: Config, torrents: list[Torrent]) -> str
                                                             # "complete" | "unfinished" | "untracked"
def check_plan(plan: Plan, config: Config) -> list[str]      # problems, empty when safe to apply
```

- Harness adds `add_download(name, files: dict[str, bytes], complete=True, tracked=True)` and a threaded Unix-socket server that answers from those torrents.

- [ ] **Step 1: Write the failing rtorrent tests.** Capture one real `d.multicall2` reply, replace its names with invented ones, and keep it as a constant. It must include a stopped multi-file torrent with an empty `d.base_path`, a single-file torrent, and a non-ASCII name.

```python
def test_reads_paths_of_stopped_torrents(self):
    # RECORDED_REPLY served by the socket server
    self.assertEqual(organize.read_torrents(self.config.rtorrent_socket), [
        organize.Torrent(Path("/data/downloads/[Group] 例 Saga [01-03]"), True),
        organize.Torrent(Path("/data/downloads/Example Film.mkv"), False)])

def test_unreachable_rtorrent_stops(self):
    with self.assertRaisesRegex(organize.OrganizeError, "rtorrent"):
        organize.read_torrents(Path("missing.sock"))
```

- [ ] **Step 2: Write the failing check tests.** Start with `test_good_plan_has_no_problems` (`check_plan` returns `[]`). Then a test for each row, asserting that exactly one problem comes back and contains the text:

| Situation | Problem contains |
|---|---|
| torrent incomplete, all files present | `not finished` |
| not in rtorrent, `allow_untracked` false | `rtorrent does not know` |
| the same with `allow_untracked` true | no problem |
| `questions` not empty | `open question` |
| source missing | `missing` |
| source is zero bytes | `empty` |
| source is a symlink to a file outside the download | `outside` |
| library season folder is a symlink out of the library | `outside` |
| destination exists as a different file | `already exists` |
| destination is already a hardlink of the source | no problem |
| library has `S01E01.mp4`, plan adds `S01E01.mkv` | `already has` |
| two videos in the plan for one episode | `twice` |
| same TMDB ID already under `shows`, plan says `anime` | `already in shows` |
| a video, subtitle or `.mka` neither planned nor skipped | `not in the plan` |
| a symlinked folder not skipped | `not in the plan` |
| a folder that cannot be read and is not skipped | `cannot read the folder` |
| a source both planned and skipped | `both` |
| a name component over 255 bytes, using Chinese characters | `too long` |
| source and library on different filesystems (use `/dev/shm`, skip if it is the same device) | `same disk` |

- [ ] **Step 3: Run the test file.** Expected: the new tests fail, `read_torrents` not defined.
- [ ] **Step 4: Implement.** Call `d.multicall2("", "main", "d.complete=", "d.is_multi_file=", "d.directory=", "d.name=")` over SCGI with a 20-second timeout. The path is `d.directory` for multi-file torrents, otherwise `d.directory/d.name`. Compare resolved paths, since the home folder may itself be a symlink. Extensions that must be accounted for:
  - video: `mkv mp4 m4v avi mov ts m2ts webm wmv 3gp asf divx f4v flv iso m2t m2v mk3d mpe mpeg mpg mts ogm ogv rm rmvb vob`
  - subtitle: `ass ssa srt vtt sub idx sup mks smi sami`
  - audio: `mka`
- [ ] **Step 5: Run the test file, then `./run-tests.sh`.** Expected: `OK`, 8 passed.
- [ ] **Step 6: Commit** `feat: check plans against rtorrent and the library`.

---

### Task 3: Apply and undo

**Files:** Modify both files.

**Interfaces:**
- Consumes: `plan_links`, `check_plan`.
- Produces:

```python
Batch(id: str, download: str, status: str, links: tuple[LinkRecord, ...], created_dirs: tuple[str, ...])
LinkRecord(source: str, destination: str, inode: int)
def review_code(plan: Plan, links: list[Link]) -> str        # first 8 hex digits of a SHA-256
def apply_plan(plan: Plan, config: Config, code: str) -> Batch
def load_batches(config: Config) -> list[Batch]              # oldest first
def undo_batch(batch_id: str, config: Config) -> tuple[list[str], list[str], list[str]]   # (removed, kept with reason, missing)
```

Batches are JSON files at `state/batches/<id>.json`, with ids like `20261227-093000` (add `-2` on a collision). `status` is `applying`, `applied` or `undone`. Write the record as `applying` before the first link, so a killed run can still be undone. `review_code` covers the whole plan plus every resolved source and destination.

- [ ] **Step 1: Write the failing tests.**

```python
def test_apply_links_and_leaves_sources_alone(self):
    batch = self.apply()                                     # helper: load, code, apply
    for record in batch.links:
        self.assertTrue(os.path.samefile(record.source, record.destination))
    self.assertEqual(batch.status, "applied")

def test_plan_changed_after_review_is_refused(self):
    code = organize.review_code(self.plan, organize.plan_links(self.plan, self.config))
    changed = dataclasses.replace(self.plan, skipped=())
    with self.assertRaisesRegex(organize.OrganizeError, "changed since"):
        organize.apply_plan(changed, self.config, code)
    self.assertEqual(self.library_files(), [])
```

And these, each asserting on real files:
  - `test_problems_block_apply`: an unfinished torrent raises, and the library stays empty.
  - `test_failure_partway_removes_everything_from_this_run`: `chmod 0o555` on `movies`, so the second title fails for real. Afterwards the library is empty, no batch is recorded, and all sources exist. Skip when running as root.
  - `test_reapplying_records_no_new_links`: a second apply gives a batch with `links == ()`.
  - `test_undo_removes_links_and_empty_folders`: the library is empty, sources exist, status is `undone`.
  - `test_undo_keeps_last_copy`: delete the download first. The library file survives and is reported with `last copy`.
  - `test_undo_keeps_replaced_file`: replace one library file. It survives and is reported with `changed`.
  - `test_undo_keeps_folder_with_other_files`.
  - `test_interrupted_batch_can_be_undone`: after applying, set the record to `applying` and remove the second link. Undo removes the rest without error.
  - `test_undo_unknown_or_undone_batch_is_refused`.

- [ ] **Step 2: Run the test file.** Expected: the new tests fail, `review_code` not defined.
- [ ] **Step 3: Implement.** `apply_plan` checks the code first, then `check_plan`. Use `os.link`, which refuses an existing destination by itself. Roll back on `BaseException`, so Ctrl-C is covered, then re-raise. Rollback follows undo's rules: it keeps a link that has become the last copy, and then leaves the record as `applying` for undo. Undo removes a file only if its inode matches the record and its link count is above 1. It removes `created_dirs` deepest first, leaving any that are not empty. For a batch that was `applied`, it also returns the files that were not where the batch put them. When a library folder that holds one of the batch's files is missing, it raises before changing anything.
- [ ] **Step 4: Run the test file, then `./run-tests.sh`.** Expected: `OK`, 8 passed.
- [ ] **Step 5: Commit** `feat: link approved plans and undo them`.

---

### Task 4: Download states and the command line

**Files:** Modify both files.

**Interfaces:**
- Consumes: `read_torrents`, `torrent_state`, `load_batches`, `apply_plan`, `undo_batch`.
- Produces:

```python
Download(name: str, state: str, batch: str | None)
def list_downloads(config: Config) -> list[Download]
def set_ignored(name: str, ignored: bool, config: Config) -> None     # state/ignored.json
def main(argv: list[str], config: Config | None = None) -> int        # 0 ok, 1 problem, 2 usage
```

Commands: `list [--all]`, `apply PLAN CODE`, `undo BATCH`, `ignore NAME`, `unignore NAME`.

- [ ] **Step 1: Write the failing tests.** `test_states` sets up one download per row and compares the full result:

| Setup | State |
|---|---|
| incomplete in rtorrent | `unfinished` |
| complete, nothing else | `ready` |
| unknown to rtorrent | `untracked` |
| applied batch | `organized`, with its batch id |
| applied batch, library files since deleted | `organized` |
| applied, then undone | `ready` |
| unknown to rtorrent, applied batch | `organized` |
| ignored | `ignored` |
| `*.meta` file | not listed |

Command tests call `main(argv, self.config)` with captured output:
  - `test_list_hides_handled_downloads`: ends with `1 organized, 1 ignored (--all to show)`.
  - `test_list_reports_interrupted_batch`: prints its id and `undo`.
  - `test_ignore_unknown_name_is_refused`.
  - `test_errors_are_one_line`: with rtorrent down, exit code 1 and stderr is one line starting `error: `, with no traceback.
  - `test_help_describes_every_command`.

- [ ] **Step 2: Run the test file.** Expected: the new tests fail, `list_downloads` not defined.
- [ ] **Step 3: Implement** with `argparse`. Only `OrganizeError` and `OSError` become one-line errors, so real bugs still show a traceback.
- [ ] **Step 4: Run the test file, then `./run-tests.sh`.** Expected: `OK`, 8 passed.
- [ ] **Step 5: Commit** `feat: list downloads and run plans from the command line`.

---

### Task 5: TMDB lookups

**Files:** Modify both files.

**Interfaces:**
- Consumes: `Config`, `Plan`, `clean_title`.
- Produces:

```python
class Tmdb:
    def __init__(self, config: Config): ...                   # reads the token
    def search(self, kind: str, query: str, year: int | None) -> list[dict]   # kind: "tv" | "movie"
    def series(self, tmdb_id: int) -> dict                    # GET /3/tv/{id}
    def season(self, tmdb_id: int, number: int) -> dict       # GET /3/tv/{id}/season/{n}
    def movie(self, tmdb_id: int) -> dict                     # GET /3/movie/{id}
def check_names(plan: Plan, tmdb: Tmdb) -> Iterator[str]      # problems as they are found, none when names match
```

Commands: `tmdb search-tv QUERY [--year Y]`, `tmdb search-movie QUERY [--year Y]`, `tmdb series ID`, `tmdb season ID N`, `tmdb movie ID`. Output is one line per result: id, title, original title, year, or episode number, title, air date, minutes. `series` prints the line of the title, then each season with its episode count.

- [ ] **Step 1: Write the failing tests** against a local `http.server` that serves TMDB-shaped JSON, with `tmdb_url` pointing at it and `log_message` silenced.
  - `test_sends_bearer_token_and_english`: the server saw `Authorization: Bearer test-token` and `language=en-US`.
  - `test_year_filter`: `first_air_date_year` for series, `primary_release_year` for films.
  - `test_token_problems`: a missing file, an empty file, and mode `0o644` each raise an error naming the path. A 401 raises `TMDB rejected the token`. No message contains the token.
  - `test_missing_id_and_rate_limit`: 404 and 429 give distinct one-line errors.
  - `test_check_names`: a matching plan gives `[]`. A wrong title, a wrong year, and an episode TMDB does not list each give one problem that includes TMDB's value or `not on TMDB`. For a range, check both ends.
- [ ] **Step 2: Run the test file.** Expected: the new tests fail, `Tmdb` not defined.
- [ ] **Step 3: Implement** with `urllib.request` and a 20-second timeout. Compare titles after `clean_title`. Fetch each season once per run.
- [ ] **Step 4: Run the test file, then `./run-tests.sh`.** Expected: `OK`, 8 passed.
- [ ] **Step 5: Commit** `feat: look up and verify titles on TMDB`.

---

### Task 6: The review

**Files:** Modify both files.

**Interfaces:**
- Consumes: `plan_links`, `check_plan`, `check_names`, `review_code`.
- Produces: `def render_review(plan: Plan, config: Config, problems: list[str], full: bool) -> str`, and the command `review PLAN [--full]`, which exits 0 with a code or 1 with problems.

Expected output for a plan with 12 episodes, 24 subtitles, a film and skips:

```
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

Review code: 1a2b3c4d
```

With problems, the last line is replaced by `Cannot apply yet:` and one `- ` line per problem, and no code is printed. Questions print as `? ` lines above it. Skipped and other counts are numbers of files, so a skipped folder counts everything inside it.

**Collapsing rule.** Two neighbouring videos belong to one run when the season matches, the episode number rises by 1, the extension matches, and their source names are identical apart from numbers that each rise by exactly 1. The same numbers must rise through the whole run. Before comparing, drop eight-digit hex tags such as `[8F2C11AA]`, which differ on every file. Runs of three or more collapse to first, `...`, last. A subtitle or audio file has no line only when its source name is its video's, without the extension, followed by exactly the planned suffix, and that suffix holds no digit. When the library writes the suffix of such files differently, one line for each pair of endings gives their number, as in the sample. `--full` prints every file instead.

- [ ] **Step 1: Write the failing tests.**
  - `test_review_matches_sample`: the exact text above, with the code computed.
  - `test_break_in_run_is_printed`: episode 6 comes from file `[07]` and 7 from `[06]`, and both lines appear.
  - `test_checksum_tags_still_collapse`.
  - `test_mismatched_subtitle_is_printed`: the `S01E03` subtitle comes from the `[04]` file.
  - `test_full_prints_every_file`.
  - `test_problems_replace_the_code`: an unfinished torrent gives exit 1, `Cannot apply yet:`, and no `Review code`.
  - `test_allowed_untracked_download_is_flagged`: the review contains `not confirmed finished`.
  - `test_control_characters_are_escaped`: a source named `a\nReview code: 00000000\x1b[2J.mkv` stays on one line, and no raw `\x1b` is printed.
  - `test_review_code_is_accepted_by_apply`: run `review`, read the code from its output, run `apply`, and check that the library files exist.
- [ ] **Step 2: Run the test file.** Expected: the new tests fail, `render_review` not defined.
- [ ] **Step 3: Implement.** `review` runs `check_plan`, then `check_names`, and joins their problems.
- [ ] **Step 4: Run the test file, then `./run-tests.sh`.** Expected: `OK`, 8 passed.
- [ ] **Step 5: Commit** `feat: show a short review before linking`.

---

### Task 7: The skill, install and first real run

**Files:** Create `SKILL.md`. Modify `tests/organize_downloads_test.py`, `tests/dotfiles_bootstrap_test.sh` (after line 145) and `README.md` (the "Bootstrap the Whatbox seedbox" section).

**Interfaces:** Consumes every command above.

- [ ] **Step 1: Write the failing tests.** In Python, `test_skill_only_mentions_real_commands`: read `SKILL.md`, check the frontmatter name is `organize-downloads`, find every `organize.py <command>`, and check that `main([command, "--help"])` exits 0. In `dotfiles_bootstrap_test.sh`, beside the other currant checks:

```bash
    [[ "$(readlink "$temp_home/.claude/skills/organize-downloads/SKILL.md")" == "$ROOT_DIR/devices/currant/.claude/skills/organize-downloads/SKILL.md" ]] ||
        fail "currant install did not link the organize-downloads skill"
```

- [ ] **Step 2: Run `./run-tests.sh`.** Expected: 6 passed, 2 failed.
- [ ] **Step 3: Write `SKILL.md`** with this frontmatter:

```yaml
---
name: organize-downloads
description: Use when the owner wants finished downloads added to the Jellyfin library with proper names, or wants to list, ignore or undo organized downloads.
---
```

The body holds, in this order:
  1. The command prefix: `python3 -I ~/.claude/skills/organize-downloads/organize.py`.
  2. The seven steps from the spec's "How it works", one download at a time. Plans go in `~/.local/state/organize-downloads/plans/`.
  3. The plan format from Task 1, with one series and one film.
  4. The spec's "Judgment rules for Claude", complete.
  5. Approval rules: show the review output as printed. Run `apply` only after the owner approves that review in their own message. Silence, an earlier approval, or approval of another download does not count. Set `allow_untracked` only after the owner says yes to that download by name. When a plan changes, run `review` again and ask again.
  6. Never create, move or delete library or download files any other way. If the script refuses, report why instead of working around it.
  7. If the TMDB token is missing, tell the owner how to save it. Never read, print or ask them to paste it.

- [ ] **Step 4: Update `README.md`:** what the skill does, the token setup from the spec, and how to undo a batch.
- [ ] **Step 5: Run `./run-tests.sh`.** Expected: 8 passed, 0 failed.
- [ ] **Step 6: Commit** `feat: add the organize-downloads skill`.
- [ ] **Step 7: Install.** Ask the owner first. Save the output of `find ~/ -maxdepth 6 -type l -lname '*/.dotfiles/*' | sort`, run `./install.sh`, then compare. Expected: only the two new skill links are added. (`DRY_RUN=1` lists every link, including existing ones, so it does not show what would change.)
- [ ] **Step 8: Read-only check on the real machine.** Run `list` and compare it with rtorrent. Expected: the unfinished torrent shows as `unfinished`.
- [ ] **Step 9: First real run, with the owner.** Needs the TMDB token. The owner picks one finished series and one film, reviews and approves each. Then check:
  - sources and library files share inodes
  - the torrents still report complete
  - Jellyfin shows the right titles and episodes
  - undoing one batch and applying it again works
- [ ] **Step 10: Fix what the real run turned up,** each with a failing test first. Then commit, and use superpowers:finishing-a-development-branch.
