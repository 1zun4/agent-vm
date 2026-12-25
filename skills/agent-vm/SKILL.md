---
name: agent-vm
description: "Set up and drive disposable Windows 11, Ubuntu Desktop, and macOS 14 VMs on a local Linux KVM host via MCP and CLI. Use when installing, building, or testing desktop apps, installers, drivers, GUI flows, or cross-platform releases like a real user."
---

# agent-vm

Give coding agents real Windows 11, Ubuntu Desktop, and macOS 14 VMs on a local Linux KVM host. Each VM clones from a golden image in ~20 seconds, exposes a fast MCP server whose actions return the updated screen inline, and tears down cleanly when done.

## First-Time Setup (Do This Automatically When Missing)

If `agent-vm` or its MCP server (`vm_up`, `vm_click`, etc.) is not installed yet, set it up for the user:

1. **Install the CLI + MCP server** (requires Python 3.11+ and `uv`):
   ```sh
   uv tool install "git+https://github.com/1zun4/agent-vm"
   agent-vm doctor --json
   ```
   Check `doctor` output before continuing: `kvm.ok` and `runtime.ok` must be true (`podman` recommended, or `docker`).

2. **Wire up the MCP server** for the user's client (re-open or start a new session after registering):
   ```sh
   agent-vm setup mcp --client claude      # or codex, cursor, windsurf, print
   ```

3. **Build the golden images** the user wants (once per OS; cached in `~/.local/share/agent-vm/golden/`):
   ```sh
   agent-vm build linux                    # unattended Ubuntu 24.04 Xfce + AT-SPI + virgl GPU (~3 min)
   agent-vm build windows                  # unattended Windows 11 + QGA + OpenSSH + VC++/Mesa/Git/JDK (~12 min)
   agent-vm build windows --profile minimal  # clean Windows 11 + QGA + OpenSSH only (catches missing-runtime bugs)
   agent-vm build macos                    # interactive macOS 14 Sonoma (ask user about Apple's EULA first!)
   ```
   - **Windows payloads download automatically** on first `build windows` (QEMU Guest Agent, OpenSSH, VC++ Redistributable, Git, Temurin 25, Mesa3D llvmpipe).
   - **macOS EULA rule:** Apple's license restricts macOS to Apple hardware. Never accept Apple's license screen without the user's explicit go-ahead. Once they approve, drive `build-macos` through Disk Utility (erase the VirtIO disk as APFS) -> Reinstall macOS -> Setup Assistant (user `ci`, password `cici`), then in macOS Terminal add `~/.local/share/agent-vm/id_ed25519.pub` to `~/.ssh/authorized_keys`, enable SSH (`sudo launchctl bootstrap system /System/Library/LaunchDaemons/ssh.plist`), enable autologin (`sudo sysadminctl -autologin set -userName ci -password cici`), register QEMU's ANSI keyboard (`sudo defaults write /Library/Preferences/com.apple.keyboardtype keyboardtype -dict-add "1-1575-0" -int 40`), optionally enable Accessibility for `sshd` in System Settings, and run `agent-vm finish macos`.

## Prefer MCP Over CLI for Live Testing

Use the `agent-vm` MCP tools (`vm_up`, `vm_windows`, `vm_focus_window`, `vm_ui`, `vm_click`, `vm_perform_action`, `vm_set_value`, `vm_batch`, `vm_wait_for`, `vm_wait_change`, `vm_exec`, `vm_copy`, `vm_snapshot`, `vm_restore`, `vm_record_start`, `vm_record_stop`, `vm_down`). Every interactive tool returns the updated screen inline as a compact JPEG (10x smaller than PNG) plus a `changed` / `unchanged` visual diff flag — or pass `screenshot=False, include_ui=True` to navigate purely on compact accessibility trees with zero vision tokens.

## Efficiency Rules (Learned From Real Cross-Platform Releases & `computer-use-linux`)

1. **Boot OSes in parallel, respecting host RAM.**
   Check `vm_doctor(as_json=True)` for the parallel VM budget (8G per VM). Boot `test-win`, `test-linux`, and `test-macos` concurrently with parallel `vm_up` calls (~10-20s total instead of 60s sequential), then copy installers in parallel. Tear down each VM as soon as its OS passes to free RAM immediately.
   A VM that does not fit is refused with the numbers: tear another one down or pass a smaller `ram`.

2. **Use `interactive_only` trees, `#element_index`, and `window` scoping.**
   - Call `vm_ui(name="w1", window="MyApp")` — it returns a compact list of interactive controls tagged `#1`, `#2`, ... plus a `snapshot_id` (e.g. `s1`).
   - Target exact controls with `element_index=5, snapshot_id="s1"` instead of guessing substrings or coordinates; stale `snapshot_id` values are refused automatically.
   - Pass `interactive_only=False` when you need to read static text labels (the `#index` numbers stay identical).
   - Use `vm_screenshot(name="w1", window="MyApp", focus=True)` to raise an app and crop out taskbar/desktop noise.

