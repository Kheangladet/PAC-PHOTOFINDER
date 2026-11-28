# PAC-PhotoFinder

Offline photo finder for the academy. Search any officer by **ID, name, rank or squad**, and sort the day's photos
into officer folders with a few clicks instead of by hand.

## Start (Windows)
1. Install Python 3.9+ from python.org (tick "Add Python to PATH").
2. Double-click `setup.bat` once (installs fastapi, uvicorn, pillow, python-multipart).
3. Double-click `run.bat`, then open http://localhost:8000
   (works on this PC only; the page needs no internet).

Other PCs on the network: double-click `run-network.bat` instead. It asks for a password and every PC must enter it.

## Daily workflow
1. **Roster** (once): *Import roster (CSV)*. Columns: `id,name,rank,squad` (see `sample_roster.csv`).
   Save Excel files as **CSV UTF-8** so Khmer names stay correct.
2. **Inbox tab:** drop the day's photos in (or copy them into `photos/raw_incoming/` and press Refresh).
3. Click the first photo of an officer, Shift+click the last, type the ID or name, press Enter.
   With "next officer after assign" ticked, shooting in roster order takes two clicks per officer.
   The photos move to `photos/organized/<ID>/` and are indexed automatically.
4. **Search tab:** type anything. Several words narrow it (`dara alpha`).
5. Photos you copy into `photos/organized/<ID>/` by hand are picked up with **Sync photos**
   (it also removes entries for files you deleted).

### Quick import: CSV + photo folder
Choose a **CSV** and click **Import connected files** to import a roster; the photo folder is optional.
When you choose both, each CSV row is linked to the photo whose filename exactly matches its `photo`
column, such as `DSC07912 copy.jpg`. Unmatched images are placed in the Inbox. Searching a name
shows the linked photo and the full original CSV row.

## Protect it
- Without a password, anyone who can reach the server can see every photo. Use `run.bat` (this PC only)
  or `run-network.bat` (password).
- `backup.bat` copies `photos/` and the database to a dated folder. Run it daily.
- The folder can be moved to another PC or restored from backup without creating duplicates.

## Checks
`python test_smoke.py` (no extra packages) and `python test_api.py` (needs `pip install httpx`).
Both use a temporary folder, so they never touch your real data.

## What changed from the previous version
- **Security:** `/api/thumbnail` and `/api/full-photo` could be tricked into serving any file on the PC
  (including the source code and the database). Fixed; only photo files inside the photo folders are served.
- Names from the roster are shown as text, not HTML (a malicious name can no longer run script).
- The page no longer loads Tailwind / Font Awesome from the internet, so it really is offline.
- Photo paths are stored relative, so moving the folder no longer duplicates every photo.
- Sync removes index entries for deleted files; PNG and JPG with the same name no longer clash.
- Roster import: delimiter detection fixed; `%` and `_` in searches are literal.
- `test_smoke.py` used to delete `pac_photos.db` (your real database). It now uses a temporary folder.
- New: Inbox (upload + assign), multi-word search, optional password, `run-network.bat`, `backup.bat`.
