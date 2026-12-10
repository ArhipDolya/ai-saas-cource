from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

STAGE_PYTHON = "Python"  # First fail-fast pipeline stage.
STAGE_REACT = "React"
STAGE_DOCKER = "Docker"
STAGE_SECRETS = "Secrets"  # pragma: allowlist secret
STAGE_CONFIG = "Config"
STAGE_STATUS_OK = "OK"
STAGE_STATUS_FAIL = "FAIL"
PIPELINE_STATUS_PASSED = "PASSED"
PIPELINE_STATUS_FAILED = "FAILED"
STAGE_SEPARATOR = " | "

VENV_PYTHON_RELPATHS = (
    Path(".venv/bin/python"),
    Path(".venv/Scripts/python.exe"),
)
VENV_DETECT_SECRETS_RELPATHS = (
    Path(".venv/bin/detect-secrets"),
    Path(".venv/Scripts/detect-secrets.exe"),
)

PYTHON_REQUIRED_DIR = "app"
PYTHON_TESTS_DIR = "tests"
PYTHON_COMPILE_TARGETS = (
    "app",
    "scripts",
    "tests",
    "check_ai.py",
    "check_db.py",
    "check_tokens.py",
)

FRONTEND_DIR_NAME = "frontend"
FRONTEND_PACKAGE_FILENAME = "package.json"
FRONTEND_NODE_MODULES_DIR = "node_modules"
FRONTEND_ASSETS_DIR = "assets"
FRONTEND_INDEX_FILENAME = "index.html"
FRONTEND_TEST_RELPATH = Path("frontend/src/utils/aiChatState.test.js")

DOCKERFILE_LOCAL_NAME = "Dockerfile"
DOCKERFILE_RENDER_NAME = "Dockerfile.render"
DOCKER_COMPOSE_FILENAME = "docker-compose.yml"
DOCKER_LOCAL_IMAGE_TAG = "ai-saas-cource-bot:preflight"
DOCKER_RENDER_IMAGE_TAG = "ai-saas-cource-render:preflight"
DOCKER_RENDER_SMOKE_PORT = 10000  # Matches Render default PORT documented in repo.

ENV_FILENAME = ".env"
ENV_EXAMPLE_FILENAME = ".env.example"
GITIGNORE_FILENAME = ".gitignore"
DOCKERIGNORE_FILENAME = ".dockerignore"
REQUIREMENTS_FILENAME = "requirements.txt"
SECRETS_BASELINE_FILENAME = ".secrets.baseline"

REQUIRED_ENV_KEYS = (
    "BOT_TOKEN",
    "DATABASE_URL",
    "ADMIN_PASSWORD",
    "GEMINI_API_KEY",
)
SECRET_KEY_SUBSTRINGS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "KEY",
    "DATABASE_URL",
    "DSN",
    "CREDENTIAL",
    "AUTH",
)
PLACEHOLDER_MARKERS = (
    "your_",
    "example",
    "placeholder",
    "changeme",
    "change_me",
    "<",
    ">",
)
PROMPT_MARKER_BY_RELPATH = {
    Path("prompts/finance_analyze_prompt.txt"): "__TRANSACTIONS_JSON__",
    Path("prompts/finance_chat_prompt.txt"): "__CURRENT_DATE__",
}

EXCLUDED_SCAN_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        "__pycache__",
        "node_modules",
        "dist",
        "build",
    },
)
BINARY_FILE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".db",
        ".sqlite",
    },
)

MIN_LITERAL_SECRET_LENGTH = 8  # Avoid false positives on short literals like 12345.
MIN_DATABASE_PASSWORD_LENGTH = 6  # Minimum URL password length checked outside .env.
COMMAND_TIMEOUT_DEFAULT_SECONDS = 90
COMMAND_TIMEOUT_BUILD_SECONDS = 300
MAX_ERROR_OUTPUT_LINES = 25

COMMAND_FAILED_MESSAGE = "Command failed ({return_code}): {command}\n{output}"
COMMAND_MISSING_MESSAGE = "Required executable not found: {executable}"
MISSING_PATH_MESSAGE = "Required path does not exist: {path}"
REACT_BUILD_MISSING_ARTIFACT_MESSAGE = (
    "React build did not produce expected artifact: {path}"
)
DOCKER_DAEMON_UNAVAILABLE_MESSAGE = (
    "Docker daemon is not reachable. Start Docker Desktop and retry."
)
BASELINE_INVALID_MESSAGE = "Invalid or missing {filename}: {reason}"
BASELINE_UNAUDITED_ENTRY_MESSAGE = (
    "Entry in {filename} at {path}:{line_number} must explicitly set "
    "is_secret=false after review"
)
SCANNER_INVALID_OUTPUT_MESSAGE = "detect-secrets returned invalid JSON output"
UNAUDITED_SECRET_FOUND_MESSAGE = (
    "Potential secret detected by detect-secrets (not in audited baseline): {findings}"
)
ENV_LITERAL_LEAK_MESSAGE = (
    "Secret value from .env leaked into repository file(s): {findings}"
)
ENV_EXAMPLE_REAL_VALUE_MESSAGE = (
    "{filename} key {env_key} must hold a placeholder, not a live value"
)
ENV_MISSING_OR_EMPTY_MESSAGE = (
    "Missing or empty required configuration key(s) in {source}: {keys}"
)
GIT_ENV_TRACKED_MESSAGE = (
    "{filename} must never be tracked by Git (git ls-files returned entries)"
)
GIT_ENV_NOT_IGNORED_MESSAGE = (
    "{filename} must be ignored by Git (.gitignore / git check-ignore failed)"
)
IGNORE_RULE_MISSING_MESSAGE = "{filename} must ignore rule '{rule}'"
PROMPT_MARKER_MISSING_MESSAGE = (
    "Prompt template {relpath} is missing required placeholder {marker}"
)


