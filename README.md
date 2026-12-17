# Focus

<img src="focus.svg" alt="Focus icon" width="128" align="right">

A Linux desktop app for reading and researching court records.
Reads record bundles prepared by [RecordPrep](https://github.com/jessemcg/record-prep)
and uses the [Pi coding agent](https://github.com/earendil-works/pi/tree/main/packages/coding-agent)
for AI questions.

- Browse transcripts and page images with bookmarks, search, and citation navigation.
- Read hearing, report, motion-paper, and minute-order summaries alongside the record.
- Ask AI questions, follow up, and jump from quoted text back to the source.
- Save answers with each case for later reference.

## Install

Focus is intentionally distributed as source rather than a Flatpak or Debian package
so that it can be easily modified by a coding agent.
The installer has been tested with Ubuntu and Fedora.

With `curl` installed, run as your normal user—not with sudo:

```bash
curl -fsSL https://raw.githubusercontent.com/jessemcg/focus/main/scripts/install-bootstrap.sh | bash
```

Installs the latest `main` code into `~/Focus` and asks before installing missing
dependencies. Focus installs fully without Pi or an AI account.

After confirming Focus is installed, setup offers to install Pi if it is missing.
Press Enter to continue with Pi or type `skip` to finish. For AI features, open Pi
and use `/login` to enter an API key or sign in. Then select an available model in
**Settings** in Focus. AI usage may incur provider charges.

[Installation options, troubleshooting, and removal](docs/source-install.md)

## Update

In **Settings → App updates**, choose **Update** to check GitHub without closing the app. If a compatible update is available, choose **Update and restart** after finishing your work. For older installations and interrupted updates, see [source installation](docs/source-install.md#update-the-public-installation).

## Uninstall

### Uninstall Focus

Close Focus, then run:

```bash
"$HOME/.local/bin/focus-uninstall" --purge
```

Review what will be deleted, then press **Enter** once to uninstall (or **Ctrl+C** to cancel). No paths to type. Pi, shared packages and external case documents stay. Then use **Install** to fetch the current `main`. If you already ran the old uninstall command, see [removal](docs/source-install.md#removal).

### Uninstall Pi

Run its official installer and choose **Uninstall Pi**:

```bash
curl -fsSL https://pi.dev/install.sh | sh
```

Pi may also serve other apps; removing it disables their Pi features, including
Focus's AI questions. Pi credentials and saved sessions are retained.

## Get started

Launch **Focus**, click **Open Case…**, and select a RecordPrep case bundle.

- Browse the record or choose a summary in **Case Tools**.
- Choose **Case Overview → Make visual** for an [interactive overview](docs/case-visual.md).
- In **Agent Q&A**, click quoted words for Find or a badge for the earliest Find match of that type. Formatting, numbers and partial words may differ. Check the original passage for meaning and speaker. [Match limits and page breaks](docs/research-method.md#quotation-badges)

## License

See [LICENSE](LICENSE).

**Recommended Agent model:** the latest DeepSeek Flash model via the Fireworks API.
