PAC-PhotoFinder

A local web app that organizes officer portrait photos by class, reads each officer's ID and name from the chest name plate, and lets staff find a person's photos in seconds by ID or name (Khmer or Latin).

Built for photo records at the Police Academy of Cambodia. FastAPI, SQLite and the Claude API (vision).

Privacy notice. This project handles photos and personal data of police officers. Photos, thumbnails, the database, backups and exports are stored only on the machine that runs the app and are never committed to this repository. See Data and privacy.

Features
Classes. One "Add class" flow: class name plus a zip of photos, with a preview (photos found, duplicates, corrupt files) before anything is imported.
Automatic reading. Finds the name plate, crops it from the original full-resolution photo, and reads the ID and name with Claude vision. Khmer numerals are converted to 0-9.
Honest statuses. Every photo is exactly one of: Not read yet, Read, Needs review, Failed, each with the reason. Nothing is auto-confirmed. Only a person's click sets Confirmed.
Search. One box for ID or name, Khmer or Latin, with Khmer digits accepted. Exact match first, then fuzzy matching. Filter by class and status.
Needs Review screen. Original photo beside the enlarged plate crop, editable fields, Enter to confirm and move on.
Trash and safe delete. Deleted photos go to Trash and can be restored. "Delete all" is admin-only, makes a backup first, and requires a typed confirmation.
Login and roles. Passwords are hashed, sessions are signed, and roles are enforced on the server: admin, editor, viewer.
Backup and restore, audit log, English and Khmer interface, light and dark mode.
Screenshots

Add screenshots here using generated sample data only. Never use real officers' photos or names.

Gallery	Needs Review
docs/images/gallery.png	docs/images/review.png
Requirements
Windows 10/11 (also runs on Linux and macOS)
Python 3.11 from python.org (tick "Add Python to PATH")
An Anthropic API key for automatic reading (billed per use, separate from any chat plan). The app also works without it: photos stay as "Not read yet" and can be tagged by hand.
Quick start (Windows)
bat
git clone https://github.com/<your-username>/pac-photofinder.git
cd pac-photofinder

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy .env.example .env
:: edit .env and set your values (see Configuration)

python -m uvicorn pacphoto.main:app --reload

Open http://127.0.0.1:8000. On first start the app asks you to create the admin account. There is no default password.

You can also double-click start.bat.

Configuration

Settings come from environment variables or a .env file. Copy .env.example to .env and fill it in. Never commit .env.

Variable	Purpose	Example
ANTHROPIC_API_KEY	Key for automatic reading. Leave empty to disable.	(your key)
CLAUDE_MODEL	Model used by the reader	claude-sonnet-5-5
PAC_ID_PATTERN	Regex an ID must match	^\d{5,6}$
PAC_DATA_DIR	Where photos, thumbnails, backups and the database live (outside the repo)	D:\pac-data
SECRET_KEY	Signs login sessions	(long random string)

Check that this table matches your .env.example, and update both together.

Usage
Log in with the admin account you created.
Add a class. Click Add class, enter the class name, drop the zip of photos, review the preview, and confirm. The import runs in the background with a progress bar and ends with a report.
Read names and IDs. Choose a scope (this class, selected photos, or all unread) and click Read name/ID. The app shows the photo count before it starts. If the API key is missing, photos stay "Not read yet" and the app says so.
Review. Open Needs Review, check each guess against the plate crop, and press Enter to confirm.
Search. Type an ID or a name. Results show the class, and an ID that appears in two classes is flagged.
Export or back up from the tools menu.
Project structure
pac-photofinder/
  src/pacphoto/
    main.py          FastAPI app
    config.py        settings from environment
    db.py            database and migrations
    auth.py          login, sessions, roles
    routes/          photos, classes, search, read, admin
    services/        reader (Claude), importer, storage, trash
    static/          css, js, fonts
    templates/       html
  tests/
  scripts/           backup and path-migration helpers
  docs/
  .env.example
  pyproject.toml
  start.bat

Adjust this to match the real layout after the restructure.

Data and privacy

The repository contains code only. These must never be committed:

photos, thumbnails and debug crops
the SQLite database and its backups
exports and result CSV files
.env files, API keys and passwords

.gitignore blocks them, and CI fails if an image, a database, a zip or a file over 2 MB is added outside the approved test assets.

Operating rules:

Keep the app on 127.0.0.1 or the private office network. Do not forward the port on the router.
Photos are sent to the Claude API only when automatic reading is on, and only the plate crops and a reduced copy used to locate the plate. Turn reading off in Settings if the academy does not allow it.
Restrict access to the data folder and back it up to an external drive regularly.
If an API key is ever exposed, delete it in the Anthropic console and create a new one.
Running on an office computer
Install Python and the dependencies as above, then copy the data folder across.
Start with python -m uvicorn pacphoto.main:app --host 0.0.0.0 --port 8000.
Allow port 8000 for private networks in Windows Firewall.
Other computers on the same network open http://<office-pc-ip>:8000. Ask IT for a fixed IP address.
Turn off sleep and hibernate on that PC, or the app stops when it sleeps.

GitHub stores the code. It cannot run this app, because GitHub Pages only serves static sites.

Testing
bat
pip install -r requirements-dev.txt
python -m pytest -q
ruff check .

Tests use generated sample images and a mocked Claude API, so they need no API key and no real photos.

Backup and restore
Use Backup in the tools menu to save the database and settings.
Copy the whole data directory (PAC_DATA_DIR) to an external drive regularly. The database and the photo files belong together: one without the other is not a working backup.
Do not move the photos folder by hand. Use the "Photos storage location" setting, which copies the files and updates the stored paths.
Troubleshooting
Problem	Fix
'uvicorn' is not recognized	Run python -m uvicorn ... instead
Could not import module	Check the module path in the start command matches the project layout
Red "Claude API: Key missing" badge	Set ANTHROPIC_API_KEY in .env and restart the app
Cards show broken images	The stored photo paths no longer match the data folder. Run scripts/migrate_paths.py on a copy of the database
Khmer text looks broken	Make sure the bundled Noto Sans Khmer font loads, and that CSV exports are opened as UTF-8
Many photos are "Needs review"	The plate is too small or blurry in the original file. Check the crop in the Debug panel
Contributing

See CONTRIBUTING.md. Use small commits with conventional messages (feat:, fix:, docs:, test:, chore:), run ruff and pytest before pushing, and never add real photos or data to a commit.

Security

See SECURITY.md for how to report a problem. Do not open a public issue that contains real names, IDs or photos.

License

All rights reserved. This is an official-use project. Replace this section if you choose an open-source license.
