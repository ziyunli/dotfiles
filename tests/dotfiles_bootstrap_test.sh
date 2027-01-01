#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

fail() {
    echo "not ok - $*" >&2
    exit 1
}

assert_file_contains() {
    local file="$1"
    local expected="$2"

    grep -Fq -- "$expected" "$file" || fail "$file is missing: $expected"
}

assert_file_not_contains() {
    local file="$1"
    local unexpected="$2"

    ! grep -Fq -- "$unexpected" "$file" || fail "$file unexpectedly contains: $unexpected"
}

assert_path_not_exists() {
    local path="$1"

    [[ ! -e "$path" && ! -L "$path" ]] || fail "$path should not exist"
}

with_fake_hostname() {
    local temp_home temp_bin output

    temp_home="$(mktemp -d)"
    temp_bin="$(mktemp -d)"
    trap 'rm -rf "$temp_home" "$temp_bin"' RETURN

    printf '#!/usr/bin/env bash\nprintf "Ziyuns-M5-MBP\\n"\n' > "$temp_bin/hostname"
    chmod +x "$temp_bin/hostname"

    set +e
    output="$(
        PATH="$temp_bin:$PATH" HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/install.sh" 2>&1
    )"
    status=$?
    set -e
    [[ "$status" -eq 0 ]] ||
        fail "install.sh reports that no Ziyuns-M5-MBP device configuration exists: $output"
    [[ "$output" == *"[dotfiles] Installing dotfiles for device: Ziyuns-M5-MBP"* ]] ||
        fail "install.sh did not default to hostname"
    [[ "$output" == *"Would link: $temp_home/.zprofile.macos -> $ROOT_DIR/shared/.zprofile.macos"* ]] ||
        fail "install.sh did not include the shared macOS .zprofile"
    [[ "$output" != *"Would link: $temp_home/.pi/agent/AGENTS.md ->"* ]] ||
        fail "install.sh should not link ~/.pi/agent/AGENTS.md into the repo (pi-config write-through risk)"
    [[ "$output" == *"Would link: $temp_home/.pi/agent/APPEND_SYSTEM.md -> $ROOT_DIR/shared/.pi/agent/APPEND_SYSTEM.md"* ]] ||
        fail "install.sh did not link the Pi APPEND_SYSTEM.md personal channel"
    [[ "$output" == *"Would seed local ~/.pi/agent/AGENTS.md"* ]] ||
        fail "install.sh did not plan to seed a local ~/.pi/agent/AGENTS.md"
    [[ "$output" != *"Would link: $temp_home/AGENTS.md ->"* ]] ||
        fail "install.sh should not link the root AGENTS.md"
    [[ "$output" == *"Would link: $temp_home/.zprofile -> $ROOT_DIR/devices/Ziyuns-M5-MBP/.zprofile"* ]] ||
        fail "install.sh did not include the current MBP .zprofile starter"
    # Migrated devices ship .zshrc.local: the repo file is linked to
    # ~/.zshrc.local and ~/.zshrc is seeded as an untracked shim that sources it,
    # leaving ~/.zshrc free for tool-appended blocks.
    [[ "$output" == *"Would link: $temp_home/.zshrc.local -> $ROOT_DIR/devices/Ziyuns-M5-MBP/.zshrc.local"* ]] ||
        fail "install.sh did not include the current MBP .zshrc.local starter"
    [[ "$output" == *"Would seed local ~/.zshrc sourcing ~/.zshrc.local"* ]] ||
        fail "install.sh did not plan to seed the local ~/.zshrc shim"
    [[ "$output" != *"Would link: $temp_home/.zshrc -> "* ]] ||
        fail "install.sh should not link ~/.zshrc directly on a migrated device"
    [[ "$output" == *"Would link: $temp_home/.local/bin/laguna -> $ROOT_DIR/devices/Ziyuns-M5-MBP/.local/bin/laguna"* ]] ||
        fail "install.sh did not include the Laguna launcher"
    [[ "$output" == *"Would link: $temp_home/.pi/agent/models.json -> $ROOT_DIR/devices/Ziyuns-M5-MBP/.pi/agent/models.json"* ]] ||
        fail "install.sh did not include the Laguna Pi model configuration"
    [[ "$output" != *"Would link: $temp_home/.config/ghostty/config ->"* ]] ||
        fail "install.sh should not link the legacy Ghostty config filename"
    [[ "$output" != *"Would link: $temp_home/Library/Application Support/com.mitchellh.ghostty/config.ghostty ->"* ]] ||
        fail "install.sh should not link the macOS Ghostty config when XDG is canonical"

    mkdir -p "$temp_home/.config/ghostty" "$temp_home/Library/Application Support/com.mitchellh.ghostty"
    ln -s "$ROOT_DIR/shared/.config/ghostty/config" "$temp_home/.config/ghostty/config"
    ln -s "$ROOT_DIR/shared/Library/Application Support/com.mitchellh.ghostty/config.ghostty" "$temp_home/Library/Application Support/com.mitchellh.ghostty/config.ghostty"
    ln -s "$ROOT_DIR/shared/AGENTS.md" "$temp_home/AGENTS.md"

    output="$(
        PATH="$temp_bin:$PATH" HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/install.sh" 2>&1
    )"
    [[ "$output" == *"Would remove obsolete symlink: $temp_home/AGENTS.md"* ]] ||
        fail "install.sh dry run did not clean up the root AGENTS.md symlink"
    [[ "$output" == *"Would remove obsolete symlink: $temp_home/.config/ghostty/config"* ]] ||
        fail "install.sh dry run did not clean up the legacy Ghostty config symlink"
    [[ "$output" == *"Would remove obsolete symlink: $temp_home/Library/Application Support/com.mitchellh.ghostty/config.ghostty"* ]] ||
        fail "install.sh dry run did not clean up the macOS Ghostty config symlink"

    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    assert_path_not_exists "$temp_home/AGENTS.md"
    assert_path_not_exists "$temp_home/.config/ghostty/config"
    assert_path_not_exists "$temp_home/Library/Application Support/com.mitchellh.ghostty/config.ghostty"
    [[ -L "$temp_home/.config/ghostty/config.ghostty" ]] ||
        fail "install.sh did not link the XDG Ghostty config"

    [[ -L "$temp_home/.config/opencode.personal.json" ]] ||
        fail "install.sh did not symlink the shared opencode overlay on a personal device"
    assert_file_contains "$temp_home/.config/opencode.personal.json" 'superpowers@git+https://github.com/obra/superpowers.git'
    assert_file_not_contains "$temp_home/.config/opencode.personal.json" '"model"'

    jq -e '.defaultProvider == "openai-codex" and .defaultModel == "gpt-6.2-sol" and .defaultThinkingLevel == "xhigh" and (.packages | index("npm:pi-subagents") != null)' "$temp_home/.pi/agent/settings.json" >/dev/null ||
        fail "personal Pi install must select Sol while preserving shared settings"
    assert_file_contains "$temp_home/.omp/agent/config.yml" 'default: openai-codex/gpt-6.2-sol:xhigh'
    assert_file_not_contains "$temp_home/.omp/agent/config.yml" 'google-antigravity/'

    output="$(
        PATH="$temp_bin:$PATH" HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/uninstall.sh" 2>&1
    )"
    [[ "$output" == *"[dotfiles] Uninstalling dotfiles for device: Ziyuns-M5-MBP"* ]] ||
        fail "uninstall.sh did not default to hostname"
}

