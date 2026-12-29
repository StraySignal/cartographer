#!/usr/bin/env bash
# Launch cartographer from its venv, whatever the cwd.
# First run creates the venv; an interactive run offers a system-wide install.
set -u
d="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
name=cartographer
cfg="${XDG_CONFIG_HOME:-$HOME/.config}/$name"
declined="$cfg/no-install-prompt"

repo="https://github.com/StraySignal/cartographer.git"

packages=(textual)

# Install the packages, or bring them up to date.
install_packages() {
  local py="$d/.venv/bin/python"
  if command -v uv >/dev/null 2>&1; then
    uv pip install -q --upgrade --python "$py" "${packages[@]}"
  else
    # a virtualenv made by uv has no pip of its own
    "$py" -m pip --version >/dev/null 2>&1 || "$py" -m ensurepip >/dev/null 2>&1
    "$py" -m pip install -q --disable-pip-version-check --upgrade "${packages[@]}"
  fi
}

setup_venv() {
  echo "$name: first run, creating virtualenv in $d/.venv ..." >&2
  if command -v uv >/dev/null 2>&1; then
    uv venv -q "$d/.venv"
  else
    python3 -m venv "$d/.venv"
  fi && install_packages || {
    echo "$name: venv setup failed. Needs python3-venv (Debian/Ubuntu: sudo apt install python3-venv) or uv." >&2
    exit 1
  }
}

# Where a system-wide link goes: /usr/local/bin if we can write it (or sudo),
# otherwise ~/.local/bin.
link_target() {
  if [ "$(id -u)" -eq 0 ] || [ -w /usr/local/bin ] || command -v sudo >/dev/null 2>&1; then
    echo /usr/local/bin
  else
    echo "$HOME/.local/bin"
  fi
}

install_link() {
  local dir; dir="$(link_target)"
  if [ "$dir" = /usr/local/bin ] && [ "$(id -u)" -ne 0 ] && [ ! -w "$dir" ]; then
    sudo ln -sf "$d/cartographer.sh" "$dir/$name"
  else
    mkdir -p "$dir" && ln -sf "$d/cartographer.sh" "$dir/$name"
  fi || { echo "$name: install failed." >&2; return 1; }
  echo "Installed: $dir/$name -> $d/cartographer.sh"
  case ":$PATH:" in *":$dir:"*) ;; *) echo "Note: $dir is not on your PATH." ;; esac
}

uninstall_link() {
  local f removed=0
  for f in /usr/local/bin/$name "$HOME/.local/bin/$name"; do
    [ -L "$f" ] && [ "$(readlink -f "$f")" = "$d/cartographer.sh" ] || continue
    if [ -w "$(dirname "$f")" ]; then rm -f "$f"; else sudo rm -f "$f"; fi && echo "Removed $f" && removed=1
  done
  [ "$removed" -eq 1 ] || echo "No installed link found."
}

offer_install() {
  [ -t 0 ] && [ -t 1 ] || return 0
  command -v "$name" >/dev/null 2>&1 && return 0
  [ -e "$declined" ] && return 0
  local dir ans; dir="$(link_target)"
  printf "Install %s system-wide (symlink in %s) so you can just run '%s'? [y/N/never] " "$name" "$dir" "$name"
  read -r ans || return 0
  case "$ans" in
    [yY]|[yY][eE][sS]) install_link ;;
    [nN][eE][vV][eE][rR]) mkdir -p "$cfg" && : > "$declined" && echo "OK, won't ask again. Run '$0 --install' any time." ;;
    *) echo "Skipped. Run '$0 --install' any time." ;;
  esac
}

say() { echo "$name: $*" >&2; }