3. **Prefer `vm_set_value` for text/Unicode and `vm_perform_action` for overlap-proof controls.**
   - `vm_set_value` writes arbitrary Unicode (`äöü`, URLs, paths) directly through Windows UIA `ValuePattern` or Linux AT-SPI `EditableText` and verifies readback (`verified=true/false`) — no US-ASCII keyboard limitation.
   - `vm_perform_action` (or `vm_click(..., semantic=True)`) invokes buttons, checkboxes, and tabs directly even when another window partially overlaps.
   - Skip unnecessary vision tokens during repetitive form steps by passing `screenshot=False, include_ui=True`.

4. **Batch multi-step UI flows with `vm_batch`.**
   Never spend 4 separate LLM turns filling a login form or wizard. Pack predictable sequences into one `vm_batch` call:
   ```json
   [
     {"action": "focus_window", "window": "MyApp"},
     {"action": "set_value", "text": "Username", "value": "TestÜser"},
     {"action": "click", "text": "Offline login", "semantic": true},
     {"action": "wait_for", "text": "Launch|Continue|Error", "window": "MyApp", "timeout": 15}
   ]
   ```
   `vm_batch` stops immediately on any failing step and returns the screenshot at the exact failure point.

5. **Use OR targets in `vm_wait_for` and visual waits in `vm_wait_change`.**
   - Pass pipe-separated targets to wake up immediately on EITHER the happy path OR an unexpected dialog/error:
     `vm_wait_for(name="w1", text="Launch|Consent|Error|Crash|Continue", timeout=60)`
   - Use `vm_wait_change(name="w1", mode="stable", stable_for=2.0)` instead of blind sleeps when waiting for animations or loading screens to settle.
   - Use `vm_screenshot(name="w1", crop=[x, y, w, h])` to zoom in at 1:1 resolution on tiny error text or icons.

6. **Snapshot after heavy setup for multi-case testing.**
   If your app needs an installer run or a large download before running 5 test cases, install once and checkpoint:
   ```
   vm_snapshot(name="w1", tag="app-installed")
   ```
   Then run each test case from a clean reset (`vm_restore("w1", "app-installed")`) or fan out parallel VMs from that checkpoint (`vm_up("case-1", from_snapshot="app-installed")`).

7. **Record GIF evidence for PRs and bug reports.**
   Call `vm_record_start(name="w1", interval=1.0, badge="Windows 11")` before a flow and `vm_record_stop(name="w1", output="/tmp/repro.gif")` afterwards. Every click gets a subtle marker and action label automatically.

## OS-Specific Pitfalls & Test Recipes

### User Profiles & Log Paths (`vm_exec`)
- **Windows:** `vm_exec(..., desktop=False)` runs as `NT AUTHORITY\SYSTEM`, where `$env:APPDATA` points to `C:\Windows\System32\config\systemprofile\AppData\Roaming`, NOT user `ci`! Always read user logs from `C:\Users\ci\AppData\Roaming\...` (or `$env:CI_HOME\AppData\Roaming\...`), or pass `desktop=True` to run interactively as `ci`.
- **Linux:** `vm_exec(..., desktop=False)` runs as `root` by default. Pass `user="ci"` for fast non-GUI commands as `ci`, or `desktop=True` / `detach=True` for X11 GUI apps (`DISPLAY=:0`).
- **macOS:** All `vm_exec` calls run over SSH as `ci` (`~/Library/Application Support/...`). Use `open -a /Applications/App.app` with `detach=True` to launch GUI apps.

### Installer Testing Recipes
- **Windows (`.exe` / `.msi`):** Copy to `:C:\Users\ci\Desktop\setup.exe`, launch with `vm_exec(name, "C:\\Users\\ci\\Desktop\\setup.exe", detach=True)`, then drive the graphical installer via `vm_ui` + `vm_click(text="Next|Install|Finish")`.
- **Linux (`.deb` / `.AppImage`):**
  - `.deb`: `vm_exec(name, "sudo apt-get update && sudo apt-get install -y /home/ci/app.deb")` then launch GUI with `detach=True`.
  - Expect Xfce / GNOME keyring prompts on first launch if the app uses `secret-service` — dismiss or verify behavior explicitly.
- **macOS (`.dmg`):**
  - **DMG license trap:** `hdiutil attach app.dmg` hangs forever if the DMG embeds a Software License Agreement (SLA)! Either pipe `yes | hdiutil attach -nobrowse /Users/ci/Downloads/app.dmg` (or test the real user GUI flow with `open /Users/ci/Downloads/app.dmg` and click Agree in Finder).
  - Copy `.app` cleanly (`cp -R /Volumes/App/App.app /Applications/ && hdiutil detach /Volumes/App`) and launch with `open -a /Applications/App.app`.
  - `vm_ui` on macOS returns full AX controls when Accessibility is enabled, and falls back to visible window bounds (`CGWindowListCopyWindowInfo`) otherwise.