with_other_personal_devices() {
    local temp_home device

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN

    for device in Ziyuns-Mac-mini Ziyuns-MBP popos currant; do
        mkdir -p "$temp_home/$device"
        HOME="$temp_home/$device" "$ROOT_DIR/install.sh" "$device" >/dev/null
        jq -e '.defaultProvider == "openai-codex" and .defaultModel == "gpt-6.2-sol" and .defaultThinkingLevel == "xhigh" and (.packages | index("npm:pi-subagents") != null)' "$temp_home/$device/.pi/agent/settings.json" >/dev/null ||
            fail "$device Pi install must select Sol while preserving shared settings"
        assert_file_contains "$temp_home/$device/.omp/agent/config.yml" 'default: openai-codex/gpt-6.2-sol:xhigh'
    done
}

# The Whatbox seedbox has no Homebrew and no root: every tool lives under $HOME,
# so its login shell must put the user-level bin directories on PATH itself.
with_whatbox_device() {
    local temp_home login_path

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN

    HOME="$temp_home" "$ROOT_DIR/install.sh" currant >/dev/null
    [[ "$(readlink "$temp_home/.zshrc.local")" == "$ROOT_DIR/devices/currant/.zshrc.local" ]] ||
        fail "currant install did not link .zshrc.local"
    [[ "$(readlink "$temp_home/.claude/skills/organize-downloads/SKILL.md")" == "$ROOT_DIR/devices/currant/.claude/skills/organize-downloads/SKILL.md" ]] ||
        fail "currant install did not link the organize-downloads skill"
    [[ "$(readlink "$temp_home/.claude/skills/organize-downloads/organize.py")" == "$ROOT_DIR/devices/currant/.claude/skills/organize-downloads/organize.py" ]] ||
        fail "currant install did not link the organize-downloads script"
    [[ -f "$temp_home/.zshrc" && ! -L "$temp_home/.zshrc" ]] ||
        fail "currant install did not seed a real local ~/.zshrc"
    [[ "$(cat "$temp_home/.nvmrc")" == "lts/*" ]] ||
        fail "currant install did not provide the default Node version"

    # Sourcing twice covers nested login shells, such as tmux panes.
    login_path="$(HOME="$temp_home" PATH=/usr/bin:/bin zsh -fc \
        'source ~/.zprofile; source ~/.zprofile; print -r -- "$PATH"')"
    [[ "$login_path" == "$temp_home/.cargo/bin:$temp_home/.local/bin:$temp_home/bin:/usr/bin:/bin" ]] ||
        fail "currant login PATH is wrong: $login_path"
}

with_pi_default_precedence() {
    local temp_home personal_settings work_settings output

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN
    personal_settings="$temp_home/personal/.pi/agent/settings.json"
    work_settings="$temp_home/work/.pi/agent/settings.json"
    mkdir -p "$(dirname "$personal_settings")" "$(dirname "$work_settings")"
    cat > "$personal_settings" <<'JSON'
{
  "defaultProvider": "openai",
  "defaultModel": "gpt-6.1-sol",
  "defaultThinkingLevel": "medium",
  "packages": ["npm:local-pi-plugin"]
}
JSON
    output="$(HOME="$temp_home/personal" "$ROOT_DIR/install.sh" Ziyuns-Mac-mini 2>&1)"
    [[ "$output" != *"CONFLICT at .defaultProvider:"* && "$output" != *"CONFLICT at .defaultModel:"* ]] ||
        fail "personal Pi model updates must not report a local-precedence conflict"
    jq -e '
        .defaultProvider == "openai-codex" and .defaultModel == "gpt-6.2-sol" and
        .defaultThinkingLevel == "medium" and
        (.packages | index("npm:local-pi-plugin") != null and index("npm:pi-subagents") != null)
    ' "$personal_settings" >/dev/null ||
        fail "personal Pi upgrade must apply the tracked model without replacing other local settings"

    printf '{"defaultProvider":"instacart-openai","defaultModel":"gpt-6-luna"}\n' > "$work_settings"
    HOME="$temp_home/work" "$ROOT_DIR/install.sh" bento >/dev/null
    jq -e '
        .defaultProvider == "instacart-openai" and .defaultModel == "gpt-6-luna" and
        (.enabledModels | index("instacart-openai/gpt-6.1-sol:high") != null)
    ' "$work_settings" >/dev/null ||
        fail "work Pi install must keep the local model when the overlay only declares an allowlist"
}

