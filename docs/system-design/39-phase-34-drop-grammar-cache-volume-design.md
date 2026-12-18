# System Design Reference -- Part 39: Phase 34 Drop the Grammar Cache Volume

> Part of the full system-design reference. See `README.md` in this folder
> for the complete set of parts. Implementation design for `docs/plan.md`
> Phase 34. Written against `main` with Phase 33 merged.

## 39.1 What happened

Phase 32 baked every tree-sitter grammar viva uses into the Docker image
(§37.3.4). `docker-compose.yml` still mounts a named volume, `tree_sitter_cache`,
over the same path, `/home/viva/.cache/tree-sitter-language-pack`. Tested on
2026-12-16 with Docker Desktop on Windows:

- A **new, empty** volume is filled from the image on first mount: after
  `docker compose down -v` and `up`, the volume held `v1.29.0` with all 11
  grammars, and a Java session downloaded nothing.
- A volume that is **not empty** hides the image's copy. With a dummy
  `v0.0.0` directory in it, the listing showed only `v0.0.0`; the baked
  `v1.29.0` was not there. Anyone who has run the container before has such a
  volume, and so does anyone after a package upgrade, because the cache path
  contains the pack version (`v1.29.0`, `v2.2.0`, ...).
- In that shadowed state the Phase 32 preflight did fetch the missing language
  into the volume, so nothing broke, but the baked grammars were not used.

So the volume can only ever do harm now: it hides what the image provides, and
the thing it was added for (surviving `down -v` without re-downloading, §26.4)
is no longer needed.

## 39.2 Decision

Remove the `tree_sitter_cache` volume from `docker-compose.yml`. The grammars
then always come from the image layer, owned by `viva` from the build step, and
nothing a volume wipe or an old volume can remove or hide.

- `entrypoint.sh` stops creating and chowning `/home/viva/.cache`: the image
  already owns it, and no mount replaces it. It still creates and chowns
  `/app/data` and `/app/logs`, which are bind mounts and are replaced at
  runtime (the reason that script exists).
- `scripts/check_compose_config.py` stops requiring a volume at the cache path
  and now **fails** if one is mounted there, with a message pointing at this
  document, so the shadowing cannot come back unnoticed.
- The README's "first analysis downloads the grammar bundle" paragraph is
  replaced (it was already wrong after Phase 32).
- Anyone upgrading has an orphaned volume. `docker compose down -v` no longer
  removes it (it is not declared), so the README and the changelog give the
  one command: `docker volume rm viva-cli_tree_sitter_cache` (the project
  name prefixes it). Leaving it is harmless.

## 39.3 Not changed

- The Dockerfile bake step, the `bundles` removal, the CI offline check, and
  the Phase 32 preflight (it still protects a native install, and a container
  run with an unusual language set).
- `./data` and `./logs` bind mounts.
- No new `Config` field.

## 39.4 Tests and real-world validation

Unit tests (written to fail before the change): the good compose config has no
cache volume and passes; a missing `/app/logs` mount is still caught; a volume
at the cache path is caught with the shadowing message; the compose file and
the entrypoint no longer mention the cache volume or path.

Real runs (Docker, not testable in the sandbox): after upgrading, with the old
volume still present, a Java session finds its grammar in the image (check
the listing inside the container: only the image's version directory, no
dummy); `docker compose down -v` followed by `up` behaves the same; the CI
`docker` job is green.
