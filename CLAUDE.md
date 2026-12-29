# safekeep

Timestamped snapshots of the files no package manager will put back. `backup run` copies a
config's sources into a new snapshot, and `restore` copies a snapshot's sources back with the
modes the destination could not keep. `docs/index.md` routes to the reference, which holds the
config schema, the manifest format and the reasoning behind each behavior.

## Two modules: the command tree, and the logic it calls

`src/safekeep/main.py` is the typer app. Each command resolves the config and hands the logic
typed parameters or a request dataclass, `BackupRequest` or `RestoreRequest`. A renamed flag then
fails mypy rather than a run. `src/safekeep/__init__.py` holds the logic and prints its output.
`tests/test_safekeep.py` is the one test module.

## The manifest is the only record of what a snapshot holds

- **A snapshot restores without the config that wrote it.** Whatever a restore needs goes in the
  manifest: sources, tags, kinds, modes, symlinks, and the home the snapshot was taken under. A
  restore by tag selects on the snapshot's tags, never the config's.
- **Modes travel in the manifest, not the copy.** The destination is typically SMB or DrvFs, which
  stores no Unix modes, so the backup writes with `--no-perms`. The manifest records each mode
  that deviates from `0644` or `0755`, and restore applies it. Tests call `flatten_modes` before a
  restore, because a local destination keeps modes and would hide a replay that does nothing.
- **`linked_from` records sharing that was observed.** `link_dest_flags` passes `--link-dest`
  only where `rsync --help` lists it. A destination can still refuse `link()`, as SMB can without
  a word: rsync copies the file in full, names nothing and exits 0. So `link_source_of` compares
  inodes after the copy, and a backup's output says what linking did only once `link_verdict`
  has read them.
- **One snapshot per run, named for the second it started, never pruned.** Two runs in one second
  share a name, and `merge_manifest` folds the second into the first. rsync never deletes, so a
  manifest naming only the second run would strand the first run's files.
- **A manifest key added later is read with a default.** Older snapshots lack it and are never
  rewritten. It also needs a row in `MANIFEST_MERGES` saying how a same-second run folds it, and
  every backup raises on a key without one.

## Every external effect has one door

Anything that leaves the process goes through one named function, and every caller uses it. That
function is where a timeout, an environment change or a test stub attaches, once. Each door lives
in `src/safekeep/__init__.py`, except the network's.

- **git** runs only through `run_git`. It strips every `GIT_*` variable, so a backup started
  from a hook lists the configured repo rather than the hook's. `git_ls_untracked` and
  `git_ls_ignored` call it, and each decides what a failure means for its own question.
- **rsync** copies only through `run_rsync_naming_files`, which backup and restore both reach.
  `rsync_help` is the one other rsync call: an option probe that copies nothing.
- **fzf** runs only through `fzf`, for the restore pickers.
- **The editor** runs only in `edit_config`.
- **The network** is reached only by pyselfupdate: the `update` command, and the once-a-day
  release check that `notify` runs on a terminal.

## The runtime dependencies are accepted, and this is what each reaches

safekeep reads every file its config names: shell and editor settings, credentials and untracked
work under the home. It also writes the destination, and on a restore the files it puts back. Any package it
imports runs in that process with that reach. The copying is rsync and the config is read with
stdlib `tomllib`, so three packages are all it declares. `uv.lock` pins the whole tree that the
suite runs against. An install from a release tag holds to that tag's lock, while an install from
a package index resolves each package afresh, within the floors in `pyproject.toml`.

- **typer**, with rich, pygments, markdown-it-py, mdurl, shellingham and annotated-doc beneath it.
  - *Reaches*: the process, and so every file above. None of it opens a socket.
  - *Gives*: the command tree, the help screens, completion and argument parsing. The stdlib
    `argparse` could parse, but would leave the help and the misplaced-option errors in
    `main.py` to be built by hand.
  - *Blast radius*: a malicious release could read or rewrite anything safekeep can, and
    send it anywhere this user's network allows. A defect shows as a wrong parse or a crash.
- **pyselfupdate**, with its `typer` extra.
  - *Reaches*: GitHub's releases API, once a day, only when stdout and stderr are both a
    terminal. On `safekeep update` it also runs git and uv, which fetch and reinstall safekeep. It is imported only for
    those two, so a piped or scripted run never loads it.
  - *Gives*: the update notice and the `update` command, with the install's own source and lock.
  - *Blast radius*: it chooses the code the next run executes, so a compromise of it, or of the
    release it is pointed at, is a compromise of safekeep. A defect fails the update and leaves the
    installed version in place.