with_explicit_work_devices() {
    local temp_home output

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN

    output="$(
        HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/install.sh" insta-laptop 2>&1
    )"
    [[ "$output" == *"[dotfiles] Installing dotfiles for device: insta-laptop"* ]] ||
        fail "install.sh did not accept explicit insta-laptop device"
    [[ "$output" == *"Would link: $temp_home/.zprofile -> $ROOT_DIR/devices/insta-laptop/.zprofile"* ]] ||
        fail "insta-laptop install did not include work laptop .zprofile"
    [[ "$output" == *"Would link: $temp_home/.zshrc.local -> $ROOT_DIR/devices/insta-laptop/.zshrc.local"* ]] ||
        fail "insta-laptop install did not include work laptop .zshrc.local"
    [[ "$output" == *"Would seed local ~/.zshrc sourcing ~/.zshrc.local"* ]] ||
        fail "insta-laptop install did not plan to seed the local ~/.zshrc shim"
    [[ "$output" == *"Would link: $temp_home/.claude/CLAUDE.md -> $ROOT_DIR/devices/insta-laptop/.claude/CLAUDE.md"* ]] ||
        fail "insta-laptop install did not override CLAUDE.md with the work overlay"
    [[ "$output" == *"Would link: $temp_home/.claude/instacart-work-context.md -> $ROOT_DIR/devices/insta-laptop/.claude/instacart-work-context.md"* ]] ||
        fail "insta-laptop install did not link the curated work-context overlay"

    # The opencode overlay is a .dotfiles-merge path on work devices, so it must
    # be composed in the merge phase -- never symlinked from the shared OR the
    # device pass (the latter is what the unconditional is_merged deferral fixes).
    [[ "$output" != *"Would link: $temp_home/.config/opencode.personal.json ->"* ]] ||
        fail "insta-laptop opencode overlay must be merged, not symlinked"
    [[ "$output" == *"Would merge: $ROOT_DIR/shared/.config/opencode.personal.json + $ROOT_DIR/devices/insta-laptop/.config/opencode.personal.json + $temp_home/.config/opencode.personal.json -> $temp_home/.config/opencode.personal.json"* ]] ||
        fail "insta-laptop install did not compose the opencode overlay from shared + device + local"

    output="$(
        HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/install.sh" bento 2>&1
    )"
    [[ "$output" == *"[dotfiles] Installing dotfiles for device: bento"* ]] ||
        fail "install.sh did not accept explicit bento device"
    [[ "$output" == *"Would link: $temp_home/.shellrc.d/005_oh-my-zshrc.zsh -> $ROOT_DIR/devices/bento/.shellrc.d/005_oh-my-zshrc.zsh"* ]] ||
        fail "bento install did not include oh-my-zsh shellrc hook"
    [[ "$output" == *"Would link: $temp_home/.shellrc.d/080_fzf.zsh -> $ROOT_DIR/devices/bento/.shellrc.d/080_fzf.zsh"* ]] ||
        fail "bento install did not include fzf shellrc hook"
    [[ "$output" == *"Would link: $temp_home/.claude/CLAUDE.md -> $ROOT_DIR/devices/bento/.claude/CLAUDE.md"* ]] ||
        fail "bento install did not override CLAUDE.md with the work overlay"
    [[ "$output" == *"Would link: $temp_home/.claude/instacart-work-context.md -> $ROOT_DIR/devices/bento/.claude/instacart-work-context.md"* ]] ||
        fail "bento install did not link the curated work-context overlay"
    [[ "$output" != *"Would link: $temp_home/.config/opencode.personal.json ->"* ]] ||
        fail "bento opencode overlay must be merged, not symlinked"
    [[ "$output" == *"Would merge: $ROOT_DIR/shared/.config/opencode.personal.json + $ROOT_DIR/devices/bento/.config/opencode.personal.json + $temp_home/.config/opencode.personal.json -> $temp_home/.config/opencode.personal.json"* ]] ||
        fail "bento install did not compose the opencode overlay from shared + device + local"
}

