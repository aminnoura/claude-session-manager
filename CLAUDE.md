# CLAUDE.md

Read `README.md` first. It describes the app (supporting both Claude Code and Antigravity), its security model, and the macOS + Ubuntu setup procedures.

- When asked to "set this up" or "install it" on Linux or macOS, follow the quick start and then the matching setup section in `README.md`, step by step. Verify each step before moving on.
- Ask the user before any `sudo` command, and before changing `/etc/systemd/logind.conf`.
- Never commit `.token`. Never print the token anywhere except in the final link you hand to the user.
- Never expose the server publicly: no `0.0.0.0` plus port forwarding, and no bare `trycloudflare.com` tunnels. Anyone with access can run commands on the host through the chat endpoint.
- The code is standard-library Python only. Do not add dependencies.
