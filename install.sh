#!/usr/bin/env bash
# Install Orbi from its source checkout and run the interactive setup.
set -euo pipefail

ORBI_HOME="${ORBI_HOME:-$HOME/.orbi}"
ORBI_SRC="$ORBI_HOME/src"

require_command() {
  if ! command -v "$1" >/dev/null 2>&1; then
    printf 'orbi install: required command missing: %s\n' "$1" >&2
    printf 'Install it and run this script again.\n' >&2
    exit 1
  fi
}

# `sort -V` is not portable across the BSD/GNU split this script must
# live on, so compare dotted version triples component by component in
# pure bash. Only Node's plain `vMAJOR.MINOR.PATCH` output is expected.
node_version_at_least() {
  local have want i
  local IFS=.
  read -r -a have <<<"${1#v}"
  read -r -a want <<<"$2"
  for i in 0 1 2; do
    [ "${have[i]:-0}" -eq "${want[i]:-0}" ] && continue
    [ "${have[i]:-0}" -lt "${want[i]:-0}" ] && return 1
    return 0
  done
  return 0
}

# A vanilla macOS has no `timeout` (coreutils ships only via Homebrew,
# as gtimeout — Issue #868), so a bare `timeout N …` aborts the whole
# install with `command not found` under set -e. When `timeout` exists
# every timed step keeps its bound; when it does not, the step simply
# runs without one.
with_timeout() {
  if command -v timeout >/dev/null 2>&1; then
    timeout "$@"
  else
    shift
    "$@"
  fi
}

# The scheduler is platform state, not a package the user can add:
# Orbi schedules its runner through launchd on macOS and systemd on
# Linux (Issue #849). A machine without its platform scheduler cannot
# run Orbi, and the error must say so plainly instead of reporting a
# bare missing command.
SCHEDULER_ISSUE_URL="https://github.com/orbi-build/orbi/issues/849"
case "$(uname -s)" in
  Darwin)
    SCHEDULER_BIN=launchctl
    SCHEDULER_NAME=launchd
    ;;
  Linux)
    SCHEDULER_BIN=systemctl
    SCHEDULER_NAME=systemd
    ;;
  *)
    printf 'orbi install: unsupported platform: %s\n' "$(uname -s)" >&2
    printf 'Orbi supports Linux (systemd) and macOS (launchd).\n' >&2
    printf 'Platform support: %s\n' "$SCHEDULER_ISSUE_URL" >&2
    exit 1
    ;;
esac
if ! command -v "$SCHEDULER_BIN" >/dev/null 2>&1; then
  printf 'orbi install: %s not found — this machine has no %s scheduler.\n' \
    "$SCHEDULER_BIN" "$SCHEDULER_NAME" >&2
  printf 'This is a platform limitation, not a missing package: Orbi needs\n' >&2
  printf 'launchd on macOS or systemd on Linux to schedule its runner.\n' >&2
  printf 'Platform support and macOS status: %s\n' "$SCHEDULER_ISSUE_URL" >&2
  exit 1
fi

# git is needed before anything can be installed. The remaining commands are
# setup prerequisites; report them here rather than failing halfway through.
require_command git
require_command gh
require_command curl

if ! command -v uv >/dev/null 2>&1; then
  printf 'orbi install: uv not found; installing it with the official installer\n' >&2
  # BSD mktemp (macOS) requires a template; the bare GNU call aborts
  # the whole install under set -e there (caught by the macOS
  # compatibility workflow, Issue #894).
  uv_installer=$(mktemp "${TMPDIR:-/tmp}/orbi-uv-installer.XXXXXXXX")
  trap 'rm -f "$uv_installer"' EXIT
  with_timeout 120 curl -LsSf https://astral.sh/uv/install.sh -o "$uv_installer"
  with_timeout 120 sh "$uv_installer"
  rm -f "$uv_installer"
  trap - EXIT
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
require_command uv