with_local_zshenv() {
    local temp_home temp_bin

    temp_home="$(mktemp -d)"
    temp_bin="$(mktemp -d)"
    trap 'rm -rf "$temp_home" "$temp_bin"' RETURN

    printf '#!/usr/bin/env bash\nprintf "Ziyuns-M5-MBP\\n"\n' > "$temp_bin/hostname"
    chmod +x "$temp_bin/hostname"

    # Fresh install seeds ~/.zshenv as a real local file sourcing the shared env,
    # and links the shared env content as ~/.zshenv.shared.
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -L "$temp_home/.zshenv.shared" ]] ||
        fail "install.sh did not link ~/.zshenv.shared"
    [[ -f "$temp_home/.zshenv" && ! -L "$temp_home/.zshenv" ]] ||
        fail "install.sh did not seed a real local ~/.zshenv"
    grep -Fq 'source "$HOME/.zshenv.shared"' "$temp_home/.zshenv" ||
        fail "seeded ~/.zshenv does not source the shared env"

    # Re-running is idempotent: no duplicate source line, and local additions
    # (e.g. a gohan block) are preserved rather than clobbered.
    printf '\n# gohan setup\nsource "$HOME/.config/gohan/gohan.sh"\n' >> "$temp_home/.zshenv"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ "$(grep -cF 'source "$HOME/.zshenv.shared"' "$temp_home/.zshenv")" == "1" ]] ||
        fail "install.sh duplicated the shared-env source line in ~/.zshenv"
    grep -Fq 'gohan' "$temp_home/.zshenv" ||
        fail "install.sh clobbered local additions in ~/.zshenv"

    # An obsolete repo-owned symlink at ~/.zshenv (old layout) is replaced with the seed.
    rm "$temp_home/.zshenv"
    ln -s "$ROOT_DIR/shared/.zshenv.shared" "$temp_home/.zshenv"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -f "$temp_home/.zshenv" && ! -L "$temp_home/.zshenv" ]] ||
        fail "install.sh did not replace the obsolete ~/.zshenv symlink with a local file"
    grep -Fq 'source "$HOME/.zshenv.shared"' "$temp_home/.zshenv" ||
        fail "replaced ~/.zshenv does not source the shared env"
}

with_local_pi_agents() {
    local temp_home temp_bin

    temp_home="$(mktemp -d)"
    temp_bin="$(mktemp -d)"
    trap 'rm -rf "$temp_home" "$temp_bin"' RETURN

    printf '#!/usr/bin/env bash\nprintf "Ziyuns-M5-MBP\\n"\n' > "$temp_bin/hostname"
    chmod +x "$temp_bin/hostname"

    # Fresh install: ~/.pi/agent/AGENTS.md is a real local file (never a repo
    # symlink), and personal content reaches Pi via ~/.pi/agent/APPEND_SYSTEM.md.
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -f "$temp_home/.pi/agent/AGENTS.md" && ! -L "$temp_home/.pi/agent/AGENTS.md" ]] ||
        fail "install.sh did not seed a real local ~/.pi/agent/AGENTS.md"
    [[ -L "$temp_home/.pi/agent/APPEND_SYSTEM.md" ]] ||
        fail "install.sh did not link ~/.pi/agent/APPEND_SYSTEM.md"
    grep -Fq "You are an experienced, pragmatic software engineer" "$temp_home/.pi/agent/APPEND_SYSTEM.md" ||
        fail "Pi APPEND_SYSTEM.md does not resolve to the personal prompt"

    # Idempotent: a pi-config-style overwrite of the local AGENTS.md is preserved.
    printf '# Instacart Engineering\n' > "$temp_home/.pi/agent/AGENTS.md"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -f "$temp_home/.pi/agent/AGENTS.md" && ! -L "$temp_home/.pi/agent/AGENTS.md" ]] ||
        fail "install.sh turned ~/.pi/agent/AGENTS.md into a symlink"
    grep -Fq "# Instacart Engineering" "$temp_home/.pi/agent/AGENTS.md" ||
        fail "install.sh clobbered the local pi-config-written ~/.pi/agent/AGENTS.md"

    # An obsolete repo-owned symlink at ~/.pi/agent/AGENTS.md is replaced with a local file.
    rm "$temp_home/.pi/agent/AGENTS.md"
    ln -s "$ROOT_DIR/shared/AGENTS.md" "$temp_home/.pi/agent/AGENTS.md"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -f "$temp_home/.pi/agent/AGENTS.md" && ! -L "$temp_home/.pi/agent/AGENTS.md" ]] ||
        fail "install.sh did not replace the obsolete ~/.pi/agent/AGENTS.md symlink with a local file"
}

with_local_codex_config() {
    local temp_home temp_bin target

    temp_home="$(mktemp -d)"
    temp_bin="$(mktemp -d)"
    trap 'rm -rf "$temp_home" "$temp_bin"' RETURN

    printf '#!/usr/bin/env bash\nprintf "Ziyuns-M5-MBP\\n"\n' > "$temp_bin/hostname"
    chmod +x "$temp_bin/hostname"
    target="$temp_home/.codex/config.toml"

    # Fresh install seeds a real config with only the requested defaults.
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -f "$target" && ! -L "$target" ]] ||
        fail "install.sh did not seed a real local ~/.codex/config.toml"
    [[ "$(cat "$target")" == $'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "xhigh"' ]] ||
        fail "seeded Codex config does not contain exactly the requested defaults"

    # Existing local edits and additional settings survive reinstall byte-for-byte.
    printf '\n[ mcp_servers.personal ]\ncommand = "local-tool"\n' >> "$target"
    cp "$target" "$temp_home/config.expected"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    cmp -s "$temp_home/config.expected" "$target" ||
        fail "install.sh changed existing local Codex config"

    # Dry-run does not create the local config.
    rm "$target"
    HOME="$temp_home" DRY_RUN=1 "$ROOT_DIR/install.sh" Ziyuns-M5-MBP >/dev/null
    [[ ! -e "$target" && ! -L "$target" ]] ||
        fail "dry-run created ~/.codex/config.toml"

    # Existing and dangling symlinks are never replaced or followed.
    mkdir -p "$temp_home/elsewhere" "$temp_home/.codex"
    printf 'outside target\n' > "$temp_home/elsewhere/config.toml"
    ln -s "$temp_home/elsewhere/config.toml" "$target"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -L "$target" && "$(readlink "$target")" == "$temp_home/elsewhere/config.toml" ]] ||
        fail "install.sh replaced existing Codex config symlink"
    [[ "$(cat "$temp_home/elsewhere/config.toml")" == "outside target" ]] ||
        fail "install.sh followed existing Codex config symlink"
    rm "$target"
    ln -s "$temp_home/missing/config.toml" "$target"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    [[ -L "$target" && "$(readlink "$target")" == "$temp_home/missing/config.toml" ]] ||
        fail "install.sh replaced dangling Codex config symlink"

    # Uninstall leaves the real local config in place.
    rm "$target"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/install.sh" >/dev/null
    cp "$target" "$temp_home/config.expected"
    PATH="$temp_bin:$PATH" HOME="$temp_home" "$ROOT_DIR/uninstall.sh" Ziyuns-M5-MBP >/dev/null
    cmp -s "$temp_home/config.expected" "$target" ||
        fail "uninstall.sh removed or changed local Codex config"
}

