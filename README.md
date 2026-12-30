# Dotfiles

Personal dotfiles managed with a single-branch structure. Shared configuration lives in `shared/`, device-specific configuration lives in `devices/<hostname>/`.

## Structure

```
dotfiles/
├── shared/           # Configuration shared across all machines
│   ├── .gitconfig    # Base git config (includes ~/.gitconfig.local)
│   ├── .tmux.conf
│   ├── TMUX_GUIDE.md # Tmux configuration guide
│   ├── HERDR_GUIDE.md # Herdr configuration guide
│   ├── .myclirc
│   └── ...
├── devices/          # Machine-specific configuration (one dir per `hostname -s`)
│   ├── insta-laptop/
│   ├── bento/
│   ├── Ziyuns-Mac-mini/
│   └── ...
├── install.sh        # Create symlinks
├── uninstall.sh      # Remove symlinks
└── migrate.sh        # Migrate from bare repo
```

## Dependencies

The shared configuration expects certain tools to be installed. These are optional—the config guards against missing tools—but for full functionality:

### FZF (Fuzzy Finder)

Install via git (preferred method for consistent shell integration):

```bash
git clone --depth 1 https://github.com/junegunn/fzf.git ~/.fzf
~/.fzf/install
```

This creates `~/.fzf.zsh` which is sourced by `shared/.zshrc.common`.

### Agkozak ZSH Prompt

Oh-my-zsh theme used by `shared/.zshrc.common`. Install via git:

```bash
git clone --depth 1 https://github.com/agkozak/agkozak-zsh-theme ~/.oh-my-zsh/custom/themes/agkozak
ln -s ~/.oh-my-zsh/custom/themes/agkozak/agkozak-zsh-prompt.plugin.zsh ~/.oh-my-zsh/custom/themes/agkozak.zsh-theme
```

### Other Tools

- `ncdu` - disk usage analyzer (aliased to `du` if available)
- `htop` - process viewer (aliased to `top` if available)
- `prettyping` - prettier ping with colors (aliased to `ping` if available; **note:** overrides system `ping`)
- `bat` - syntax-highlighted file viewer (used by fzf previews)
- `fd` - fast file finder (used by fzf)
- `eza` - modern `ls` replacement (aliased to `ls` if available)
- `nvim` - Neovim text editor (set as `$EDITOR`)
- `gh` - GitHub CLI (required for `pr-checkout` function)
- `jq` - JSON processor (required for `pr-checkout` function)
- `zoxide` - smarter cd command (oh-my-zsh plugin)
- `tig` - text-mode interface for git (oh-my-zsh plugin)

Install via Homebrew:
```bash
brew install ncdu htop prettyping bat fd eza neovim gh jq zoxide tig
```

### Zsh startup files

Use zsh startup files by responsibility:

- `~/.zprofile.macos` contains macOS login-shell environment shared by personal Apple devices.
- `~/.zprofile` is for login-shell environment inherited by child processes: Homebrew `shellenv`, durable PATH entries, and language or tool paths.
- `~/.zshrc` is for interactive shell behavior: Oh My Zsh, prompt, plugins, completions, aliases, and shell functions.
- `~/.zshenv` is read by every zsh, including non-interactive `zsh -c '...'`. It is a machine-local, untracked file (seeded by `install.sh`) that sources the repo-managed `~/.zshenv.shared`. Keeping it local lets machine tooling append its own setup without churning this repo; `~/.zshenv.shared` holds env every shell needs (e.g. fzf on PATH for the tmux file-picker popup).
- Non-login interactive shells such as `zsh -ic '...'` do not read `~/.zprofile`; they inherit PATH from their parent process.

Personal Apple device `.zprofile` files should source `~/.zprofile.macos`. Device-specific `.zshrc` files should set `DEVICE_PLUGINS` before sourcing `~/.zshrc.common`. Avoid adding installer PATH snippets to both `.zprofile` and `.zshrc`; put durable entries in `.zprofile` and keep them idempotent.