# Pi is the coding agent the Runner drives. Like uv it is a single
# user-scope CLI with an official install command, so the installer
# provides it (Issue #1080) instead of leaving the install "successful"
# with every later tick failing at the first Pi call. Node is Pi's
# engine and stays the user's prerequisite, the way gh is: a Node
# toolchain is a system-level decision this script does not make. The
# floor is Pi's own `engines` requirement.
PI_NODE_FLOOR="22.19.0"
PI_PACKAGE="@earendil-works/pi-coding-agent"
PI_REPO_URL="https://github.com/earendil-works/pi"
NODE_INSTALL_URL="https://nodejs.org/en/download"

# npm writes global packages into {prefix}/lib/node_modules and links
# their bins into {prefix}/bin (npm help folders). A Node from the
# system package manager (Ubuntu's nodejs, prefix /usr or /usr/local)
# owns that prefix, so the plain `npm install -g` stops the whole
# install with `EACCES … mkdir '/usr/local/lib/node_modules/@earendil-works'`
# before any Orbi setup runs (Issue #2493). `npm prefix -g` prints that
# prefix (npm-prefix(1)); when this user cannot write it, Pi is installed
# into a user-owned prefix instead and npm is never run with sudo. That
# prefix is the one both scheduler units already put on the Runner's
# PATH (~/.npm-global/bin in systemd/orbi@.service and
# launchd/org.orbi.runner.plist), so a scheduled run finds the same pi.
PI_USER_PREFIX="${PI_USER_PREFIX:-$HOME/.npm-global}"

npm_prefix_writable() {
  local prefix="$1"
  [ -n "$prefix" ] || return 1
  if [ -d "$prefix/lib/node_modules" ]; then
    [ -w "$prefix/lib/node_modules" ]
  else
    [ -w "$prefix" ]
  fi
}

if pi --version >/dev/null 2>&1; then
  printf 'orbi install: pi already installed; skipping\n' >&2
else
  if ! command -v node >/dev/null 2>&1; then
    printf 'orbi install: required command missing: node\n' >&2
    printf 'Pi needs Node >= %s; install Node first: %s\n' \
      "$PI_NODE_FLOOR" "$NODE_INSTALL_URL" >&2
    printf 'Node is a system-level prerequisite this installer leaves to you.\n' >&2
    exit 1
  fi
  node_version="$(node --version)"
  if ! node_version_at_least "$node_version" "$PI_NODE_FLOOR"; then
    printf 'orbi install: node %s found; Pi needs Node >= %s\n' \
      "$node_version" "$PI_NODE_FLOOR" >&2
    printf 'Install Node from %s and run this script again.\n' "$NODE_INSTALL_URL" >&2
    exit 1
  fi
  if ! command -v npm >/dev/null 2>&1; then
    printf 'orbi install: required command missing: npm (it ships with Node)\n' >&2
    printf 'npm is what installs Pi (%s); Pi details: %s\n' \
      "$PI_PACKAGE" "$PI_REPO_URL" >&2
    exit 1
  fi
  printf 'orbi install: pi not found; installing it with npm\n' >&2
  npm_global_prefix="$(npm prefix -g 2>/dev/null || true)"
  if npm_prefix_writable "$npm_global_prefix"; then
    with_timeout 300 npm install -g --ignore-scripts @earendil-works/pi-coding-agent
  else
    mkdir -p "$PI_USER_PREFIX"
    printf 'orbi install: the npm global prefix (%s) is not writable by you;\n' \
      "${npm_global_prefix:-unknown}" >&2
    printf 'installing Pi into %s instead — npm is never run with sudo.\n' \
      "$PI_USER_PREFIX" >&2
    with_timeout 300 npm install -g --prefix "$PI_USER_PREFIX" --ignore-scripts @earendil-works/pi-coding-agent
    export PATH="$PI_USER_PREFIX/bin:$PATH"
    printf 'orbi install: add this line to your shell profile so later shells find pi:\n' >&2
    printf '  export PATH="%s/bin:$PATH"\n' "$PI_USER_PREFIX" >&2
  fi
  if ! pi --version >/dev/null 2>&1; then
    printf 'orbi install: the pi install did not produce a working `pi --version`\n' >&2
    printf 'a broken or too-old Node is the usual cause; Pi details: %s\n' \
      "$PI_REPO_URL" >&2
    exit 1
  fi
