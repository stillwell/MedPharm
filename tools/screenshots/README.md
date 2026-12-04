# README screenshots

These scripts retake every screenshot shown in the main [README](../../README.md#screenshots):
each window, tab and dialog of the PyQt6 desktop app and each page of the patient
web portal, at 1920x1080.

The [Screenshots workflow](../../.github/workflows/screenshots.yml) runs them on every
push to `master` that changes code, and commits the new images (and the README's
Screenshots section) back to `master` when any image changed.

## Run them yourself (Ubuntu 24.04)

```bash
sudo apt-get install -y xvfb xauth libegl1 libgl1 libxkbcommon-x11-0 libxcb-cursor0 \
  libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 \
  libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 fonts-noto-color-emoji
pip install -r requirements.txt playwright
python -m playwright install --with-deps chromium

tools/screenshots/run.sh                 # both parts
tools/screenshots/run.sh --only desktop  # just the desktop app
tools/screenshots/run.sh --only portal   # just the portal
python tools/screenshots/capture.py --readme-only   # rebuild the README section only
```

`run.sh` starts a 1920x1080 Xvfb display when there is none.

## How it works

| File | Does |
|---|---|
| `catalog.py` | The list of screenshots, their file names and README captions. Add or remove a screenshot here. |
| `desktop.py` | Signs in as `dr.carter` and walks every page, tab, dialog and menu; every dialog is closed with Cancel or No. |
| `portal.py` | Starts headless Chromium and visits every portal page as the demo patients. |
| `capture.py` | Runs both against a fresh demo database, swaps in the new PNGs under `docs/screenshots/`, and rewrites the README between `<!-- SCREENSHOTS:START -->` and `<!-- SCREENSHOTS:END -->`. |

Everything uses a throwaway demo database under the system temp folder
(`MEDPHARM_DB_PATH` and `MEDPHARM_SECRETS_DIR` point there, and
`MEDPHARM_DATABASE_URL` is cleared), so no real patient data or secret can
reach the images or the repository. If a part fails, its old screenshots are
kept and the script exits non-zero, so the workflow commits nothing.
