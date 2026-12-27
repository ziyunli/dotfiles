# ABOUTME: Whatbox seedbox (currant) login-shell environment.
# ABOUTME: Puts the user-level tool directories on PATH; there is no root or Homebrew here.

typeset -U path
path=(
  "$HOME/.cargo/bin"
  "$HOME/.local/bin"
  "$HOME/bin"
  $path
)
export PATH
