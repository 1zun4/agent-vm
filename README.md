# agent-vm

Disposable Windows 11, Ubuntu Desktop, and macOS 14 VMs on a local Linux KVM host, driven live by coding agents over MCP or CLI.

<a href="https://1zun4.github.io/agent-vm/ai-usage/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://1zun4.github.io/agent-vm/ai-usage-dark.svg">
    <img alt="AI models used in agent-vm and their cost" src="https://1zun4.github.io/agent-vm/ai-usage-light.svg">
  </picture>
</a>

Containers and unit tests miss installer bugs, WebView2 crashes, keyring prompts, firewall popups, and OS-specific UI freezes. `agent-vm` clones a golden disk image via copy-on-write reflinks, boots the real desktop in 10 to 30 seconds, lets your agent click controls by accessibility name, batch multi-step flows into one round trip, checkpoint state between test cases, and throw the VM away when it finishes.

Install the skill and tell your agent to set it up. It checks KVM, Podman/Docker, and `/dev/dri`, registers the MCP server, downloads the unattended Windows installers, and builds whichever golden images you want.

## Demos

Each GIF below was recorded directly by `agent-vm`'s built-in recorder on a Ryzen desktop with an Intel Arc B580 (KVM + rootless Podman).

### Windows 11 Pro (UI Automation + `vm_batch`)

The agent boots a fresh Windows 11 clone, opens Calculator in the interactive user session, queries buttons through the resident UI Automation helper, and clicks `7 × 6 = 42 + 100 = 142` by control name in one batched call.

![Windows 11 live demo](docs/media/demo-windows.gif)

### Ubuntu 24.04 Desktop (virgl / Venus GPU + AT-SPI)

Linux VMs attach `/dev/dri` automatically when available, exposing hardware OpenGL 4.6 (virgl) and Vulkan (Virtio-GPU Venus) inside Xfce alongside a resident AT-SPI accessibility daemon.

![Ubuntu 24.04 GPU live demo](docs/media/demo-linux.gif)

### macOS 14 Sonoma (KVM + SSH + QMP)

macOS boots into an autologged desktop over KVM, runs shell and app commands over SSH, lists visible windows via CoreGraphics (or full controls once Accessibility is granted), and accepts live keyboard and pointer events.

![macOS 14 Sonoma live demo](docs/media/demo-macos.gif)

## Install as an Agent Skill

Pick whichever skill installer your agent uses, then ask the agent to set up `agent-vm` on your machine:

```sh
# skills CLI (Claude Code, Codex, OpenCode, Cursor, Antigravity, ...)
npx skills add 1zun4/agent-vm

# Claude Code plugin marketplace
claude plugin marketplace add 1zun4/agent-vm
claude plugin install agent-vm@agent-vm

# Codex plugin (ships .codex-plugin/plugin.json + codex-mcp.json)
codex mcp add agent-vm -- uvx --from git+https://github.com/1zun4/agent-vm agent-vm-mcp
```

