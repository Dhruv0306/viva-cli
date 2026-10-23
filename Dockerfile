# Phase 21 (docs/plan.md, docs/system-design/
# 26-phase-21-containerized-setup-design.md). viva serve only -- no
# Ollama bundled, no GPU passthrough for this image to own (§26.1). Point
# OLLAMA_HOST at wherever you already run Ollama; see the README's
# "Docker" section for per-platform host networking.
FROM python:3.11-slim

# git: GitPython shells out to a real git binary (confirmed directly,
# `git.Git().version()`), which python:3.11-slim's Debian base does not
# include by default -- without this, the entire ingest/clone pipeline
# (this project's core functionality) fails immediately.
# ca-certificates: HTTPS clones against GitHub.
# No extra package for entrypoint.sh's privilege drop -- it uses plain
# `su` (part of every Debian base image already), not `gosu`, precisely
# to avoid depending on an apt package this design doc's own authoring
# environment couldn't verify is available (entrypoint.sh has the full
# reasoning).
RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --shell /bin/bash viva
WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

# Phase 32 (docs/system-design/37-phase-32-grammar-download-failure-
# design.md). Bake every tree-sitter grammar viva uses into the image, in the
# cache of the user the server runs as. Without this, the first file in each
# language downloads its grammar from GitHub at run time, and a wiped volume
# or a flaky network turns that into minutes of failed downloads (a real run
# lost about 6 minutes to 14 failed attempts at one Java grammar). The list
# comes from the language allowlist, so the image cannot drift from it; the
# assert fails the build, loudly, if a download did not land. HOME is set for
# this step because the build runs as root, whose cache is not `viva`'s. The
# `bundles` directory holds the downloaded archives and is not needed to load
# a grammar (checked offline), so it is removed.
RUN HOME=/home/viva python -c "import tree_sitter_language_pack as t; from viva.analyzer.languages import supported_language_keys; keys = supported_language_keys(); t.download(keys); missing = sorted(set(keys) - set(t.downloaded_languages())); assert not missing, 'grammars not downloaded: ' + ', '.join(missing)" \
    && rm -rf /home/viva/.cache/tree-sitter-language-pack/*/bundles \
    && chown -R viva:viva /home/viva/.cache

# Not --voice: native audio deps (PortAudio via sounddevice) assume a
# host audio device a headless container doesn't have -- same
# optional-by-design reasoning as Phase 11 itself, doubly true here.

COPY entrypoint.sh /entrypoint.sh
# Strip any stray \r regardless of how this file was checked out on the
# host -- .gitattributes (eol=lf) is the real fix and prevents this from
# happening on a fresh clone, but this makes the build itself robust
# even against a host git config that ignores it (an existing checkout
# from before .gitattributes existed, a manual re-save in a CRLF editor,
# etc.). A CRLF shebang (`#!/bin/sh\r`) makes the kernel look for a
# literal `/bin/sh\r` interpreter that doesn't exist --
# `exec /entrypoint.sh: no such file or directory`, despite the file
# being right there. Found via a real `docker compose up --build` on
# real Windows hardware. See docs/system-design/
# 26-phase-21-containerized-setup-design.md §26.12.
RUN sed -i 's/\r$//' /entrypoint.sh && chmod +x /entrypoint.sh

# Deliberately no `USER viva` here -- entrypoint.sh needs to start as
# root to fix ownership of the runtime-writable, bind-mounted ./data and
# the ./logs directory viva's own code creates on every invocation,
# *then* drops to the non-root `viva` user via `su` before exec'ing the
# real command. A build-time chown here can't do this: /app/data's
# actual content and ownership only exist once docker-compose's bind
# mount attaches at runtime, replacing whatever this image had baked in
# for that path.

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
CMD ["viva", "serve", "--host", "0.0.0.0", "--port", "8000"]
