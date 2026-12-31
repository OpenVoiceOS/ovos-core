# Skill installer
<!-- agent-hint
covers: how to install and uninstall skills and Python packages over the bus
source: ovos_core/skill_installer.py
generated: no
verify: python3 docs/check_examples.py
see: bus-events.md
-->

`SkillsStore` installs and uninstalls Python packages when a bus message asks for it. It refuses each request until you allow it.

## Example

Set this in `mycroft.conf`:

```json
{"skills": {"installer": {"allow_pip": true}}}
```

Then send a request:

```text
ovos.pip.install   data: {"packages": ["ovos-skill-hello-world"]}
```

## Steps

1. Set `skills.installer.allow_pip` to `true`. Each client of the bus can then install code.
2. Send one of the requests below.
3. Wait for the `.complete` or `.failed` reply.

## Requests

| Request | Data | Effect |
| :--- | :--- | :--- |
| `ovos.skills.install` | `url` | Installs a skill from a GitHub repository |
| `ovos.skills.uninstall` | `skill` | Uninstalls one package |
| `ovos.pip.install` | `packages` | Installs each package in order |
| `ovos.pip.uninstall` | `packages` | Uninstalls each package in order |

The reply topic is the request topic with `.complete` or `.failed`. A `.failed` reply has `error` and `detail`. `detail` holds the last 2000 characters of the output of pip, or nothing when pip did not run.

An `ovos.pip.*` request can name one service with `service_name`. The name of this service is `ovos_core`. It ignores a request for another service.

## Install from GitHub

The `url` must start with `https://github.com/`. The service asks the GitHub API for the repository. It refuses a repository that does not exist, or that has no `pyproject.toml`, `setup.cfg` or `setup.py`. It does not read the files. When GitHub does not answer, or answers with another error, it accepts the URL. Then it installs `git+<url>`.

## Uninstall

Send the name of the package, not the skill ID. The service replaces each `.` of `skill` with `-`, so a skill ID gives a wrong name.

Each name must be a bare distribution name: no version, extras, URL, path or option. A package that the constraints file names cannot be uninstalled. `ovos-core`, `ovos-utils`, `ovos-plugin-manager`, `ovos-config`, `ovos-bus-client` and `ovos-workshop` are also protected. When the service cannot read the whole constraints file, it refuses the request.

## pip and constraints

The service uses `uv pip` when `uv` is on the `PATH`, and `pip` otherwise. It installs with `-c` and the constraints file. The default is:

```text
https://raw.githubusercontent.com/OpenVoiceOS/ovos-releases/refs/heads/main/constraints-stable.txt
```

`skills.installer.constraints` takes another URL or a local path. A request fails when the service cannot reach the file. See [configuration](configuration.md#skill-installer) for the other keys.

After a successful request, the [skill manager](skill-manager.md#after-an-install) loads or unloads the skills.

## Errors

| Error | Value in `error` |
| :--- | :--- |
| `DISABLED` | `pip disabled in mycroft.conf` |
| `PIP_ERROR` | `error in pip subprocess` |
| `BAD_URL` | `skill url validation failed` |
| `NO_PKGS` | `no packages to install` |

An error in the uninstall of a skill can give the text of the exception in `error`.

## Run the installer alone

`ovos-skill-installer` runs the installer as its own process. Then start `ovos-core` with `--disable-installer`.

---
[← Converse, fallback and stop](converse-fallback.md) · [Home](index.md) · [Next →](bus-events.md)