Bento's `devices/bento/.shellrc.d/000_environment.zsh` loads `~/.shellenv.d/*.sh` and `*.zsh` in lexical order before the interactive NVM and pyenv hooks, for remotes whose `~/.zshrc` only loads `~/.shellrc.d`. `./install.sh bento` links that hook; keep `~/.zshrc` machine-local and do not duplicate the environment loader there.

### Tailscale CLI on the Mac mini

`./install.sh Ziyuns-Mac-mini` links the App Store Tailscale CLI launcher into
`~/.local/bin/tailscale`. It uses the installed app in `/Applications`; no alias
or additional PATH entry is needed.

## Recipes

### Install dotfiles on a new system

```bash
git clone git@github.com:ziyunli/dotfiles.git ~/.dotfiles
cd ~/.dotfiles
./install.sh              # Uses $(hostname -s) as device name
# or
./install.sh <device>     # Specify device explicitly
```

`shared/.codex/config.toml` provides the Codex CLI defaults (`gpt-6.2-sol` with `xhigh` reasoning). `install.sh` copies it to `~/.codex/config.toml` only when that local path is absent; this is a fresh-install-only seed, not a symlink or ongoing sync. Existing Codex configuration and overrides remain local and untouched, and uninstall leaves the local file in place.


### Bootstrap a new Mac

Install Homebrew first:

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

Add Homebrew to login shells so `brew` is available after opening a new terminal:

```bash
echo >> ~/.zprofile
echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
eval "$(/opt/homebrew/bin/brew shellenv)"
```

After the dotfiles are installed, personal Apple device `.zprofile` files source the repo-managed `~/.zprofile.macos` for this setup.

Install and authenticate GitHub CLI, then add an SSH key for SSH-based GitHub clones:

```bash
brew install gh
gh auth login
ssh-keygen -t ed25519 -C "your_email@example.com"
eval "$(ssh-agent -s)"
ssh-add ~/.ssh/id_ed25519
gh ssh-key add ~/.ssh/id_ed25519.pub --title "personal laptop"
```

Install Oh My Zsh:

```bash
sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)"
```

Install the shell dependencies used by `shared/.zshrc.common`:

```bash
git clone --depth 1 https://github.com/junegunn/fzf.git ~/.fzf
~/.fzf/install

git clone --depth 1 https://github.com/agkozak/agkozak-zsh-theme ~/.oh-my-zsh/custom/themes/agkozak
ln -s ~/.oh-my-zsh/custom/themes/agkozak/agkozak-zsh-prompt.plugin.zsh ~/.oh-my-zsh/custom/themes/agkozak.zsh-theme
```

Then install the dotfiles for the current hostname:

```bash
git clone git@github.com:ziyunli/dotfiles.git ~/.dotfiles
cd ~/.dotfiles
./install.sh
```

### Bootstrap the Whatbox seedbox

