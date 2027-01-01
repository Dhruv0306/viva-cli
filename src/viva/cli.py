"""CLI entrypoint.

`viva start` / `resume` / `list` / `report` / `cleanup` (Phase 6/8/9,
docs/system-design/06-cli-contract-and-profile-scaling.md §6.1) are the
real command surface, built on `Orchestrator` (`orchestrator.py`),
`RichSessionUI` (`session_ui.py`), `ReportBuilder` (`report.py`), and
`run_cleanup` (`cleanup.py`, docs/system-design/
14-phase-9-polish-design.md). `ingest`/`analyze`/`index`/`questiongen`
remain as the Phase 2-5 smoke-test harnesses they always were -- not
stubs of `start`.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import logging
from dataclasses import asdict
from pathlib import Path

import typer
import ollama
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from viva import __version__
from viva.analyzer import analyze_repo
from viva.cleanup import run_cleanup
from viva.config import Config, ConfigError, ollama_host_source
from viva.embedding_client import OllamaEmbeddingClient
from viva.indexer import index_repo
from viva.indexer.store import VectorStore
from viva.ingest import ingest_repo
from viva.ingest.clone import CloneError
from viva.llm_client import OllamaClient
from viva.orchestrator import (
    InvalidParametersError,
    Orchestrator,
    OrchestratorError,
    SessionAlreadyCompleteError,
    SessionNotFoundError,
    SessionNotResumableError,
)
from viva.phase0_demo import run_demo
from viva.profile import ProjectProfile
from viva.questiongen import generate_all
from viva.report import ReportBuilder, load_analysis_notes, render_json, render_markdown
from viva.session_logging import (
    TRACEBACK_FILE_ONLY,
    current_session_id,
    install_session_logging,
)
from viva.session_ui import RichSessionUI
from viva.storage import SessionStore
from viva.voice_io import LocalVoiceIO, VoiceDependencyError, setup_models

app = typer.Typer(
    help="viva-cli: a local-LLM RAG tool for a code-grounded project viva.",
    no_args_is_help=True,
)
voice_app = typer.Typer(help="Voice I/O setup (Phase 11).")
app.add_typer(voice_app, name="voice")
console = Console()


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"viva-cli {__version__}")
        raise typer.Exit()


_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_LOG_RETENTION_DAYS = 3
_NOISY_LOGGER_NAMES = ("httpx", "httpcore", "viva.questiongen.retrieval", "viva.duplicates")


class _ConsoleFormatter(logging.Formatter):
    """The console's formatter: a record marked `TRACEBACK_FILE_ONLY` prints
    its message and nothing more; every other record, traceback included,
    prints as before. Works on a copy, so the file handlers, which format the
    same record, still see the traceback (Phase 37)."""

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, TRACEBACK_FILE_ONLY, False) and (record.exc_info or record.exc_text):
            record = copy.copy(record)
            record.exc_info = None
            record.exc_text = None
        return super().format(record)


def _configure_logging() -> None:
    # No logging configuration existed anywhere in this codebase before
    # Phase 13 -- every logger.info()/logger.debug() call (e.g. orchestrator
    # .py's planning-decision log, docs/system-design/18-phase-13-
    # architecture-tier-questions-design.md §18.8) was silently swallowed
    # by Python's default root-logger level (WARNING), with no way to
    # tell from the outside. INFO by default, since "what did the tool
    # actually decide and why" turned out to be a real diagnosability gap
    # in practice, not a hypothetical one.
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
    # The console handler basicConfig just created, and only it: a FileHandler
    # is a StreamHandler subclass, and pytest's capture handlers are too.
    for handler in logging.getLogger().handlers:
        if type(handler) is logging.StreamHandler:
            handler.setFormatter(_ConsoleFormatter(_LOG_FORMAT))

    # Phase 17 (docs/plan.md, docs/system-design/19-panel-review-
    # findings-2026-09.md's logging-hygiene follow-up): the line above
    # configures the *root* logger, and httpx (used for every Ollama
    # call) logs each request at INFO and propagates to the root logger
    # by default, same as viva's own loggers -- flooding a live
    # session's terminal with "HTTP Request: POST http://localhost:11434
    # /..." lines interleaved with the actual question/answer UI. Not a
    # removal: that request trace has real debugging value (confirming
    # retries, spotting a hung request, correlating timing with a slow
    # answer). It moves to a per-day file instead of stdout -- httpx/
    # httpcore specifically get propagate=False and their own
    # FileHandler.
    #
    # questiongen.retrieval's own INFO line (Phase 16 §19.6.2 -- category
    # /topic/module/file, fetch/filter counts, min/max distance) joined
    # this list once real usage confirmed it: useful for diagnosing why
    # a question felt weakly grounded, but printed once per question
    # asked, interleaved with the live question/answer UI the same way
    # httpx's lines were -- moved here for the same reason, not because
    # it stopped being useful. Every *other* logger (orchestrator,
    # evaluator, llm_client, analyzer.extract) is untouched and keeps
    # logging to console exactly as before -- in particular, Phase 13's
    # planning-decision line (orchestrator.py) is deliberately not on
    # this list; it fires once per session, not once per question, and
    # was the original reason INFO-level logging exists at all.
    logs_dir = Path("logs")
    logs_dir.mkdir(exist_ok=True)

    cutoff = dt.datetime.now() - dt.timedelta(days=_LOG_RETENTION_DAYS)
    for old_log in logs_dir.glob("log_*.log"):
        try:
            if dt.datetime.fromtimestamp(old_log.stat().st_mtime) < cutoff:
                old_log.unlink()
        except OSError:
            # Best-effort housekeeping -- a file another process has open,
            # or a permissions hiccup, shouldn't block the CLI from
            # starting.
            pass

    formatter = logging.Formatter(_LOG_FORMAT)
    log_path = logs_dir / f"log_{dt.date.today():%Y_%m_%d}.log"
    file_handler = logging.FileHandler(log_path)
    file_handler.setFormatter(formatter)
    # Phase 30 (docs/system-design/35-phase-30-session-logs-and-duplicate-
    # logging-design.md §35.2): a record logged while a session is running
    # goes to that session's own file (below), so the per-day file keeps
    # only what happens outside any session and the two never double up.
    file_handler.addFilter(lambda record: current_session_id() is None)
    noisy_loggers = []
    for name in _NOISY_LOGGER_NAMES:
        noisy_logger = logging.getLogger(name)
        noisy_logger.setLevel(logging.INFO)
        noisy_logger.propagate = False
        noisy_logger.addHandler(file_handler)
        noisy_loggers.append(noisy_logger)

    # One file per session: log_<date>_session_<id>.log. The router sits on
    # the root logger (every viva logger propagates there) and on the noisy
    # loggers, which do not.
    install_session_logging(logs_dir, formatter, (logging.getLogger(), *noisy_loggers))


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the viva-cli version and exit.",
    ),
) -> None:
    """viva-cli"""
    # Only configured here (the CLI app callback), not in web/app.py's
    # create_app(), so importing the FastAPI app directly for tests
    # doesn't also reconfigure pytest's global logging or write log files
    # as a side effect of an unrelated test.
    _configure_logging()


@app.command()
def demo(
    duration: int = typer.Option(
        120,
        "--duration",
        help="Seconds allotted to answer the hardcoded Phase 0 question.",
    ),
) -> None:
    """Run the Phase 0 walking skeleton: one hardcoded question, one real
    schema-validated Ollama evaluation call, one bare-bones report.

    Not the real `viva start` -- see docs/plan.md Phase 0 and
    docs/system-design/06-cli-contract-and-profile-scaling.md for what the
    eventual command contract looks like.
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    llm_client = OllamaClient(
        model=config.llm_model,
        temperature=config.temperature,
        host=config.ollama_host,
    )

    try:
        run_demo(llm_client=llm_client, duration_seconds=float(duration), console=console)
    except Exception as exc:  # noqa: BLE001 - Phase 0 harness, not prod error handling
        console.print(f"[red]Demo failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured LLM_MODEL been "
            "pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None


@app.command()
def ingest(
    repo_url: str = typer.Argument(..., help="GitHub repo URL to clone and sample, e.g. https://github.com/owner/repo"),
    branch: str = typer.Option(None, "--branch", help="Branch to clone (defaults to the repo's default branch)."),
) -> None:
    """Clone a repo and run Phase 2 ingestion (hard exclusion, priority
    sampling, stack detection) without doing anything else.

    This is a Phase 2 smoke-test command, not the real `viva start` --
    see docs/system-design/06-cli-contract-and-profile-scaling.md §6.1 for
    the eventual command contract. Useful for manually verifying ingestion
    behavior against a real repo (docs/plan.md Phase 2 exit criteria).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    console.print(f"Cloning [bold]{repo_url}[/bold]...")
    try:
        result = ingest_repo(repo_url, config, branch=branch)
    except CloneError as exc:
        console.print(f"[red]Clone failed:[/red] {exc}")
        raise typer.Exit(code=1) from None

    console.print(f"[green]Cloned[/green] {result.repo_slug} @ {result.commit_sha} (branch: {result.branch})")
    console.print(f"Local path: {result.local_path}")
    console.print(f"Detected stack: {', '.join(result.detected_stack) or '(none detected)'}")
    console.print(f"Files: {result.files_analyzed}/{result.files_total} analyzed")
    console.print(f"Sampling note: {result.sampling_note}")
    if result.excluded_notable:
        console.print("Exclusion summary:")
        for note in result.excluded_notable:
            console.print(f"  - {note}")


@app.command()
def analyze(
    repo_url: str = typer.Argument(..., help="GitHub repo URL to clone, ingest, and analyze, e.g. https://github.com/owner/repo"),
    branch: str = typer.Option(None, "--branch", help="Branch to clone (defaults to the repo's default branch)."),
    output: str = typer.Option(
        "./project_profile.json", "--output", help="Path to write the resulting Project Profile as JSON."
    ),
) -> None:
    """Clone, ingest, and run Phase 3 analysis (tree-sitter extraction +
    map-reduce Project Profile generation) against a repo.

    This is a Phase 3 smoke-test command for manually reviewing Project
    Profile quality (docs/plan.md Phase 3 exit criteria), not the real
    `viva start` -- see
    docs/system-design/06-cli-contract-and-profile-scaling.md §6.1 for the
    eventual command contract. Runs one LLM call per sampled file plus the
    module/architecture reduce calls, so expect this to take noticeably
    longer than `viva ingest` alone on anything but a small repo.
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    console.print(f"Cloning [bold]{repo_url}[/bold]...")
    try:
        ingest_result = ingest_repo(repo_url, config, branch=branch)
    except CloneError as exc:
        console.print(f"[red]Clone failed:[/red] {exc}")
        raise typer.Exit(code=1) from None

    console.print(
        f"[green]Ingested[/green] {ingest_result.files_analyzed}/{ingest_result.files_total} files "
        f"(stack: {', '.join(ingest_result.detected_stack) or '(none detected)'})"
    )

    console.print("Analyzing (this runs one LLM call per file, plus reduce calls)...")
    llm_client = OllamaClient(model=config.llm_model, temperature=config.temperature, host=config.ollama_host)
    try:
        analysis_result = analyze_repo(ingest_result, config, llm_client)
    except Exception as exc:  # noqa: BLE001 - Phase 3 smoke-test command, not prod error handling
        console.print(f"[red]Analysis failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured LLM_MODEL been "
            "pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None

    profile = ProjectProfile.build(ingest_result, analysis_result)

    console.print(f"\n[bold]Architecture summary:[/bold]\n{profile.architecture_summary}\n")
    console.print(f"[bold]Modules[/bold] ({len(profile.modules)}):")
    for module in profile.modules:
        console.print(f"  - {module.module or '(root)'} ({module.file_count} files): {module.summary}")
    console.print(f"[bold]Entry points:[/bold] {', '.join(profile.entry_points) or '(none detected)'}")
    console.print(f"[bold]Test coverage present:[/bold] {profile.test_coverage_present}")
    stats = profile.analysis_stats
    console.print(
        f"[bold]Parse method:[/bold] {stats.ast_parsed} AST / {stats.line_window_fallback} line-window "
        f"(of {stats.files_analyzed} analyzed)"
    )
    grammar_note = stats.grammar_note()
    if grammar_note:
        console.print(f"[bold]Note:[/bold] {grammar_note}")

    output_path = Path(output)
    output_path.write_text(json.dumps(_profile_to_dict(profile), indent=2, default=str))
    console.print(f"\nWrote Project Profile to [bold]{output_path}[/bold]")


@app.command()
def index(
    repo_url: str = typer.Argument(..., help="GitHub repo URL to clone, ingest, analyze, and index, e.g. https://github.com/owner/repo"),
    branch: str = typer.Option(None, "--branch", help="Branch to clone (defaults to the repo's default branch)."),
    query: str = typer.Option(
        None, "--query", help="After indexing, run one sample retrieval query against the resulting collection."
    ),
) -> None:
    """Clone, ingest, analyze, and run Phase 4 indexing (function/class-
    granularity chunking, local embedding, Chroma vector store) against a
    repo.

    This is a Phase 4 smoke-test command for manually reviewing retrieval
    quality (docs/plan.md Phase 4 exit criteria: "manual retrieval
    queries return relevant, correctly-scoped chunks"), not the real
    `viva start` -- see
    docs/system-design/06-cli-contract-and-profile-scaling.md §6.1 for
    the eventual command contract. Runs one embedding call per file plus
    the map-reduce analysis calls, so expect this to take at least as
    long as `viva analyze` alone on anything but a small repo -- unless
    the exact commit was already indexed, in which case indexing is
    skipped entirely (see docs/system-design/09-phase-4-indexing-design.md
    §9.4).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    console.print(f"Cloning [bold]{repo_url}[/bold]...")
    try:
        ingest_result = ingest_repo(repo_url, config, branch=branch)
    except CloneError as exc:
        console.print(f"[red]Clone failed:[/red] {exc}")
        raise typer.Exit(code=1) from None

    console.print(
        f"[green]Ingested[/green] {ingest_result.files_analyzed}/{ingest_result.files_total} files "
        f"(stack: {', '.join(ingest_result.detected_stack) or '(none detected)'})"
    )

    console.print("Analyzing (this runs one LLM call per file, plus reduce calls)...")
    llm_client = OllamaClient(model=config.llm_model, temperature=config.temperature, host=config.ollama_host)
    try:
        analysis_result = analyze_repo(ingest_result, config, llm_client)
    except Exception as exc:  # noqa: BLE001 - Phase 4 smoke-test command, not prod error handling
        console.print(f"[red]Analysis failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured LLM_MODEL been "
            "pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None

    profile = ProjectProfile.build(ingest_result, analysis_result)

    console.print("Indexing (chunking + one embedding call per file)...")
    embedding_client = OllamaEmbeddingClient(model=config.embedding_model, host=config.ollama_host)
    try:
        index_result = index_repo(profile, config, embedding_client)
    except Exception as exc:  # noqa: BLE001 - Phase 4 smoke-test command, not prod error handling
        console.print(f"[red]Indexing failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured EMBEDDING_MODEL "
            "been pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None

    console.print(f"\n[bold]Collection:[/bold] {index_result.collection_name}")
    if index_result.stats.reused_existing_collection:
        console.print(
            "[yellow]Reused existing collection[/yellow] for this exact commit -- skipped re-embedding."
        )
    else:
        console.print(
            f"[bold]Chunks indexed:[/bold] {index_result.stats.chunks_built} "
            f"(from {index_result.stats.files_processed} files)"
        )

    if query:
        console.print(f"\n[bold]Retrieval query:[/bold] {query!r}")
        [query_embedding] = embedding_client.embed([query])
        store = VectorStore(config.vector_db_path)
        results = store.query(index_result.collection_name, query_embedding, n_results=config.top_k_retrieval)
        if not results:
            console.print("[dim](no results)[/dim]")
        for rank, r in enumerate(results, start=1):
            meta = r["metadata"]
            label = meta["symbol_name"] or meta["kind"]
            console.print(
                f"  {rank}. {meta['filepath']}:{meta['start_line']}-{meta['end_line']} "
                f"({label}, {meta['parse_method']}) [distance={r['distance']:.4f}]"
            )
            preview = r["text"].strip().splitlines()[0][:100]
            console.print(f"     {preview}")


@app.command()
def questiongen(
    repo_url: str = typer.Argument(..., help="GitHub repo URL to clone, ingest, analyze, index, and generate questions for, e.g. https://github.com/owner/repo"),
    branch: str = typer.Option(None, "--branch", help="Branch to clone (defaults to the repo's default branch)."),
) -> None:
    """Clone, ingest, analyze, index, and run Phase 5 question generation
    (coverage plan + just-in-time grounded question generation) against a
    repo, printing every generated question.

    This is a Phase 5 smoke-test command for manually reviewing question
    grounding accuracy and category coverage (docs/plan.md Phase 5 exit
    criteria), not the real `viva start` -- see
    docs/system-design/06-cli-contract-and-profile-scaling.md §6.1 for the
    eventual command contract. Runs one embedding call per retrieval plus
    one LLM call per generated question, on top of everything `viva index`
    already does.
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    console.print(f"Cloning [bold]{repo_url}[/bold]...")
    try:
        ingest_result = ingest_repo(repo_url, config, branch=branch)
    except CloneError as exc:
        console.print(f"[red]Clone failed:[/red] {exc}")
        raise typer.Exit(code=1) from None

    console.print(
        f"[green]Ingested[/green] {ingest_result.files_analyzed}/{ingest_result.files_total} files "
        f"(stack: {', '.join(ingest_result.detected_stack) or '(none detected)'})"
    )

    console.print("Analyzing (this runs one LLM call per file, plus reduce calls)...")
    llm_client = OllamaClient(model=config.llm_model, temperature=config.temperature, host=config.ollama_host)
    try:
        analysis_result = analyze_repo(ingest_result, config, llm_client)
    except Exception as exc:  # noqa: BLE001 - Phase 5 smoke-test command, not prod error handling
        console.print(f"[red]Analysis failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured LLM_MODEL been "
            "pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None

    profile = ProjectProfile.build(ingest_result, analysis_result)

    console.print("Indexing (chunking + one embedding call per file)...")
    embedding_client = OllamaEmbeddingClient(model=config.embedding_model, host=config.ollama_host)
    try:
        index_result = index_repo(profile, config, embedding_client)
    except Exception as exc:  # noqa: BLE001 - Phase 5 smoke-test command, not prod error handling
        console.print(f"[red]Indexing failed:[/red] {exc}")
        console.print(
            "[dim]Is Ollama running, and has the configured EMBEDDING_MODEL "
            "been pulled? See README.md 'Installation'.[/dim]"
        )
        raise typer.Exit(code=1) from None

    console.print("Generating questions (one embedding + one LLM call per question)...")
    store = VectorStore(config.vector_db_path)
    try:
        questions, stats = generate_all(
            profile, config, store, index_result.collection_name, embedding_client, llm_client
        )
    except Exception as exc:  # noqa: BLE001 - Phase 5 smoke-test command, not prod error handling
        console.print(f"[red]Question generation failed:[/red] {exc}")
        raise typer.Exit(code=1) from None

    console.print(
        f"\n[bold]Plan:[/bold] {stats.plan_items_built} planned, "
        f"{stats.questions_generated} generated, "
        f"{stats.plan_items_skipped_no_grounding} skipped (no grounding)"
    )
    for q in questions:
        item = q.plan_item
        label = f"({item.category} / {item.target_module or '(project-level)'}"
        label += f" / {item.target_file})" if item.target_file else ")"
        console.print(f"\n[bold]{item.id}[/bold] {label}")
        console.print(f"  {q.question_text}")
        console.print(f"  [dim]grounded in: {', '.join(q.grounding_chunk_ids)}[/dim]")


def _profile_to_dict(profile: ProjectProfile) -> dict:
    return asdict(profile)


def _build_session_ui(config: Config) -> RichSessionUI:
    """Constructs the RichSessionUI `start`/`resume` use, wiring in voice
    mode when VOICE_ENABLED=true (docs/system-design/
    16-phase-11-voice-io-design.md §16.6).

    Both models are warmed up here, before any ingest work starts,
    rather than lazily on the first question -- a missing `voice` extra
    or an un-pulled model surfaces once, up front, and the whole session
    falls back to text mode rather than failing awkwardly mid-question.
    """
    if not config.voice_enabled:
        return RichSessionUI(console)

    voice = LocalVoiceIO(
        stt_model_size=config.stt_model_size,
        tts_voice=config.tts_voice,
        cache_dir=config.voice_cache_dir,
    )
    try:
        voice.ensure_ready()
    except VoiceDependencyError as exc:
        console.print(
            f"[yellow]Voice mode unavailable ({escape(str(exc))}) -- falling back to text "
            "for this session.[/yellow]"
        )
        return RichSessionUI(console)

    return RichSessionUI(
        console,
        voice=voice,
        voice_max_answer_seconds=config.voice_max_answer_seconds,
        voice_silence_timeout_seconds=config.voice_silence_timeout_seconds,
    )


def _build_orchestrator(config: Config) -> tuple[Orchestrator, SessionStore]:
    store = SessionStore(config.session_db_path)
    orchestrator = Orchestrator(config=config, session_store=store, ui=_build_session_ui(config))
    return orchestrator, store


@app.command()
def start(
    repo_url: str = typer.Argument(..., help="GitHub repo URL, e.g. https://github.com/owner/repo"),
    branch: str = typer.Option(None, "--branch", help="Branch to clone (defaults to the repo's default branch)."),
    duration: int = typer.Option(None, "--duration", help="Session duration in minutes (overrides VIVA_DURATION_MINUTES for this session only)."),
    session_name: str = typer.Option(None, "--session-name", help="Optional human-friendly label shown in `viva list`."),
) -> None:
    """Clone, analyze, index, plan, and run a full timed viva session
    end-to-end (docs/plan.md Phase 6, CLI contract §6.1).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    orchestrator, store = _build_orchestrator(config)
    try:
        orchestrator.start(repo_url, branch=branch, duration_minutes=duration, session_name=session_name)
    except (CloneError, InvalidParametersError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from None
    except OrchestratorError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from None
    except Exception as exc:  # noqa: BLE001 - top-level command boundary
        console.print(f"[red]Session failed:[/red] {exc}")
        raise typer.Exit(code=1) from None
    finally:
        store.close()


@app.command()
def resume(
    session_id: str = typer.Argument(..., help="Session ID printed by `viva start` or shown in `viva list`."),
) -> None:
    """Resume an interrupted session strictly from persisted state --
    never re-touches the remote repo (05-repo-lifecycle-and-language-coverage.md §5.3).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    orchestrator, store = _build_orchestrator(config)
    try:
        orchestrator.resume(session_id)
    except (SessionNotFoundError, SessionAlreadyCompleteError, SessionNotResumableError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=3) from None
    except OrchestratorError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from None
    except Exception as exc:  # noqa: BLE001 - top-level command boundary
        console.print(f"[red]Session failed:[/red] {exc}")
        raise typer.Exit(code=1) from None
    finally:
        store.close()


@app.command(name="list")
def list_sessions(
    status: str = typer.Option(None, "--status", help="Filter by session status, e.g. IN_PROGRESS, COMPLETE."),
) -> None:
    """List past/resumable sessions -- session IDs aren't shown anywhere
    else after the initial `viva start` run (CLI contract §6.1).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    store = SessionStore(config.session_db_path)
    try:
        sessions = store.list_sessions(status=status)
    finally:
        store.close()

    if not sessions:
        console.print("[dim]No sessions found.[/dim]")
        return

    table = Table()
    table.add_column("session_id")
    table.add_column("repo")
    table.add_column("commit")
    table.add_column("status")
    table.add_column("created_at")
    table.add_column("duration budget (s)")
    for record in sessions:
        table.add_row(
            record.session_id,
            record.repo_slug or "(unknown)",
            (record.commit_sha or "")[:12],
            record.status,
            record.created_at,
            str(int(record.duration_seconds)),
        )
    console.print(table)


@app.command()
def report(
    session_id: str = typer.Argument(..., help="Session ID printed by `viva start` or shown in `viva list`."),
    format: str = typer.Option("md", "--format", help="Output format: 'md' (default) or 'json'."),
    output: Path = typer.Option(None, "--output", help="Write the report to this path instead of stdout."),
    allow_partial: bool = typer.Option(
        False,
        "--allow-partial",
        help="Show a report for a session that isn't COMPLETE yet, instead of erroring.",
    ),
) -> None:
    """Render a session's final report -- aggregation and formats per FR25/FR26
    (docs/plan.md Phase 8, CLI contract §6.1, docs/system-design/
    13-phase-8-report-design.md).
    """
    if format not in ("md", "json"):
        console.print(f"[red]--format must be 'md' or 'json', got {format!r}[/red]")
        raise typer.Exit(code=2)

    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    store = SessionStore(config.session_db_path)
    try:
        session = store.get_session(session_id)
        if session is None:
            console.print(f"[red]No session found with id {session_id!r}.[/red]")
            raise typer.Exit(code=3)
        if session.status != "COMPLETE" and not allow_partial:
            console.print(
                f"[red]Session {session_id!r} is not COMPLETE (status: {session.status}). "
                "Pass --allow-partial to show a report anyway.[/red]"
            )
            raise typer.Exit(code=3)

        qa_records = store.get_qa_records(session_id)
    finally:
        store.close()

    built_report = ReportBuilder().build(
        session, qa_records, max_items_per_section=config.report_max_items_per_section,
        analysis_notes=load_analysis_notes(session),
    )
    text = render_json(built_report) if format == "json" else render_markdown(built_report)

    if output is not None:
        output.write_text(text, encoding="utf-8")
        console.print(f"[green]Report written to {output}[/green]")
    else:
        # Not console.print(text): Rich markup parsing would corrupt the
        # report body -- summaries/quoted code containing "[...]" (e.g.
        # "the [correct] classification", a Markdown link) get silently
        # swallowed as (mis)parsed markup tags rather than printed
        # verbatim. `viva report`'s stdout must be raw, pipeable text.
        typer.echo(text)


@app.command()
def cleanup(
    older_than: int = typer.Option(
        None, "--older-than",
        help="Remove sessions with no activity in this many days (overrides SESSION_RETENTION_DAYS for this run).",
    ),
    purge_all: bool = typer.Option(
        False, "--all",
        help="Remove every session regardless of age (full reset).",
    ),
) -> None:
    """Enforce NFR7 retention: remove session/Q&A records, Project Profile
    JSON files, and Chroma collections past retention -- or everything,
    with --all (docs/plan.md Phase 9, CLI contract §6.1,
    docs/system-design/14-phase-9-polish-design.md).

    A Chroma collection is only removed once no remaining session still
    points at it -- sessions against the same unchanged commit can share
    one (§14.3), and this must never break another session's still-valid
    `viva report`.
    """
    if older_than is not None and older_than <= 0:
        console.print(f"[red]--older-than must be positive, got {older_than}[/red]")
        raise typer.Exit(code=2)

    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    retention_days = older_than if older_than is not None else config.session_retention_days

    store = SessionStore(config.session_db_path)
    try:
        result = run_cleanup(
            store,
            VectorStore(config.vector_db_path),
            older_than_days=retention_days,
            purge_all=purge_all,
        )
    except Exception as exc:  # noqa: BLE001 - top-level command boundary
        console.print(f"[red]Cleanup failed:[/red] {exc}")
        raise typer.Exit(code=1) from None
    finally:
        store.close()

    if result.is_empty and result.sessions_retained == 0:
        console.print("[dim]Nothing to clean up.[/dim]")
        return

    # Two shorter prints rather than one long line: Rich wraps at the
    # console width, and a single f-string here has previously split
    # mid-phrase in a way that made the retained-count hard to spot.
    console.print(
        f"[green]Removed {len(result.sessions_removed)} session(s), "
        f"{len(result.collections_removed)} vector collection(s), "
        f"{len(result.profiles_removed)} profile file(s).[/green]"
    )
    console.print(f"[green]{result.sessions_retained} session(s) retained.[/green]")


def _with_default_tag(name: str) -> str:
    """Ollama reports every pulled model as `name:tag` and treats a bare
    name as `name:latest`; return `name` in that tagged form so a bare
    config value can be compared against the list. Only the last path
    segment is checked for a tag, so namespaced names such as
    `someone/embedder` get `:latest` and `host:5000/repo` is not mistaken
    for already tagged. docs/system-design/27-phase-22-container-
    resumption-and-planning-split-design.md §27.13.
    """
    last_segment = name.rsplit("/", 1)[-1]
    return name if ":" in last_segment else f"{name}:latest"


@app.command()
def doctor() -> None:
    """Read-only environment check: is Ollama reachable, and are
    LLM_MODEL/EMBEDDING_MODEL actually pulled (docs/plan.md Phase 20,
    docs/system-design/25-phase-20-serve-hardening-onboarding-design.md
    §25.3). Makes no changes to the environment or to any session --
    `viva start`/`serve` are unaffected by this command either way.
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None
    console.print(
        f"[green]\u2713[/green] Configuration loaded "
        f"(LLM_MODEL={config.llm_model}, EMBEDDING_MODEL={config.embedding_model})"
    )
    # Phase 37 (docs/system-design/42-phase-37-ollama-host-diagnosis-design.md
    # §42.11): which layer wins is invisible otherwise, and a `.env` line that
    # a Windows user or machine variable overrides looks exactly like a `.env`
    # line that does nothing.
    host_source = ollama_host_source(os.environ)
    host_origin = "built-in default" if host_source.source == "default" else host_source.source
    console.print(f"[green]\u2713[/green] OLLAMA_HOST is {config.ollama_host} ({host_origin})")
    if host_source.ignored_dotenv is not None:
        console.print(
            f"[yellow]![/yellow] the .env value {host_source.ignored_dotenv!r} is "
            "ignored: OLLAMA_HOST is also set in the environment of this process "
            "(for example a Windows user or machine variable, or $env:OLLAMA_HOST), "
            "and the environment wins."
        )

    all_ok = True

    # 5s, not OllamaClient's 120s generation timeout (llm_client.py) --
    # this is a read-only reachability probe that should either succeed
    # almost instantly or fail fast, not a real generation call.
    #
    # Catches bare Exception around this one call specifically, not the
    # whole command: ollama.Client.list() raises two different,
    # differently-wrapped exception types depending on the failure mode,
    # confirmed by actually testing both, not assumed. "Connection
    # refused" (Ollama not running -- the common case) is wrapped by
    # ollama's own code into a friendly plain ConnectionError. A
    # network-level timeout (host set but unreachable) raises
    # httpx.ConnectTimeout *unwrapped*. Catching only ConnectionError
    # would miss the second case with an ugly traceback instead of a
    # clean report -- str(exc) already gives a reasonable reason either
    # way, so there's no need to enumerate every possible httpx
    # exception subclass to ollama's own internal choice of client.
    try:
        response = ollama.Client(host=config.ollama_host, timeout=5.0).list()
    except Exception as exc:  # noqa: BLE001 - see comment above
        all_ok = False
        console.print(f"[red]\u2717[/red] Ollama not reachable at {config.ollama_host}: {exc}")
        console.print(
            f"[red]\u2717[/red] LLM_MODEL {config.llm_model!r}: could not check "
            "(Ollama unreachable)"
        )
        console.print(
            f"[red]\u2717[/red] EMBEDDING_MODEL {config.embedding_model!r}: could not "
            "check (Ollama unreachable)"
        )
    else:
        console.print(f"[green]\u2713[/green] Ollama reachable at {config.ollama_host}")
        pulled = {
            _with_default_tag(m.model) for m in response.models if m.model is not None
        }
        for label, model in (
            ("LLM_MODEL", config.llm_model),
            ("EMBEDDING_MODEL", config.embedding_model),
        ):
            if _with_default_tag(model) in pulled:
                console.print(f"[green]\u2713[/green] {label} {model!r} is pulled")
            else:
                all_ok = False
                # Two prints, not one long f-string -- Rich wraps at the
                # console width, and a single line here can split
                # mid-command (`ollama pull` from its own model name),
                # same reasoning as cleanup's own two-print split above.
                console.print(f"[red]\u2717[/red] {label} {model!r} is not pulled.")
                console.print(f"  Run: ollama pull {model}")

    if not all_ok:
        raise typer.Exit(code=1)


@voice_app.command("setup")
def voice_setup(
    stt_model: str = typer.Option(None, "--stt-model", help="Whisper model size to pull (overrides STT_MODEL_SIZE for this run)."),
    tts_voice: str = typer.Option(None, "--tts-voice", help="Piper voice ID to pull (overrides TTS_VOICE for this run)."),
) -> None:
    """Pull the local speech-to-text model and text-to-speech voice used
    by voice mode (docs/system-design/16-phase-11-voice-io-design.md
    \u00a716.5), so `viva start --` with VOICE_ENABLED=true never stalls
    mid-session on a first-run download.

    Requires the 'voice' extra: `pip install -e ".[voice]"`.
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    resolved_stt_model = stt_model or config.stt_model_size
    resolved_tts_voice = tts_voice or config.tts_voice

    console.print(
        f"[cyan]Pulling STT model '{resolved_stt_model}' and TTS voice "
        f"'{resolved_tts_voice}' into {config.voice_cache_dir}...[/cyan]"
    )
    try:
        setup_models(resolved_stt_model, resolved_tts_voice, config.voice_cache_dir)
    except VoiceDependencyError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=2) from None
    except Exception as exc:  # noqa: BLE001 - top-level command boundary
        console.print(f"[red]Voice setup failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    console.print("[green]Voice models ready. Set VOICE_ENABLED=true to use them.[/green]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Address to bind the local web server to."),
    port: int = typer.Option(8000, "--port", help="Port to bind the local web server to."),
) -> None:
    """Run viva room, the local browser interface (docs/plan.md Phase 10,
    docs/system-design/15-phase-10-web-ui-design.md) over the same
    Orchestrator/SessionStore/ReportBuilder/run_cleanup every other
    command already uses -- not a daemon, runs until interrupted, same
    posture as `viva start`.

    Binds to 127.0.0.1 by default: this is a local single-user tool with
    the same trust boundary the CLI itself already has, not a hardened
    multi-user service (design doc \u00a715.2). Binding to any other address
    (e.g. --host 0.0.0.0) requires an access token on every /api/*
    request -- printed here at startup -- since that's no longer just
    this machine talking to itself (docs/system-design/19-panel-review-
    findings-2026-09.md \u00a719.4.1, docs/system-design/21-phase-15-serve-
    authentication-design.md).
    """
    try:
        config = Config.load()
    except ConfigError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    # Imported lazily, not at module load time: every other command in
    # this file pays zero import cost for fastapi/uvicorn -- only running
    # `viva serve` itself does (design doc \u00a715.12 item 1).
    import uvicorn

    from viva.web.app import create_app

    from viva.web.app import resolve_access_token

    # Phase 26 (docs/system-design/31-phase-26-followups-design.md §31.3):
    # an optional fixed token instead of a random one per start. Read here,
    # after Config.load() has loaded .env, and passed to create_app() the
    # way `host` is, so there is no new Config field.
    try:
        configured_token = resolve_access_token(os.environ.get("VIVA_ACCESS_TOKEN"))
    except ValueError as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=2) from None

    console.print(f"[green]Starting viva room on http://{host}:{port}[/green]")
    web_app = create_app(config, host=host, token=configured_token)
    if configured_token:
        # Never printed: it is the user's own secret, already in their
        # environment, and a log is not where it belongs.
        console.print(
            "[yellow]An access token is required for every /api/* request "
            "(from VIVA_ACCESS_TOKEN). Open the page with ?token=<your token>, "
            "or send it as the X-Viva-Token header.[/yellow]"
        )
    elif web_app.state.viva_token:
        console.print(
            "[yellow]Binding to a non-loopback address -- an access token is "
            "required for every /api/* request.[/yellow]\n"
            f"[yellow]Token: {web_app.state.viva_token}[/yellow]\n"
            f"[yellow]Append ?token={web_app.state.viva_token} to the URL, "
            "or send it as the X-Viva-Token header.[/yellow]"
        )
    # Phase 28 (docs/system-design/33-phase-28-log-and-report-fixes-design.md
    # §33.2): uvicorn's access log must not carry the access token.
    from viva.web.logging_filters import uvicorn_log_config

    uvicorn.run(web_app, host=host, port=port, log_config=uvicorn_log_config())


if __name__ == "__main__":
    app()
