# Agent Session Manager

Browse and continue your **Claude Code** and **Antigravity (`agy`)** sessions from your phone. A small web app that runs on your own Mac or Linux computer.

<p>
  <img src="docs/home.png" width="250" alt="Home screen with pinned and recent sessions from both agents">
  <img src="docs/conversation.png" width="250" alt="A Claude conversation with tool calls and a message box">
  <img src="docs/project.png" width="250" alt="The sessions of one project, with Claude and Antigravity tabs">
</p>

The screenshots use made-up data.

It needs only Python 3.9 or later and the `claude` and/or `agy` command-line tools. There are no packages to install.

> [!WARNING]
> **Anyone who can reach the app and has its token can run commands on your computer.** It starts coding agents, including in modes that skip approval. Don't forward its port on a router or put it on a public URL. To use it from your phone, set up [Tailscale](#setup-on-macos), which keeps it private to your own devices.

## Quick start

```sh
git clone https://github.com/aminnoura/claude-session-manager.git ~/claude-session-manager
cd ~/claude-session-manager
python3 server.py
```

Open the link it prints. It works on this computer only, until you set up remote access for [macOS](#setup-on-macos) or [Ubuntu](#setup-on-ubuntu).

## Features

- Lists every project from `~/.claude/projects` and `~/.gemini/antigravity/conversation_summaries.db`.
- Inside each project, provides **separate tabs** for **Claude** and **Antigravity** sessions, with provider-specific models, execution/permission modes, and slash commands.
- Shows a session's conversation: user messages, assistant replies, tool calls/results, and edited files.
- Lets you continue an existing session or start a new one (text, images, and file attachments):
  - **Claude Code**: runs `claude -p --resume <session-id>` with `stream-json`.
  - **Antigravity**: runs `agy acp` (Agent Client Protocol), so approval requests and questions appear in the chat and wait for your answer. "Accept all file edits" covers edits inside the project folder for the rest of that reply.
  - Antigravity chats that belong to the **VS Code extension** are continued in a copy with the full history, because two programs writing to one conversation could damage it. A prompt that is already open in VS Code can only be answered there.
  - A reply that ends with an error shows **Retry** and **Retry with another model**.

- **Browse project files** (text, Markdown, images) from a project or a session's changed-files list.
- **Tags** on sessions, with a filter on Home, and **bulk actions** (mark read, pin, archive, delete).
- **Trash**: restore deleted Claude sessions and hidden Antigravity sessions (More → Trash).
- **Scheduled messages**: write a message, tap the clock, pick a time. The computer must be awake; a message is sent up to 2 hours late, then marked missed. It runs unattended in the permission mode you chose.
- **Continue in the other agent**: opens a new chat with the conversation attached (its last 60,000 characters).
- **Commit from the Git page**: choose files and write a message. It never pushes, and files that look like secrets start unselected.
- **Prompt history**: reuse any recent prompt from either agent.
- **Unread markers** for sessions that changed since you last opened them (stored per device).
- **Claude limits** (More): a backup model for when the main one is busy, and a spend cap per message.

Models: the Antigravity list comes live from `agy models` (cached for 10 minutes; "Refresh model list" in the picker reloads it). The Claude list is `CLAUDE_MODELS` in `index.html`; the "(latest)" entries are CLI aliases that follow new releases.

## Security

- The server listens on `127.0.0.1` by default, so other devices can't reach it directly.
- Opening `/?t=<token>` once signs a browser in with an HttpOnly cookie that lasts one year. The token is created on first run, saved in `.token` (ignored by git) and printed at startup.
- To sign out every device, delete `.token` and restart the server.
- Tailscale is the recommended way to connect from elsewhere. It is private to your own devices and gives you HTTPS.
- If you really need a public URL, use a Cloudflare Tunnel **with a Cloudflare Access policy** limited to your own email. Never use a bare `trycloudflare.com` tunnel.

## Setup on macOS

Do the [quick start](#quick-start) first, then stop the server with Ctrl-C.

### 1. Run it in the background

This installs a LaunchAgent that starts the server when you log in:

```sh
cd ~/claude-session-manager
mkdir -p ~/Library/LaunchAgents
sed -e "s|__REPO_DIR__|$PWD|g" -e "s|__HOME__|$HOME|g" deploy/com.claude-sessions.plist \
  > ~/Library/LaunchAgents/com.claude-sessions.server.plist
launchctl load -w ~/Library/LaunchAgents/com.claude-sessions.server.plist
```

Logs: `tail -f ~/Library/Logs/claude-sessions.log ~/Library/Logs/claude-sessions.err`

### 2. Connect with Tailscale

Install the Tailscale app on the Mac and on your phone, and sign in to the **same** account on both. Then share the port with your own devices:

```sh
tailscale serve --bg 8787
tailscale serve status
```

### 3. Open it on your phone

Print the link, then open it on your phone once. After that, the address works without the token.

```sh
echo "https://$(tailscale status --json | python3 -c 'import sys,json;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')/?t=$(cat ~/claude-session-manager/.token)"
```

The Mac has to be awake. Turn on **Prevent automatic sleeping when the display is off** in the Battery or Energy settings, or run `caffeinate -s`.

## Setup on Ubuntu

Do the [quick start](#quick-start) first, then stop the server with Ctrl-C.

### 1. Run it in the background

```sh
mkdir -p ~/.config/systemd/user
cp ~/claude-session-manager/deploy/claude-sessions.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-sessions
loginctl enable-linger "$USER"        # keep running when logged out and after a reboot
systemctl --user status claude-sessions --no-pager
```

If you cloned to another folder, change `ExecStart` in the service file.

Logs: `journalctl --user -u claude-sessions -f`

### 2. Connect with Tailscale

```sh
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up                      # prints a login link: open it and sign in
sudo tailscale serve --bg 8787         # HTTPS, for your own devices only
tailscale serve status                 # shows https://<machine>.<tailnet>.ts.net
```

Install the Tailscale app on your phone and sign in to the **same** account.

### 3. Open it on your phone

Print the link, then open it on your phone once. After that, the address works without the token.

```sh
echo "https://$(tailscale status --json | python3 -c 'import sys,json;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')/?t=$(cat ~/claude-session-manager/.token)"
```

### 4. Optional: keep a laptop awake with the lid closed

In `/etc/systemd/logind.conf`, set:

```
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
```

```sh
sudo systemctl restart systemd-logind
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing'
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-battery-type 'nothing'
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8787` | Port to listen on |
| `HOST` | `127.0.0.1` | Address to listen on. `0.0.0.0` opens it to your whole network over plain HTTP, so use that only on a network you trust |

## Updating

- **macOS:** `git pull && launchctl kickstart -k "gui/$(id -u)/com.claude-sessions.server"`
- **Ubuntu:** `git pull && systemctl --user restart claude-sessions`

Restarting stops any reply that is still being written.

## Troubleshooting

- **401 page:** the token or cookie is missing or wrong. Open the `?t=` link again.
- **Chat fails or the CLI isn't found:** run `which claude` or `which agy`, and check that you are signed in. The background service has its own `PATH`, set in the files in `deploy/`.
- **Can't reach it from the phone:** run `tailscale status` on the computer, check that the phone is connected, run `tailscale serve status`, and check that the service is running.
- **Tailscale says HTTPS isn't enabled:** turn on MagicDNS and HTTPS certificates on the DNS page of the Tailscale admin console.
- **Empty project list:** there are no sessions on this computer yet. The app reads `~/.claude/projects`, `~/.gemini/antigravity` and `~/.gemini/antigravity-cli`.

## Files

| File | Purpose |
|---|---|
| `server.py` | Web server and JSON API |
| `index.html` | The whole user interface |
| `deploy/` | Background service files for macOS and Ubuntu |

## Licence

[MIT](LICENSE). This is an unofficial project, not affiliated with Anthropic, Google or Tailscale.