class StageCheckException(Exception):
    """Raised when a single preflight stage fails and must abort later stages."""


@dataclass(frozen=True)
class ToolRegistry:
    """Resolved executables and repository root used across preflight stages."""

    repo_root: Path
    python_executable: str
    detect_secrets_executable: str | None
    npm_executable: str | None
    node_executable: str | None
    docker_executable: str | None
    git_executable: str | None


@dataclass(frozen=True)
class CommandOutcome:
    """Captured result from executing one external preflight command."""

    command: tuple[str, ...]
    return_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SecretBaselineEntry:
    """One audited finding recorded in the repository detect-secrets baseline."""

    filename: str
    secret_type: str
    hashed_secret: str
    is_secret: bool


ProgressCallback = Callable[[str], None]


class StageRunner(Protocol):
    """Keyword-only callable contract implemented by each preflight stage."""

    def __call__(
        self,
        *,
        tools: ToolRegistry,
        on_step: ProgressCallback,
    ) -> str:
        """Execute checks for a single stage and report progress via on_step."""


@dataclass(frozen=True)
class StageCheck:
    """Definition pairing a display stage name with its verification callable."""

    name: str
    runner: StageRunner


@dataclass(frozen=True)
class StageReport:
    """Outcome of executing one preflight stage."""

    name: str
    is_ok: bool
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    """Full fail-fast result for a preflight execution."""

    stage_reports: tuple[StageReport, ...]
    is_passed: bool
    failure_stage: str | None
    failure_reason: str | None


