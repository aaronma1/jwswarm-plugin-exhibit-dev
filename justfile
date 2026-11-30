# Develop the Exhibit plugin against a live JiuwenSwarm.
#
#   just dev         clone/update JiuwenSwarm, sync its venv, mirror plugin/exhibit
#                    into the plugin package, then run JiuwenSwarm in the foreground.
#                    Ctrl-C stops it.
#   just dev debug   same, then the debug launcher: frontend rebuild, starts detached
#                    in .cache/jiuwenswarm/logs/swarm-<timestamp>.log, `just stop` ends it.
#   just install     clone/update + sync + init the data root + mirror the plugin only.
#   just stop        stop a detached (debug) instance.
#   just info        show checkout, commit, data root and plugin install path.
#   just reset       delete .cache: fresh checkout and fresh state next run.
#   just models      copy the app's model configs into the dev instance (part of
#                    every build, see below).
#   just gallery [N] serve a standalone exhibits gallery with N exhibits (default 200)
#                    on its own store and port: the gallery speed repro. Ctrl-C stops it.
#
# Everything a run needs or writes lives in .cache/ and is disposable:
#
#   .cache/jiuwenswarm        upstream checkout, pinned to JIUWENSWARM_REF
#   .cache/jiuwenswarm/.venv  its uv venv (jiuwenswarm-start/-stop/-init)
#   .cache/data               JIUWENSWARM_DATA_DIR: config, memory, plugins,
#                             workspace, and the swarm's own logs/
#   .cache/gallery            `just gallery`'s store: 200 made-up exhibits, served
#                             by the repo's plugin on a free port, printed as a URL
#                             (also in .cache/gallery/url.txt). Ctrl-C stops it.
#
# The paths inside the data root follow the tracked ref's layout (develop:
# <data>/config for the model config, <data>/profile/agent/workspace for the
# agent workspace and installed plugins), so `just info` is the truth after a
# ref change.
#
# Model configs are carried over from the installed app on every build: the
# model/provider keys of <app>/config/.env and the models: block of its
# config.yaml are copied into .cache/data/config, so the dev instance talks to
# the same providers with the same keys. Everything else (ports, memory, search
# tokens, permissions) stays private to the dev instance, and its other config
# is untouched.
#
# Nothing outside this directory is written, so an existing ~/.jiuwenswarm and
# any other checkout are left alone (its model configs are only read). The
# checkout is reset to origin/<ref> on every run, so local edits there are
# thrown away: work in plugin/ here.
#
# Overrides:
#   JIUWENSWARM_REPO      clone URL (default upstream; point at a fork to patch)
#   JIUWENSWARM_REF       branch or tag to track (default develop)
#   JIUWENSWARM_LANG      language used for the first init (default en)
#   JIUWENSWARM_CONFIG_SOURCE  app data root the model configs come from
#                         (default ~/.jiuwenswarm)
#   JIUWENSWARM_DEV       use this existing checkout instead of .cache/jiuwenswarm
#                         (never reset or updated by this justfile)
#   JIUWENSWARM_DATA_DIR  use this data root instead of .cache/data

repo := env_var_or_default("JIUWENSWARM_REPO", "https://github.com/openJiuwen-ai/jiuwenswarm.git")

ref := env_var_or_default("JIUWENSWARM_REF", "develop")

lang := env_var_or_default("JIUWENSWARM_LANG", "en")

cache := justfile_directory() / ".cache"

# JiuwenSwarm source checkout that holds .venv/bin/jiuwenswarm-start.
jws := env_var_or_default("JIUWENSWARM_DEV", cache / "jiuwenswarm")

# Data root: JIUWENSWARM_DATA_DIR wins, else the cache. Exported so the launcher
# and every child service resolve the same paths without repeating it.
data := env_var_or_default("JIUWENSWARM_DATA_DIR", cache / "data")

export JIUWENSWARM_DATA_DIR := data

# Installed app whose model configs get copied into the dev data root.
model_src := env_var_or_default("JIUWENSWARM_CONFIG_SOURCE", home_directory() / ".jiuwenswarm")

sync_models := justfile_directory() / "scripts/sync-model-config.py"

plugin_src := justfile_directory() / "plugin/exhibit"

# Installed plugin package: same layout the app installs from Extensions.
plugin_dst := data / "profile/agent/workspace/plugins/plugin_packages/local/exhibit"

# Model config inside the data root (config.yaml holds preferred_language).
cfg := data / "config/config.yaml"

swarm_start := jws / ".venv/bin/jiuwenswarm-start"

swarm_stop := jws / ".venv/bin/jiuwenswarm-stop"

swarm_init := jws / ".venv/bin/jiuwenswarm-init"

py := jws / ".venv/bin/python"

# Store the standalone gallery serves, and the script that fills and serves it.
gallery_home := cache / "gallery"

gallery_server := justfile_directory() / "scripts/serve-gallery.py"

default:
    @just --list

