from __future__ import annotations

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DOMAIN = "classicwinnebagos.com"
CDX_URL = "https://web.archive.org/cdx/search/cdx"
DEFAULT_DB = "progress.db"
DEFAULT_OUTPUT = "batch_output"


class SkipCapture(Exception):
    """A capture to record as skipped, without a retry or the batch delay."""


@dataclass(frozen=True)
class Capture:
    urlkey: str
    timestamp: str
    original: str
    mime: str
    status: str
    digest: str
    length: int
    wayback_url: str


def db_connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
      CREATE TABLE IF NOT EXISTS captures (
        id INTEGER PRIMARY KEY,
        urlkey TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        original TEXT NOT NULL,
        mime TEXT NOT NULL,
        status TEXT NOT NULL,
        digest TEXT NOT NULL,
        length INTEGER NOT NULL,
        wayback_url TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        local_path TEXT,
        sha256 TEXT,
        error TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        discovered_at TEXT NOT NULL,
        downloaded_at TEXT,
        UNIQUE(urlkey, timestamp)
      );
    """)
    columns = {row[1] for row in con.execute("PRAGMA table_info(captures)")}
    if "retry_count" not in columns:
        con.execute("ALTER TABLE captures ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
        con.commit()
    return con


def checkpoint_db(con: sqlite3.Connection) -> None:
    # Fold the WAL into the database file before that file is recorded.
    con.commit()
    checkpoint = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if checkpoint is None or checkpoint[0]:
        raise sqlite3.OperationalError("progress database checkpoint did not finish")


def is_allowed_host(url: str) -> bool:
    hostname = urllib.parse.urlparse(url).hostname
    return hostname is not None and hostname.endswith(DOMAIN)


def cdx_rows(from_year: int, to_year: int):
    seen = set()
    for host_pattern in (f"{DOMAIN}/*", f"*.{DOMAIN}/*"):
        yield from _cdx_rows_for_pattern(host_pattern, from_year, to_year, seen)


def _cdx_rows_for_pattern(host_pattern: str, from_year: int, to_year: int, seen: set[tuple[str, str]]):
    params = {
        "url": host_pattern,
        "output": "json",
        "filter": ["statuscode:200", "!mimetype:warc/revisit"],
        "from": str(from_year),
        "to": str(to_year),
        "fl": "urlkey,timestamp,original,mimetype,statuscode,digest,length",
        "collapse": "digest",
    }
    # urllib.urlencode handles repeated filter parameters when supplied as a list.
    query = urllib.parse.urlencode(params, doseq=True)
    request = urllib.request.Request(CDX_URL + "?" + query, headers={"User-Agent": "WinnebagoArchive/0.1 research archive"})
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.load(response)
    if not payload or not isinstance(payload[0], list):
        return
    header = payload[0]
    for row in payload[1:]:
        record = dict(zip(header, row))
        original = record["original"]
        if not is_allowed_host(original):
            continue
        timestamp = record["timestamp"]
        identity = (record["urlkey"], timestamp)
        if identity in seen:
            continue
        seen.add(identity)
        yield Capture(
            record["urlkey"], timestamp, original, record.get("mimetype", ""),
            record.get("statuscode", ""), record.get("digest", ""),
            int(record.get("length") or 0),
            f"https://web.archive.org/web/{timestamp}id_/{original}",
        )


def discover(con: sqlite3.Connection, from_year: int, to_year: int, include_media: bool = False) -> int:
    # include_media is accepted so older commands still run. A normal batch
    # already keeps images and other real files.
    del include_media
    count = 0
    now = datetime.now(timezone.utc).isoformat()
    for capture in cdx_rows(from_year, to_year):
        reason = capture_skip_reason(capture.mime, capture.length)
        con.execute("""
          INSERT OR IGNORE INTO captures
          (urlkey,timestamp,original,mime,status,digest,length,wayback_url,state,error,discovered_at)
          VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (capture.urlkey, capture.timestamp, capture.original, capture.mime,
              capture.status, capture.digest, capture.length, capture.wayback_url,
              "pending" if reason is None else "skipped", reason, now))
        count += 1
        if count % 100 == 0:
            con.commit()
    con.commit()
    # INSERT OR IGNORE leaves rows that an older run marked skipped.
    promote_real_files(con)
    return count


