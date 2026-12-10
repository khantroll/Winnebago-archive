# Winnebago archive

Resumable Wayback Machine archiver for `classicwinnebagos.com`.

The archiver discovers captures through the Wayback CDX API, stores its
progress in SQLite, downloads captures in small batches, creates a timestamped
ZIP, and optionally uploads that ZIP to Google Drive through `rclone`.

See [SETUP.md](SETUP.md) for local use and GitHub Actions configuration.

## Quick start

```text
python -m venv .venv
.venv\Scripts\activate       # Windows
source .venv/bin/activate     # macOS/Linux
python -m pip install -r requirements.txt
python -m winnebago_archive --discover --batch-size 25
python -m winnebago_archive --run --batch-size 25
```

The default output directory is `batch_output/`. It is intentionally ignored
by Git; completed ZIP files belong in Drive rather than in the repository.