`devices/currant/` configures the [Whatbox](https://whatbox.ca) slot, named after its host (`currant.whatbox.ca`). There is no root or Homebrew, so everything installs under `$HOME`.

Install FZF as described in [Dependencies](#dependencies), then Oh My Zsh, the Agkozak prompt (after Oh My Zsh, from the same section), and the remaining tools:

```bash
sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)"

# git-delta provides the pager that shared/.gitconfig requires
cargo install bat zoxide fd-find eza git-delta --locked

curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | bash
curl -fsSL https://claude.ai/install.sh | bash

# https://whatbox.ca/wiki/youtube-dlp
mkdir -p ~/bin
curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp -o ~/bin/yt-dlp
chmod +x ~/bin/yt-dlp
```

Create `~/.gitconfig.local` (see [User-Maintained Files](#user-maintained-files)). `install.sh` leaves an existing `~/.zshrc` alone, including the one Oh My Zsh generates, so move it aside first:

```bash
mv ~/.zshrc ~/.zshrc.pre-dotfiles
cd ~/.dotfiles
./install.sh
```

Open a new login shell and run `nvm install` from `~` to install the Node version in `~/.nvmrc`. See [Multica MCP](#multica-mcp) for the MCP server, and the [Whatbox wiki](https://whatbox.ca/wiki/Jellyfin) for Jellyfin hosting.

`install.sh` also links the `organize-downloads` skill. Run `/organize-downloads` in Claude Code to add finished downloads in `~/downloads` to the Jellyfin library in `~/watch`. Claude proposes names and shows a review, and hardlinks the files only after you approve it, so the originals keep seeding.

It looks titles up on TMDB with your API Read Access Token (not the shorter API key). Save it from your own terminal. The command asks for the token, so it stays out of the shell history, and leaves the file with mode 600:

```bash
(printf 'TMDB token: ' && read -rs token && echo && [ -n "$token" ] && install -D -m 600 /dev/null ~/.config/organize-downloads/tmdb-token && printf '%s\n' "$token" > ~/.config/organize-downloads/tmdb-token)
```

Each approved download is one batch, and `apply` prints the command that undoes it. To undo one later, find its batch id with `list --all`, then pass it to `undo`:

```bash
python3 -I ~/.claude/skills/organize-downloads/organize.py list --all
python3 -I ~/.claude/skills/organize-downloads/organize.py undo <batch-id>
```

Undo takes that batch's files out of the library. It keeps any file that was replaced since, or that is the last copy.

### Shell shortcuts for coding agents

`freshen` updates the installed coding CLIs and runs Homebrew upgrades without asking for confirmation. Standalone `brew upgrade` keeps its usual behavior.

`claudeyolo`, `codexyolo`, `ompyolo`, `agyyolo`, `opencodeyolo`, and `ampyolo` opt into skipping tool approvals. `claudeyolo` leaves Claude's effort unchanged; `codexyolo` also disables the Codex sandbox; `opencodeyolo` still honors explicit denials. `pigood` starts Pi at `xhigh` without changing project trust; Pi already runs ordinary tools without approval prompts.

### Install herdr agent integrations

[Herdr](https://herdr.dev) tracks each agent pane's state through a per-agent hook script. Those scripts live in each agent's own config directory and are **not** tracked in this repo, so every machine needs its own copy — install one per agent CLI in use here:

```bash
herdr integration install claude
herdr integration install pi
herdr integration install opencode
herdr integration install codex
herdr integration install omp
```

Run these *after* `./install.sh`, not before: `herdr integration install claude` registers its hook in `~/.claude/settings.json`, which `install.sh` symlinks into this repo. That install dirties the working tree and needs the fixups described in [`shared/HERDR_GUIDE.md`](shared/HERDR_GUIDE.md) — a portable `~` path, the missing-script guard, and pretty-printed JSON.

Hook state is per-machine, so `herdr integration status` is the only authority on what is actually installed here; it lists every supported agent with its hook path and version. `freshen` reinstalls outdated hooks after its updates, except `claude`, which it reports for a manual reinstall.

### Preview what install/uninstall would do

```bash
DRY_RUN=1 ./install.sh
DRY_RUN=1 ./uninstall.sh
```

### Add a new shared config file

```bash
cd ~/.dotfiles
# Add the file to shared/
cp ~/.some-new-config shared/.some-new-config
# Or create it directly
vim shared/.some-new-config

# Link it to $HOME
./install.sh

# Commit
git add shared/.some-new-config
git commit -m "add some-new-config"
```

### Add a device-specific config file

```bash
cd ~/.dotfiles
mkdir -p devices/$(hostname -s)
cp ~/.device-specific-config devices/$(hostname -s)/.device-specific-config

./install.sh

git add devices/
git commit -m "add device-specific config for $(hostname -s)"
```

### Add a new device

```bash
cd ~/.dotfiles
mkdir -p devices/<new-hostname>
# Copy any device-specific files
cp ~/.zshrc devices/<new-hostname>/.zshrc

git add devices/<new-hostname>
git commit -m "add device config for <new-hostname>"
```

### Remove all symlinks (uninstall)

```bash
cd ~/.dotfiles
./uninstall.sh

# Restore backed-up files if needed
ls ~/.dotfiles-backup-*/
cp ~/.dotfiles-backup-*/.some-file ~/
```

### Re-link after pulling changes

```bash
cd ~/.dotfiles
git pull
./install.sh    # Safe to re-run; skips already-correct symlinks
```

### Check which files are linked

```bash
# List all symlinks in $HOME pointing to dotfiles
find ~ -maxdepth 3 -type l -exec sh -c 'readlink "$1" | grep -q "\.dotfiles" && echo "$1 -> $(readlink "$1")"' _ {} \; 2>/dev/null
```

### Migrate from bare repo pattern

If you're using the old bare repo setup (`git --git-dir=$HOME/.dotfiles --work-tree=$HOME`):

```bash
# Option 1: Run migrate script directly
./migrate.sh <device-name>

# Option 2: Manual migration
git clone git@github.com:ziyunli/dotfiles.git ~/.dotfiles-new
mv ~/.dotfiles ~/.dotfiles.bare-backup
mv ~/.dotfiles-new ~/.dotfiles
~/.dotfiles/install.sh <device-name>

# Clean up: remove dotfiles() function from .zshrc/.bashrc
# Then delete backup once verified: rm -rf ~/.dotfiles.bare-backup
```

## User-Maintained Files

These files are created and maintained by the user. `~/.gitconfig.local` is personal and gitignored (never committed); the per-device `.dotfiles-skip` and `.dotfiles-merge` control files are committed under `devices/<hostname>/`.

### `~/.gitconfig.local` (required)

Personal git settings included by `shared/.gitconfig`. Create from the template:

```bash
cp ~/.dotfiles/.gitconfig.local.example ~/.gitconfig.local
# Then edit with your details
```

```gitconfig
[user]
    name = Your Name
    email = your@email.com

[github]
    user = yourusername

[credential]
    helper = osxkeychain  # or appropriate helper for your OS
```

`install.sh` will remind you if this file is missing.

### `devices/<hostname>/.dotfiles-skip` (optional)

Lists paths from `shared/` that should NOT be symlinked for this device. One path per line, relative to `$HOME`. Lines starting with `#` are comments.

```bash
# Example: devices/bento/.dotfiles-skip
# The company environment manages these directly.
.claude/settings.json
```

Use this when a device manages certain configs externally (e.g., corporate-managed settings) or when a shared config conflicts with device-specific needs.

### `devices/<hostname>/.dotfiles-merge` (optional)

Lists paths that should be **deep-merged** instead of symlinked. One path per line, relative to `$HOME`. Lines starting with `#` are comments.

```bash
# Example: devices/insta-laptop/.dotfiles-merge
.claude/settings.json
.config/opencode.personal.json
.pi/agent/settings.json
```

For each listed path, `install.sh` composes up to three layers, normally with later layers winning:

```
shared/<path>  ->  devices/<hostname>/<path>  ->  existing ~/<path>
  (base)             (optional device layer)         (optional local)
```

The result is written as a real file, never a symlink, so an externally-managed local file (e.g. company-injected settings) keeps its own values while your shared and device-specific settings merge in. When no `devices/<hostname>/<path>` fragment exists, this reduces to the original `shared -> local` merge. Merge semantics (`merge-json.sh`): objects merge recursively, arrays union, and scalar conflicts resolve to the later layer; conflicts are reported to stderr.

For example, `.config/opencode.personal.json` is composed from the shared `superpowers` plugin plus a work-device `model` override, then loaded by opencode via `OPENCODE_CONFIG` (exported from `.zshenv.shared`). `.claude/settings.json` has only a shared source, so its device layer is a no-op.

## AI harness configs (Pi and omp)

Both harnesses are tracked with a work/personal split:

| File | Layer | Purpose |
| ---- | ----- | ------- |
| `shared/.pi/agent/settings.json` | shared | Pi base settings with no model allowlist; personal devices merge in their own OpenAI default |
| `devices/<work-host>/.pi/agent/settings.json` | device | Work overlay: Tally gateway `enabledModels` allowlist (merged, arrays union) |
| `devices/<personal-host>/.pi/agent/settings.json` | device | Personal Pi default: `openai-codex/gpt-6.2-sol` at the shared `xhigh` thinking level; merged with shared settings |
| `shared/.pi/agent/APPEND_SYSTEM.md` | shared | Personal prompt appended to every Pi session (both work and personal) |
| `shared/.omp/agent/config.yml` | shared | Personal omp defaults to `openai-codex/gpt-6.2-sol:xhigh`; model roles use the personal OpenAI catalog (work routing is separate) |
| `devices/<work-host>/.omp/agent/config.yml` | device | Work omp config: model roles on the internal Tally gateway (`bento` and `insta-laptop` ship two named profiles, both defaulting to Sol 6.2 `xhigh` — see [OMP_MODELS.md](OMP_MODELS.md)) |
| `devices/Ziyuns-M5-MBP/.omp/agent/config.yml` | device | Personal Sol-first omp roles with local `task`, `tiny`, and `commit` models; preserves the local theme and web-search order |
| `devices/Ziyuns-M5-MBP/.omp/agent/models.yml` | device | Credential-free local ds4 provider catalog; linked to `~/.omp/agent/models.yml` |
| `shared/.omp/agent/APPEND_SYSTEM.md` | shared | Personal prompt appended to every omp session (task subagents don't inherit it) |
| `devices/Ziyuns-M5-MBP/.config/skillshare/config.yaml` | device | skillshare source config: skill targets for every Agent plus the MCP servers it writes into their native files; linked to `~/.config/skillshare/config.yaml` (skillshare writes through the symlink) |

When a device's Pi overlay declares both `defaultProvider` and `defaultModel`, `./install.sh <device>` reapplies that pair, even over a model previously saved by Pi. Other local settings keep their usual merge precedence, including `defaultThinkingLevel`. Work overlays only supply an `enabledModels` allowlist, so work-device model defaults remain local. On work devices, the gateway provider definitions (`~/.omp/agent/models.yml`, `~/.pi/agent/models.json`) and `~/.pi/agent/AGENTS.md` are Instacart-managed and intentionally not tracked. The personal device's credential-free local catalogs are tracked only in its device directory, never in `shared/`.

The **bento** and **insta-laptop** work-device omp configs ship two named model
presets — `provider-diverse` (active) and `baseline-reasoning` (available) —
switchable with `/modelpreset switch`. Both default the main conversation to
`instacart-openai/gpt-6.2-sol:xhigh` with `defaultThinkingLevel: high`; the
presets differ only in how the specialist/worker lanes are staffed. The laptop
keeps its own UI, expanded catalog, and compaction settings. Its hostname is
`Stephen-CFL6GJN2YR`, but its installed profile is `insta-laptop`; reinstall with
`./install.sh insta-laptop`. Personal-device routing is described below.
[`OMP_MODELS.md`](OMP_MODELS.md) documents every role's purpose and trigger, the
full profile comparison, switching caveats, the Tally credit economics, and the
[personal-device routing](OMP_MODELS.md#personal-device-routing-2026-11-19).

- `provider-diverse` keeps provider diversity for the workers: Sol 6.2 `xhigh` orchestrates the main conversation, DeepSeek v4.1 Flash runs `task`, GLM 5.3 Flash `smol`, Gemini 4 Carbon `slow`/`designer`, Gemini 4 Hydrogen at `high` runs `vision`, and Opus 5.5 runs `plan`.
- `baseline-reasoning` keeps the same Sol 6.2 `xhigh` main session, with its other assignments unchanged: worker work on GPT 6 Luna (`xhigh` for `task`/`vision`), and Sol 6.1 for planning and `slow`/`designer`.
- Specialist fallbacks are shared by both presets: `slow`/`designer` fail over to `instacart-openai/gpt-6.1-sol:high`, and `vision` fails over to `vertex-proxy/gemini-3.8-flash:medium`. They are availability recovery, not escalation, and presets never swap them.
- The advisor runtime stays off (`advisor.enabled: false`) even though the `advisor` role is assigned to Sol 6.1.
- `judge` is unassigned: the work catalog no longer carries the old Decisions provider, and `retry.fallbackChains.judge` stays `[]`.
- GPT 5.6 Luna was dropped from the catalog, so it is gone from both the `task` and `smol` fallback chains. Managed config refresh preserves user-authored fallback chains, which is why such a stale entry can outlive its model.
- General-purpose task agents resolve `modelRoles.task` (with `retry.fallbackChains.task` as fallbacks). Bundled scouts and sonic use `smol`; `reviewer` uses `slow` (Gemini 4 Carbon on the active preset); both tracked work configs override `security-reviewer` to `@slow` via `task.agentModelOverrides`. On bento the live config is a symlink to its tracked file, so that override and the `tiny` fallback are active there; the laptop's live deployment is managed on that device. `APPEND_SYSTEM.md` tells both harnesses to keep frontier models out of implementation paths.

On personal devices, the shared omp config defaults to
`openai-codex/gpt-6.2-sol:xhigh`; the `Ziyuns-M5-MBP` override uses that same
default and assigns `openai-codex/gpt-6-luna` to `smol` and `memory`.
`ollama/qwen3.5:4b-32k:off` handles `commit` and `tiny`, and
`ds4/qwen3.8-flash-next:medium` handles `task`. Sol 6.1 handles `slow`,
`vision`, `plan`, `designer`, and `advisor`. No personal omp role or retry
fallback selects `google-antigravity/*`. Personal Pi uses the built-in
`openai-codex/gpt-6.2-sol` selector, not the work gateway. Credentials remain
local. Run `./install.sh <device>` to apply the tracked Pi model on each device.

The personal device sets `title.generator: tiny` so automatic session titles use
the local `tiny` role rather than a fork of the conversation model. Thinking is
disabled for both lightweight roles. They use `qwen3.5:4b-32k`, a local build of
`qwen3.5:4b` capped at a 32K context: without a cap, Ollama sizes the context by
VRAM (256K on 128 GB), which nearly triples the model's memory. The tracked
Modelfile is linked to `~/.config/ollama/`. On a fresh machine, after
`./install.sh`, create it (no download beyond the base model):

```sh
ollama pull qwen3.5:4b
ollama create qwen3.5:4b-32k -f ~/.config/ollama/qwen3.5-4b-32k.Modelfile
```

The derived model is a snapshot: re-run the `ollama create` line after re-pulling
`qwen3.5:4b` or editing the Modelfile.

### Local ds4 task workers on the personal device

`devices/Ziyuns-M5-MBP/.local/bin/ds4-serve` is a foreground launcher for
Qwen3.8 Flash Next Q4. `./install.sh Ziyuns-M5-MBP` links it into `~/.local/bin`.
Run `ds4-serve` in one terminal, then use omp in another. Ctrl-C stops the
server and releases its model memory; it is not started at login or by Pi.
The runtime defaults to `~/codebase/ds4` (`DS4_RUNTIME_DIR` overrides it) and
must already be built with `make`. The launcher does not build or download.

Download the pinned, self-contained GGUF without changing the checkout's
existing `ds4flash.gguf` symlink:

```sh
uv tool run --from huggingface-hub==1.24.0 hf download \
  antirez/qwen3.8-flash-next-gguf Qwen3.8-Flash-Next-Q4.gguf \
  --revision d600fe1a43d2e1cdcadb85144ce3142f66f9eefe \
  --local-dir "$HOME/codebase/ds4/gguf"
shasum -a 256 "$HOME/codebase/ds4/gguf/Qwen3.8-Flash-Next-Q4.gguf"
```

Verify SHA-256 `680944460a8cbe93ba8b6d7b6107213ffb7e22320bd913000e563ca0a0f25a8a`
and size `177280286720` bytes before starting the model. Its n-gram table stays
on SSD; main/MTP weights occupy about 69.74 GiB of unified memory, plus runtime
and context buffers.

The credential-free local provider catalog is tracked at
[`devices/Ziyuns-M5-MBP/.omp/agent/models.yml`](devices/Ziyuns-M5-MBP/.omp/agent/models.yml).
`./install.sh Ziyuns-M5-MBP` links it to `~/.omp/agent/models.yml`; edit the tracked
file to change the local provider. Keep work-device gateway catalogs untracked.

The launcher and provider use the dedicated loopback port `8040`, leaving
Laguna's port `8000` unchanged. Both cap context at 100000 tokens; change them
together (`tests/ds4_config_test.py` fails when the launcher and the Pi or omp
catalogs disagree). The server runs Qwen's built-in MTP speculative decoding with
`--mtp-exact-sampling`, the mode ds4 documents for non-zero temperature (omp
samples at 1.0); on the M5 Max it measured about 1.25x faster decode for about
0.4 GiB more memory. It keeps one resident session, so concurrent workers queue
rather than loading additional copies of the model.
Private KV checkpoints live under `${XDG_CACHE_HOME:-$HOME/.cache}/ds4/qwen38-q4/kv`
with an 8192 MiB disk budget. Checkpoints contain prompts and model state.

The device's `task` role prefers local Qwen and automatically falls back to
`openai-codex/gpt-6-luna:high` when ds4 is stopped or a local request fails.
Start `ds4-serve` to use the local worker; falling back sends the task's context
to the cloud and consumes cloud quota. Main chat, scouts, review, and other
roles keep their existing providers, so this is a local-first worker lane,
not a fully offline omp configuration. Titles and commit messages remain on
Ollama, not ds4.

### omp extensions on the personal device

Plugins are installed separately from dotfile symlinks. The migrated Pi packages
live under `~/.omp/plugins`; no Pi configuration or credentials are copied.

```sh
omp plugin install github:obra/superpowers npm:@ff-labs/pi-fff
omp plugin install npm:@ollama/pi-web-search npm:pi-web-access
omp plugin disable @ollama/pi-web-search
omp plugin disable pi-web-access
```

- **Superpowers 7.0.0:** enabled; loads its extension and 15 skills, including
  `/skill:brainstorming`, `/skill:writing-plans`, and `/skill:systematic-debugging`.
- **pi-fff 0.11.0:** enabled in its default `tools-and-ui` mode. Adds discoverable
  `fffind` and `ffgrep` tools (`read xd://fffind` / `read xd://ffgrep`), plus
  `/fff-mode`, `/fff-health`, and `/fff-rescan`. Native `glob` and `grep` stay intact.
  Pi-specific autocomplete is skipped when the omp UI API does not support it.
- **@ollama/pi-web-search 0.0.5** and **pi-web-access 0.40.0:** installed but
  disabled because both register `web_search`, overriding omp's native search.
  The Ollama package also targets localhost's experimental Ollama web endpoints.
  `omp plugin enable <package>` restores a package, including that override;
  do not enable both together.
- **pi-subagents 0.78.0:** not installed. omp 18.11.0 rejects its `MouseRegion`
  import from the Pi TUI compatibility module and rolls back installation.
  Use omp's native `task` tool with the configured `task` model role instead.

Inspect state with `omp plugin list`; update an installed package with
`omp plugin upgrade <package>`. Package versions above record the verified setup,
not pins on future installations.

### Adding a new work device

1. Add `devices/<hostname>/.dotfiles-merge` with `.claude/settings.json`, `.config/opencode.personal.json`, and `.pi/agent/settings.json`.
2. Copy the gateway `enabledModels` allowlist into `devices/<hostname>/.pi/agent/settings.json` (see `devices/bento/.pi/agent/settings.json`).
3. Copy `devices/bento/.omp/agent/config.yml` to `devices/<hostname>/.omp/agent/config.yml` (gateway model roles).
4. Run `./install.sh <hostname>`.

## How It Works

- **install.sh** creates symlinks from `$HOME` to files in the repo
- Files in `shared/` are linked for all devices
- Files in `devices/<hostname>/` are linked only for that device
- Device-specific files override shared files (linked second)
- Existing files are backed up to `~/.dotfiles-backup-<timestamp>/`
- Edit files in the repo; changes take effect immediately (symlinks)

## Scripts Reference

| Script | Purpose |
|--------|---------|
| `install.sh [device]` | Create symlinks to $HOME |
| `uninstall.sh [device]` | Remove symlinks |
| `migrate.sh <device>` | Migrate from bare repo pattern |
| `run-tests.sh` | Run every `tests/*_test.{sh,py}`; fails on a non-zero exit or any stderr output |

`install.sh`, `uninstall.sh`, and `migrate.sh` support `DRY_RUN=1` to preview changes. Laguna launcher checks isolate optional build-tool availability and do not download runtime or model files.

## MCP

From https://github.com/obra/private-journal-mcp:

```bash
claude mcp add-json private-journal '{"type":"stdio","command":"npx","args":["github:obra/private-journal-mcp"]}' -s user
```

### Safari MCP

Safari 27 ships a local MCP server inside `safaridriver` (17 tools: tabs, navigation, page text extraction, DOM interactions, screenshots, console and network inspection). From https://webkit.org/blog/18136/introducing-the-safari-mcp-server-for-web-developers/:

1. Safari > Settings > Advanced: enable **Show features for web developers**.
2. Safari > Settings > Developer: enable **Allow remote automation and external agents**. Until this is on, every tool call fails with `You must enable 'Allow remote automation'`.
3. Register it for Claude Code, Codex, omp, and Pi through skillshare, which writes each Agent's native MCP file (`~/.claude.json`, `~/.codex/config.toml`, `~/.omp/agent/mcp.json`, `~/.pi/agent/mcp.json`):

```bash
skillshare mcp add safari-mcp --target claude --target codex --target omp --target pi --sync --no-tui -- /usr/bin/safaridriver --mcp
skillshare mcp check safari-mcp --live   # expects 17 tools
```

On `Ziyuns-M5-MBP` the definition is already in the tracked skillshare config, so after `./install.sh` only `skillshare sync mcp` is needed. Then reload running sessions: `/mcp reload` in omp, `/reload` in Pi. If the server was already added with `claude mcp add`, `skillshare mcp import safari-mcp --from claude --target ...` adopts it instead.

The server runs locally and makes no network calls of its own, but page content, screenshots, and console logs it captures go to whichever agent and model you run. It has no access to personal Safari data such as AutoFill or other browser activity.

### Multica MCP

[Multica MCP](https://multica.ai/docs/multica-mcp) lets coding agents read project context and work with issues and docs. In your Multica workspace, open **Settings → Multica MCP** and copy the workspace-specific URL.

Register it once with Skillshare. Replace the example URL with the one you copied, and omit `--target` flags for clients you don't use. `--global` makes the server available across projects for your user on this machine.

```bash
multica_url='https://api.multica.ai/w/<workspace-slug>/mcp'
skillshare mcp add multica --global --url "$multica_url" \
  --target claude --target codex --target omp --target pi \
  --target opencode --target antigravity --target amp --target cursor \
  --sync --no-tui
skillshare mcp check multica --global
```

If `multica` is already defined in your Skillshare source, run `skillshare sync mcp --global` instead of adding it again. The check verifies configuration, not OAuth access.

Authorize each client you use in the browser. Choose **Read-only** unless you want the client to make changes such as posting comments, creating issues, or editing docs; for those actions, choose **Read & write**. No API token is needed.

| Client | First-time authorization |
| ---- | ----- |
| Claude Code | `/mcp` → `multica` → Authenticate |
| Codex | `codex mcp login multica` |
| Oh My Pi | `/mcp reload`, then `/mcp reauth multica` |
| Pi | `pi mcp login multica`, then `/reload` in any open session |
| OpenCode | `opencode mcp auth multica` |
| Antigravity CLI | `/mcp` → `multica` → Authenticate |
| Amp | Restart the Amp TUI and follow the browser prompt |
| Cursor CLI | `cursor-agent mcp login multica` |

After signing in, ask **“List my open Multica issues.”** This tests access without writing to the workspace.