def safe_name(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    value = parsed.netloc + parsed.path
    if parsed.query:
        value += "__query__" + parsed.query
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return (value or "index")[:220]


def capture_skip_reason(mime: str, length: int | None = None) -> str | None:
    value = (mime or "").lower().split(";", 1)[0].strip()
    if value == "warc/revisit":
        return "skipped warc revisit"
    if length is not None and int(length) <= 0:
        return "skipped empty body"
    return None


def is_allowed_mime(mime: str, include_media: bool = False) -> bool:
    # include_media no longer gates images. Real files are downloaded either way.
    del include_media
    return capture_skip_reason(mime) is None


def download_capture(row: sqlite3.Row, output_dir: Path, include_media: bool = False) -> tuple[str, str]:
    del include_media
    reason = capture_skip_reason(row["mime"], row["length"])
    if reason:
        raise SkipCapture(reason)
    request = urllib.request.Request(row["wayback_url"], headers={"User-Agent": "WinnebagoArchive/0.1 research archive"})
    with urllib.request.urlopen(request, timeout=90) as response:
        data = response.read()
    if not data:
        raise SkipCapture("skipped empty body")
    suffix = mimetypes.guess_extension(row["mime"].split(";")[0].strip()) or ".bin"
    path = output_dir / (row["timestamp"] + "_" + safe_name(row["original"]) + suffix)
    path.write_bytes(data)
    return str(path), hashlib.sha256(data).hexdigest()


def make_zip(output_dir: Path, batch_id: str) -> Path:
    archive = output_dir.parent / f"classicwinnebagos_{batch_id}.zip"
    files = [path for path in sorted(output_dir.rglob("*")) if path.is_file()]
    written = 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            try:
                zf.write(path, path.relative_to(output_dir))
            except OSError as exc:
                # Windows can refuse to open a saved capture (error 225).
                # Keep the rest of the batch in the zip.
                print(f"left out of zip: {path.name}: {exc}")
                continue
            written += 1
    if files and written == 0:
        raise OSError(f"could not read any files for {archive.name}")
    return archive


def promote_real_files(con: sqlite3.Connection) -> int:
    """Make skipped images and other real files eligible again.

    WARC revisits and empty bodies stay skipped. Older databases marked every
    non-text row skipped, and INSERT OR IGNORE will not reopen those rows.
    """
    skipped = con.execute("SELECT id, mime, length FROM captures WHERE state='skipped'").fetchall()
    ids = [
        (row["id"],)
        for row in skipped
        if capture_skip_reason(row["mime"], row["length"]) is None
    ]
    con.executemany(
        "UPDATE captures SET state='pending', error=NULL WHERE id=? AND state='skipped'",
        ids,
    )
    con.commit()
    return len(ids)


def _mark_skipped(con: sqlite3.Connection, row_id: int, reason: str) -> None:
    con.execute(
        "UPDATE captures SET state='skipped', error=? WHERE id=?",
        (reason, row_id),
    )
    con.commit()


def run_batch(con: sqlite3.Connection, output_root: Path, batch_size: int, delay: float, include_media: bool = False) -> Path | None:
    promote_real_files(con)
    batch_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = output_root / batch_id
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = con.execute("""
      SELECT * FROM captures
      WHERE state='pending' OR (state='error' AND retry_count < 5)
      ORDER BY id LIMIT ?
    """, (batch_size,)).fetchall()
    if not rows:
        return None
    for row in rows:
        reason = capture_skip_reason(row["mime"], row["length"])
        if reason:
            _mark_skipped(con, row["id"], reason)
            continue
        try:
            path, digest = download_capture(row, output_dir, include_media)
            con.execute("UPDATE captures SET state='done',local_path=?,sha256=?,downloaded_at=? WHERE id=?",
                        (path, digest, datetime.now(timezone.utc).isoformat(), row["id"]))
            con.commit()
        except SkipCapture as exc:
            _mark_skipped(con, row["id"], str(exc))
            continue
        except Exception as exc:  # keep the batch moving; the error is resumable and visible
            con.execute("UPDATE captures SET state='error',error=?,retry_count=retry_count+1 WHERE id=?",
                        (str(exc)[:1000], row["id"]))
            con.commit()
        time.sleep(max(0.0, delay))
    return make_zip(output_dir, batch_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT)
    parser.add_argument("--discover", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--from-year", type=int, default=2000)
    parser.add_argument("--to-year", type=int, default=2025)
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--delay", type=float, default=1.5)
    parser.add_argument(
        "--include-media",
        action="store_true",
        help="Accepted for compatibility. A normal batch already downloads images and other real files.",
    )
    args = parser.parse_args()
    con = db_connect(args.db)
    try:
        if args.discover:
            found = discover(con, args.from_year, args.to_year, args.include_media)
            print(f"discovered {found} capture rows")
        if args.run:
            archive = run_batch(con, Path(args.output_dir), args.batch_size, args.delay, args.include_media)
            print(f"created {archive}" if archive else "no pending captures")
        if not args.discover and not args.run:
            parser.error("choose --discover and/or --run")
    finally:
        try:
            checkpoint_db(con)
        finally:
            con.close()


if __name__ == "__main__":
    main()

