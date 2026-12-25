# agent-vm

## Layout

```
src/agent_vm/
  core.py        VM lifecycle, QMP/QGA/SSH channels, snapshots, copy, exec, build
  screen.py      Fast QMP/VNC screen capture, JPEG/PNG/crop encoding, diff hashing, GIF recorder
  remote.py      Guest agent protocol and input for Windows machines reached over SSH
  ui.py          Cross-platform accessibility element discovery (Windows UIA, Linux AT-SPI, macOS AX)
  input.py       Mouse/keyboard QMP events and multi-step batch execution
  setup.py       Host diagnostics (`doctor`), MCP client wiring, upstream Windows payload downloads
  cli.py         `agent-vm` CLI
  mcp_server.py  Persistent `agent-vm-mcp` server
  limits.py      When a VM may start and when it has to stop: pure functions over bytes and seconds
  display.py     Live display over one shared VNC connection: frames for viewers, pointer and keys
  hub.py         `agent-vm hub` for T3 Code's Device panel: HTTP API, touch and key mapping, memory watchdog, `/mcp`
skills/agent-vm/SKILL.md  Installable agent skill (setup + cross-platform testing guide)
tests/           pytest unit tests
docs/media/      Recorded Windows, Linux, and macOS demo GIFs
```

## Design references

- [`agent-sh/computer-use-linux`](https://github.com/agent-sh/computer-use-linux) is anchored as an ongoing design/idea reference for accessibility contracts (`snapshot_id` staleness checks, compact `interactive_only` trees, semantic `perform_action` and readback-verified `set_value`, window-scoped observation, per-action `screenshot`/`include_ui` controls, structured `doctor --json`, and Codex/Claude plugin manifests). Keep `agent-vm` dependency-free from host Wayland/X11 compositor plumbing and adapt ideas cleanly across Windows UIA, Linux AT-SPI, and macOS AX/CoreGraphics.

## Invariants

- Containers start only in `core.start_vm`: it holds the start lock, checks `limits.refusal`, caps memory with swap equal to it and sets `--oom-score-adj 1000`. A path around it can run the host out of memory.
- A VM's disk, container and `state.json` change only inside `Vm.changing()`, and the state is saved before the container starts. Otherwise two starts share a disk, or a container runs that no hub sees.
- Files in a VM folder without a readable `state.json` are not ours: folder and state of somebody's own machine may be links, and one can lead nowhere for a while. Nor are they with a state that `agent-vm` did not write (`Vm.ours`), such as one with a misspelled `unit`. Never delete or reuse them.
- `Vm.running()` raises when the container runtime gives no answer. Never treat that as off: a disposable VM that is off gets deleted.
- A machine with `Vm.external` is somebody's own computer. The hub never stops, clones or deletes it by itself, and `mayShutDown: false` makes T3 Code's `device_close` only detach from it.
- Whatever keeps a VM busy without a `ctl/*.lock` held or touched has to run in `Vm.in_use()`, or the hub stops the VM as unused.
- A guest chooses the size of its screen, its output and its files. Bound them before they are held in memory, the hub may have only 512 MiB.
- The hub's routes, chunk tags and message bytes belong to expo-device-hub's API as T3 Code speaks it. `platform` stays `ios`: released T3 clients reject any other value for a PC.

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