### Test Like a Real User Checklist
1. Install from the real release artifact (not just a dev binary) and launch in the desktop session (`detach=True`).
2. Inspect every returned screen before acting; watch `unchanged` flags to catch ignored clicks, freezes, or modal dialogs.
3. Click controls by `text` via accessibility (`vm_ui` / `vm_click(text=...)`); fall back to pixel coordinates only for canvases, games, or unlabelled widgets.
4. Exercise the real workflow end-to-end: forms, tabs, settings toggles, resize/close, restart persistence, and negative cases (invalid input, offline firewall block, second instance).
5. During long waits (downloads, builds, game startup), poll every 10-20s with `vm_screenshot` or `vm_wait_for` so a hidden dialog never stalls the run.
6. Always run `vm_down` on throwaway VMs when done and report which OSes passed, what each level cannot see (e.g. Windows uses Mesa llvmpipe CPU OpenGL; macOS is x86_64 without Metal), and any screenshot/GIF evidence.

## T3 Code's Device Panel

`agent-vm hub` (token of 32+ characters in `AGENT_VM_HUB_TOKEN`, `127.0.0.1:4717`) lets T3 Code list, start, watch and stop VMs. Start VMs with T3 Code's `device_open` there, so the user can watch, and drive them with these tools by the device id it returns.

While a hub runs it stops disposable VMs: the newest first when the host runs low on memory, any after 30 minutes without a viewer, a command or a connection to its ports, all after 8 hours. A VM that is gone was stopped for one of these; start a new one. Use `keep=True` for state that must survive: such a VM only shuts down, after 2 hours without use or when the host runs low and no disposable VM is left to stop. Its disk takes 15 to 25 GB until `agent-vm down NAME --delete`. The CLI's screenshots of a VM go a day after it did, so copy what you want to keep. A job started with `detach=True` does not count as use, so look in on it.

## Persistent and Remote Windows Machines

`runs/<name>/state.json` can also name a machine `agent-vm` did not create. It keeps its own disk: never cloned, snapshotted, or deleted.

- **Local QEMU run by a systemd user unit:** `{"os": "windows", "unit": "desk.service", "user": "Ada"}`. The unit serves QMP and the guest agent on `runs/<name>/ctl/qmp.sock` and `qga.sock`. `vm_up` / `vm_down` start and stop the unit. A start needs `ram`, such as `"16G"`, and is refused like any other VM's when the host has no memory for it.
- **Windows on another host:** `{"os": "windows", "ssh": "Ada@desk", "user": "Ada"}`. Needs OpenSSH with key login for an administrator who is signed in to the desktop. `vm_up` / `vm_down` are refused; start it where it runs.
- `user` replaces `ci` in `$env:CI_HOME` and for `desktop=True`. Screenshots are taken inside Windows and show the primary monitor; the secure desktop (UAC, lock screen) is not visible. On another host, UAC prompts take no clicks or keys at all: start installers through `vm_exec`, which has admin rights.
- **In T3 Code:** the hub lists both kinds under their `label`, with the picture taken inside Windows, a few times a second. Text pasted there replaces what is in the machine's clipboard. The hub never stops one by itself, and `device_close` only detaches from it. Optional in `state.json`:
  - `note`: told to every agent that opens the machine, such as "Mute it before you start a game."
  - `occupied`: system units that run the same disk in another mode, and what to show meanwhile, such as `{"desk-gpu.service": "it has the whole GPU"}`.

## CLI Quick Reference

```sh
agent-vm doctor [--json]
agent-vm list
agent-vm up w1 --os windows [--keep] [--from SNAPSHOT] [--ram 8G --cpus 6]
agent-vm view w1
agent-vm windows w1
agent-vm focus w1 'Calculator'
agent-vm exec w1 [--desktop|--detach] [--user ci] [--cwd DIR] -- '<command>'
agent-vm cp w1 ./installer.exe ':C:\Users\ci\Desktop\installer.exe'
agent-vm ui w1 [--window App] [--text Login] [--role button] [--all]
agent-vm screenshot w1 out.png [--window App] [--focus]
agent-vm click w1 [--index 5 --snapshot s1 | --text 'Install'] [--window App] [--semantic]
agent-vm action w1 --text 'Install' [--verb invoke]
agent-vm set-value w1 'Grüß Gott' --text 'Username' [--window App]
agent-vm type w1 'TestUser' --enter
agent-vm batch w1 -f steps.json
agent-vm wait w1 'Finish|Error' [--window App] --timeout 60
agent-vm snapshot save installed w1
agent-vm snapshot restore installed w1
agent-vm watch w1 --every 1 --seconds 15 --gif demo.gif --badge 'Windows 11'
agent-vm run --os windows --desktop --copy src.tar='C:\ci\src.tar' -- 'tar -xf C:\ci\src.tar -C C:\ci; ...'
agent-vm down w1 [--delete]
AGENT_VM_HUB_TOKEN=... agent-vm hub [--host 127.0.0.1] [--port 4717 | --socket PATH]
```