Or install the CLI and MCP server directly with [uv](https://docs.astral.sh/uv/):

```sh
uv tool install "git+https://github.com/1zun4/agent-vm"
agent-vm doctor            # or `agent-vm doctor --json` for machine-readable checks
agent-vm setup mcp --client claude    # or codex, cursor, windsurf, print
```

### Build the golden images (once per OS)

```sh
agent-vm build linux                     # unattended Ubuntu 24.04 Xfce + AT-SPI + GPU (~3 min)
agent-vm build windows                   # unattended Windows 11 + QGA + OpenSSH + VC++/Mesa/Git/JDK (~12 min)
agent-vm build windows --profile minimal # clean Windows 11 + QGA + OpenSSH only (catches missing DLLs)
agent-vm build macos                     # interactive macOS 14 Sonoma (see Apple EULA note below)
```

`build windows` downloads QEMU Guest Agent, Win32-OpenSSH, VC++ Redistributable, Git for Windows, Temurin 25, and Mesa3D automatically from upstream releases into `~/.local/share/agent-vm/cache`. Nothing needs to be fetched by hand.

## Measured Speed

Measured on a Linux desktop (64 GiB RAM, btrfs reflinks, rootless Podman, Arc B580):

| Operation | Measured | Notes |
| --- | --- | --- |
| Cold boot to desktop (warm cache) | 9–13 s (single), 33–58 s (3 OSes in parallel) | Waits for `explorer` / `xfce4-session` / `Dock` + `Finder` |
| Screen capture (QMP PPM / VNC) | 20–31 ms (Win/macOS), 89 ms (Linux GPU) | Inline JPEG q82 is 40–59 KB (~10x smaller than PNG) |
| Accessibility tree (`vm_ui`) | 0.21 s (Windows), 0.30 s (Linux), 0.36 s (macOS) | Resident helpers on Windows/Linux; CoreGraphics/AX on macOS |
| Multi-step form (`vm_batch`) | 1 tool call, 1 screenshot | Stops immediately on error with failure screenshot |
| Throwaway teardown (`vm_down`) | ~10 s for 3 VMs | Skips 120 s ACPI wait when discarding throwaway disks |

## MCP Tools

The persistent `agent-vm-mcp` server returns the updated display inline after every input action along with a `changed` / `unchanged` visual diff flag so agents spot swallowed clicks or frozen windows right away. Every interactive tool also accepts `screenshot=False` (skip vision tokens), `include_ui=True` (return the fresh compact UI tree in the same turn), and `window="App"` (scope both lookup and screenshot crop to one window).

| Tool | What it does |
| --- | --- |
| `vm_doctor` | Checks `/dev/kvm`, Podman/Docker, `/dev/dri`, reflink CoW, RAM budget, and built golden images (`as_json=True` for structured JSON) |
| `vm_list` | Lists golden images, saved snapshots, and running or kept VMs |
| `vm_up` / `vm_down` / `vm_view` | Boots a fresh clone (or snapshot), tears it down, or prints web/VNC/RDP/SSH/shared paths |
| `vm_windows` / `vm_focus_window` | Lists visible top-level windows with bounds/focus state and raises/focuses a target window |
| `vm_screenshot` | Captures screen as JPEG or PNG, with optional `window="App"` (`focus=True`) or `crop=[x, y, w, h]` for 1:1 inspection |
| `vm_ui` | Lists visible controls with `snapshot_id` and `#index` handles (defaults to `interactive_only=True`, optional `window="App"`) |
| `vm_click` / `vm_move` / `vm_drag` / `vm_scroll` | Drives the pointer by pixel, `#element_index` (with stale `snapshot_id` guard), or `text` (`a\|b` OR targets); `semantic=True` invokes directly |
| `vm_perform_action` | Invokes a semantic accessibility action (`invoke`, `toggle`, `select`, `expand`, `click`, `press`, `activate`, `focus`) directly on Windows UIA / Linux AT-SPI |
| `vm_set_value` | Writes arbitrary Unicode text or slider/spinner values directly through Windows UIA `ValuePattern` / Linux AT-SPI `EditableText` and verifies readback |
| `vm_type` / `vm_key` | Sends US-layout typing and key chords (`["ctrl-a", "delete"]`, `["win-r"]`, `["cmd-down"]`) |
| `vm_batch` | Runs a JSON sequence of clicks, `set_value`, `perform_action`, `focus_window`, typing, keys, scrolls, drags, and waits in one round trip |
| `vm_wait_for` | Polls until any target in `"Launch\|Consent\|Error"` appears on screen (optionally scoped to `window`) |
| `vm_wait_change` | Waits until the display changes (`change`) or stops changing (`stable`) |
| `vm_exec` | Runs PowerShell/sh headless, as Linux `user="ci"`, or visibly inside the desktop session (`desktop`, `detach`) |
| `vm_copy` | Copies files or whole directories in/out (`:` marks the guest path) |
| `vm_snapshot` / `vm_restore` | Saves a CoW disk checkpoint after setup/install and resets or fans out clones from it |
| `vm_record_start` / `vm_record_stop` | Records actions with click rings and captions and compiles an optimized GIF |

## CLI Quick Reference

Every MCP capability is also available from the shell:

```sh
agent-vm up w1 --os windows --ram 8G --cpus 6
agent-vm cp w1 ./MyApp-Setup.exe ':C:\Users\ci\Desktop\MyApp-Setup.exe'
agent-vm exec w1 --detach 'C:\Users\ci\Desktop\MyApp-Setup.exe'
agent-vm wait w1 'Install|Next|Error' --timeout 30
agent-vm batch w1 -f login-steps.json
agent-vm snapshot save installed w1
agent-vm up w2 --from installed
agent-vm watch w1 --every 1 --seconds 15 --gif repro.gif --badge 'Windows 11'
agent-vm down w1

# One-shot CI run: fresh VM, copy in, run in desktop session, fetch logs, delete VM
agent-vm run --os windows --desktop --copy src.tar='C:\ci\src.tar' \
  --fetch 'C:\ci\test.log=test.log' \
  -- 'tar -xf C:\ci\src.tar -C C:\ci; cd C:\ci; .\test.ps1'

# T3 Code's Device panel: list, start, watch and stop VMs
AGENT_VM_HUB_TOKEN=<32 or more characters> agent-vm hub --port 4717
```

Set `AGENT_VM_HOME` to move golden images, caches, and runs (default: `~/.local/share/agent-vm`). Set `AGENT_VM_RUNTIME=docker` to force Docker when both Docker and Podman are installed.

## Real-World Testing Patterns

A few lessons baked into the tools and `skills/agent-vm/SKILL.md` after using this to test cross-platform desktop releases:

- **Boot all three OSes in parallel.** With 32+ GiB host RAM, start Windows, Linux, and macOS concurrently and tear each one down as soon as its check passes.
- **Checkpoint before branching test cases.** If your app downloads gigabytes of runtime assets on first launch, run the installer once, call `vm_snapshot`, and run every subsequent test case from that checkpoint instead of re-downloading.
- **Watch Windows `SYSTEM` vs `ci` paths.** Plain `vm_exec` on Windows runs through QEMU Guest Agent as `SYSTEM` (so `$env:APPDATA` points at `systemprofile`, not `C:\Users\ci\AppData\Roaming`). `agent-vm` injects `$env:CI_HOME = 'C:\Users\ci'` automatically; pass `desktop=True` when you want user `ci`'s interactive session and environment.
- **macOS `.dmg` license prompts.** Piping `yes | hdiutil attach -nobrowse app.dmg` avoids hanging on embedded Software License Agreements during scripted installs; `open app.dmg` tests the graphical Finder flow instead.
- **VMs die with the agent.** Containers run inside the starting agent's process tree rather than detaching into a persistent system scope, so abandoned sessions don't leak 8 GB VMs overnight.

## Requirements and Honest Limits

- **Host:** Linux with `/dev/kvm` enabled (VT-x / AMD-V) and rootless Podman (recommended) or Docker. btrfs or XFS gives instant 0-byte copy-on-write clones; ext4 works via sparse copy fallback, just slower.
- **Windows graphics:** Windows VMs render OpenGL on CPU via Mesa `llvmpipe` and D3D via WARP (same as GitHub Actions Windows runners). Good for functional UI and WebView2 tests, not GPU driver benchmarks.
- **Linux graphics:** Passes `/dev/dri` through automatically via virgl/Venus when a render node is readable; falls back to software rendering on headless servers without DRI.
- **macOS:** Runs x86_64 macOS 14 Sonoma without Metal or Apple Silicon coverage. Building the macOS image requires clicking through Disk Utility and Setup Assistant once. Apple's macOS license only permits running macOS on Apple-branded hardware; deciding whether to build or use the macOS image is up to you.

## Inspiration & Design Sources

Several interaction and accessibility contracts in `agent-vm` are directly inspired by **[agent-sh/computer-use-linux](https://github.com/agent-sh/computer-use-linux)** and adapted to cross-platform Windows, Linux, and macOS KVM guests:

- **Direct semantic actions & verified `set_value`**: invoking accessibility actions (`vm_perform_action`) and writing Unicode strings directly to editable controls with readback verification (`vm_set_value`) instead of relying solely on keyboard layout synthesis and pixel coordinates.
- **Compact `interactive_only` trees & `snapshot_id` guards**: filtering static-text noise by default while keeping stable `#element_index` handles bound to a `snapshot_id` so stale clicks are rejected cleanly.
- **Window-scoped observation**: listing/focusing windows (`vm_windows`, `vm_focus_window`) and scoping both `vm_ui` and `vm_screenshot` crops to a single window.
- **Single-round-trip observation controls**: per-action `screenshot=False` and `include_ui=True` flags so agents can step through UI forms on compact text trees without spending vision tokens on every click.
- **Structured diagnostics & plugin packaging**: machine-readable `agent-vm doctor --json` and bundled `.codex-plugin` / `.claude-plugin` manifests.

## Development

```sh
git clone https://github.com/1zun4/agent-vm && cd agent-vm
uv sync --extra dev
uv run ruff check src tests
uv run pytest -v
```

## License

[MIT](LICENSE)
