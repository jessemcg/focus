# Source installation and removal

## Release status

Fresh installs download the bootstrap and installer from `main` and clone the
latest `origin/main` source. There is no release-pin publication step. The actual
installed commit is recorded in the receipt for diagnostics, not version selection.
Copy the command from the [README Install section](../README.md#install).
This does not establish complete clean-machine Ubuntu/Fedora certification;
see [validation](source-install-validation.md).

Existing receipt-owned checkouts support `--repair` without replacing
local source. Installing latest code does not mean silently updating existing installs.

## What is installed

Focus remains an ordinary editable Git checkout, normally `~/Focus`, on a named
`focus-install` branch. It is not a `.deb`, `.rpm`, Flatpak, AppImage or binary-only
application. Native dependencies still come from official apt/dnf repositories.

Initial platform policy: Ubuntu 24.04/26.04 or compatible mutable derivatives,
Fedora 43/44 or compatible conventional dnf derivatives; x86_64 and aarch64.
Capabilities, not distro names alone, are required: GLib/girepository 2.80+, GTK
4.12+, Libadwaita 1.4+, GTK4 VTE 3.91 and the APIs used by Focus. Immutable
rpm-ostree desktops are rejected, without layering packages, rebooting, disabling
SELinux, adding PPAs or upgrading the OS. Unsupported hosts stop before app changes.

Unavoidable prerequisites: Bash, working system package manager, network and
privilege authorization when dependencies are missing. Missing bootstrap Python or
downloader is explained and separately authorized. Native transactions are previewed,
keep package-manager progress visible and require sudo authorization; unavailable
repository components must be enabled by the user, never silently.

| Component | Default |
| --- | --- |
| Source | `~/Focus` (custom `--source-dir`) |
| Environment | `~/.local/share/uv/project-envs/Focus` |
| Focus-managed Python | `~/.local/share/uv/project-python/Focus` |
| Private uv when necessary | `~/.local/share/focus/tools` |
| Settings | `$XDG_CONFIG_HOME/focus` or `~/.config/focus` |
| Private receipt/stage log | `$XDG_STATE_HOME/focus` or `~/.local/state/focus` |
| Durable maintenance | `$XDG_DATA_HOME/focus/installer` or `~/.local/share/focus/installer` |
| Owned cache | `$XDG_CACHE_HOME/focus` or `~/.cache/focus` |
| Commands | `~/.local/bin/focus`, `~/.local/bin/focus-uninstall` |
| Desktop ID | `com.mcglaw.Focus` |

Runtime roots must be machine-local below HOME, non-symlinked, nonoverlapping,
user-owned and not writable by other users/groups. Custom source directories can
be elsewhere but cannot contain runtime ownership roots. Existing foreign command,
environment, desktop-entry or icon collisions stop installation. In particular,
the public installer will **not take over Jesse's maintained environment/launchers**.
Do not work around a collision by deleting private configuration.

## Terminal workflow

Use a published checkout as the installer payload, with a **new, nonexistent**
source destination. An existing unowned checkout is not silently adopted; choose
another destination. `--repair` applies only to a receipt-owned install.

```sh
./install.sh --dry-run
./install.sh
# Or choose a new empty source destination:
./install.sh --source-dir "$HOME/Applications/Focus source"
```

The installer shows a welcome banner, colored status labels, check marks and an
eight-stage progress bar in interactive terminals. The bar counts stages passed,
not elapsed time; it fills after the final Focus runtime/launcher checks succeed. Native package
managers keep their own live progress visible. Output is append-only: no screen
clearing, hidden errors or spinner interfering with prompts. Non-Unicode terminals
use ASCII symbols. Redirected output, `TERM=dumb` and `NO_COLOR` use plain
`[CHECK]`, `[OK]`, `[ACTION]`, `[WAIT]`, `[WARN]`, `[FAIL]` markers without styling.
It prints commands and reasons before running them; prompts read the controlling terminal, never the
download stream. The initial path confirmation and native dependency approval use
**Enter to continue**, or **Ctrl+C to cancel**. Removal and paid-verification
confirmations remain explicit. No shell tracing or authentication transcripts are recorded.

### Copyable command and readable bootstrap

The README uses **curl | bash**, following `main`. It requires curl already
installed; if absent, install it through your distro's software manager first.
Manually installed curl is pre-existing shared software and is retained.
This executes the bootstrap as it arrives and trusts the current repository code.
Use the optional `--download-first` form below to download the complete bootstrap
before execution; it refuses execution on download failure and cleans its temporary file.

The published bootstrap is exactly `scripts/download-bootstrap.sh.in`. It retains
platform checks and dependency approvals. Pi is optional after Focus completes. After downloading
the complete installer, it starts setup directly: no source-code viewer or extra
execution prompt. Package previews print in the terminal without opening a pager.
Review the [bootstrap](https://github.com/jessemcg/focus/blob/main/scripts/install-bootstrap.sh)
before running the command if desired. Add arguments using `bash -s --`, for example:

```sh
curl -fsSL https://raw.githubusercontent.com/jessemcg/focus/main/scripts/install-bootstrap.sh | bash -s -- --source-dir "$HOME/Applications/Focus source"
```

From a checkout, print (never execute) these forms:

```sh
python3 scripts/print-install-command.py                    # README's short curl command
python3 scripts/print-install-command.py --downloader wget  # short alternative if wget is installed
python3 scripts/print-install-command.py --download-first    # complete-file alternative
python3 scripts/print-install-command.py --expanded          # readable full bootstrap
python3 scripts/print-install-command.py --inline            # previous self-contained long command
```

If neither downloader exists and you do not want to install one manually, use
`--inline` from a checkout. That self-contained form visibly previews/authorizes
official curl provisioning and carries its successful package delta in
`FOCUS_BOOTSTRAP_PACKAGES`. The bootstrap reads required approvals from `/dev/tty`
and cleans its download files. Source inspection is optional through the web link
above, not an installation step.
Introduced packages are reported/retained if a later download fails. The checkout
installer can likewise offer missing prerequisites. No release manifest or commit
pin is required to generate the command.

## Optional Pi setup — after Focus is installed

Focus installation requires **no Pi, AI account, model selection or paid verification**.
After installing the runtime, commands and desktop entry, the installer saves a
completed receipt and confirms **“Focus is installed. Open it from your applications
menu.”** The closing screen contains only this confirmation and optional Pi guidance,
not developer commands or installation paths.

Only then does it check whether Pi is present. If Pi is missing, press **Enter**
to run its official installer in the current terminal, or type **skip** to finish.
There is no separate-window handoff or return protocol in this installation flow.
The Pi script is downloaded completely before execution; no `sudo npm install`
is used. An existing Pi is retained, not reinstalled. Missing terminal input,
skipping, cancellation or Pi failure cannot undo Focus's completed installation,
change its receipt to incomplete, or require reinstalling Focus.

To enable AI features afterward:

1. Open Pi (`pi`; follow its PATH instructions if necessary).
2. Run **`/login`** to enter an API key or sign in to a provider.
3. Open **Focus Settings** and select one of the now-available models.

Focus discovers the managed `PI_CODING_AGENT_DIR/bin/pi` installation without
requiring a new login shell or installer-written settings. Credentials remain in
Pi's own store. The installer neither logs in for you nor runs an AI request.
AI use from Focus may incur provider charges. Basic record browsing remains
available without Pi.

The separate `focus setup-pi` command remains an advanced, explicitly invoked
onboarding/verification tool; it is **not called by the installer**. Its optional
synthetic verification requires explicit paid-run approval and does not determine
whether Focus is installed. Legacy installer `--login`, provider/model/thinking
and verification flags no longer run AI onboarding; use Focus Settings instead.

## Update the public installation

In **Settings → App updates**, choose **Update**. Checking does not close the
app or save your drafts. When offered, **Update and restart** prepares the
approved commit before closing. Finish any active work first.

If you installed before this button existed, close the app and its children,
then run the public bootstrap with `--update`:

```bash
curl -fsSL https://raw.githubusercontent.com/jessemcg/focus/main/scripts/install-bootstrap.sh | bash -s -- --update
```

This verifies the original receipt and uses its checkout location, including
custom source directories and XDG roots. Use the same account and XDG paths as
at installation. It does not run normal install, sudo, Pi setup, or browser
setup. `--repair` does not update source.

The installer accepts only clean fast-forwards on its own branch following
public `main`. Pins, forks, local commits, staged/unstaged edits, ordinary
untracked files, or modified installed launch/maintenance files stop it. It
leaves noncolliding ignored files alone and refuses an incoming path that
would overwrite one (including historical checkout settings). Preserve your
work and update manually if you are maintaining a custom checkout. An update
never stashes, resets, cleans, or changes your branch.

Changed locked dependencies are built and tested in a separate environment
first, then synced offline at the original environment path. If preparation
fails, the app stays open. Correct missing build prerequisites or incompatible
`uv` and try again. If the launcher reports an interrupted update, retry **only**
with `--resume-update`, either through the same public bootstrap:

```bash
curl -fsSL https://raw.githubusercontent.com/jessemcg/focus/main/scripts/install-bootstrap.sh | bash -s -- --resume-update
```

or, without downloading a new maintenance engine:

```bash
/usr/bin/python3 -I "${XDG_DATA_HOME:-$HOME/.local/share}/focus/installer/focus_maintenance.py" resume-update
```

The journal binds recovery to the approved revision and recognized on-disk
state. It is not a rollback. If it reports unexpected edits, leave the files
in place and inspect them before continuing. Ordinary launch, repair, and
uninstall do not clear a pending update. Once resumed, reopen the app normally.

## Repair and diagnostics

```sh
./install.sh --source-dir "$HOME/Focus" --repair
focus doctor
focus doctor --json
focus setup-pi --login
```

Every saved stage is rechecked. Repair does not fetch/reset/clean/stash user source,
update the lockfile or repair malformed settings by guessing. Native packages and
Pi auth changes are not automatically rolled back on failure. The receipt records
installation ID, phase, canonical paths, actual commit, dependency fingerprint,
tool versions, ownership hashes, created resources and package deltas, not case
content or credentials. An installed maintenance copy and uninstall command are
available even before native/source stages finish. A concurrent operation is
locked out. Use the receipt/installed maintenance path printed on failure if source
has not downloaded yet. Follow [Removal](#removal), then install again.

`doctor` is read-only, offline except that user-supplied credential commands inside
Pi's own configuration can run. It never sends a model prompt or refreshes OAuth
credentials. It distinguishes current credential availability from a previous
successful synthetic verification and reports native/resources/editable binding.
Its AI-readiness failures do not mean the independent Focus installation failed.

## Launch, settings and development

Ordinary launch executes the verified external environment directly; it never
calls uv sync/run, installs dependencies, downloads Python or updates Git. The
public desktop entry uses the existing SVG, symbolic SVG and 512px PNG unchanged,
with the exact SVG path. It does not refresh MCGLAW current-case selection, add
keyboard mappings/favorites, create a desktop shortcut or install other projects.
Optional metrics are disabled by default. Jesse's maintained launcher/metrics
behavior remains separate and unchanged.

Public launchers explicitly set `FOCUS_CONFIG_DIR` to XDG Focus storage. Without
that override, existing checkout `config.json`/`.pi/settings.json` remain supported
when present; otherwise XDG storage is used. No migration or deletion occurs. New
installations ship no model, reasoning or general Pi preference defaults. Missing
app overrides inherit the user's live Pi settings/native behavior. Reads, refresh,
launch and unrelated Settings saves never seed preferences. Explicit model-only
saves retain reasoning inheritance. Credentials always remain with Pi. Existing
standalone XDG preferences are unaffected; no paths or preferences are migrated.
The private Agent workspace enables skill-command expansion because the fixed
workflow invokes `/skill:`; compaction and retry policy remain inherited.

Embedded resources live in `focus/agent_resources`, not developer `.pi`. Every new
session stages the same application-owned neutral method: prompt, canonical skill,
record extension, explicit follow-up bridge and answer protocol, with selected model
settings in a private disposable workspace. No private/bundled practice profile,
legacy prompt field or preparation metadata supplies instructions. Coding agents opened
in the source checkout retain their normal coding prompt and tools. Embedded
sessions retain exactly `read,focus_record,submit_focus_answer`, guarded text-only
reads, answer artifacts, explicit follow-ups, cleanup and `--no-session`.

Edit source with any coding agent/editor; restart Focus to load changes. Keep Git:

```sh
cd "$HOME/Focus"
git status --short
git diff
scripts/focus-env check
scripts/focus-env run focus
scripts/focus-env sync --dev       # explicitly provision tests
scripts/focus-env run pytest -q
scripts/focus-env run python -m compileall -q focus scripts tests
# After intentionally editing dependency declarations/lockfile:
scripts/focus-env sync             # locked editable sync; excludes dev by default
```

`run` never provisions; `sync --dev` explicitly adds the dev dependency group.
Do not create `.venv` in the source. Private preferences/case materials are not
Git source. See the README's separate maintained-runtime instructions for Jesse's
sibling UvEnvironments workflow; that repository is not a public dependency.

## Removal

For a fresh reinstall, use `focus-uninstall --purge` as in the README and press **Enter** once after reviewing the preview, or **Ctrl+C** to cancel. If an earlier uninstall already removed that command, finish with the retained engine:

```sh
/usr/bin/python3 -I "${XDG_DATA_HOME:-$HOME/.local/share}/focus/installer/focus_maintenance.py" uninstall --purge
```

Then rerun the ordinary install command.

Close Focus and its embedded sessions yourself; the uninstaller never kills them.
Always preview:

```sh
focus-uninstall --dry-run
focus-uninstall
focus-uninstall --purge --dry-run
focus-uninstall --purge
# Separately requested shared-tool cleanup:
focus-uninstall --purge --cleanup-packages --cleanup-pi
```

Normal removal deletes owned commands, entry/icons, environment, private managed
Python/tools and disposable cache, preserving source, settings and maintenance
receipt/logs. Purge includes installer-created source, owned Focus settings, maintenance and
receipt/logs in the same preview and Enter confirmation. No path entry is required. It reports
modified/untracked/ignored files, additional branches and commits not represented
by remote refs before source deletion. Pre-existing settings are not owned and are
retained. Changed installed files, malformed receipts, symlinked roots or foreign
ownership fail closed. Recursive deletion does not follow symlinks; recognized
record/document layouts block purge even if someone put a case inside the checkout.

Shared native packages remain by default. Optional cleanup considers only newly
introduced packages, previews removals, rejects transactions removing unrelated
packages, and never invokes autoremove. Unrecognized dnf removal tables fail closed.
Optional introduced Pi removal uses its official uninstaller; pre-existing Pi is
never removed. Introduced Node requires independent exact-path consent and a
no-active-Node-process check. Pi credentials/session stores are always retained by
these interfaces, even during tool cleanup. They may now serve unrelated coding
work. This version offers no credential-store deletion switch.

**Case bundles, source records, bookmarks and case-local saved answers are user
documents and are never removed by either removal mode.**
