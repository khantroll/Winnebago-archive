# Setup

## Local run

Python 3.11 or newer is recommended. Install the small dependency set:

```bash
python -m pip install -r requirements.txt
python -m winnebago_archive --discover
python -m winnebago_archive --run --batch-size 25
```

The SQLite state is `progress.db`. It records discovered captures, download
status, errors, and hashes, so an interrupted run can be repeated safely.
Transient download errors are retried on later runs up to five times.

Useful options:

```text
--from-year 2000 --to-year 2025
--batch-size 500
--delay 1.5
--output-dir batch_output
--include-media
```

The default mode archives HTML, text, CSS, and JavaScript. `--include-media`
adds images, fonts, audio, video, and PDFs; use it only after estimating Drive
space because old sites often contain many duplicate thumbnails.

## GitHub Actions and Drive

The workflow is `.github/workflows/archive.yml`. It runs every four hours and
can also be started manually. It keeps only the SQLite progress database in
the repository; ZIP archives are uploaded to Drive and then removed from the
runner.

One-time setup:

1. Install `rclone` locally and run `rclone config`, choosing Google Drive.
2. Run `rclone config file` and copy the complete contents of the generated
   config file. Do not commit it or paste it into chat.
3. Add that content to the repository secret `RCLONE_CONFIG`.
4. Set the repository variable `DRIVE_REMOTE` to the remote name and folder,
   for example `gdrive:classicwinnebagos_archive`.

The workflow writes the secret to a temporary file, sets `RCLONE_CONFIG` to
that file, uploads the ZIP, and deletes the file before the job ends. The
secret is never printed.

The repository must be public or have sufficient Actions minutes enabled for
its visibility. Respect the Internet Archive terms, site permissions, and
reasonable request rates; the default delay is 1.5 seconds.