with_work_opencode_overlay() {
    local work_root insta_home bento_home

    work_root="$(mktemp -d)"
    trap 'rm -rf "$work_root"' RETURN

    # Work device (insta-laptop): the overlay is COMPOSED into a real file --
    # superpowers (from the shared base) + the work model (from the device layer).
    # Explicit device arg means no hostname fake is needed.
    insta_home="$work_root/insta"
    mkdir -p "$insta_home"
    HOME="$insta_home" "$ROOT_DIR/install.sh" insta-laptop >/dev/null
    [[ -f "$insta_home/.config/opencode.personal.json" && ! -L "$insta_home/.config/opencode.personal.json" ]] ||
        fail "insta-laptop install did not compose a real opencode overlay file"
    assert_file_contains "$insta_home/.config/opencode.personal.json" 'superpowers@git+https://github.com/obra/superpowers.git'
    assert_file_contains "$insta_home/.config/opencode.personal.json" 'openai/gpt-5.4'

    # bento shares insta-laptop's work fragment via a repo symlink; the compose
    # must read through it and still yield both keys.
    bento_home="$work_root/bento"
    mkdir -p "$bento_home"
    HOME="$bento_home" "$ROOT_DIR/install.sh" bento >/dev/null
    [[ -f "$bento_home/.config/opencode.personal.json" && ! -L "$bento_home/.config/opencode.personal.json" ]] ||
        fail "bento install did not compose a real opencode overlay file"
    assert_file_contains "$bento_home/.config/opencode.personal.json" 'superpowers@git+https://github.com/obra/superpowers.git'
    assert_file_contains "$bento_home/.config/opencode.personal.json" 'openai/gpt-5.4'
}

with_settings_backward_compat() {
    local temp_home

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN

    # Pre-seed a local Claude settings file with a personal key.
    mkdir -p "$temp_home/.claude"
    printf '{"local_only_key": "keep-me"}\n' > "$temp_home/.claude/settings.json"

    # A work-device install merges shared settings over the local file. There is
    # no devices/insta-laptop/.claude/settings.json fragment, so the new device
    # layer is a no-op: local values still survive AND shared keys are merged in
    # (proving a real deep-merge, not a clobber or a symlink). Explicit device
    # arg means no hostname fake is needed.
    HOME="$temp_home" "$ROOT_DIR/install.sh" insta-laptop >/dev/null
    [[ -f "$temp_home/.claude/settings.json" && ! -L "$temp_home/.claude/settings.json" ]] ||
        fail "settings.json merge did not produce a real local file"
    assert_file_contains "$temp_home/.claude/settings.json" 'local_only_key'
    assert_file_contains "$temp_home/.claude/settings.json" 'keep-me'
    assert_file_contains "$temp_home/.claude/settings.json" 'ANTHROPIC_MODEL'
}

with_herdr_hook_guard() {
    local temp_home hook_cmd stderr_file marker status

    temp_home="$(mktemp -d)"
    trap 'rm -rf "$temp_home"' RETURN

    hook_cmd="$(python3 -c '
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
data = json.loads((root / "shared/.claude/settings.json").read_text())
starts = data["hooks"]["SessionStart"]
cmds = [h["command"] for e in starts for h in e["hooks"]]
herdr = [c for c in cmds if "herdr-agent-state.sh" in c]
if len(herdr) != 1:
    raise SystemExit("expected exactly one herdr SessionStart hook, got %d" % len(herdr))
print(herdr[0])
' "$ROOT_DIR")"

    # The hook script is generated per-machine by `herdr integration install
    # claude` and is deliberately untracked (see shared/HERDR_GUIDE.md), but the
    # registration lives in shared/ and therefore reaches every device. On a
    # machine that has not run the install the command must degrade to a silent
    # no-op instead of failing SessionStart with a 127.
    stderr_file="$temp_home/stderr"
    set +e
    HOME="$temp_home" bash -c "$hook_cmd" >/dev/null 2>"$stderr_file"
    status=$?
    set -e
    [[ $status -eq 0 ]] ||
        fail "herdr SessionStart hook exited $status with no script installed"
    [[ ! -s "$stderr_file" ]] ||
        fail "herdr SessionStart hook wrote to stderr with no script installed: $(cat "$stderr_file")"

    # Where the integration *is* installed the guard must stay out of the way:
    # the script still runs and still receives the `session` argument.
    marker="$temp_home/invoked"
    mkdir -p "$temp_home/.claude/hooks"
    printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$1" > "%s"\n' "$marker" \
        > "$temp_home/.claude/hooks/herdr-agent-state.sh"
    chmod +x "$temp_home/.claude/hooks/herdr-agent-state.sh"

    HOME="$temp_home" bash -c "$hook_cmd" >/dev/null 2>&1 ||
        fail "herdr SessionStart hook failed with the script installed"
    [[ -f "$marker" ]] ||
        fail "herdr SessionStart hook did not run the installed script"
    assert_file_contains "$marker" 'session'
}

assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" 'eval "$(/opt/homebrew/bin/brew shellenv)"'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" 'typeset -U path'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" '"$HOME/.local/bin"'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" '"$HOME/.opencode/bin"'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" '"$HOME/bin"'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" '"$HOME/go/bin"'
assert_file_contains "$ROOT_DIR/shared/.zprofile.macos" '"$HOME/.cargo/bin"'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zprofile" 'source ~/.zprofile.macos'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zshrc" '# MBP zsh configuration'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zshrc" 'DEVICE_PLUGINS=(macos)'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zshrc" 'source ~/.zshrc.common'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-Mac-mini/.zprofile" 'source ~/.zprofile.macos'
assert_file_contains "$ROOT_DIR/devices/currant/.zshrc.local" 'source ~/.zshrc.common'
assert_file_contains "$ROOT_DIR/devices/currant/.zshrc.local" '$NVM_DIR/nvm.sh'
assert_file_contains "$ROOT_DIR/README.md" '### Bootstrap the Whatbox seedbox'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.zprofile" 'source ~/.zprofile.macos'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.zprofile" 'source ~/.orbstack/shell/init.zsh 2>/dev/null || :'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.zshrc.local" 'DEVICE_PLUGINS=(macos)'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.zshrc.local" 'source ~/.zshrc.common'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.zshrc.local" 'source "$HOME/.instacart_shell_profile"'
# gohan (Instacart tooling) is sourced from a machine-local, untracked ~/.zshenv
# that gohan's own installer manages -- never from repo-tracked files. The shared
# env stays clean, the old redundant interactive-shell source is gone, and the
# only repo-tracked gohan hook is bento's (its remote env may not auto-inject).
assert_file_not_contains "$ROOT_DIR/devices/insta-laptop/.zshrc.local" 'gohan'
assert_file_contains "$ROOT_DIR/devices/bento/.shellrc.d/090_gohan.zsh" 'source "$HOME/.config/gohan/gohan.sh"'
assert_file_not_contains "$ROOT_DIR/shared/.zshenv.shared" 'gohan'
assert_file_contains "$ROOT_DIR/shared/.zshenv.shared" '$HOME/.fzf/bin'
# The personal prompt must be the canonical shared/AGENTS.md content, never the
# company boilerplate (a re-clobber landing in the repo would trip this).
assert_file_contains "$ROOT_DIR/shared/AGENTS.md" 'You are an experienced, pragmatic software engineer'
assert_file_not_contains "$ROOT_DIR/shared/AGENTS.md" '# Instacart Engineering'

# No tracked file may be a pi-config write target. shared/.pi/agent/AGENTS.md is
# retired; personal reaches Pi through APPEND_SYSTEM.md instead.
assert_path_not_exists "$ROOT_DIR/shared/.pi/agent/AGENTS.md"
[[ -L "$ROOT_DIR/shared/.pi/agent/APPEND_SYSTEM.md" ]] ||
    fail "shared/.pi/agent/APPEND_SYSTEM.md should be a symlink to the personal prompt"
[[ "$(readlink "$ROOT_DIR/shared/.pi/agent/APPEND_SYSTEM.md")" == "../../AGENTS.md" ]] ||
    fail "shared/.pi/agent/APPEND_SYSTEM.md should point to ../../AGENTS.md"

# Work-device Claude overlay: personal first (@AGENTS.md), curated company facts second.
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.claude/CLAUDE.md" '@AGENTS.md'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.claude/CLAUDE.md" '@instacart-work-context.md'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.claude/instacart-work-context.md" 'aigateway.instacart.tools'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.claude/instacart-work-context.md" 'isc-web'
assert_file_contains "$ROOT_DIR/devices/bento/.claude/CLAUDE.md" '@AGENTS.md'
assert_file_contains "$ROOT_DIR/devices/bento/.claude/CLAUDE.md" '@instacart-work-context.md'
# bento's overlay is a symlink to insta-laptop's canonical copy; grep follows it.
assert_file_contains "$ROOT_DIR/devices/bento/.claude/instacart-work-context.md" 'aigateway.instacart.tools'

# Personal opencode overlay: superpowers plugin everywhere via the shared base;
# the work model default is layered in only on work devices (Tasks 2-3).
assert_file_contains "$ROOT_DIR/shared/.config/opencode.personal.json" 'superpowers@git+https://github.com/obra/superpowers.git'
assert_file_not_contains "$ROOT_DIR/shared/.config/opencode.personal.json" '"model"'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.config/opencode.personal.json" 'openai/gpt-5.4'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.dotfiles-merge" '.config/opencode.personal.json'
[[ -L "$ROOT_DIR/devices/bento/.config/opencode.personal.json" ]] ||
    fail "devices/bento/.config/opencode.personal.json should be a symlink to insta-laptop's fragment"
[[ "$(readlink "$ROOT_DIR/devices/bento/.config/opencode.personal.json")" == "../../insta-laptop/.config/opencode.personal.json" ]] ||
    fail "devices/bento/.config/opencode.personal.json should point to ../../insta-laptop/.config/opencode.personal.json"
