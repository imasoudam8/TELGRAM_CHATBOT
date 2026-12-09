"""Subprocess and unit regression tests for F-01 process exit codes and signal handling."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import GetMe

from src.app.config.settings import Settings
from src.app.infrastructure.telegram.polling_lock import PollingConflictError

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(PROJECT_ROOT),
        "APP_ENV": "test",
        "BOT_TOKEN": "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ_TEST_TOKEN",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": "5432",
        "POSTGRES_USER": "postgres",
        "POSTGRES_PASSWORD": "test_postgres_password",
        "POSTGRES_DB": "matching_bot",
        "REDIS_HOST": "127.0.0.1",
        "REDIS_PORT": "6379",
        "REDIS_PASSWORD": "test_redis_pass",
        "LOG_FORMAT": "console",
    }
    env.update(overrides)
    return env


def test_subprocess_config_validation_error_exits_code_1(tmp_path: Path) -> None:
    """Invalid/missing configuration must terminate the process with exit code 1."""
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.main"],
        cwd=str(tmp_path),
        env=_clean_env(BOT_TOKEN="invalid-token-format"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1
    assert "Configuration error" in proc.stderr


def test_subprocess_missing_bot_token_exits_code_1(tmp_path: Path) -> None:
    """Missing required BOT_TOKEN must terminate the process with exit code 1."""
    env = _clean_env()
    env.pop("BOT_TOKEN")
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.main"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1
    assert "Configuration error" in proc.stderr


def test_subprocess_staging_weak_secrets_exits_code_1(tmp_path: Path) -> None:
    """Staging configuration policy violations must terminate with exit code 1."""
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.main"],
        cwd=str(tmp_path),
        env=_clean_env(APP_ENV="staging", POSTGRES_PASSWORD="postgres"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1
    assert "Configuration error" in proc.stderr


def test_subprocess_unreachable_postgres_exits_code_2(tmp_path: Path) -> None:
    """Startup infrastructure failure (PostgreSQL unreachable) must exit with code 2."""
    dead_port = _unused_tcp_port()
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.main"],
        cwd=str(tmp_path),
        env=_clean_env(POSTGRES_PORT=str(dead_port)),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 2


def test_subprocess_migration_mismatch_exits_code_2(tmp_path: Path) -> None:
    """Startup readiness failure (database migrations not current) must exit with code 2."""
    script = textwrap.dedent(
        """
        from unittest.mock import AsyncMock, MagicMock, patch
        from src.app.main import main

        mock_db = MagicMock()
        mock_db.initialize = AsyncMock()
        mock_db.validate_connection = AsyncMock(return_value=True)
        mock_db.close = AsyncMock()

        with (
            patch("src.app.infrastructure.lifecycle.get_database_manager", return_value=mock_db),
            patch(
                "src.app.infrastructure.lifecycle.assert_database_migrations_current",
                new=AsyncMock(side_effect=RuntimeError("Database migration mismatch")),
            ),
        ):
            main()
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=_clean_env(REQUIRE_MIGRATIONS_CURRENT="true"),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 2


