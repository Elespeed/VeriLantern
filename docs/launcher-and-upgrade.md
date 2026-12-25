# Elantio launcher and project upgrades

Elantio keeps a launcher and a shared pool per host. On Windows the default
home is `%LOCALAPPDATA%\Elantio`. On Linux it is
`~/.local/share/elantio`. Set `ELANTIO_HOME` to use another local directory.

- `bin/` contains the launcher shim. Add the directory to your user PATH once
  and keep the Python environment used to install it available.
- `kernels/<software_version>-<first-12-commit-characters>/` contains verified
  release contents, including the kernel's Skills when the release bundles them.
  Repositories share that directory on the same host.
- `registry.json` records the full commit, software version, release origin,
  package SHA-256, release status, verification status and installation time.
  Elantio also checks the installed tree digest before dispatch.

After `elantio update` creates `elantio.cmd`, Windows users can add the
reported `path_entry` via **Edit environment variables for your account** and
open a new PowerShell session. For the current session only, use
`$env:Path = "<path_entry>;$env:Path"`. On Linux, add
`export PATH="${ELANTIO_HOME:-$HOME/.local/share/elantio}/bin:$PATH"` to your
shell startup file. Verify discovery with `Get-Command elantio` or
`command -v elantio`.

## Configure releases and update the host

Populate `trust.json` in the launcher home from an independently authenticated
release manifest. A `releases` entry has these fields.

| Field | Value |
| --- | --- |
| `software_version` | Release label such as `0.2.0-candidate` |
| `commit_sha` | Full lowercase 40-character Git commit |
| `source_origin` | Official Elantio or legacy VeriLantern GitHub origin |
| `digest_sha256` | Lowercase SHA-256 of the release ZIP |
| `release_status` | `official` or `candidate` |
| `url` | Optional HTTPS ZIP URL for host downloads |
| `default` | Set to `true` on the one release chosen by bare `update` |
| `launcher` | Set to `true` to also activate this release as the host launcher |

A release ZIP contains `src/elantio/` at its root. To build a standard ZIP
with the complete Skills and documentation, run the following from a clean
release checkout with the package importable. Place the output outside the
checkout so repeated builds start from a clean tree.

```python
import json
from pathlib import Path
from elantio.core.launcher import build_release

record = build_release(Path.cwd(), Path("../elantio-release.zip"),
                       software_version="0.2.0-candidate")
print(json.dumps(record, indent=2))
```

The builder uses the exact Git commit's file contents and writes the package
SHA-256 into the release record. Authenticate the record before adding it to
`trust.json`. Trust is explicit per package. Elantio accepts files
through `elantio update --from-source PATH` only when the ZIP matches one
trusted entry. The launcher uses the existing Python environment and its
dependencies. When replacing the launcher, it probes the new entry point
before atomically publishing the registry and keeps the previous registry for
recovery.

Optionally add `"index": {"url": "...", "digest_sha256": "..."}` in
`trust.json` to load a pinned HTTPS release-index snapshot with a `releases`
array. Configure its digest through the same independent channel. A verified
index is cached for one hour and can be used during an outage. Release checks
and downloads use a bounded network timeout. Ordinary project commands run
from the installed pool and perform no update checks.

## Pin and migrate a project

```text
elantio version --format json
elantio versions
elantio update --check
elantio update --from-source /path/to/release.zip
elantio upgrade --repo /path/to/project --to-commit FULL_SHA --dry-run
elantio upgrade --repo /path/to/project --to-commit FULL_SHA --confirm
elantio rollback --repo /path/to/project --dry-run
elantio rollback --repo /path/to/project --confirm
```

`update` changes the host pool. `upgrade` changes the project's exact kernel
pin and, when necessary, migrates project metadata. If a display version
matches several installed kernels, select the full commit. A missing or
corrupt pinned kernel stops dispatch and identifies the pool problem.

The installation `schema_version` is an integer and evolves separately from
the kernel's `software_version`. Schema 2 copies legacy managed metadata into
`.elantio/`, including the early managed layout with no installation record
and the installer candidate layout with a manifest. Project and task
documents, policies, evidence, and audit records are copied byte for byte.
The upgrade writes a current pin, updates the owned bootstrap and ignore
blocks, and copies a portable legacy TOML to `elantio.toml`. A legacy TOML
containing detected machine-local paths or credentials blocks migration until
those settings have been moved to local configuration. Machine-specific
installation data and the original manifest when redaction is needed are
saved under `.elantio/local/`. The source `.verilantern/` stays available
alongside the migrated records.

Both project mutations require `--confirm`. Dry runs read files and validate
the plan without creating locks, journals, caches, or directories. A mutation
holds the worktree's bootstrap lock, refuses conflicting destinations and
active leases, checks the external workspace's worktree ownership, and rejects
symlinks, junctions, and unsafe path components. Release active leases through
the owning workflow before migrating. Upgrade verifies the resulting files
and exact pin. It keeps a timestamped transaction journal under
`.elantio/local/migration-backups/`.

Rollback restores only files that still match the migration's output and
reports modified files it preserved. It leaves new user files in place. A
modified current or legacy pin is a rollback conflict. Roll back the latest
migration first. The completed rollback journal is archived under
`elantio-migration-backups/` in the worktree's Git metadata. If user changes
keep `.elantio/` present after a legacy rollback, the result reports
`remaining_current_metadata`. The legacy manifest remains authoritative
after rollback. After a process interruption that prevents automatic
recovery, use `elantio rollback --confirm` to recover the pending journal.
No migration command uses Git reset or clean.
