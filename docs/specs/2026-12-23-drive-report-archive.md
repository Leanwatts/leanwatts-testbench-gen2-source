# PDI report files in the long-term archive

Asked by the owner, 2026-12-23. Class: major.

## Problem

The PDI report files (Full CSV, Range CSV, AKASA workbook, BAXY summary, session backups) exist only on the bench PC. If
that PC is lost, so are they. Ops gets the results, not the files.

## What it does

The bench sends the files to Ops, and Ops keeps them in Google Drive. The bench holds no Google sign-in.

| # | Acceptance criterion | Test |
|---|---|---|
| 1 | A folder is queued when its session ends, otherwise at most every 2 hours, and once after start if it changed | `test_report_archive.py` |
| 2 | Reports already on the PC, also those of older versions, are queued after the first start | same |
| 3 | The same results are never sent twice, also when the file was written again | same |
| 4 | Files survive a restart, no connection, no dashboard settings and an Ops without the archive | same |
| 5 | Nothing is read or sent while a test runs, and a stuck read cannot hold up a result for more than 5 seconds | same |
| 6 | Simulated results never leave the bench | same |
| 7 | "Open in Drive" on Test reports opens the work order's folder, only on `https://drive.google.com/`, and not during a test | `test_reports_screens.py` |

## Contract with Ops

- `POST /api/v1/eol/archive-files`, `Idempotency-Key` = `client_file_id`: `client_file_id`, `work_order`, `serial` (always
  null, the files cover many serials), `kind`, `filename`, `sha256`, `content_base64`, `station`, `tool_version`, `created_at`
  (when the file was last written). At most 8 MiB raw. 201 new, 200 replay, 413 and 422 are final, 404 means "later".
- `GET /api/v1/eol/work-orders/{ref}/archive`: `connected`, `work_order`, `folder_url`, `files`.

The same file name is sent again whenever its content changed. Ops must keep every version.

## Limits

- A file over 8 MiB is counted on Test reports and stays on the bench. If a backup or CSV is too large or unreadable, cumulative reports wait until simulation can be checked. Independently verified real backups can still be sent.
- The CSV and Excel files mix all sessions of a work order. If one of them was simulated, those files are held back and only
  the backups of the real sessions are sent.
- At most 20 copies wait in the queue. A partial folder resumes when space opens. If Ops is offline for a long time, the newest version replaces intermediate changes that have yet to be queued.
- A file Ops refused is not sent again until its content changes.
- A file already on its way when a test starts is finished.

## Safety and rollout

No instrument, CAN, load or firmware path changes. Test results and grading are untouched. Ops goes first; the bench can be
updated before or after without losing files. Not checked on a Windows bench yet: the file lock with Excel open, and sending
over the factory's connection.