# Clone the checkout (first run) or hard-reset it to origin/<ref>, then sync its venv
swarm:
    #!/usr/bin/env bash
    set -euo pipefail
    if ! command -v uv >/dev/null; then
        echo "error: uv not found; install it from https://docs.astral.sh/uv/" >&2
        exit 1
    fi
    managed=1
    case "{{jws}}" in
        "{{cache}}"/*) ;;
        *) managed=0 ;;
    esac
    if [ "$managed" = 0 ]; then
        # An explicit JIUWENSWARM_DEV is somebody's working copy: do not pull it
        # and do not sync it (a sync would undo its local patches).
        if [ ! -x "{{py}}" ]; then
            echo "error: JIUWENSWARM_DEV={{jws}} has no venv at {{py}}" >&2
            echo "       unset it to use the managed checkout in {{cache}}" >&2
            exit 1
        fi
        echo "note: {{jws}} is outside .cache, leaving its git state and venv alone" >&2
    elif [ ! -d "{{jws}}/.git" ]; then
        mkdir -p "$(dirname "{{jws}}")"
        echo "cloning {{repo}} ({{ref}}) -> {{jws}}" >&2
        git clone --quiet --branch "{{ref}}" "{{repo}}" "{{jws}}"
    else
        echo "pulling {{jws}} to origin/{{ref}}" >&2
        git -C "{{jws}}" fetch --quiet --prune --tags origin "{{ref}}"
        # Fresh tree: anything local in the cache is disposable.
        git -C "{{jws}}" checkout --quiet --force -B "{{ref}}" "origin/{{ref}}"
        git -C "{{jws}}" reset --quiet --hard "origin/{{ref}}"
        git -C "{{jws}}" clean -qfd
    fi
    if [ "$managed" = 1 ]; then
        uv sync --quiet --directory "{{jws}}"
    fi

# Bootstrap or refresh the cached data root (only fills in missing files)
init: swarm
    #!/usr/bin/env bash
    set -euo pipefail
    cfg="{{cfg}}"
    fresh=0
    [ -f "$cfg" ] || fresh=1
    # init always rewrites preferred_language with the non-interactive default
    # (zh), so remember what the app has and put it back afterwards.
    prev=""
    if [ -f "$cfg" ]; then
        prev=$(sed -n 's/^preferred_language:[[:space:]]*"\{0,1\}\([A-Za-z]*\)"\{0,1\}$/\1/p' "$cfg" | head -1)
    fi
    # stdin from /dev/null makes init non-interactive, so it copies the templates
    # (config.yaml, config/.env, agent workspace, builtin skills) and merges
    # missing files without asking anything.
    "{{swarm_init}}" </dev/null
    sed -i "s/^preferred_language:.*/preferred_language: ${prev:-{{lang}}}/" "$cfg"
    if [ "$fresh" = 1 ]; then
        echo "data root:  {{data}}"
        echo "model keys: {{data}}/config/.env"
    fi

# Copy the app's model configs (config/.env keys + config.yaml models) into the dev data root
models: init
    @"{{py}}" "{{sync_models}}" "{{model_src}}" "{{data}}"

# Mirror plugin/exhibit into the installed package and mark it installed
install: models
    #!/usr/bin/env bash
    set -euo pipefail
    if ! command -v rsync >/dev/null; then
        echo "error: rsync not found" >&2
        exit 1
    fi
    mkdir -p "{{plugin_dst}}"
    # --delete makes the package an exact mirror, so deleted files do not linger.
    rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' \
        "{{plugin_src}}/" "{{plugin_dst}}/"
    "{{py}}" -c \
        'from jiuwenswarm.server.runtime.extension_package_manager import upsert_plugin_marketplace_entry as u; u("exhibit", installed=True, source="local")'
    version=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "{{plugin_dst}}/manifest.json" | head -1)
    echo "exhibit ${version:-?} -> {{plugin_dst}}"

# Sync the plugin, then launch JiuwenSwarm
dev mode="all": install
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -x "{{swarm_start}}" ]; then
        echo "error: no launcher at {{swarm_start}} (try 'just swarm')" >&2
        exit 1
    fi
    # Run from the checkout so the swarm's logs/ and web build land in .cache.
    cd "{{jws}}"
    exec "{{swarm_start}}" {{mode}}

# Stop a detached (debug-mode) instance
stop:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -x "{{swarm_stop}}" ]; then
        echo "error: no stopper at {{swarm_stop}} (try 'just swarm')" >&2
        exit 1
    fi
    cd "{{jws}}"
    exec "{{swarm_stop}}"

# Delete the cached checkout and cached state (nothing outside .cache)
reset:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "$(basename "{{cache}}")" != ".cache" ]; then
        echo "refusing to delete unexpected cache path {{cache}}" >&2
        exit 1
    fi
    for p in "{{jws}}" "{{data}}"; do
        case "$p" in
            "{{cache}}"/*) rm -rf "$p"; echo "removed $p" ;;
            *) echo "skipped $p (outside .cache)" >&2 ;;
        esac
    done

# Show the checkout, commit, data root and plugin install path
info:
    @echo "checkout:    {{jws}}"
    @git -C "{{jws}}" log -1 --format='commit:      %h %s' 2>/dev/null || echo "commit:      (not cloned yet)"
    @echo "data root:   {{data}}"
    @echo "models from: {{model_src}}"
    @echo "plugin:      {{plugin_dst}}"

# Serve a standalone exhibits gallery with a made-up store (the gallery speed repro)
gallery count="200" home=gallery_home:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -x "{{py}}" ]; then
        echo "error: no Python at {{py}} (try 'just swarm' first): the plugin imports the real openjiuwen" >&2
        exit 1
    fi
    exec "{{py}}" "{{gallery_server}}" --count {{count}} --home {{home}}
