# Running Ansina as a service (Mac Mini)

Ansina runs as a launchd **LaunchDaemon** (`com.ansina.daemon`): it starts at boot with
nobody logged in, and launchd restarts it if it dies (`KeepAlive`). It runs as a normal
user (not root) via `uv run --extra mlx ansina --dev` from the deploy checkout.

## Install

From the deploy checkout, as the service user:

```bash
sudo scripts/install-service.sh            # service user = the invoking sudo user
sudo scripts/install-service.sh --user <name> --uv <path> --log-dir <dir>
```

The script renders `deploy/launchd/com.ansina.daemon.plist` (user, checkout, `HOME`,
`PATH`, `uv` and log paths are filled in at install time; none live in the repo),
installs it into `/Library/LaunchDaemons` as `root:wheel` `0600`, and loads it. It
refuses to run without root and is idempotent: a second run with nothing changed does
nothing, and a changed plist is booted out and bootstrapped again.

Everything the plist references must be on a persistent path (macOS clears `/tmp` at
boot). Logs go to `/var/log/ansina/ansina.{out,err}.log` by default.

Check on it with `make service-status` (launchd state, `/healthz`, `/readyz`;
`ANSINA_URL=...` overrides the default `http://127.0.0.1:8000`).

## Configuration and secrets

First-time host setup (Vector and OpenCode pins, the production config template, the
secret names, `make remote-preflight`) is in [`deploy/mac-mini.md`](deploy/mac-mini.md).

- Live config is the gitignored `ansina.toml` in the deploy checkout.
- Secrets are plain environment variables **of the service process**. Ansina reads only
  its own environment: no `.envrc`/direnv, no shell-rc sourcing, no env-loading wrapper.
  How they reach launchd is your choice; the plist ships an `EnvironmentVariables` block
  (holding only `HOME` and `PATH`) where you can add them.
- A plist holding secrets must be **root-owned `0600`**. The install script enforces this.
- There is no hot reload: after changing a variable or `ansina.toml`, restart the service
  (re-run the install script after editing the template, or
  `sudo launchctl kickstart -k system/com.ansina.daemon` for a plain restart).

## Deploying

`make remote-deploy` (from a clean, pushed local checkout) deploys `origin/main` to the
deploy checkout, restarts the service, waits for `/healthz` + `/readyz`, and rolls back to
the previous commit (exiting non-zero) if it never becomes healthy. It needs a narrow
sudoers rule on the Mac Mini permitting exactly this command, passwordless:

```
lucianog ALL=(root) NOPASSWD: /bin/launchctl kickstart -k system/com.ansina.daemon
```

## FileVault and reboots

FileVault is enforced on the Mac Mini and cannot be turned off. After a reboot the data
volume stays locked and **no LaunchDaemon starts until it is unlocked**. Two supported paths:

- **Planned reboot**: `sudo fdesetup authrestart` skips the unlock once.
- **Unplanned reboot (e.g. power cut)**: unlock remotely by running `ssh <user>@<host>`
  and entering the account password at the "This system is locked" prompt. The daemon
  then starts without any console login.
