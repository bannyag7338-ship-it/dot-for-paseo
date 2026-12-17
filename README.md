# Dot for Paseo

[한국어](README.ko.md) | [Connect an account](docs/CONNECT.md) | [Give Dot a coding task](docs/CODING.md)

Choose your ChatGPT Dot as an agent in Paseo. Ask questions, review code or request a tested change. This is an independent project, not an official OpenAI or Paseo product.

| Goal | How |
| --- | --- |
| Ask a question, research the public web or review pasted code | Open a new chat with **Dot for Paseo**. |
| Change code and run tests | [Approve coding and choose a folder](docs/CODING.md), then just say what to change in one sentence (Dot finds the files). The older `/code app:src/first.py -- Fix and test empty input` needs different settings and can not run on the same bridge. You get a diff and a test report. |
| Delegate from another AI | [Connect the local MCP server](#use-dot-from-other-ai-tools) to send work and retrieve results. |

## What you need

- A Windows PC with Python 3.11 or later, Git and Paseo 0.21.5 or later. Check that `paseo.cmd plugin ls` works in a normal PowerShell window. Turn on **Settings → Plugins → Enable plugins** in Paseo. This affects all installed plugins.
- A ChatGPT account with access to Dot and custom MCP servers. Connect only one bridge per account. If you already use one, [check your existing setup](docs/CONNECT.md#if-you-already-used-dot-with-another-bridge) first.
- A **fixed public HTTPS address** for the bridge on your PC. Set up your own tunnel. Changing the address breaks the connection. Forward only the public port shown by the installer. Never expose the admin port.

## Install and connect

### 1. Copy the callback address in ChatGPT

Open the screen for adding a custom MCP server (connector). Copy the callback address starting with `https://chatgpt.com/connector/oauth/`. Leave this screen open.

### 2. Install in a normal PowerShell window

Do not run as administrator.

```powershell
git clone https://github.com/bannyag7338-ship-it/dot-for-paseo.git
cd dot-for-paseo
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

1. Choose a language (`ko` or `en`), enter your public HTTPS address, then paste the callback. Type `y` to create the settings folder.
2. Press Enter at the automatic startup prompt to start the bridge now and every time you sign in. If you choose `n`, run the first command shown in another window and leave it open. The second command checks the settings.
3. Check that the plugin is running. If it fails, check **Enable plugins** and `paseo.cmd plugin ls`. The installer prints the connection details even if the plugin fails.
4. Point your tunnel at the address shown, for example `http://127.0.0.1:28765`. If you see a different port, use that number. Keep the installer window open.

The installer puts the virtual environment, bridge settings and plugin defaults in `%LOCALAPPDATA%\DotForPaseo`. Running it again keeps your existing `bridge.toml` and `chat.toml`. Keep the downloaded repository in place so Paseo can load the plugin.

### 3. Connect the server in ChatGPT

Fill in the screen from step 1 using the installer table. See [field values and callback checks](docs/CONNECT.md).

When **Connect dot-bridge** opens, check that the address bar shows your own HTTPS address. When you see **Owner key**, press Enter in the installer. Paste the key **only on that page** and select **Allow**. The clipboard clears the key after 30 seconds. Finish signing in within 5 minutes. Never send the key in a chat.

### 4. Send instructions to Dot in ChatGPT

Press Enter in the installer to copy the basic instructions. Send them once to **Dot in ChatGPT** on the connected account, not in Paseo. Check that Dot saved them, connected and created or found a subscription.

Copying coding approval is optional. Paste the basic instructions first. Press Enter to skip coding for now. You can copy the same text later from the [coding guide](docs/CODING.md).

### 5. Send your first question in Paseo

Start a new chat with **Dot for Paseo** and send `17+25? Answer with just the number.` A receipt starting with `bat_` followed by `42` confirms the connection. Leave the paths in [plugin settings](paseo-plugin/README.md) empty. The plugin reads them from the installer's `paseo.json`.

## Chat and coding

Ordinary questions go straight to Dot after local checks. To review each send, turn on `confirm` in plugin settings, select **Save** and open a new chat. Only **Send to Dot this once** sends the message. **Local preview only** and **Reject** do not. For multiple lines use `[dot]` on the first line and `[/dot]` on the last. Use `/status bat_...` in the same chat to check progress or retrieve a result.

Ordinary chat does not read your open folder. It sends your question, default instructions and the last successful exchange if it fits. Dot searches the public web only on request and reviews pasted code without running it. The bridge stores sent content in its job history. Checks for paths and secrets are incomplete. Send only text you can share.

[Coding requests](docs/CODING.md) always require confirmation. The bridge sends selected files from a commit. Dot edits and tests them in its own temporary environment. Review and apply the verified result yourself. Dot never writes changes to your PC automatically.

## Use Dot from other AI tools

Start the bridge and connect only trusted local tools. This MCP server reads `bridge.toml`, which holds the admin key. **There is no send confirmation dialog.** To register in Claude Code, run this in PowerShell:

```powershell
claude mcp add dot-bridge -- "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe" mcp-stdio --config "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
```

For other tools, register the executable and arguments below as a stdio server. If run directly, the command waits for input.

```powershell
& "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe" mcp-stdio --config "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
```

Send work with `dispatcher_enqueue_batch` and retrieve results with `dispatcher_get_batch`. Use `dispatcher_list_batches` to list jobs, `dispatcher_cancel_batch` to cancel and `dispatcher_list_subscriptions` to check subscriptions. For coding, follow [approval, file selection and MCP arguments](docs/CODING.md#use-dot-from-other-ai-tools).

## Manual install and troubleshooting

To skip the installer, follow [manual setup](docs/PASEO_SETUP.md) (Korean), [plugin installation](paseo-plugin/README.md) and [account connection](docs/CONNECT.md), in order. The connection guide also covers incorrect addresses, multiple accounts and missing replies.

## Remove

Check outstanding work first. To cancel a job, replace `bat_...` with its actual receipt. Stop any work already running in ChatGPT there too.

```powershell
$dot = "$env:LOCALAPPDATA\DotForPaseo\venv\Scripts\dot-bridge.exe"
$cfg = "$env:LOCALAPPDATA\DotForPaseo\config\bridge.toml"
& $dot status --config $cfg
& $dot cancel bat_... --config $cfg
```

Run `powershell -ExecutionPolicy Bypass -File .\uninstall.ps1` from the repository. This removes the scheduled task and plugin. The installation folder stays by default. Choosing `y` deletes it, including keys and job history. [Close the tunnel and disconnect ChatGPT](docs/CONNECT.md#disconnect) too.

## Try it without an account

Open [the offline preview](onboarding/index.html) in a browser on your PC. It does not change settings or send questions. `42` is a sample answer.
