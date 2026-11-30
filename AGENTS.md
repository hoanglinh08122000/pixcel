# Repository Guidelines

## Project Structure & Module Organization

The toolkit lives in `HoSoDiAn_Toolkit/`. `gen_images.py` generates assets and scene images through Gemini-compatible providers; `make_video.py` renders pixel-art clips with Pillow, NumPy, and FFmpeg. `jobs_ep01.json` defines prompts and image dependencies; `effects_ep01.json` defines scene timing and effects. Provider and narration settings live in `config.json`.

Reference artwork and fonts belong in `assets/{characters,locations,views,props,fonts}/`; narration belongs in `audio/`. Generated images, clips, review sheets, and generation logs go under `out/`. Consult `README.md` for the production workflow and `PROMPT_GIAO_DIEN.md` for interface design context.

## Build, Test, and Development Commands

Use Python 3.10+ and install FFmpeg on your PATH. Run these commands from `HoSoDiAn_Toolkit/`:

- `python -m pip install -r requirements.txt`: install Python dependencies.
- `python gen_images.py --dry-run`: inspect pending jobs, missing dependencies, and estimated cost without API calls.
- `python gen_images.py --only assets`: generate missing reference assets; requires a provider key.
- `python gen_images.py --review`: create contact sheets from existing scene images.
- `python make_video.py --scenes S14,S15`: render selected scenes.
- `python make_video.py --roughcut`: render missing clips and assemble a draft with configured narration.

## Coding Style & Naming Conventions

Follow existing Python conventions: four-space indentation, `snake_case` functions and variables, `PascalCase` classes, and uppercase constants. Preserve UTF-8 Vietnamese text and each JSON file’s existing indentation. No formatter or linter is configured.

Use scene IDs such as `S01` and `S02_end`, and asset prefixes `CHAR_`, `LOC_`, `VIEW_`, and `PROP_`. Keep identifiers consistent across prompts, references, effects, and filenames. Generate dependencies before dependent scenes.

## Testing Guidelines

No automated test framework or coverage threshold is configured. Check syntax with `python -m py_compile gen_images.py make_video.py`, then run the dry run. For rendering changes, render affected scenes and inspect timing, effects, text, and output dimensions. Record validation commands and results in the PR.

## Commit & Pull Request Guidelines

Git history is unavailable in this checkout. Use concise, imperative commit subjects, such as `Fix scene dependency selection`. Keep changes focused. Describe the behavior changed, affected scene IDs, validation, and any linked issue; attach screenshots or short clips for visual changes.

## Security & Configuration

Keep credentials in `SHOPAIKEY_API_KEY` or `GEMINI_API_KEY`, never in committed files. Preview generation costs with `--dry-run`; `--force` regenerates existing images and incurs API charges.