def main(*, argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for sequential fail-fast repository preflight checks."""
    args = _parse_args(argv=argv)
    repo_root = Path(args.repo_root).resolve()
    tools = resolve_tools(repo_root=repo_root)
    report = run_preflight(
        tools=tools,
        on_progress=_print_progress_line,
    )

    if not report.is_passed:
        print(
            f"[{report.failure_stage} {STAGE_STATUS_FAIL}] {report.failure_reason}",
            file=sys.stderr,
            flush=True,
        )
        print()
        print(format_summary_line(report=report), flush=True)
        return 1

    print()
    print(format_summary_line(report=report), flush=True)
    return 0


def _print_progress_line(message: str) -> None:
    """Print one real-time stage progress line and flush stdout immediately."""
    print(message, flush=True)


def _noop_progress(_: str) -> None:
    """Default no-op progress handler when silent execution is desired."""


def _parse_args(*, argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for overriding the target repository root."""
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description=(
            "Run sequential fail-fast build, Docker, secrets, and config "
            "preflight checks."
        ),
    )
    parser.add_argument(
        "--repo-root",
        default=str(default_root),
        help="Optional repository root override (defaults to project root).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def resolve_tools(*, repo_root: Path) -> ToolRegistry:
    """Resolve Python, detect-secrets, Node/npm, Docker, and Git paths."""
    resolved_root = repo_root.resolve()
    python_executable = _resolve_venv_binary(
        repo_root=resolved_root,
        candidate_relpaths=VENV_PYTHON_RELPATHS,
        fallback_executable=sys.executable,
    )
    detect_secrets_executable = _resolve_optional_venv_binary(
        repo_root=resolved_root,
        candidate_relpaths=VENV_DETECT_SECRETS_RELPATHS,
        path_binary_name="detect-secrets",
    )
    return ToolRegistry(
        repo_root=resolved_root,
        python_executable=python_executable,
        detect_secrets_executable=detect_secrets_executable,
        npm_executable=shutil.which("npm"),
        node_executable=shutil.which("node"),
        docker_executable=shutil.which("docker"),
        git_executable=shutil.which("git"),
    )


def _resolve_venv_binary(
    *,
    repo_root: Path,
    candidate_relpaths: tuple[Path, ...],
    fallback_executable: str,
) -> str:
    """Return project virtualenv binary path or fall back to sys.executable."""
    for relpath in candidate_relpaths:
        candidate = repo_root / relpath
        if candidate.is_file():
            return str(candidate)
    return fallback_executable


def _resolve_optional_venv_binary(
    *,
    repo_root: Path,
    candidate_relpaths: tuple[Path, ...],
    path_binary_name: str,
) -> str | None:
    """Return virtualenv binary path or resolve from system PATH if installed."""
    for relpath in candidate_relpaths:
        candidate = repo_root / relpath
        if candidate.is_file():
            return str(candidate)
    return shutil.which(path_binary_name)


def format_summary_line(*, report: PreflightReport) -> str:
    """Format single-line pipeline summary ending in PASSED or FAILED."""
    tokens: list[str] = []
    for stage_report in report.stage_reports:
        status_label = STAGE_STATUS_OK if stage_report.is_ok else STAGE_STATUS_FAIL
        tokens.append(f"{stage_report.name} {status_label}")
    final_status = (
        PIPELINE_STATUS_PASSED if report.is_passed else PIPELINE_STATUS_FAILED
    )
    tokens.append(final_status)
    return STAGE_SEPARATOR.join(tokens)


def run_preflight(
    *,
    tools: ToolRegistry,
    stage_checks: Sequence[StageCheck] | None = None,
    on_progress: ProgressCallback | None = None,
) -> PreflightReport:
    """Execute preflight stages in strict order and stop on first failure."""
    checks = (
        tuple(stage_checks)
        if stage_checks is not None
        else build_default_stage_checks()
    )
    emit_progress: ProgressCallback = (
        on_progress if on_progress is not None else _noop_progress
    )
    total_stages = len(checks)
    reports: list[StageReport] = []

    for index, stage_check in enumerate(checks, start=1):
        prefix = f"[{index}/{total_stages} {stage_check.name}]"
        started_at = time.monotonic()

        def _report_step(step_message: str, *, _prefix: str = prefix) -> None:
            emit_progress(f"{_prefix} {step_message}")

        try:
            detail = stage_check.runner(
                tools=tools,
                on_step=_report_step,
            )
        except StageCheckException as error:
            elapsed = time.monotonic() - started_at
            emit_progress(f"{prefix} {STAGE_STATUS_FAIL} ({elapsed:.1f}s)")
            failure_reason = str(error)
            reports.append(
                StageReport(
                    name=stage_check.name,
                    is_ok=False,
                    detail=failure_reason,
                ),
            )
            return PreflightReport(
                stage_reports=tuple(reports),
                is_passed=False,
                failure_stage=stage_check.name,
                failure_reason=failure_reason,
            )
        elapsed = time.monotonic() - started_at
        emit_progress(f"{prefix} {STAGE_STATUS_OK} ({elapsed:.1f}s)")
        reports.append(
            StageReport(
                name=stage_check.name,
                is_ok=True,
                detail=detail,
            ),
        )

    return PreflightReport(
        stage_reports=tuple(reports),
        is_passed=True,
        failure_stage=None,
        failure_reason=None,
    )


def build_default_stage_checks() -> tuple[StageCheck, ...]:
    """Return the five canonical stages in required fail-fast execution order."""
    return (
        StageCheck(name=STAGE_PYTHON, runner=check_python_stage),
        StageCheck(name=STAGE_REACT, runner=check_react_stage),
        StageCheck(name=STAGE_DOCKER, runner=check_docker_stage),
        StageCheck(name=STAGE_SECRETS, runner=check_secrets_stage),
        StageCheck(name=STAGE_CONFIG, runner=check_config_stage),
    )


def check_python_stage(
    *,
    tools: ToolRegistry,
    on_step: ProgressCallback = _noop_progress,
) -> str:
    """Compile Python modules and run the Python unit test suite."""
    app_dir = tools.repo_root / PYTHON_REQUIRED_DIR
    if not app_dir.is_dir():
        raise StageCheckException(MISSING_PATH_MESSAGE.format(path=app_dir))

    targets: list[str] = []
    for target in PYTHON_COMPILE_TARGETS:
        candidate = tools.repo_root / target
        if candidate.exists():
            targets.append(target)

    if not targets:
        raise StageCheckException(MISSING_PATH_MESSAGE.format(path=app_dir))

    on_step(f"Compiling Python modules ({', '.join(targets)})...")
    # Force recompile and bypass .pyc cache so same-second edits cannot be skipped.
    _run_required_command(
        command=[tools.python_executable, "-m", "compileall", "-f", "-q", *targets],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )

    tests_dir = tools.repo_root / PYTHON_TESTS_DIR
    if not tests_dir.is_dir():
        raise StageCheckException(MISSING_PATH_MESSAGE.format(path=tests_dir))

    on_step("Running Python unit tests (unittest discover)...")
    _run_required_command(
        command=[
            tools.python_executable,
            "-B",
            "-m",
            "unittest",
            "discover",
            "-s",
            PYTHON_TESTS_DIR,
        ],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    return "Python compileall and unittest passed"


def check_react_stage(
    *,
    tools: ToolRegistry,
    on_step: ProgressCallback = _noop_progress,
) -> str:
    """Build React Vite bundle into a temp directory and run frontend tests."""
    npm_executable = _require_executable(
        executable=tools.npm_executable,
        label="npm",
    )
    frontend_dir = tools.repo_root / FRONTEND_DIR_NAME
    package_json_path = frontend_dir / FRONTEND_PACKAGE_FILENAME
    if not package_json_path.is_file():
        raise StageCheckException(
            MISSING_PATH_MESSAGE.format(path=package_json_path),
        )

    node_modules_dir = frontend_dir / FRONTEND_NODE_MODULES_DIR
    if not node_modules_dir.is_dir():
        raise StageCheckException(
            f"Frontend dependencies missing ({node_modules_dir}); "
            "run npm install in frontend/",
        )

    on_step("Building Vite production bundle into temporary directory...")
    with tempfile.TemporaryDirectory(prefix="preflight-vite-") as temp_dir:
        build_out_dir = Path(temp_dir)
        _run_required_command(
            command=[
                npm_executable,
                "run",
                "build",
                "--",
                "--outDir",
                str(build_out_dir),
                "--emptyOutDir",
            ],
            cwd=frontend_dir,
            timeout_seconds=COMMAND_TIMEOUT_BUILD_SECONDS,
        )
        built_index = build_out_dir / FRONTEND_INDEX_FILENAME
        built_assets = build_out_dir / FRONTEND_ASSETS_DIR
        has_assets = built_assets.is_dir() and any(built_assets.iterdir())
        if not built_index.is_file():
            raise StageCheckException(
                REACT_BUILD_MISSING_ARTIFACT_MESSAGE.format(path=built_index),
            )
        if not has_assets:
            raise StageCheckException(
                REACT_BUILD_MISSING_ARTIFACT_MESSAGE.format(path=built_assets),
            )

    frontend_test_path = tools.repo_root / FRONTEND_TEST_RELPATH
    if frontend_test_path.is_file() and tools.node_executable:
        on_step(f"Running frontend JS tests ({FRONTEND_TEST_RELPATH.as_posix()})...")
        _run_required_command(
            command=[
                tools.node_executable,
                "--test",
                str(FRONTEND_TEST_RELPATH),
            ],
            cwd=tools.repo_root,
            timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
        )

    return "Vite production build and JS tests passed"


def check_docker_stage(
    *,
    tools: ToolRegistry,
    on_step: ProgressCallback = _noop_progress,
) -> str:
    """Build Dockerfile and Dockerfile.render and smoke-test both containers."""
    docker_executable = _require_executable(
        executable=tools.docker_executable,
        label="docker",
    )
    dockerfile_local = tools.repo_root / DOCKERFILE_LOCAL_NAME
    dockerfile_render = tools.repo_root / DOCKERFILE_RENDER_NAME
    for required_file in (dockerfile_local, dockerfile_render):
        if not required_file.is_file():
            raise StageCheckException(
                MISSING_PATH_MESSAGE.format(path=required_file),
            )

    on_step("Checking Docker daemon availability...")
    info_outcome = _run_command(
        command=[docker_executable, "info", "--format", "{{.ServerVersion}}"],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    if info_outcome.return_code != 0:
        details = _trim_command_output(
            stdout=info_outcome.stdout,
            stderr=info_outcome.stderr,
        )
        raise StageCheckException(
            f"{DOCKER_DAEMON_UNAVAILABLE_MESSAGE}\n{details}".strip(),
        )

    on_step(f"Building {DOCKERFILE_LOCAL_NAME} ({DOCKER_LOCAL_IMAGE_TAG})...")
    _run_required_command(
        command=[
            docker_executable,
            "build",
            "-f",
            DOCKERFILE_LOCAL_NAME,
            "-t",
            DOCKER_LOCAL_IMAGE_TAG,
            ".",
        ],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_BUILD_SECONDS,
    )
    on_step("Smoke-testing local bot container (imports, prompts, no .env)...")
    _run_required_command(
        command=[
            docker_executable,
            "run",
            "--rm",
            "--entrypoint",
            "python",
            DOCKER_LOCAL_IMAGE_TAG,
            "-c",
            _build_local_container_smoke_script(),
        ],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )

    on_step(f"Building {DOCKERFILE_RENDER_NAME} ({DOCKER_RENDER_IMAGE_TAG})...")
    _run_required_command(
        command=[
            docker_executable,
            "build",
            "-f",
            DOCKERFILE_RENDER_NAME,
            "-t",
            DOCKER_RENDER_IMAGE_TAG,
            ".",
        ],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_BUILD_SECONDS,
    )
    on_step(
        "Smoke-testing Render container (/health, SPA /, /api auth 401)...",
    )
    _run_required_command(
        command=[
            docker_executable,
            "run",
            "--rm",
            "-e",
            f"PORT={DOCKER_RENDER_SMOKE_PORT}",
            "--entrypoint",
            "python",
            DOCKER_RENDER_IMAGE_TAG,
            "-c",
            _build_render_container_smoke_script(),
        ],
        cwd=tools.repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    return "Dockerfile and Dockerfile.render builds and container checks passed"


def _build_local_container_smoke_script() -> str:
    """Return isolated smoke check script verifying Dockerfile runtime contents."""
    return (
        "import compileall\n"
        "from pathlib import Path\n"
        "from app.actions import InMemoryPendingActionStore\n"
        "from app.api import create_api_app, resolve_api_address\n"
        "from app.auth import AdminAuthService\n"
        "from app.chat import ProjectChatService\n"
        "from app.main import create_dispatcher\n"
        "assert not Path('/app/.env').exists(), '.env leaked into Docker image'\n"
        "assert not Path('/app/.git').exists(), '.git leaked into Docker image'\n"
        "assert Path('/app/prompts/finance_analyze_prompt.txt').is_file()\n"
        "assert Path('/app/prompts/finance_chat_prompt.txt').is_file()\n"
        "assert compileall.compile_dir('/app/app', quiet=1)\n"
        "dispatcher = create_dispatcher(expense_service=object())\n"
        "assert dispatcher is not None\n"
    )


def _build_render_container_smoke_script() -> str:
    """Return isolated HTTP + SPA smoke script for Dockerfile.render runtime."""
    return (
        "import asyncio\n"
        "from http import HTTPStatus\n"
        "from pathlib import Path\n"
        "import aiohttp\n"
        "from langgraph.checkpoint.memory import InMemorySaver\n"
        "from app.actions import InMemoryPendingActionStore\n"
        "from app.api import resolve_api_address, start_api_server\n"
        "from app.auth import AdminAuthService\n"
        "from app.chat import ProjectChatService\n"
        "from app.expenses import FinancialSummary\n"
        "\n"
        "class _SmokeExpenseService:\n"
        "    def get_summary(self):\n"
        "        return FinancialSummary(\n"
        "            total_income=0.0,\n"
        "            total_expense=0.0,\n"
        "            balance=0.0,\n"
        "        )\n"
        "    def list_transactions(self, *, transaction_type=None):\n"
        "        return []\n"
        "\n"
        "assert not Path('/app/.env').exists(), '.env leaked into Render image'\n"
        "assert not Path('/app/.git').exists(), '.git leaked into Render image'\n"
        "dist_index = Path('/app/frontend/dist/index.html')\n"
        "dist_assets = Path('/app/frontend/dist/assets')\n"
        "assert dist_index.is_file(), 'Missing frontend/dist/index.html'\n"
        "assert dist_assets.is_dir() and any(dist_assets.iterdir()), "
        "'Missing frontend/dist/assets'\n"
        "host, port = resolve_api_address()\n"
        f"assert (host, port) == ('0.0.0.0', {DOCKER_RENDER_SMOKE_PORT})\n"
        "\n"
        "async def _verify_http():\n"
        "    expense_service = _SmokeExpenseService()\n"
        "    pending_store = InMemoryPendingActionStore()\n"
        "    chat_service = ProjectChatService(\n"
        "        expense_service=expense_service,\n"
        "        pending_action_store=pending_store,\n"
        "        checkpointer=InMemorySaver(),\n"
        "    )\n"
        "    runner = await start_api_server(\n"
        "        expense_service=expense_service,\n"
        "        auth_service=AdminAuthService(admin_password='smoke-stub-pw'),\n"
        "        chat_service=chat_service,\n"
        "        pending_action_store=pending_store,\n"
        "        host='127.0.0.1',\n"
        "        port=port,\n"
        "    )\n"
        "    try:\n"
        "        base = f'http://127.0.0.1:{port}'\n"
        "        timeout = aiohttp.ClientTimeout(total=5)\n"
        "        async with aiohttp.ClientSession(timeout=timeout) as session:\n"
        "            async with session.get(f'{base}/health') as resp:\n"
        "                assert resp.status == HTTPStatus.OK\n"
        "                assert await resp.json() == {'status': 'ok'}\n"
        "            async with session.get(f'{base}/') as resp:\n"
        "                assert resp.status == HTTPStatus.OK\n"
        "                assert 'id=\"root\"' in await resp.text()\n"
        "            async with session.get(f'{base}/api/transactions') as resp:\n"
        "                assert resp.status == HTTPStatus.UNAUTHORIZED\n"
        "    finally:\n"
        "        await runner.cleanup()\n"
        "\n"
        "asyncio.run(_verify_http())\n"
    )


def check_secrets_stage(
    *,
    tools: ToolRegistry,
    on_step: ProgressCallback = _noop_progress,
) -> str:
    """Verify no secrets leaked via detect-secrets baseline and literal .env scan."""
    detect_secrets_executable = _require_executable(
        executable=tools.detect_secrets_executable,
        label="detect-secrets",
    )
    on_step(f"Validating {SECRETS_BASELINE_FILENAME}...")
    baseline_path = tools.repo_root / SECRETS_BASELINE_FILENAME
    audited_counts_by_key = _load_audited_baseline(baseline_path=baseline_path)

    scannable_relpaths = _collect_scannable_files(
        repo_root=tools.repo_root,
        git_executable=tools.git_executable,
    )
    on_step(
        f"Running detect-secrets on {len(scannable_relpaths)} repository file(s)...",
    )
    _run_detect_secrets_against_baseline(
        detect_secrets_executable=detect_secrets_executable,
        repo_root=tools.repo_root,
        scannable_relpaths=scannable_relpaths,
        audited_counts_by_key=audited_counts_by_key,
    )
    on_step("Checking that .env secret values did not leak into repository files...")
    _check_env_literals_not_in_files(
        repo_root=tools.repo_root,
        scannable_relpaths=scannable_relpaths,
    )
    return "detect-secrets and .env leak checks passed"


def _load_audited_baseline(
    *,
    baseline_path: Path,
) -> Counter[tuple[str, str, str]]:
    """Load audited false-positive findings from .secrets.baseline."""
    if not baseline_path.is_file():
        raise StageCheckException(
            BASELINE_INVALID_MESSAGE.format(
                filename=SECRETS_BASELINE_FILENAME,
                reason="file does not exist",
            ),
        )
    try:
        payload = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise StageCheckException(
            BASELINE_INVALID_MESSAGE.format(
                filename=SECRETS_BASELINE_FILENAME,
                reason=str(error),
            ),
        ) from None

    results_by_file = payload.get("results")
    if not isinstance(results_by_file, dict):
        raise StageCheckException(
            BASELINE_INVALID_MESSAGE.format(
                filename=SECRETS_BASELINE_FILENAME,
                reason="missing 'results' mapping",
            ),
        )

    audited_counts: Counter[tuple[str, str, str]] = Counter()
    for relpath, raw_entries in results_by_file.items():
        if not isinstance(raw_entries, list):
            raise StageCheckException(
                BASELINE_INVALID_MESSAGE.format(
                    filename=SECRETS_BASELINE_FILENAME,
                    reason=f"invalid entries list for {relpath}",
                ),
            )
        for raw_entry in raw_entries:
            entry = _parse_baseline_entry(
                fallback_filename=str(relpath),
                raw_entry=raw_entry,
            )
            if entry.is_secret is not False:
                line_number = raw_entry.get("line_number", "?")
                raise StageCheckException(
                    BASELINE_UNAUDITED_ENTRY_MESSAGE.format(
                        filename=SECRETS_BASELINE_FILENAME,
                        path=entry.filename,
                        line_number=line_number,
                    ),
                )
            key = (entry.filename, entry.secret_type, entry.hashed_secret)
            audited_counts[key] += 1

    return audited_counts


def _parse_baseline_entry(
    *,
    fallback_filename: str,
    raw_entry: object,
) -> SecretBaselineEntry:
    """Validate and parse one entry from the detect-secrets baseline file."""
    if not isinstance(raw_entry, dict):
        raise StageCheckException(
            BASELINE_INVALID_MESSAGE.format(
                filename=SECRETS_BASELINE_FILENAME,
                reason="baseline finding must be an object",
            ),
        )
    filename = str(raw_entry.get("filename") or fallback_filename)
    secret_type = str(raw_entry.get("type") or "")
    hashed_secret = str(raw_entry.get("hashed_secret") or "")
    is_secret = raw_entry.get("is_secret") is True or (
        raw_entry.get("is_secret") is not False
    )
    if not secret_type or not hashed_secret:
        raise StageCheckException(
            BASELINE_INVALID_MESSAGE.format(
                filename=SECRETS_BASELINE_FILENAME,
                reason=f"incomplete finding metadata in {filename}",
            ),
        )
    return SecretBaselineEntry(
        filename=filename,
        secret_type=secret_type,
        hashed_secret=hashed_secret,
        is_secret=is_secret,
    )


def _run_detect_secrets_against_baseline(
    *,
    detect_secrets_executable: str,
    repo_root: Path,
    scannable_relpaths: tuple[str, ...],
    audited_counts_by_key: Counter[tuple[str, str, str]],
) -> None:
    """Scan repository files and reject any finding missing from baseline."""
    if not scannable_relpaths:
        return

    scan_outcome = _run_required_command(
        command=[detect_secrets_executable, "scan", *scannable_relpaths],
        cwd=repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    try:
        scan_payload = json.loads(scan_outcome.stdout)
    except json.JSONDecodeError:
        raise StageCheckException(SCANNER_INVALID_OUTPUT_MESSAGE) from None

    results_by_file = scan_payload.get("results")
    if not isinstance(results_by_file, dict):
        raise StageCheckException(SCANNER_INVALID_OUTPUT_MESSAGE)

    remaining_audited = Counter(audited_counts_by_key)
    unaudited_findings: list[str] = []

    for relpath, entries in sorted(results_by_file.items()):
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            finding_filename = str(entry.get("filename") or relpath)
            finding_type = str(entry.get("type") or "Unknown")
            finding_hash = str(entry.get("hashed_secret") or "")
            line_number = entry.get("line_number", "?")
            lookup_key = (finding_filename, finding_type, finding_hash)
            if remaining_audited.get(lookup_key, 0) > 0:
                remaining_audited[lookup_key] -= 1
                continue
            unaudited_findings.append(
                f"{finding_filename}:{line_number} ({finding_type})",
            )

    if unaudited_findings:
        raise StageCheckException(
            UNAUDITED_SECRET_FOUND_MESSAGE.format(
                findings=", ".join(unaudited_findings),
            ),
        )


def _check_env_literals_not_in_files(
    *,
    repo_root: Path,
    scannable_relpaths: tuple[str, ...],
) -> None:
    """Fail without printing secret values if .env secrets appear in code."""
    env_path = repo_root / ENV_FILENAME
    if not env_path.is_file():
        return

    env_values_by_key = _parse_env_file(env_path=env_path)
    example_values_by_key = _load_example_values(repo_root=repo_root)
    sensitive_candidates = _extract_sensitive_candidates(
        env_values_by_key=env_values_by_key,
        placeholder_values=set(example_values_by_key.values()),
    )
    if not sensitive_candidates:
        return

    leak_findings: list[str] = []
    for relpath in scannable_relpaths:
        file_path = repo_root / relpath
        text_content = _read_text_safely(file_path=file_path)
        if text_content is None:
            continue
        for line_number, line in enumerate(text_content.splitlines(), start=1):
            for env_key, secret_fragment in sensitive_candidates:
                if secret_fragment in line:
                    leak_findings.append(f"{relpath}:{line_number} ({env_key})")

    if leak_findings:
        raise StageCheckException(
            ENV_LITERAL_LEAK_MESSAGE.format(
                findings=", ".join(leak_findings),
            ),
        )


def _extract_sensitive_candidates(
    *,
    env_values_by_key: dict[str, str],
    placeholder_values: set[str],
) -> tuple[tuple[str, str], ...]:
    """Extract non-placeholder .env secret values and DB password substrings."""
    candidates: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for env_key, raw_value in env_values_by_key.items():
        if not _is_sensitive_env_key(env_key=env_key):
            continue
        cleaned = raw_value.strip()
        is_placeholder = _is_unfilled_env_value(
            value=cleaned,
            example_values=placeholder_values,
        )
        if not cleaned or is_placeholder:
            continue
        if len(cleaned) >= MIN_LITERAL_SECRET_LENGTH:
            pair = (env_key, cleaned)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                candidates.append(pair)

        if "://" in cleaned:
            parsed_url = urlsplit(cleaned)
            db_password = parsed_url.password or ""
            is_placeholder_pw = _is_unfilled_env_value(
                value=db_password,
                example_values=placeholder_values,
            )
            if (
                len(db_password) >= MIN_DATABASE_PASSWORD_LENGTH
                and not is_placeholder_pw
            ):
                pw_pair = (f"{env_key}[password]", db_password)
                if pw_pair not in seen_pairs:
                    seen_pairs.add(pw_pair)
                    candidates.append(pw_pair)

    return tuple(candidates)


def _is_sensitive_env_key(*, env_key: str) -> bool:
    """Return True when an env var name represents credentials or tokens."""
    upper_key = env_key.upper()
    return any(marker in upper_key for marker in SECRET_KEY_SUBSTRINGS)


def _collect_scannable_files(
    *,
    repo_root: Path,
    git_executable: str | None,
) -> tuple[str, ...]:
    """List tracked and untracked non-ignored text files excluding .env."""
    is_git_repo = (repo_root / ".git").exists() and git_executable is not None
    raw_relpaths: list[str]
    if is_git_repo and git_executable is not None:
        outcome = _run_required_command(
            command=[
                git_executable,
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=repo_root,
            timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
        )
        raw_relpaths = [item for item in outcome.stdout.split("\0") if item]
    else:
        raw_relpaths = _walk_repo_relpaths(repo_root=repo_root)

    filtered: list[str] = []
    for relpath in sorted(set(raw_relpaths)):
        path_obj = Path(relpath)
        if _should_skip_scan_relpath(relpath=path_obj):
            continue
        full_path = repo_root / path_obj
        if full_path.is_file():
            filtered.append(path_obj.as_posix())
    return tuple(filtered)


def _walk_repo_relpaths(*, repo_root: Path) -> list[str]:
    """Walk non-excluded repository paths when Git metadata is unavailable."""
    collected: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in EXCLUDED_SCAN_DIRS
        )
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            relpath = (current_dir / filename).relative_to(repo_root)
            collected.append(relpath.as_posix())
    return collected


def _should_skip_scan_relpath(*, relpath: Path) -> bool:
    """Exclude build/vendor dirs, binaries, baseline, and live .env files."""
    if any(part in EXCLUDED_SCAN_DIRS for part in relpath.parts):
        return True
    name = relpath.name
    is_env_secret_file = name == ENV_FILENAME or (
        name.startswith(f"{ENV_FILENAME}.") and name != ENV_EXAMPLE_FILENAME
    )
    if is_env_secret_file or name == SECRETS_BASELINE_FILENAME:
        return True
    return relpath.suffix.lower() in BINARY_FILE_EXTENSIONS


def check_config_stage(
    *,
    tools: ToolRegistry,
    on_step: ProgressCallback = _noop_progress,
) -> str:
    """Validate ignore hygiene, env template/keys contract, and prompt markers."""
    on_step("Checking .gitignore and .dockerignore exclusions...")
    _verify_ignore_files(repo_root=tools.repo_root)
    on_step("Checking Git tracking and ignore status for .env...")
    _verify_git_env_hygiene(
        repo_root=tools.repo_root,
        git_executable=tools.git_executable,
    )
    on_step("Validating .env.example placeholders and required env keys...")
    _verify_env_contract(repo_root=tools.repo_root)
    on_step("Checking Docker/requirements files and prompt template markers...")
    _verify_runtime_files_and_prompts(repo_root=tools.repo_root)
    return "Ignore rules, env contract, and prompt templates valid"


def _verify_ignore_files(*, repo_root: Path) -> None:
    """Verify .gitignore and .dockerignore exclude live environment files."""
    gitignore_path = repo_root / GITIGNORE_FILENAME
    _assert_ignore_contains(
        ignore_path=gitignore_path,
        filename=GITIGNORE_FILENAME,
        required_rules=(ENV_FILENAME,),
    )
    dockerignore_path = repo_root / DOCKERIGNORE_FILENAME
    _assert_ignore_contains(
        ignore_path=dockerignore_path,
        filename=DOCKERIGNORE_FILENAME,
        required_rules=(ENV_FILENAME, ".env.*"),
    )


def _assert_ignore_contains(
    *,
    ignore_path: Path,
    filename: str,
    required_rules: tuple[str, ...],
) -> None:
    """Ensure all required ignore patterns appear as active lines."""
    if not ignore_path.is_file():
        raise StageCheckException(MISSING_PATH_MESSAGE.format(path=ignore_path))
    lines = {
        line.strip()
        for line in ignore_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for rule in required_rules:
        if rule not in lines:
            raise StageCheckException(
                IGNORE_RULE_MISSING_MESSAGE.format(filename=filename, rule=rule),
            )


def _verify_git_env_hygiene(
    *,
    repo_root: Path,
    git_executable: str | None,
) -> None:
    """Confirm .env is untracked and ignored by Git rules."""
    if not (repo_root / ".git").exists() or git_executable is None:
        return

    tracked_outcome = _run_required_command(
        command=[git_executable, "ls-files", ENV_FILENAME],
        cwd=repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    if tracked_outcome.stdout.strip():
        raise StageCheckException(
            GIT_ENV_TRACKED_MESSAGE.format(filename=ENV_FILENAME),
        )

    ignore_outcome = _run_command(
        command=[git_executable, "check-ignore", "-q", ENV_FILENAME],
        cwd=repo_root,
        timeout_seconds=COMMAND_TIMEOUT_DEFAULT_SECONDS,
    )
    if ignore_outcome.return_code != 0:
        raise StageCheckException(
            GIT_ENV_NOT_IGNORED_MESSAGE.format(filename=ENV_FILENAME),
        )


def _verify_env_contract(*, repo_root: Path) -> None:
    """Verify .env.example placeholders and presence of required env keys."""
    example_path = repo_root / ENV_EXAMPLE_FILENAME
    if not example_path.is_file():
        raise StageCheckException(MISSING_PATH_MESSAGE.format(path=example_path))

    example_values_by_key = _parse_env_file(env_path=example_path)
    missing_example_keys = [
        key for key in REQUIRED_ENV_KEYS if key not in example_values_by_key
    ]
    if missing_example_keys:
        raise StageCheckException(
            ENV_MISSING_OR_EMPTY_MESSAGE.format(
                source=ENV_EXAMPLE_FILENAME,
                keys=", ".join(missing_example_keys),
            ),
        )

    for env_key, example_value in example_values_by_key.items():
        is_valid_placeholder = bool(example_value) and _is_safe_example_placeholder(
            value=example_value
        )
        if not is_valid_placeholder:
            raise StageCheckException(
                ENV_EXAMPLE_REAL_VALUE_MESSAGE.format(
                    filename=ENV_EXAMPLE_FILENAME,
                    env_key=env_key,
                ),
            )

    env_path = repo_root / ENV_FILENAME
    example_placeholders = set(example_values_by_key.values())
    required_keys = tuple(example_values_by_key.keys())
    if env_path.is_file():
        local_env_by_key = _parse_env_file(env_path=env_path)
        invalid_keys = [
            key
            for key in required_keys
            if _is_unfilled_env_value(
                value=local_env_by_key.get(key, ""),
                example_values=example_placeholders,
            )
        ]
        if invalid_keys:
            raise StageCheckException(
                ENV_MISSING_OR_EMPTY_MESSAGE.format(
                    source=ENV_FILENAME,
                    keys=", ".join(invalid_keys),
                ),
            )
        return

    missing_os_keys = [
        key
        for key in required_keys
        if _is_unfilled_env_value(
            value=os.environ.get(key, ""),
            example_values=example_placeholders,
        )
    ]
    if missing_os_keys:
        raise StageCheckException(
            ENV_MISSING_OR_EMPTY_MESSAGE.format(
                source=f"{ENV_FILENAME} / process environment",
                keys=", ".join(missing_os_keys),
            ),
        )


def _verify_runtime_files_and_prompts(*, repo_root: Path) -> None:
    """Confirm core runtime files exist and prompts retain required markers."""
    for relpath_str in (
        REQUIREMENTS_FILENAME,
        DOCKERFILE_LOCAL_NAME,
        DOCKERFILE_RENDER_NAME,
        DOCKER_COMPOSE_FILENAME,
    ):
        file_path = repo_root / relpath_str
        if not file_path.is_file() or file_path.stat().st_size == 0:
            raise StageCheckException(MISSING_PATH_MESSAGE.format(path=file_path))

    for prompt_relpath, marker in PROMPT_MARKER_BY_RELPATH.items():
        prompt_path = repo_root / prompt_relpath
        if not prompt_path.is_file():
            raise StageCheckException(MISSING_PATH_MESSAGE.format(path=prompt_path))
        content = prompt_path.read_text(encoding="utf-8")
        if marker not in content:
            raise StageCheckException(
                PROMPT_MARKER_MISSING_MESSAGE.format(
                    relpath=prompt_relpath.as_posix(),
                    marker=marker,
                ),
            )


def _load_example_values(*, repo_root: Path) -> dict[str, str]:
    """Read key-to-placeholder mapping from .env.example when present."""
    example_path = repo_root / ENV_EXAMPLE_FILENAME
    if not example_path.is_file():
        return {}
    return _parse_env_file(env_path=example_path)


def _parse_env_file(*, env_path: Path) -> dict[str, str]:
    """Parse dotenv key-value lines into an in-memory dictionary."""
    values_by_key: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", maxsplit=1)
        cleaned_key = key.strip()
        if not cleaned_key:
            continue
        values_by_key[cleaned_key] = _strip_matching_quotes(
            raw_value=raw_value.strip(),
        )
    return values_by_key


def _strip_matching_quotes(*, raw_value: str) -> str:
    """Strip matching surrounding single or double quotes from a dotenv value."""
    has_quotes = len(raw_value) >= 2 and raw_value[0] == raw_value[-1]
    if has_quotes and raw_value[0] in {"'", '"'}:
        return raw_value[1:-1].strip()
    return raw_value


def _is_safe_example_placeholder(*, value: str) -> bool:
    """Check that a value in .env.example is clearly a non-live placeholder."""
    lowered = value.strip().lower()
    if not lowered:
        return False
    if "://" in lowered:
        return False
    return any(marker in lowered for marker in PLACEHOLDER_MARKERS)


def _is_unfilled_env_value(
    *,
    value: str,
    example_values: set[str],
) -> bool:
    """Return True when a live env value is blank or still an unfilled template."""
    stripped = value.strip()
    if not stripped:
        return True
    if stripped in example_values:
        return True
    lowered = stripped.lower()
    is_bracketed = lowered.startswith("<") and lowered.endswith(">")
    is_your_here_template = lowered.startswith("your_") and lowered.endswith("_here")
    return is_bracketed or is_your_here_template


def _read_text_safely(*, file_path: Path) -> str | None:
    """Read UTF-8 text file or return None for unreadable or binary content."""
    try:
        raw_bytes = file_path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw_bytes:
        return None
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _require_executable(*, executable: str | None, label: str) -> str:
    """Return executable path or fail fast with a clear missing-tool error."""
    if not executable:
        raise StageCheckException(
            COMMAND_MISSING_MESSAGE.format(executable=label),
        )
    return executable


def _run_required_command(
    *,
    command: Sequence[str],
    cwd: Path,
    timeout_seconds: int,
) -> CommandOutcome:
    """Run subprocess command and raise StageCheckException on non-zero exit."""
    outcome = _run_command(
        command=command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
    )
    if outcome.return_code != 0:
        trimmed_output = _trim_command_output(
            stdout=outcome.stdout,
            stderr=outcome.stderr,
        )
        raise StageCheckException(
            COMMAND_FAILED_MESSAGE.format(
                return_code=outcome.return_code,
                command=" ".join(outcome.command),
                output=trimmed_output or "(no output)",
            ),
        )
    return outcome


def _run_command(
    *,
    command: Sequence[str],
    cwd: Path,
    timeout_seconds: int,
) -> CommandOutcome:
    """Execute one subprocess command and capture stdout, stderr, and status."""
    command_tuple = tuple(command)
    try:
        completed = subprocess.run(
            command_tuple,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        raise StageCheckException(
            COMMAND_MISSING_MESSAGE.format(executable=command_tuple[0]),
        ) from None
    except subprocess.TimeoutExpired:
        raise StageCheckException(
            f"Command timed out after {timeout_seconds}s: {' '.join(command_tuple)}",
        ) from None
    return CommandOutcome(
        command=command_tuple,
        return_code=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _trim_command_output(*, stdout: str, stderr: str) -> str:
    """Keep trailing diagnostic output lines capped at MAX_ERROR_OUTPUT_LINES."""
    lines: list[str] = []
    for chunk in (stderr, stdout):
        stripped = chunk.strip()
        if stripped:
            lines.extend(stripped.splitlines())
    if len(lines) <= MAX_ERROR_OUTPUT_LINES:
        return "\n".join(lines)
    return "\n".join(lines[-MAX_ERROR_OUTPUT_LINES:])


if __name__ == "__main__":
    raise SystemExit(main())
