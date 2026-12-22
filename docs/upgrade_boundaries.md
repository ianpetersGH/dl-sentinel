# Upgrade verification boundaries

Deployment uploads require the existing deploy token and signed request. A
manifest SHA-256 detects changes to the uploaded bytes; it does not identify a
publisher by itself. Whoever authorizes an upload is authorizing the candidate
release to execute as the service account. Candidate validation is not an
operating-system sandbox for hostile code.

The running service uses its installed `tools/upgrade_install.py` to plan a
candidate. It does not import the candidate installer. Staging uses a new,
unpredictable directory for each request, leaving earlier reviewed candidates
intact. ZIP paths must be unambiguous, with no traversal, symlinks or duplicate
case-insensitive names. The archive is limited to 100 MiB, extracted bytes to
300 MiB, and entries to 20,000. Existing traversal defenses are retained; this
does not claim the previously rejected ZIP exploit was present.

Candidate `--check-config` runs in a separate process using installed Python
with isolated import settings and bytecode writes disabled. It receives a
temporary synthetic config: secret values retain their type and length, and
password hashes retain their format, while their contents are replaced. Its
working directory is temporary, standard input is closed, output is limited to
128 KiB, and wall time to 120 seconds. Only required Windows platform variables
are retained in its environment. Temporary configs are removed on successful
validation, exceptions, timeout and output overflow.

On Windows, validation is assigned to a job with one active process, a 512 MiB
process-memory limit and termination on job close. On POSIX it receives its own
process group, which is terminated at completion or timeout. On Windows a trusted
installed-Python entry gate waits on a private stdin pipe until job assignment
succeeds, then closes stdin before executing candidate code. Assignment failure
closes the gate and terminates the child without an unconfined retry. These are
resource and lifetime guards, not a claim that
malicious code cannot escape them. The child retains the service account's file
and network access and could independently read files that account can read.
The installed dependency set is used for this early config check; the packaged
interpreter and dependency inventory are separately exercised in Windows CI.

The service stores an inventory digest of every extracted file and directory.
It checks the original archive and extracted inventory before and after
validation and again before accepting apply. A trusted bootstrap copied from
the installed code and interpreter runs from a unique directory under preserved
`updater/`, outside the paths replaced by the upgrade. The existing scheduled-task
launcher can invoke it without being reinstalled. It rechecks both archive and
tree before executing the candidate interpreter or updater. The candidate
updater checks again before importing its installer, during preflight, before
swapping files and before applying config patches. Extra files, missing files,
changed bytes and symlinks cause refusal. These checks detect changes between
steps; they do not provide a filesystem snapshot or exclude a concurrent writer
with the same privileges.

Valid-length secret replacements are independently random synthetic values;
one validation pass retains equality between repeated credentials and keeps
distinct API/deploy tokens distinct, including named tokens. Whitespace and
length are retained so blank/short credentials remain invalid. Password hashes
keep their algorithm metadata and separators, with synthetic salt/digest text.
No replacement is derived by hashing an original secret.

Requests report `planner`, `bootstrap`, `trust` and `sandbox` provenance. Config
values in the request are removed atomically even when task launch, bootstrap
verification or installer import fails. The journal and archive remain available
for diagnosis. Trusted bootstrap runtime copies contain code, not request config
values; they remain under `updater/` for diagnosis and are not rollback payloads.
An operating-system failure that prevents both rewriting and deleting a request
can also prevent cleanup; it is reported as a failure, not a successful scrub.

An upgrade initiated by a 2.15 server still uses that server's older validation
and direct candidate launch. The new updater derives an inventory from the
authenticated archive and checks the extracted tree before further installer
execution, but cannot retroactively add an installed bootstrap before the
candidate entry point that the old server already launched. This first-upgrade
trust boundary is explicit. Upgrades initiated by the new server use the full
installed-bootstrap path. The disposable Windows harness must exercise both
the 2.15-source transition and subsequent upgrade/rollback paths.

The old staging import creates an installer bytecode cache. For a legacy request
without a tree digest, the new entry point first verifies the archive checksum,
deletes only extra `__pycache__/*.cpython-*.pyc` files paired with archived Python
sources, then verifies the complete remaining tree against the archive. Caches
are removed, never trusted or ignored during verification; modified sources and
other added files still fail. New requests cannot use this compatibility cleanup.
Candidate `--check-config` disables cache writes before importing the application,
including when an old server invokes it without `-B`.

## Windows launchers and optional offline backups

The foreground and newly generated boot launchers use UTF-8 explicitly, including
the foreground log mirror. The application also configures Windows stdout and
stderr as UTF-8, so the already installed, preserved boot wrapper gains readable
redirected output without being replaced or reinstalled.

STOP no longer terminates every process that happens to use port 8090. It checks
the listener's executable image against this install's embedded Python, its
entry-point command and creation time, then repeats the identity check before
termination. Another program using even that same Python is refused. New absolute
script paths and the exact older generated boot command are supported; an unknown
command must be stopped through its own process controls. The identity recheck
detects observed PID replacement; it is not a kernel handle lock against an
adversarial PID race. The launcher does not stop unrelated scheduled tasks.

The optional offline `upgrade_install.py --backup-db` uses SQLite's backup API
and verifies the resulting database, preserving committed WAL frames. It refuses
an existing backup directory instead of overwriting a prior restore point, and a
failed database backup prevents the code swap. The online updater already used
a SQLite backup; this closes the separate optional offline-copy gap.

## Disposable Windows qualification

The guarded GitHub-hosted harness keeps scheduling disabled throughout and uses
only a synthetic, unmonitored TEST-NET device. It builds a throwaway candidate
that pauses after the file swap, kills its real bootstrap and updater processes,
and recovers through the same copied runtime layout as the interactive recovery
launcher. It checks previous-build health, interrupted journal and backup
preservation, and removal of stale request values and validation config copies.
Explicit recovery scrubs the killed request only after acquiring the updater
process lock. Abrupt termination itself cannot run a cleanup finally block.

The harness also starts a foreign listener with the installed Python image and
requires STOP to leave it alive, verifies STOP can stop the real scratch service,
and runs the shipped log mirror with non-ASCII UTF-8 text. These checks execute
real Windows processes; unit tests alone do not qualify their OS behavior.

`--baseline-package` requires a separately verified v2.15.0 build. Set
DL_SENTINEL_BASELINE_SHA256 and DL_SENTINEL_BASELINE_COMMIT from a trusted
record of its digest and embedded commit. The standard drill uses only
synthetic installations built from the checkout. A supplied legacy package
has its config overwritten with synthetic data and any bundled
database is removed before the first startup. The historical interpreter/Expat
versions are recorded without claiming they meet the new inventory or parser
requirements. After upgrade, health, runtime inventory and parser checks use
the shipped current interpreter, including after rollback and crash recovery.
