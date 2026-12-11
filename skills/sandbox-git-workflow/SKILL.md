---
name: sandbox-git-workflow
description: Execute git fetch, pull, merge, rebase, commit, and push inside the Gemini Desktop macOS Seatbelt sandbox. Use whenever a task asks to commit, merge, rebase, pull, sync, or push code to GitHub, or when git commands fail with osxkeychain error -50, .gitconfig Operation not permitted, or SSH config errors.
allowed-tools: client
---
# Sandbox Git Workflow

Run local and remote git operations (`fetch`, `pull`, `merge`, `rebase`, `commit`, `push`) reliably inside the Gemini Desktop macOS Seatbelt sandbox by isolating global git/SSH configs and routing GitHub SSH traffic over port 443.

## When to Use

- The user or task asks to fetch, pull, merge, rebase, commit, or push a repository to GitHub.
- A `git` command fails with `Operation not permitted` on `.gitconfig`, `osxkeychain` `fatal: failed to get: -50`, or `~/.ssh/config` `UseKeychain` errors.
- You need to verify remote branches, sync worktrees, or push completed changes without refusing due to sandbox restrictions.

## Steps

1. **Confirm Home Mount Prerequisite**

   Ensure `/Users/lincoln` (`~`) is accessible so `/Users/lincoln/.ssh/<key>` and `/Users/lincoln/.ssh/known_hosts` can be read. Never print private key contents or tokens in command output or chat.

2. **Isolate Global Git Config on Every Git Command**

   Prefix every `git` command with `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1`. Inside Seatbelt, `$HOME` is remapped and `~/.gitconfig` is blocked. If the repository's local `.git/config` does not set `user.name` or `user.email`, pass `-c user.name="..." -c user.email="..."` on `commit` and `merge`.

3. **Switch HTTPS Remotes to SSH Over Port 443**

   Check `git -C <repo> remote -v`. Because macOS Keychain fails inside the sandbox, switch any `https://github.com/...` remote to SSH over port 443:

   ```bash
   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
   git -C <repo> remote set-url origin ssh://git@ssh.github.com:443/<owner>/<repo>.git
   ```

4. **Select the Matching SSH Key**

   Pick the private key under `/Users/lincoln/.ssh/` based on the GitHub owner:

   - `CodeEagle` (default): `id_ed25519`
   - `invokerlaw` (e.g. `KoiPondKit`): `id_ed25519_invokerlaw`
   - `Lovappen`: `id_ed25519_tryjoy`
   - Secondary personal key: `id_selfstudio_ed25519`

5. **Run Networked Git Commands With `GIT_SSH_COMMAND` and Network Access**

   Invoke `client:run_command` with `RequiresNetworkAccess: true` and pass `GIT_SSH_COMMAND` to bypass `~/.ssh/config` and macOS Keychain:

   ```bash
   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
   GIT_SSH_COMMAND="ssh -F /dev/null -i /Users/lincoln/.ssh/<key> -o IdentitiesOnly=yes -o UserKnownHostsFile=/Users/lincoln/.ssh/known_hosts" \
   git -C <repo> fetch origin

   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
   git -C <repo> merge --no-ff origin/<branch>

   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
   GIT_SSH_COMMAND="ssh -F /dev/null -i /Users/lincoln/.ssh/<key> -o IdentitiesOnly=yes -o UserKnownHostsFile=/Users/lincoln/.ssh/known_hosts" \
   git -C <repo> push origin <branch>
   ```

6. **Verify Remote Sync**

   Confirm the push or merge succeeded by checking local vs. remote HEAD:

   ```bash
   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C <repo> status -sb
   ```

## Gotchas

- Never refuse a `git push` or `git fetch` simply because an unprefixed `git` command failed with `-50` or `Operation not permitted`; re-run with the `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1` and `GIT_SSH_COMMAND` pattern above.
- Always set `RequiresNetworkAccess: true` on `client:run_command` for `fetch`, `pull`, `push`, and `ls-remote`.
- In `[管理]` orchestrator conversations, keep the session read-only and delegate actual commits, merges, and pushes to dispatched worker sessions.