assert_file_contains "$ROOT_DIR/devices/bento/.dotfiles-merge" '.config/opencode.personal.json'

# Pi settings tracking: shared personal base + per-device work gateway overlay
# (deep-merged, arrays union), mirroring the opencode.personal.json pattern.
assert_file_contains "$ROOT_DIR/shared/.pi/agent/settings.json" '"defaultThinkingLevel"'
assert_file_not_contains "$ROOT_DIR/shared/.pi/agent/settings.json" 'enabledModels'
assert_file_contains "$ROOT_DIR/devices/bento/.pi/agent/settings.json" 'instacart-openai/gpt-6.1-sol:high'
assert_file_contains "$ROOT_DIR/devices/bento/.dotfiles-merge" '.pi/agent/settings.json'
assert_file_contains "$ROOT_DIR/devices/insta-laptop/.dotfiles-merge" '.pi/agent/settings.json'
# The Tally gateway baseUrl and user header stay out of the repo entirely.
if grep -rq "icprivate.com" "$ROOT_DIR/shared" "$ROOT_DIR/devices"; then
    fail "no repo file may embed the Tally gateway URL (icprivate.com); provider defs are tool-managed"
fi

# omp config tracking: linked per device (YAML, not jq-merged), not symlinks of
# one another -- shared is personal ChatGPT, bento is the work gateway.
assert_file_contains "$ROOT_DIR/shared/.omp/agent/config.yml" 'security-reviewer: "@slow"'
assert_file_not_contains "$ROOT_DIR/shared/.omp/agent/config.yml" 'instacart-'
assert_file_contains "$ROOT_DIR/devices/bento/.omp/agent/config.yml" 'open-weights/deepseek-v4p1-flash-priority:high'
assert_file_contains "$ROOT_DIR/devices/bento/.omp/agent/config.yml" 'security-reviewer: "@slow"'
assert_file_contains "$ROOT_DIR/devices/bento/.omp/agent/config.yml" 'modelRoles'
# Work omp config must not point roles at a provider absent from the gateway.
if grep -Eq "(^|[^a-z-])openai/gpt" "$ROOT_DIR/devices/bento/.omp/agent/config.yml"; then
    fail "work omp config must not reference built-in openai/ catalog models"
fi
assert_file_contains "$ROOT_DIR/shared/.omp/agent/APPEND_SYSTEM.md" 'Model routing'
assert_file_contains "$ROOT_DIR/shared/.pi/agent/APPEND_SYSTEM.md" 'Model routing'

# opencode reads OPENCODE_CONFIG and deep-merges it over its global config, so
# the personal overlay reaches opencode without touching the tool-managed dir.
assert_file_contains "$ROOT_DIR/shared/.zshenv.shared" 'if [[ -f "$HOME/.config/opencode.personal.json" ]]; then'
assert_file_contains "$ROOT_DIR/shared/.zshenv.shared" 'export OPENCODE_CONFIG="$HOME/.config/opencode.personal.json"'

# The tool-managed ~/.config/opencode/ dir embeds the work email in every provider
# URL and is regenerated by the company opencode-config tool. No repo file may map
# into it (install.sh would symlink it into ~/.config/opencode/), or that email and
# provider block would leak into git. Our overlay is the sibling
# ~/.config/opencode.personal.json, which this -path pattern does not match.
if [[ -n "$(find "$ROOT_DIR/shared" "$ROOT_DIR/devices" -path '*/.config/opencode/*' -print -quit)" ]]; then
    fail "no repo file may map into ~/.config/opencode/ (tool-managed; would leak the work email)"
fi

assert_path_not_exists "$ROOT_DIR/shared/.zshenv"
assert_file_not_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zshrc" 'brew shellenv'
assert_file_not_contains "$ROOT_DIR/devices/Ziyuns-Mac-mini/.zshrc.local" 'brew shellenv'
assert_file_not_contains "$ROOT_DIR/devices/Ziyuns-MBP/.zshrc" 'export PATH='
assert_file_not_contains "$ROOT_DIR/devices/Ziyuns-Mac-mini/.zshrc.local" '.opencode/bin'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'export PATH="$HOME/.local/bin:$PATH"'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'export PATH="$HOME/bin:$PATH"'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'export PATH="$HOME/go/bin:$PATH"'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'export PATH="$HOME/.cargo/bin:$PATH"'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'export TERM="xterm-256color"'
assert_file_contains "$ROOT_DIR/shared/.zshenv.shared" 'if [[ -o interactive && -n "${TERM:-}" ]] && ! infocmp "$TERM" &>/dev/null; then'
assert_file_contains "$ROOT_DIR/shared/.zshrc.common" 'source "$GHOSTTY_RESOURCES_DIR/shell-integration/zsh/ghostty-integration"'
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'exec tmux new-session -A -s main'
assert_file_contains "$ROOT_DIR/shared/.zshrc.common" "alias tm='tmux new-session -A -s main'"

assert_file_contains "$ROOT_DIR/shared/.tmux.conf" 'set -g extended-keys on'
assert_file_contains "$ROOT_DIR/shared/.tmux.conf" 'set -g extended-keys-format csi-u'
assert_file_contains "$ROOT_DIR/shared/.tmux.conf" 'GHOSTTY_RESOURCES_DIR'
assert_file_contains "$ROOT_DIR/shared/.config/ghostty/config.ghostty" 'shell-integration-features = cursor,no-sudo,title,ssh-env,ssh-terminfo,path'
assert_file_contains "$ROOT_DIR/shared/.config/ghostty/config.ghostty" 'macos-option-as-alt = left'
assert_path_not_exists "$ROOT_DIR/shared/.config/ghostty/config"
assert_path_not_exists "$ROOT_DIR/shared/Library/Application Support/com.mitchellh.ghostty/config.ghostty"

