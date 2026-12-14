# Mac Mini production install

One-time setup to run Ansina on the Mac Mini (Apple M4) with the Heart, Brain,
telemetry shipping and OpenCode all on. Day-to-day operation (install the launchd job,
deploy, reboots) is in [`../service.md`](../service.md); this page covers what has to be
on the host first and the configuration it runs with.

Do these as the **service user**, from the deploy checkout.

## 1. Binaries

Both are external binaries Ansina shells out to. Install them to a persistent location
and note the absolute paths: the service's `PATH` holds only `uv`'s directory and the
system dirs, so a bare `vector`/`opencode` is not found under launchd.

**Vector, pinned to 0.45.x.** Later releases send a checksum header combination that
Cloudflare R2 rejects, so do not install "latest" or use Homebrew's current formula.

```bash
curl -L https://sh.vector.dev | VECTOR_VERSION=0.45.0 bash -s -- -y
~/.vector/bin/vector --version        # expect: vector 0.45.0
```

**OpenCode, v2 only.** The installer refuses to guess a version:

```bash
make opencode-install ARGS='--version <v2 release>'
~/.opencode/bin/opencode --version    # expect: opencode v2.<minor>.<patch>
```

## 2. Configuration

```bash
cp docs/deploy/mac-mini-production.toml ansina.toml    # gitignored
```

Replace every `CHANGE_ME`: the two binary paths, the bucket and R2 endpoint, and the
LiteLLM proxy URL and model ids (`[brain]` and `[opencode]`). Set
`required_version_prefix` to the exact version you installed to pin it.

The profile turns `[heart]`, `[brain]`, `[telemetry]` (+ `[telemetry.s3]`) and
`[opencode]` on, and `opencode_interventions` too: the Heart supervises OpenCode with
nudge, compact, pause intake and escalate, never cancelling a run (budget values are in
the profile). `escalate_to_brain` stays `false`, so an escalation is journaled as
declined and the Heart calls no Brain. `[opencode.agenda]`
and `[heart.tick] agenda_start` (the Heart starting each day's work inside an operator
work window) are off too; turning them on is covered in
[`../opencode.md`](../opencode.md) ("A day on the Mac Mini").

## 3. Secrets

The TOML holds no secret values (Ansina refuses a secret in the file). Put them in `.env`
in the deploy checkout:

```bash
cp .env.example .env && chmod 600 .env     # then fill in the values
```

| Variable | Purpose |
|---|---|
| `ANSINA_TELEMETRY__S3__ACCESS_KEY_ID` / `ANSINA_TELEMETRY__S3__SECRET_ACCESS_KEY` | bucket credentials (required) |
| `ANSINA_BRAIN__API_KEY` | LiteLLM proxy key for `[brain]` (at least 16 chars) |
| `ANSINA_OPENCODE__PROVIDER_API_KEY` | key OpenCode's own model uses, passed to its child as `LITELLM_API_KEY` |
| `ANSINA_SECURITY__ADMIN_USERNAME` / `ANSINA_SECURITY__API_TOKEN` | optional: provision a named Admin on first boot |
| `ANSINA_SECURITY__ENCRYPTION__KEY` | optional until a user enrolls TOTP |

The service sources `.env` with `/bin/sh`: no `export`, no spaces around `=`, and wrap
values containing anything but letters, digits or `._-` in single quotes (`$` is expanded
inside double quotes). Everything that is not a secret (URLs, model ids, bucket, flags)
belongs in `ansina.toml`. Generate token-shaped values with
`python -c "import secrets; print(secrets.token_urlsafe(32))"`.

## 4. Preflight

From your workstation, before starting the service:

```bash
make remote-preflight
```

It runs the daemon's real Vector and OpenCode `preflight()` against the deploy checkout
and prints a pass/fail per check, the external commands run (`vector validate`,
`opencode --version`) with exit codes, and a final verdict per
component. Exit status is non-zero if either is skipped. Without it a failed check is
only a logged skip and the service starts with the sidecar or executor missing.

It runs the way the service starts: a clean environment (`env -i`) with `HOME`, the
service `PATH` (so a bare `vector`/`opencode` that only resolves on your interactive
`PATH` fails here, as it would under launchd), then `.env`. Nothing from your ssh session
leaks in. Secret names are listed set/unset, never values. It judges the commit currently
deployed, so `make remote-deploy` first to check a newer one.

## 5. Start and verify

Install the service (`sudo scripts/install-service.sh`, see `service.md`; later changes to `.env` or `ansina.toml` need only a restart), then:

```bash
make service-status
```

Expect `/readyz` to report `heart`, `heart_tick` and `opencode` all true, and after a
minute or two telemetry objects under `host=mac-mini-m4/` (your `key_prefix` first) in
the bucket.