fi

mkdir -p "$ORBI_HOME"
if [ -e "$ORBI_SRC/.git" ]; then
  : # Keep the existing checkout and make setup idempotent.
elif [ -e "$ORBI_SRC" ]; then
  printf 'orbi install: %s exists but is not a git checkout\n' "$ORBI_SRC" >&2
  exit 1
else
  with_timeout 300 git clone git@github.com:orbi-build/orbi.git "$ORBI_SRC"
fi

cd "$ORBI_SRC"
with_timeout 300 uv tool install --force --reinstall --editable .
if [ ! -e orbi.toml ]; then
  cp src/orbi/example_config.toml orbi.toml
fi

# The unattended form names the task-pool repository in ORBI_TASK_REPO
# (CI, provisioning scripts). It never opens /dev/tty — not even to probe
# it: there is no terminal, and the pass to setup must not try to redirect
# from one (Issue #2525).
if [ -n "${ORBI_TASK_REPO:-}" ]; then
  unattended=1
else
  unattended=0
fi

# The example intentionally uses placeholders. Collect the first task-pool
# repo before setup validates GitHub access. Without ORBI_TASK_REPO read it
# from the terminal, because stdin is the installer itself in a curl | bash
# invocation.
if grep -q 'OWNER/PILOT-REPO' orbi.toml; then
  if [ "$unattended" = 1 ]; then
    source_repo="$ORBI_TASK_REPO"
    printf 'orbi install: task-pool repository from ORBI_TASK_REPO: %s\n' \
      "$source_repo" >&2
  else
    # Open the terminal instead of testing `-r`: the device node is
    # world-readable with or without a controlling terminal (Issue #322).
    if ! { : </dev/tty; } 2>/dev/null; then
      printf 'orbi install: cannot collect the GitHub repository without a terminal\n' >&2
      exit 1
    fi
    printf 'GitHub task-pool repository (OWNER/REPO): ' >&2
    IFS= read -r source_repo </dev/tty
  fi
  if [[ ! "$source_repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    printf 'orbi install: invalid GitHub repository: %s\n' "$source_repo" >&2
    exit 1
  fi
  # The Orbi checkout is the deployment home, not the task-pool
  # checkout: `orbi setup` requires repo_dir to be a clone of the first
  # source repo, so leaving the example's `repo_dir = "."` ends setup
  # with `origin remote repo mismatch` for every repository except
  # Orbi's own (Issue #322). Clone the task-pool repo next to the
  # source, under its owner so two owners' same-named repositories
  # never share a path, and point the config at both. The clone comes first: when it
  # fails, the placeholder stays and the next run asks again.
  task_repo_dir="$ORBI_HOME/repos/$source_repo"
  if [ ! -e "$task_repo_dir/.git" ]; then
    with_timeout 300 git clone "git@github.com:$source_repo.git" "$task_repo_dir"
  fi
  sed -i.bak \
    -e "s#OWNER/PILOT-REPO#$source_repo#" \
    -e '/OWNER\/BACKLOG-REPO/d' \
    -e "s#^repo_dir = \"\\.\"#repo_dir = \"$task_repo_dir\"#" \
    -e "s#^\\# deploy_home = \"/path/to/orbi\"#deploy_home = \"$ORBI_SRC\"#" \
    -e "s#^workspace_root = \"\\.\\.\"#workspace_root = \"$ORBI_HOME/repos/${source_repo%%/*}\"#" \
    orbi.toml && rm -f orbi.toml.bak
fi

# uv's tool bin directory may not be in PATH in the shell running curl|bash.
export PATH="$HOME/.local/bin:$PATH"
printf 'orbi install: starting interactive setup\n' >&2
# The unattended form runs setup with the installer's own stdin: there is
# no terminal, and redirecting /dev/tty would abort the last step with
# bash's own open error. The typed path keeps its terminal stdin.
if [ "$unattended" = 1 ]; then
  orbi setup
else
  orbi setup </dev/tty
fi