# Pull the newest version of whatever branch this copy is on. Never touches local changes.
update() {
  command -v git >/dev/null 2>&1 || { say "updating needs git."; return 1; }
  [ -w "$d" ] || { say "no permission to change $d."; return 1; }
  [ -e "$d/.git" ] || { replace_copy; return; }
  local old new branch up main
  if [ -n "$(git -C "$d" status --porcelain --untracked-files=no)" ]; then
    say "not updated, these files were changed here:"
    git -C "$d" status --short --untracked-files=no >&2
    return 1
  fi
  echo "Checking for updates ..."
  git -C "$d" fetch -q --prune origin '+refs/heads/*:refs/remotes/origin/*' || { say "could not reach the update server. Nothing changed."; return 1; }
  old="$(git -C "$d" rev-parse HEAD)" || return 1
  branch="$(git -C "$d" symbolic-ref -q --short HEAD)" || { say "not on a branch, so there is nothing to follow. Try: git -C $d switch main"; return 1; }
  up="origin/$branch"
  if ! git -C "$d" rev-parse -q --verify "$up" >/dev/null; then
    # the branch was merged and deleted: go back to the main one, the local branch stays
    main="$(git -C "$d" ls-remote --symref origin HEAD | sed -n 's|^ref: refs/heads/\([^[:space:]]*\).*|\1|p')"
    [ -n "$main" ] || { say "could not tell which branch to follow. Nothing changed."; return 1; }
    echo "Branch $branch is gone, moving to $main."
    git -C "$d" switch -q "$main" 2>/dev/null || git -C "$d" switch -q --no-track -c "$main" "origin/$main" || return 1
    branch="$main" up="origin/$main"
  fi
  git -C "$d" merge -q --ff-only "$up" >/dev/null 2>&1 || {
    say "not updated: this copy of $branch has its own commits, or a file in the way."
    return 1
  }
  new="$(git -C "$d" rev-parse HEAD)"
  if [ "$old" = "$new" ]; then
    echo "Already up to date ($branch, $(git -C "$d" log -1 --format='%h, %cs'))."
  else
    echo "Updated $branch to $(git -C "$d" log -1 --format='%h, %cs'):"
    git -C "$d" log --no-merges --format='  %s' -n 10 "$old..$new"
  fi
  finish
}

# A copy that was not cloned has nothing to pull into: put a fresh clone in its place.
replace_copy() {
  local ans kept fresh
  echo "$d is a plain copy, not a git clone, so it cannot be updated in place."
  [ -t 0 ] || { say "run this in a terminal to swap it for a fresh one."; return 1; }
  kept="$d.old-$(date +%Y%m%d-%H%M%S)"
  printf "Swap it for the main version from GitHub? The old one is kept as %s [y/N] " "$kept"
  read -r ans || return 1
  case "$ans" in [yY]|[yY][eE][sS]) ;; *) echo "Nothing changed."; return 1 ;; esac
  fresh="$(mktemp -d "$d.new-XXXXXX")" || return 1
  git clone -q "$repo" "$fresh" && chmod 755 "$fresh" || { rm -rf "$fresh"; say "download failed. Nothing changed."; return 1; }
  mv "$d" "$kept" || { rm -rf "$fresh"; say "could not move $d. Nothing changed."; return 1; }
  mv "$fresh" "$d" || { mv "$kept" "$d"; say "swap failed, the old copy is back."; return 1; }
  if [ -d "$kept/.venv" ]; then mv "$kept/.venv" "$d/.venv"; fi
  cd "$d" || return 1
  echo "Updated to $(git -C "$d" log -1 --format='%h, %cs'). Old copy: $kept"
  finish
}

# The rest is the new version's job, it knows best what it needs.
finish() {
  if grep -q -- '--finish-update)' "$d/cartographer.sh"; then exec "$d/cartographer.sh" --finish-update; fi
}

finish_update() {
  if [ ! -x "$d/.venv/bin/python" ]; then
    setup_venv
  elif install_packages; then
    echo "Packages are up to date."
  elif "$d/.venv/bin/python" -c "import textual" 2>/dev/null; then
    say "the code is current, but its packages could not be updated. The ones already here still load."
    return 1
  else
    say "the packages could not be installed. To start over: rm -r $d/.venv, then run $name."
    return 1
  fi
  offer_install
}

case "${1:-}" in
  update|--update) update; exit $? ;;
  --finish-update) finish_update; exit $? ;;
  --install)   install_link; exit $? ;;
  --uninstall) uninstall_link; exit $? ;;
esac

# The camera sweep needs only python3, so it works with no venv and no internet.
for a in "$@"; do
  case "$a" in
    --camera-sweep|--security-sweep) PYTHONPATH="$d" exec python3 -m cartographer "$@" ;;
  esac
done

[ -x "$d/.venv/bin/python" ] || setup_venv
offer_install
PYTHONPATH="$d" exec "$d/.venv/bin/python" -m cartographer "$@"
