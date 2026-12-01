"""Test del watcher daemon con directory temporanea."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from factum_fic.config import Settings
from factum_fic.watcher.daemon import WatcherDaemon


@pytest.fixture
def watch_dir(tmp_path: Path) -> Path:
    """Directory temporanea per il watcher."""
    d = tmp_path / "watch"
    d.mkdir()
    return d


@pytest.fixture
def mock_settings_for_watcher(watch_dir: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        FACTUM_API_URL="https://mock.factum.test",
        FACTUM_API_KEY="mock-key",
        FIC_BASE_URL="https://mock.fic.test",
        FIC_TOKEN="mock-fic-token",
        FIC_COMPANY_ID="99999",
        WATCH_DIR=str(watch_dir),
    )


def _wait_for_file(watch_dir: Path, filename: str, timeout: float = 5.0) -> Path | None:
    """Aspetta che un file compaia nella directory, poll ogni 0.1s."""
    import time
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        candidate = watch_dir / filename
        if candidate.exists():
            return candidate
        time.sleep(0.1)
    return None


def test_watcher_rileva_file(
    watch_dir: Path,
    mock_settings_for_watcher: Settings,
) -> None:
    """Il watcher rileva un nuovo file nella cartella monitorata."""
    detected_paths: list[Path] = []
    lock = threading.Lock()

    def sync_callback(path: Path) -> None:
        with lock:
            detected_paths.append(path)

    daemon = WatcherDaemon(mock_settings_for_watcher, sync_callback)
    daemon.start()

    dst = Path(mock_settings_for_watcher.watch_dir) / "test_invoice.txt"
    dst.write_text("contenuto test fattura digitalocean inc. 59.00 USD")

    import time
    start = time.monotonic()
    while time.monotonic() - start < 5.0:
        with lock:
            if len(detected_paths) >= 1:
                break
        time.sleep(0.1)

    daemon.stop()

    assert len(detected_paths) >= 1, \
        f"Nessun file rilevato dopo 5s. watch_dir={watch_dir}, creato={dst.exists()}"
    assert detected_paths[0].name == "test_invoice.txt"


def test_watcher_ignora_non_pdf(
    mock_settings_for_watcher: Settings,
) -> None:
    """Il watcher ignora file con estensione non supportata."""
    detected_paths: list[Path] = []
    lock = threading.Lock()

    def sync_callback(path: Path) -> None:
        with lock:
            detected_paths.append(path)

    daemon = WatcherDaemon(mock_settings_for_watcher, sync_callback)
    daemon.start()

    src = Path(mock_settings_for_watcher.watch_dir) / "temp.crdownload"
    src.write_text("temp")

    import time
    time.sleep(0.5)
    daemon.stop()

    assert len(detected_paths) == 0


def test_watcher_start_stop(
    mock_settings_for_watcher: Settings,
) -> None:
    """Il watcher si avvia e si arresta senza errori."""
    daemon = WatcherDaemon(mock_settings_for_watcher, lambda p: None)
    daemon.start()
    assert daemon.watch_dir == Path(mock_settings_for_watcher.watch_dir).resolve()
    daemon.stop()
    daemon.start()
    daemon.stop()
    assert True
