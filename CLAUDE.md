# CLAUDE.md

@AGENTS.md

Claude Code specifics. On conflict, AGENTS.md wins.

- At session start read `docs/PROGRESS.md`; read `docs/NOTES.md` before touching
  anything it lists. Do not read the whole package: use the map in AGENTS.md
  and grep for symbols.
- Reply to the user in Russian.
- The sandbox may have no access to `workers.dev`. A failing `--check` there
  is an environment limit, not a code bug. Say so in the report.
- Windows-only code (`msvcrt` key reader, console table) cannot be verified
  on Linux or macOS. Say so instead of claiming it works.
- Do not "fix" items from `docs/NOTES.md` (section "Do not change unasked")
  while working on something else.
