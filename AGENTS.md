# agent-vm

## Layout

```
src/agent_vm/
  core.py        VM lifecycle, QMP/QGA/SSH channels, snapshots, copy, exec, build
  screen.py      Fast QMP/VNC screen capture, JPEG/PNG/crop encoding, diff hashing, GIF recorder
  ui.py          Cross-platform accessibility element discovery (Windows UIA, Linux AT-SPI, macOS AX)
  input.py       Mouse/keyboard QMP events and multi-step batch execution
  setup.py       Host diagnostics (`doctor`), MCP client wiring, upstream Windows payload downloads
  cli.py         `agent-vm` CLI
  mcp_server.py  Persistent `agent-vm-mcp` server
skills/agent-vm/SKILL.md  Installable agent skill (setup + cross-platform testing guide)
tests/           pytest unit tests
docs/media/      Recorded Windows, Linux, and macOS demo GIFs
```

## Checks

```sh
uv sync --extra dev
uv run ruff check src tests
uv run pytest -v
```

## Agent usage

- Every commit made with an AI model adds its own file to `.agent-usage/`, recorded from the session logs of that commit. Never edit or delete an existing file.
- Every class or top-level function a model wrote carries `@agent <model>` as the last tag of its docstring, naming the model that wrote it (lowercase `name-version` without provider prefix, e.g. `gemini-4-neon`).
- A model that later changes a function's logic adds its own tag; several models get one tag each, oldest first. Renames, imports, formatting and moves add none. Tags move with the code.
- Code people wrote with AI only assisting gets no tag. Code taken from elsewhere keeps the tags it had there.
- Validate before pushing with `agent-usage check --base origin/main`.
