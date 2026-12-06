# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
# Email: Andrew.Stillwell@enlightec.com
# License: GNU General Public License v3.0
#
# Resumable downloads for the public-data loaders.
#
# The full FDA, NIH and DailyMed downloads run to tens of gigabytes, so a
# dropped connection must not mean starting again. Every file is written
# to "<name>.part" first and only renamed into place once the whole file
# has arrived, so a file in the cache is always complete. A later run that
# finds a ".part" file asks the server for the rest (an HTTP Range request)
# and carries on from there; servers that ignore Range get a fresh copy.

from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

USER_AGENT = "MedPharm-ERP/1.7.6 (+https://github.com/stillwell/MedPharm)"
CHUNK = 1024 * 1024
RETRIES = 5


class DownloadError(Exception):
    """A download that could not be completed after retries."""


def _request(url: str, *, method: str = "GET",
             start: int = 0) -> urllib.request.Request:
    headers = {"User-Agent": USER_AGENT}
    if start:
        headers["Range"] = f"bytes={start}-"
    return urllib.request.Request(url, headers=headers, method=method)


def remote_size(url: str, *, timeout: int = 60) -> Optional[int]:
    """Size in bytes the server reports for `url`, or None if it says nothing."""
    try:
        with urllib.request.urlopen(_request(url, method="HEAD"),
                                    timeout=timeout) as resp:
            length = resp.headers.get("Content-Length")
            return int(length) if length and length.isdigit() else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def human_size(n: Optional[int]) -> str:
    if n is None:
        return "size unknown"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{n} B"


def fetch(url: str, dest: Path, *, refresh: bool = False, label: str = "download",
          retries: int = RETRIES, timeout: int = 120,
          backoff: float = 5.0) -> Path:
    """Download `url` to `dest`, resuming a broken earlier attempt.

    Returns `dest`. A complete `dest` is reused unless `refresh` is set.
    Raises DownloadError once `retries` attempts have failed; the partial
    file is kept so the next run resumes instead of starting over.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")

    if refresh:
        for f in (dest, part):
            if f.exists():
                f.unlink()
    elif dest.exists() and dest.stat().st_size > 0:
        print(f"  [{label}] already downloaded: {dest} "
              f"({human_size(dest.stat().st_size)})")
        return dest

    last_error: Optional[BaseException] = None
    for attempt in range(1, retries + 1):
        have = part.stat().st_size if part.exists() else 0
        try:
            with urllib.request.urlopen(_request(url, start=have),
                                        timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if have and status == 206:
                    mode = "ab"
                    print(f"  [{label}] resuming {url} at {human_size(have)}")
                else:
                    # 200: the server sent the whole file (Range ignored).
                    mode, have = "wb", 0
                    print(f"  [{label}] downloading {url}")
                length = resp.headers.get("Content-Length")
                expected = (have + int(length)) if length and length.isdigit() else None
                if expected:
                    print(f"  [{label}] {human_size(expected)} in all")
                got = have
                last_print = time.time()
                with open(part, mode) as out:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        got += len(chunk)
                        if time.time() - last_print > 10:
                            done = f" of {human_size(expected)}" if expected else ""
                            print(f"  [{label}] {human_size(got)}{done}")
                            last_print = time.time()
                if expected is not None and got < expected:
                    raise DownloadError(
                        f"connection closed at {human_size(got)} of "
                        f"{human_size(expected)}")
            part.replace(dest)
            print(f"  [{label}] saved {dest} ({human_size(dest.stat().st_size)})")
            return dest
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and have:
                # Our partial file is already as long as the remote file,
                # or the remote file changed size. Start over once.
                part.unlink()
                last_error = exc
                continue
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                raise DownloadError(f"{label}: HTTP {exc.code} for {url}") from exc
            last_error = exc
        except (urllib.error.URLError, OSError, http.client.HTTPException,
                DownloadError) as exc:
            # HTTPException covers a body cut short (IncompleteRead).
            last_error = exc
        if attempt < retries:
            wait = backoff * attempt
            print(f"  [{label}] attempt {attempt} failed ({last_error}); "
                  f"retrying in {wait:.0f}s")
            time.sleep(wait)
    reason = getattr(last_error, "reason", None) or last_error
    raise DownloadError(f"{label}: {reason} (partial file kept at {part}; "
                        f"run again to resume)") from last_error