def test_subprocess_polling_conflict_exits_code_2(tmp_path: Path) -> None:
    """Duplicate polling lock acquisition failure must terminate with exit code 2."""
    script = textwrap.dedent(
        """
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, MagicMock, patch
        from src.app.main import main

        mock_ctx = MagicMock()
        mock_ctx.bot = MagicMock()
        mock_ctx.dispatcher = MagicMock()
        mock_ctx.redis_manager = MagicMock()
        mock_ctx.redis_manager.client = MagicMock()
        mock_ctx.redis_manager.client.set = AsyncMock(return_value=False)

        @asynccontextmanager
        async def _fake_lifespan(_settings):
            yield mock_ctx

        with patch("src.app.main.application_lifespan", side_effect=_fake_lifespan):
            main()
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 2


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_subprocess_graceful_signal_shutdown_exits_code_0(
    tmp_path: Path, sig: signal.Signals
) -> None:
    """Graceful SIGTERM and SIGINT during polling must terminate with exit code 0."""
    ready_file = tmp_path / "polling_ready.flag"
    script = textwrap.dedent(
        f"""
        import asyncio
        from contextlib import asynccontextmanager
        from pathlib import Path
        from unittest.mock import AsyncMock, MagicMock, patch
        from src.app.main import main

        stopped = asyncio.Event()

        async def _fake_start_polling(*_args, **_kwargs):
            Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
            await stopped.wait()

        async def _fake_stop_polling():
            stopped.set()

        mock_ctx = MagicMock()
        mock_ctx.bot = MagicMock()
        mock_ctx.dispatcher = MagicMock()
        mock_ctx.dispatcher.resolve_used_update_types.return_value = ["message"]
        mock_ctx.dispatcher.start_polling = AsyncMock(side_effect=_fake_start_polling)
        mock_ctx.dispatcher.stop_polling = AsyncMock(side_effect=_fake_stop_polling)
        mock_ctx.redis_manager = MagicMock()
        mock_ctx.redis_manager.client = MagicMock()
        mock_ctx.redis_manager.client.set = AsyncMock(return_value=True)
        mock_ctx.redis_manager.client.eval = AsyncMock(return_value=1)

        @asynccontextmanager
        async def _fake_lifespan(_settings):
            yield mock_ctx

        with patch("src.app.main.application_lifespan", side_effect=_fake_lifespan):
            main()
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=_clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready_file.exists():
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                pytest.fail(f"Process exited prematurely ({proc.returncode}): {out}\n{err}")
            time.sleep(0.05)

        assert ready_file.exists(), "Timed out waiting for mock polling startup"
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, (
            f"Unexpected exit {proc.returncode} on {sig.name}: {out}\n{err}"
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_main_does_not_swallow_system_exit(test_settings: Settings) -> None:
    """SystemExit raised inside run_app() or application_lifespan() must propagate intact."""
    from src.app.main import main

    @asynccontextmanager
    async def _lifespan_system_exit(_settings: Settings):
        raise SystemExit(2)
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_system_exit),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 2


def test_main_unauthorized_token_and_telegram_network_error_exit_codes(
    test_settings: Settings,
) -> None:
    """TelegramUnauthorizedError exits 1; TelegramNetworkError / PollingConflictError exit 2."""
    from src.app.main import main

    @asynccontextmanager
    async def _lifespan_unauth(_settings: Settings):
        raise TelegramUnauthorizedError(method=GetMe(), message="Unauthorized")
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_unauth),
        pytest.raises(SystemExit) as exc_unauth,
    ):
        main()
    assert exc_unauth.value.code == 1

    @asynccontextmanager
    async def _lifespan_tg_net(_settings: Settings):
        raise TelegramNetworkError(method=GetMe(), message="Connection reset")
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_tg_net),
        pytest.raises(SystemExit) as exc_net,
    ):
        main()
    assert exc_net.value.code == 2

    @asynccontextmanager
    async def _lifespan_conflict(_settings: Settings):
        raise PollingConflictError("duplicate instance")
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_conflict),
        pytest.raises(SystemExit) as exc_conflict,
    ):
        main()
    assert exc_conflict.value.code == 2


def test_main_preserves_keyboard_interrupt_and_cancelled_error_graceful_exit(
    test_settings: Settings,
) -> None:
    """KeyboardInterrupt and asyncio.CancelledError shutdown cleanly without non-zero exit."""
    from src.app.main import main

    @asynccontextmanager
    async def _lifespan_kb(_settings: Settings):
        raise KeyboardInterrupt()
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_kb),
    ):
        main()

    @asynccontextmanager
    async def _lifespan_cancel(_settings: Settings):
        raise asyncio.CancelledError()
        yield  # pragma: no cover

    with (
        patch("src.app.main.get_settings", return_value=test_settings),
        patch("src.app.main.configure_logging"),
        patch("src.app.main.application_lifespan", side_effect=_lifespan_cancel),
    ):
        main()
