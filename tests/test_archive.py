import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from winnebago_archive.cli import db_connect, is_allowed_mime, safe_name


def _db_path():
    path = Path(".test-tmp")
    path.mkdir(exist_ok=True)
    return path / "progress.db"


def _remove_db(path):
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()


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


def test_media_is_opt_in():
    assert is_allowed_mime("text/html", False)
    assert not is_allowed_mime("image/jpeg", False)
    assert is_allowed_mime("image/jpeg", True)


def test_safe_name_removes_path_separators():
    name = safe_name("https://classicwinnebagos.com/forum/a thread.php?id=2")
    assert "/" not in name
    assert "\\" not in name

