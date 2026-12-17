# Dot for Paseo (Paseo plugin)

[한국어](README.ko.md) | [Overview](../README.md)

This plugin adds a chat provider called `dot-for-paseo` to Paseo. It starts the Dot ACP adapter from your own Python environment.

If you ran the installer, open a new **Dot for Paseo** chat. For changes and tests, describe the change in one plain sentence (direct work mode, see [coding tasks](../docs/CODING.md)); the older `/code` command is the alternative and needs a different bridge setup. Every send always asks before sending, even with `confirm` off.

## What you need

- A Dot virtual environment (Python 3.11 or later) and the `chat.toml` that `init` made (you need the full paths to the venv's `python.exe` and `chat.toml`)
- Paseo 0.21.5 or later

## Install and configure

Paseo plugins run without a sandbox. Plugin code runs with the same rights as the user who runs the Paseo daemon. Install only code you trust.

### 1. [Paseo] Enable plugins

In Paseo **Settings**, open the **Plugins** screen and turn on **Enable plugins**. This global switch (`pluginsEnabled`) turns on every plugin on that daemon, not only this one.

### 2. [PowerShell] Install the plugin

Run these commands from the repository folder. No separate build is needed.

```
paseo.cmd plugin install (Resolve-Path .\paseo-plugin).Path
paseo.cmd plugin ls
```

Look for `dot-for-paseo`. Check for `running` after saving your settings in the next step.

### 3. [Paseo] Fill in the three settings

If you ran the installer, leave both `python` and `config` blank. The plugin reads `python`, `config` and `lang` from `%LOCALAPPDATA%\DotForPaseo\paseo.json`. In this case either the file or the screen can enable `confirm`. If you enter either path, only the four on-screen settings apply.

In Paseo, open **Settings, Plugins**, find **Dot for Paseo**, and open its settings. Fill in these three settings. The fourth, `confirm`, is optional:

| Setting  | Value                                                  |
| -------- | ------------------------------------------------------ |
| `python` | Full path to `python.exe` in the Dot venv              |
| `config` | Full path to the `chat.toml` that `init` made          |
| `lang`   | `ko` or `en` (the default is `en`)                     |
| `confirm` | Off (default) or on. Off: a question that passes the checks goes straight to Dot. On: a confirmation window opens before every send. |

Type each path without quotes and press **Save**.

With manual setup, a path error names the invalid fields without showing the values. Check both paths.

### 4. [Paseo] Start a new chat

In Paseo, start a new chat and choose the provider **Dot for Paseo** (`dot-for-paseo`). The provider name is shown in English (`Dot for Paseo`). A saved change applies to the next new session.

For your first question and the send check, see the [account connection guide](../docs/CONNECT.md).

## Remove

In PowerShell, run:

```
paseo.cmd plugin remove dot-for-paseo
```

This removes the plugin and its saved UI settings. Your source folder, virtual environment, bridge settings and account connection remain.

## What it runs

The plugin runs this command without a shell. With `confirm` on it appends `--confirm`.

```
<python> -I -m dot_bridge.paseo_acp --config <config> --lang <lang> --chat-only
```

- It removes `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP` and `PYTHONUSERBASE` from the default environment Paseo gives it. It removes them again from the session environment that Paseo adds when a chat opens. The real guard is `python -I`, which makes Python ignore these variables.
- The plugin does not read your `chat.toml`.
- The plugin reads its settings again for every new chat session.
- If Dot cannot start, you see one fixed message. It never shows your paths.

## Paseo tools are not passed to Dot

Paseo's plugin API has no switch that keeps MCP tools away from a provider, so the plugin blocks them in two ways. It sends an empty `mcpServers` list when a chat opens, and the Dot ACP adapter never reads the `mcpServers` list in `session/new`.

## For developers

Node.js 22.6 or later and npm are needed only here. Paseo bundles the TypeScript files itself. `node_modules` is used only for the type check and the tests.

```
cd paseo-plugin
npm ci
npm run typecheck
npm test
```