- **pytermstyle**, held to a git tag in `[tool.uv.sources]`.
  - *Reaches*: the strings it is handed, the environment and the terminal's width. It has no
    dependencies, and opens no file or socket.
  - *Gives*: the color helpers that read `NO_COLOR` and the terminal, shared with sibling CLIs.
  - *Blast radius*: wrong or missing color. A change reaches safekeep only when the tag moves.

## A backup narrows, and a restore must be told

`backup run` with no selection copies every source. `--tag` and `--source` narrow it, so there is
no `--all` to forget, and a narrowed run writes a snapshot holding only what it collected. A run
that left a source out records its selection as `narrowed_to` in the manifest, because a short
source list alone could also mean a source was dropped from the config. A restore from a narrowed
newest snapshot ends by printing a restore for each selected source it lacks, from the newest
snapshot holding it, and exits 1. A manifest without the key predates it and might be narrowed, so it is read as
full for display but never ends that walk.

`--source` has one predicate, `source_selects`, for backup, restore, the check before either and
`snapshots show`. A path selects the source at it and those beneath it, and a bare word matches as
a substring. `snapshots show` shows one source, so it takes an exact match first and refuses a
needle that selects several, listing them.

`restore` requires `--all`, `--source` or `--tag` and never infers one. On a terminal with none,
it opens fzf pickers instead. A selection that matches nothing exits 1.

## Every command safekeep prints runs as printed

- A hint starts with `safekeep_for(config_path)`. That is bare `safekeep` when there is one
  config, `-c NAME` among several, and `-c PATH` for a config outside the config directory.
  Prose names a config by `config_handle`, the word `-c` takes, never by its file name, which
  `-c` would read as a path relative to the working directory.
- A printed restore is built by `restore_command`. It quotes each word alone, so a path under the
  home keeps an unquoted tilde.
- A label comes before its command, so the command ends the line and copies whole. A command
  that can outgrow the terminal, such as one `restore_command` builds, goes on its own line under
  its label through `print_hint`. `wrapped` breaks the prose at the width the terminal reports.
- Tests run what was printed. `printed`, `printed_after` and `printed_line_containing` parse a
  command out of the output, and the test executes it.
  `test_every_help_example_names_commands_and_flags_safekeep_has` runs every help example with
  `-h` appended.
- Errors go to stderr, prefixed `safekeep:`, and a miss exits 1. A usage error exits 2 and names
  the command that gets past it. In `main.py` it is `ctx.fail`. In `__init__.py` it prints its own
  `safekeep:` line to stderr and calls `sys.exit(2)`. An fzf preview pane shows stderr and a
  failed exit, so a command that doubles as a pane needs no exception.
- An option on the wrong side of a command word is caught before click parses: a verb's option
  before the verb by `Namespace.parse_args`, and a root option after the command by
  `InWorkflowOrder.parse_args`. A config name typed after `config show` or `config edit` is
  caught by `ConfigNamedBeforeIt`. Each prints the line with the option or name moved.

## Paths follow XDG, so a test that moves HOME unsets them

Configs live in `$XDG_CONFIG_HOME/safekeep`, falling back to `~/.config/safekeep`. The rehearsal
directory the help and hints name is `$XDG_CACHE_HOME/safekeep/rehearsal`. A test or sandbox that
moves `HOME` must also unset `XDG_CONFIG_HOME` and `XDG_CACHE_HOME`, or it reads and writes the
real ones. The autouse fixture `config_and_cache_follow_home` does this for the suite.

## Tests run safekeep the way a user does

`run_safekeep` invokes `python -m safekeep` as a subprocess and strips color from both streams.
Typer forces color whenever `GITHUB_ACTIONS` is set, so an assertion on raw output passes locally
and fails in CI. The suite writes two backups well inside one second, so tests separate them with
`age_todays_snapshot` or `earlier_run_today` rather than sleeping.

## A config key that changes meaning fails the run

An unknown key warns. A key in `RETIRED_KEYS` gets its own message. A key in `RENAMED_KEYS` is
fatal, because ignoring it would shrink the backup without a word.

## Release

python-semantic-release cuts releases from conventional commits on `main`. `task test` runs the
suite, `task lint` runs ruff and mypy, and `task setup` makes a fresh worktree runnable.
