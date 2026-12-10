import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))

from winnebago_archive.cli import (
    Capture,
    SkipCapture,
    capture_skip_reason,
    cdx_rows,
    checkpoint_db,
    db_connect,
    discover,
    is_allowed_host,
    is_allowed_mime,
    main,
    make_zip,
    run_batch,
    safe_name,
)


def _db_path():
    path = Path(".test-tmp")
    path.mkdir(exist_ok=True)
    return path / "progress.db"


def _remove_db(path):
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


def _capture(original, mime, timestamp, digest="D", length=1):
    return Capture(
        urlkey=f"{timestamp}-{digest}",
        timestamp=timestamp,
        original=original,
        mime=mime,
        status="200",
        digest=digest,
        length=length,
        wayback_url=f"https://web.archive.org/web/{timestamp}id_/{original}",
    )


def _insert(con, mime, timestamp, state="pending", length=1):
    con.execute("""
      INSERT INTO captures
      (urlkey,timestamp,original,mime,status,digest,length,wayback_url,state,discovered_at)
      VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (
        f"{timestamp}-{mime}", timestamp, "http://classicwinnebagos.com/page",
        mime, "200", "D", length,
        "https://web.archive.org/web/id_/http://classicwinnebagos.com/page",
        state, "2020-01-01T00:00:00+00:00",
    ))
    con.commit()


def _capture_count(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM captures").fetchone()[0]
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def _states(con):
    return {row["mime"]: row["state"] for row in con.execute("SELECT mime, state FROM captures")}


def test_database_is_resumable():
    path = _db_path()
    _remove_db(path)
    con = db_connect(str(path))
    con.execute("SELECT 1 FROM captures")
    con.close()
    _remove_db(path)


def test_database_has_retry_state():
    path = _db_path()
    _remove_db(path)
    con = db_connect(str(path))
    assert con.execute("SELECT retry_count FROM captures").description[0][0] == "retry_count"
    con.close()
    _remove_db(path)


def test_real_files_are_eligible_without_a_media_flag():
    assert is_allowed_mime("text/html", False)
    assert is_allowed_mime("image/jpeg", False)
    assert is_allowed_mime("application/pdf", False)
    assert is_allowed_mime("application/octet-stream", False)
    assert is_allowed_mime("application/x-javascript", False)
    assert not is_allowed_mime("warc/revisit", True)
    assert capture_skip_reason("image/png", 12575) is None
    assert capture_skip_reason("application/pdf", 14234) is None
    assert capture_skip_reason("warc/revisit", 20) == "skipped warc revisit"
    assert capture_skip_reason("image/gif", 0) == "skipped empty body"
    assert capture_skip_reason("text/html", 0) == "skipped empty body"


def test_safe_name_removes_path_separators():
    name = safe_name("https://classicwinnebagos.com/forum/a thread.php?id=2")
    assert "/" not in name
    assert "\\" not in name


def test_allowed_host_compares_hostname_without_port():
    ported = "http://www.classicwinnebagos.com:80/"
    parsed = urllib.parse.urlparse(ported)
    assert parsed.hostname == "www.classicwinnebagos.com"
    assert not parsed.netloc.endswith("classicwinnebagos.com")
    assert is_allowed_host(ported)
    assert is_allowed_host("http://user:pass@www.classicwinnebagos.com:80/forum")
    assert is_allowed_host("https://forum.classicwinnebagos.com/index.html")
    assert is_allowed_host("HTTP://WWW.CLASSICWINNEBAGOS.COM:80/")
    assert not is_allowed_host("http://example.com:80/")
    assert not is_allowed_host("http://classicwinnebagos.com.evil.com/")
    assert not is_allowed_host("http:///")


def test_cdx_rows_keep_ported_classic_hosts():
    payload = [
        ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
        ["com,classicwinnebagos)/", "20060102030405", "http://www.classicwinnebagos.com:80/", "text/html", "200", "AAA", "12"],
        ["com,classicwinnebagos)/forum", "20060102030406", "http://user:pass@www.classicwinnebagos.com:80/forum", "text/html", "200", "BBB", "12"],
        ["com,classicwinnebagos,forum)/", "20060102030407", "https://forum.classicwinnebagos.com/index.html", "text/html", "200", "CCC", "12"],
        ["com,example)/", "20060102030408", "http://example.com:80/", "text/html", "200", "DDD", "12"],
        ["com,evil)/", "20060102030409", "http://classicwinnebagos.com.evil.com/a", "text/html", "200", "EEE", "12"],
    ]

    def fake_urlopen(*args, **kwargs):
        return io.BytesIO(json.dumps(payload).encode())

    with patch("winnebago_archive.cli.urllib.request.urlopen", fake_urlopen):
        found = list(cdx_rows(2000, 2025))
    originals = {item.original for item in found}
    assert "http://www.classicwinnebagos.com:80/" in originals
    assert "http://user:pass@www.classicwinnebagos.com:80/forum" in originals
    assert "https://forum.classicwinnebagos.com/index.html" in originals
    assert "http://example.com:80/" not in originals
    assert "http://classicwinnebagos.com.evil.com/a" not in originals


def test_cdx_query_negates_revisit_before_the_field_name():
    # Wayback treats "mimetype:!warc/revisit" as a literal regex and returns [].
    # Negation belongs in front of the field: "!mimetype:warc/revisit".
    requested = []

    def fake_urlopen(request, *args, **kwargs):
        requested.append(request.full_url)
        header = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]
        return io.BytesIO(json.dumps([header]).encode())

    with patch("winnebago_archive.cli.urllib.request.urlopen", fake_urlopen):
        assert list(cdx_rows(2000, 2025)) == []

    assert len(requested) == 2
    for url in requested:
        filters = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["filter"]
        assert filters == ["statuscode:200", "!mimetype:warc/revisit"]


def test_checkpoint_writes_rows_into_the_database_file():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "progress.db"
        con = db_connect(str(db_path))
        try:
            _insert(con, "text/html", "20010101120000")
            before = Path(tmp) / "before.db"
            shutil.copy(db_path, before)
            assert _capture_count(before) in (None, 0)
            checkpoint_db(con)
            after = Path(tmp) / "after.db"
            shutil.copy(db_path, after)
            assert _capture_count(after) == 1
            assert _capture_count(before) in (None, 0)
        finally:
            con.close()


def test_main_checkpoints_database_before_exit():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "progress.db")
        capture = _capture("http://classicwinnebagos.com/", "text/html", "20060102120000")
        calls = []
        real_checkpoint = checkpoint_db

        def wrapped(con):
            calls.append(con.execute("SELECT COUNT(*) FROM captures").fetchone()[0])
            real_checkpoint(con)

        argv = ["winnebago_archive", "--db", db_path, "--discover"]
        with patch("winnebago_archive.cli.cdx_rows", lambda from_year, to_year: iter([capture])), \
             patch("winnebago_archive.cli.checkpoint_db", wrapped), \
             patch.object(sys, "argv", argv):
            main()
        assert calls == [1]
        for suffix in ("-wal", "-shm"):
            sidecar = Path(db_path + suffix)
            if sidecar.exists():
                sidecar.unlink()
        assert _capture_count(db_path) == 1


def test_workflow_force_adds_progress_database():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/archive.yml").read_text()
    save = workflow.split("Save progress database", 1)[1]
    assert "set -euo pipefail" in save
    assert "git add -f progress.db" in save


def test_gitignore_ignores_sqlite_sidecars():
    root = Path(__file__).resolve().parents[1]
    names = (
        "progress.db-wal",
        "progress.db-shm",
        ".test-tmp/progress.db-wal",
        ".test-tmp/progress.db-shm",
    )
    for name in names:
        result = subprocess.run(["git", "check-ignore", "-q", "--", name], cwd=root, check=False)
        assert result.returncode == 0, name


def test_discover_keeps_pages_images_and_other_files():
    captures = [
        _capture("http://classicwinnebagos.com/a", "text/html", "1", "a"),
        _capture("http://classicwinnebagos.com/a2", "text/html; charset=utf-8", "2", "b"),
        _capture("http://classicwinnebagos.com/c", "text/css", "3", "c"),
        _capture("http://classicwinnebagos.com/d", "application/javascript", "4", "d"),
        _capture("http://classicwinnebagos.com/e", "application/json", "5", "e"),
        _capture("http://classicwinnebagos.com/f", "application/xml", "6", "f"),
        _capture("http://classicwinnebagos.com/g.jpg", "image/jpeg", "7", "g"),
        _capture("http://classicwinnebagos.com/h.pdf", "application/pdf", "8", "h"),
        _capture("http://classicwinnebagos.com/i.mp4", "video/mp4", "9", "i"),
        _capture("http://classicwinnebagos.com/j.bin", "application/octet-stream", "10", "j"),
        _capture("http://classicwinnebagos.com/k", "warc/revisit", "11", "k", length=40),
        _capture("http://classicwinnebagos.com/empty.gif", "image/gif", "12", "m", length=0),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        con = db_connect(str(Path(tmp) / "progress.db"))
        try:
            with patch("winnebago_archive.cli.cdx_rows", lambda from_year, to_year: iter(captures)):
                assert discover(con, 2000, 2025) == len(captures)
            states = _states(con)
            for mime in ("text/html", "text/html; charset=utf-8", "text/css",
                         "application/javascript", "application/json", "application/xml",
                         "image/jpeg", "application/pdf", "video/mp4", "application/octet-stream"):
                assert states[mime] == "pending", mime
            revisit = con.execute(
                "SELECT state, retry_count, error FROM captures WHERE mime='warc/revisit'"
            ).fetchone()
            assert revisit["state"] == "skipped"
            assert revisit["retry_count"] == 0
            assert revisit["error"] == "skipped warc revisit"
            empty = con.execute(
                "SELECT state, retry_count, error FROM captures WHERE mime='image/gif'"
            ).fetchone()
            assert empty["state"] == "skipped"
            assert empty["retry_count"] == 0
            assert empty["error"] == "skipped empty body"
        finally:
            con.close()


def test_discover_reopens_skipped_images_and_files():
    with tempfile.TemporaryDirectory() as tmp:
        con = db_connect(str(Path(tmp) / "progress.db"))
        try:
            _insert(con, "image/jpeg", "1", state="skipped", length=100)
            _insert(con, "application/pdf", "2", state="skipped", length=200)
            _insert(con, "application/octet-stream", "3", state="skipped", length=300)
            _insert(con, "warc/revisit", "4", state="skipped", length=40)
            _insert(con, "image/gif", "5", state="skipped", length=0)
            with patch("winnebago_archive.cli.cdx_rows", lambda from_year, to_year: iter(())):
                assert discover(con, 2000, 2025) == 0
            states = _states(con)
            assert states["image/jpeg"] == "pending"
            assert states["application/pdf"] == "pending"
            assert states["application/octet-stream"] == "pending"
            assert states["warc/revisit"] == "skipped"
            assert states["image/gif"] == "skipped"
            assert con.execute(
                "SELECT error FROM captures WHERE mime='image/jpeg'"
            ).fetchone()["error"] is None
        finally:
            con.close()


def _run_with_fakes(con, output_root, include_media, download):
    sleeps = []
    with patch("winnebago_archive.cli.time.sleep", lambda delay: sleeps.append(delay)), \
         patch("winnebago_archive.cli.download_capture", download):
        archive = run_batch(con, output_root, 10, 1.5, include_media)
    return archive, sleeps


def _fake_download(downloaded):
    def fake_download(row, output_dir, include_media):
        downloaded.append(row["mime"])
        target = output_dir / f"{row['timestamp']}.bin"
        target.write_bytes(b"ok")
        return str(target), "hash"
    return fake_download


def test_revisit_and_empty_are_skipped_without_sleep_or_retry():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        con = db_connect(str(root / "progress.db"))
        try:
            _insert(con, "image/jpeg", "20010101120000", length=80)
            _insert(con, "warc/revisit", "20010101120001", length=40)
            _insert(con, "text/html", "20010101120002", length=0)
            downloaded = []
            archive, sleeps = _run_with_fakes(con, root, False, _fake_download(downloaded))
            assert archive is not None
            assert downloaded == ["image/jpeg"]
            assert sleeps == [1.5]
            revisit = con.execute(
                "SELECT state, retry_count, error FROM captures WHERE mime='warc/revisit'"
            ).fetchone()
            assert revisit["state"] == "skipped"
            assert revisit["retry_count"] == 0
            assert revisit["error"] == "skipped warc revisit"
            empty = con.execute(
                "SELECT state, retry_count, error FROM captures WHERE mime='text/html'"
            ).fetchone()
            assert empty["state"] == "skipped"
            assert empty["retry_count"] == 0
            assert empty["error"] == "skipped empty body"
            assert con.execute("SELECT state FROM captures WHERE mime='image/jpeg'").fetchone()["state"] == "done"
            _archive, again = _run_with_fakes(con, root, False, _fake_download(downloaded))
            assert _archive is None
            assert again == []
            assert downloaded == ["image/jpeg"]
        finally:
            con.close()


def test_empty_response_body_is_skipped_without_sleep_or_retry():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        con = db_connect(str(root / "progress.db"))
        try:
            _insert(con, "application/pdf", "20010101120000", length=20)

            def empty_body(row, output_dir, include_media):
                raise SkipCapture("skipped empty body")

            archive, sleeps = _run_with_fakes(con, root, False, empty_body)
            assert archive is not None
            assert sleeps == []
            row = con.execute("SELECT state, retry_count, error FROM captures").fetchone()
            assert row["state"] == "skipped"
            assert row["retry_count"] == 0
            assert row["error"] == "skipped empty body"
        finally:
            con.close()


def test_run_downloads_files_skipped_by_an_older_database():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        con = db_connect(str(root / "progress.db"))
        try:
            _insert(con, "text/html", "1")
            _insert(con, "image/jpeg", "2", state="skipped", length=100)
            _insert(con, "application/octet-stream", "3", state="skipped", length=50)
            _insert(con, "warc/revisit", "4", state="skipped", length=40)
            downloaded = []
            archive, sleeps = _run_with_fakes(con, root, False, _fake_download(downloaded))
            assert archive is not None
            assert downloaded == ["text/html", "image/jpeg", "application/octet-stream"]
            assert sleeps == [1.5, 1.5, 1.5]
            revisit = con.execute(
                "SELECT state, retry_count, error FROM captures WHERE mime='warc/revisit'"
            ).fetchone()
            assert revisit["state"] == "skipped"
            assert revisit["retry_count"] == 0
            assert revisit["error"] is None or revisit["error"] == "skipped warc revisit"
        finally:
            con.close()


def test_make_zip_keeps_readable_pages_images_and_files():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        batch = root / "batch"
        batch.mkdir()
        (batch / "page.html").write_text("<html>hi</html>", encoding="utf-8")
        (batch / "photo.jpg").write_bytes(b"\xff\xd8\xff")
        (batch / "notes.pdf").write_bytes(b"%PDF-1.1")
        (batch / "blocked.html").write_text("blocked", encoding="utf-8")
        original = zipfile.ZipFile.write

        def selective(self, filename, *args, **kwargs):
            if Path(filename).name == "blocked.html":
                raise OSError(22, "Invalid argument", filename)
            return original(self, filename, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", selective):
            archive = make_zip(batch, "TEST")
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
        assert names == {"page.html", "photo.jpg", "notes.pdf"}
        assert archive.name == "classicwinnebagos_TEST.zip"


def test_download_failure_still_retries_after_the_delay():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        con = db_connect(str(root / "progress.db"))
        try:
            _insert(con, "text/html", "20010101120000")

            def boom(row, output_dir, include_media):
                raise TimeoutError("slow")

            archive, sleeps = _run_with_fakes(con, root, False, boom)
            assert archive is not None
            assert sleeps == [1.5]
            row = con.execute("SELECT state, retry_count, error FROM captures").fetchone()
            assert row["state"] == "error"
            assert row["retry_count"] == 1
            assert "slow" in row["error"]
        finally:
            con.close()
