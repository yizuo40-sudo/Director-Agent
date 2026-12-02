# Changelog

Product releases use `vMAJOR.MINOR.PATCH[-beta.N]`. The Git tag and GitHub Release are the public product version. Internal Python distribution versions are maintained separately in `pyproject.toml` and `uv.lock`; for this beta they are `director-agent-v2 0.1.0` and `director-workbench 0.1.0`. Do not infer a product release from the Python package version. Keep the project Python pin and vendored Hermes kernel unchanged unless a separately reviewed release explicitly changes them.

## v4.0.0-beta.1 — 2026-12-02

- First public beta of the Director Agent / Director Workbench product pair.
- Published bilingual product pages, public manuals, screenshots, installation archives, component notes, issue templates and shared `component-management` source.
- Clean Windows installation and RTX 3090 / RTX 5070 Ti end-to-end production acceptance remain pending.

## Updating this file

For every public release, add a dated section with user-visible changes, compatibility changes, known limits, and links to its GitHub Release. Keep package locks, `.python-version`, vendored Hermes pin/source, installer component manifests, and release assets synchronized. Do not edit a published beta tag; publish a new tag.