assert_file_contains "$ROOT_DIR/README.md" '### Bootstrap a new Mac'
assert_file_contains "$ROOT_DIR/README.md" '### Zsh startup files'
assert_file_contains "$ROOT_DIR/README.md" '`~/.zprofile.macos` contains macOS login-shell environment shared by personal Apple devices'
assert_file_contains "$ROOT_DIR/README.md" '`~/.zprofile` is for login-shell environment'
assert_file_contains "$ROOT_DIR/README.md" '`~/.zshrc` is for interactive shell behavior'
assert_file_contains "$ROOT_DIR/README.md" '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
assert_file_contains "$ROOT_DIR/README.md" 'brew install gh'
assert_file_contains "$ROOT_DIR/README.md" 'ssh-keygen -t ed25519 -C "your_email@example.com"'
assert_file_contains "$ROOT_DIR/README.md" 'gh ssh-key add ~/.ssh/id_ed25519.pub --title "personal laptop"'
assert_file_contains "$ROOT_DIR/README.md" 'sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)"'
assert_file_contains "$ROOT_DIR/README.md" 'git clone --depth 1 https://github.com/junegunn/fzf.git ~/.fzf'
assert_file_contains "$ROOT_DIR/README.md" 'git clone --depth 1 https://github.com/agkozak/agkozak-zsh-theme ~/.oh-my-zsh/custom/themes/agkozak'

# Herdr hook scripts are per-machine and untracked, so bootstrapping a machine
# has to reinstall them. Keep the README list in step with the integrations
# HERDR_GUIDE.md declares this repo expects.
assert_file_contains "$ROOT_DIR/README.md" '### Install herdr agent integrations'
for integration in claude pi opencode codex omp; do
    assert_file_contains "$ROOT_DIR/README.md" "herdr integration install $integration"
    assert_file_contains "$ROOT_DIR/shared/HERDR_GUIDE.md" "\`$integration\`"
done
assert_file_contains "$ROOT_DIR/README.md" 'herdr integration status'
# The ollama server runs as a launchd brew service, so server settings exported
# from an interactive shell never reach it.
assert_file_not_contains "$ROOT_DIR/shared/.zshrc.common" 'OLLAMA_KEEP_ALIVE'
# omp's commit and tiny roles use a 32K-context build of qwen3.5:4b: Ollama sizes
# its default context by VRAM (256K on 128 GB), which nearly triples the model's memory.
m5_qwen_modelfile="$ROOT_DIR/devices/Ziyuns-M5-MBP/.config/ollama/qwen3.5-4b-32k.Modelfile"
assert_file_contains "$m5_qwen_modelfile" 'FROM qwen3.5:4b'
assert_file_contains "$m5_qwen_modelfile" 'PARAMETER num_ctx 32768'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.omp/agent/config.yml" 'commit: ollama/qwen3.5:4b-32k:off'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.omp/agent/config.yml" 'tiny: ollama/qwen3.5:4b-32k:off'
assert_file_contains "$ROOT_DIR/README.md" 'ollama create qwen3.5:4b-32k -f ~/.config/ollama/qwen3.5-4b-32k.Modelfile'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.omp/agent/config.yml" 'security-reviewer: "@slow"'
# skillshare's config is the source for every Agent's MCP entries and skill
# targets on the personal device; keep the Safari definition in it.
m5_skillshare_config="$ROOT_DIR/devices/Ziyuns-M5-MBP/.config/skillshare/config.yaml"
assert_file_contains "$m5_skillshare_config" '    safari-mcp:'
assert_file_contains "$m5_skillshare_config" 'command: /usr/bin/safaridriver'
# The Agent MCP files themselves are untracked, so the README recipe is the
# record of how to register Safari from scratch.
assert_file_contains "$ROOT_DIR/README.md" 'skillshare mcp add safari-mcp --target claude --target codex --target omp --target pi --sync --no-tui -- /usr/bin/safaridriver --mcp'
assert_file_contains "$ROOT_DIR/README.md" 'Allow remote automation and external agents'
assert_file_contains "$ROOT_DIR/shared/TMUX_GUIDE.md" 'it no longer auto-starts tmux'
assert_file_contains "$ROOT_DIR/shared/GHOSTTY_GUIDE.md" '`ssh-env`'
assert_file_contains "$ROOT_DIR/devices/bento/.shellrc.d/005_oh-my-zshrc.zsh" 'source ~/.zshrc.common'

with_fake_hostname
with_other_personal_devices
with_whatbox_device
with_pi_default_precedence
with_explicit_work_devices
with_local_zshenv
with_local_pi_agents
with_local_codex_config

with_work_opencode_overlay
with_settings_backward_compat
with_herdr_hook_guard

assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.zprofile" 'source ~/.zprofile.macos'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.zshrc.local" 'DEVICE_PLUGINS=(macos)'
assert_file_contains "$ROOT_DIR/devices/Ziyuns-M5-MBP/.zshrc.local" 'source ~/.zshrc.common'
assert_path_not_exists "$ROOT_DIR/devices/Ziyuns-M5-MacBook-Pro"

echo "ok - dotfiles bootstrap checks passed"
