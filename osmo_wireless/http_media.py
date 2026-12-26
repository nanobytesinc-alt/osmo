"""HTTP media client for the camera's lighttpd server on 192.168.2.1."""

from __future__ import annotations

import http.client
import logging
import os
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote

log = logging.getLogger("osmo.http")

ProgressCb = Callable[[int], None]


class CameraHttp:
    def __init__(self, host: str = "192.168.2.1", timeout: float = 15.0):
        self.host = host
        self.timeout = timeout
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        if self._conn is None:
            self._conn = http.client.HTTPConnection(self.host, 80, timeout=self.timeout)
        return self._conn

    def _reset(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        self._reset()

    @staticmethod
    def media_url(storage: int, path: str) -> str:
        return f"/v2?storage={storage}&path={quote(path, safe='/')}"

    def head_size(self, storage: int, path: str) -> int | None:
        url = self.media_url(storage, path)
        try:
            conn = self._connect()
            conn.request("HEAD", url)
            resp = conn.getresponse()
            resp.read()
            log.debug("HTTP HEAD %s -> %d (Content-Length=%s)", url, resp.status, resp.getheader("Content-Length"))
            if resp.status == 200:
                cl = resp.getheader("Content-Length")
                return int(cl) if cl is not None else None
            return None
        except (OSError, http.client.HTTPException) as e:
            log.debug("HTTP HEAD %s error: %s", url, e)
            self._reset()
            return None

    def probe_storage(self, path: str, candidates: tuple[int, ...] = (1, 0)) -> tuple[int, int] | None:
        for storage in candidates:
            size = self.head_size(storage, path)
            if size is not None:
                return storage, size
        return None

    def download_file(
        self,
        storage: int,
        path: str,
        dest: Path,
        expected_size: int | None = None,
        chunk_size: int = 1024 * 1024,
        on_chunk: ProgressCb | None = None,
        max_retries: int = 6,
    ) -> int:
        """Stream a file from the camera to dest via .part temp file with Range resume."""
        url = self.media_url(storage, path)
        part = dest.with_name(dest.name + ".part")
        dest.parent.mkdir(parents=True, exist_ok=True)

        downloaded = part.stat().st_size if part.exists() else 0
        if downloaded > 0 and on_chunk:
            on_chunk(downloaded)

        for attempt in range(1, max_retries + 1):
            headers = {"Range": f"bytes={downloaded}-"} if downloaded > 0 else {}
            try:
                conn = self._connect()
                conn.request("GET", url, headers=headers)
                resp = conn.getresponse()
                log.debug("HTTP GET %s (offset=%d) -> %d", url, downloaded, resp.status)

                if resp.status == 200 and downloaded > 0:
                    downloaded = 0
                elif resp.status not in (200, 206):
                    resp.read()
                    raise RuntimeError(f"HTTP {resp.status} for {url}")

                if expected_size is None:
                    cl = resp.getheader("Content-Length")
                    if cl is not None:
                        expected_size = downloaded + int(cl)

                mode = "ab" if downloaded > 0 else "wb"
                with open(part, mode) as f:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        f.write(chunk)
                        n = len(chunk)
                        downloaded += n
                        if on_chunk:
                            on_chunk(n)

                if expected_size is not None and downloaded < expected_size:
                    raise RuntimeError(f"Truncated download: got {downloaded} of {expected_size} bytes")

                os.replace(part, dest)
                log.debug("HTTP download complete: %s (%d bytes)", dest, downloaded)
                return downloaded

            except (OSError, http.client.HTTPException, RuntimeError) as e:
                log.debug("HTTP download attempt %d/%d failed for %s: %s", attempt, max_retries, url, e)
                self._reset()
                if attempt == max_retries:
                    raise
                time.sleep(min(1.5 * attempt, 5.0))

        raise RuntimeError(f"Failed to download {url}")
