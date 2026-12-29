"""Tests for safekeep — config leniency, manifest contents, and restore fidelity.

safekeep is an installed package here, so it imports normally; the subprocess
tests invoke it with `python -m safekeep`, which is the closest thing to how a
user runs it without depending on the console script being on PATH. The restore
path is destructive, so the tests that matter most are the round-trips: back up a
fixture tree to a temp dest, restore it to a second temp dir, and assert that modes
survived the trip. The destination in real use is SMB and cannot store modes, which is
the whole reason the manifest records them — these tests stand in for that by asserting
against the manifest rather than against the copied tree's own permissions.
"""

import json
import os
import pty
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from itertools import chain
from pathlib import Path
from typing import Any

import pytest
import tomli_w
import typer.main
from typer.testing import CliRunner

import safekeep
from safekeep.main import app


def write_config(tmp_path, dest, **extra):
    """Write a TOML config. tomli_w is a dev dependency only — safekeep reads with stdlib
    tomllib and never writes a config, so nothing it ships depends on this."""
    config = {'back_up_to': str(dest), **extra}
    config_path = tmp_path / 'test.toml'
    config_path.write_text(tomli_w.dumps(config))
    return config_path


def paths(*entries):
    """[[back_up_paths]] blocks — every entry is a table with a 'path'."""
    return [{'path': str(entry)} for entry in entries]


ANSI = re.compile(r'\x1b\[[0-9;]*m')


def run_safekeep(*args, env=None, cwd=None):
    """Invoke the script as a subprocess, the way a user does, with color stripped from both streams.

    Typer forces a color terminal whenever GITHUB_ACTIONS is set, so its help and usage errors carry
    escapes in CI that they never carry in a local pipe.
    """
    result = subprocess.run([sys.executable, '-m', 'safekeep', *args], capture_output=True, text=True, env=env, cwd=cwd)
    return subprocess.CompletedProcess(result.args, result.returncode, plain(result.stdout), plain(result.stderr))


def editor_writing(tmp_path, content):
    """A stand-in $EDITOR: a script that replaces the file it is handed with `content`.

    $VISUAL is dropped because it outranks $EDITOR, and a real one would open mid-test.
    """
    script = tmp_path / 'fake-editor.py'
    script.write_text(f'import pathlib\nimport sys\n\npathlib.Path(sys.argv[1]).write_text({content!r})\n')
    env = {key: value for key, value in os.environ.items() if key != 'VISUAL'}
    return {**env, 'EDITOR': f'{sys.executable} {script}'}


def plain(text):
    return ANSI.sub('', text)


@pytest.fixture(autouse=True)
def config_and_cache_follow_home(monkeypatch):
    """A test that moves HOME moves the config and cache directories with it.

    An exported XDG variable would otherwise keep pointing every run at the real ones.
    """
    for variable in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME'):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def source_tree(tmp_path):
    """A source tree carrying every shape the tool branches on.

    Restore branches on directory vs single file, and again on whether the source itself was a
    symlink; backup branches on the mode deviations worth recording and on what the excludes
    drop. All three shapes are groups in `matrix_config` below, so the restore tests cross the
    whole matrix instead of one corner of it.
    """
    src = tmp_path / 'src'
    (src / 'notes').mkdir(parents=True)
    (src / 'notes' / 'plain.md').write_text('plain\n')
    (src / 'notes' / 'secret.txt').write_text('secret\n')
    (src / 'notes' / 'run.sh').write_text('#!/bin/sh\necho hi\n')
    (src / 'notes' / '.venv').mkdir()
    (src / 'notes' / '.venv' / 'junk').write_text('junk\n')

    (src / 'notes' / 'plain.md').chmod(0o644)
    (src / 'notes' / 'secret.txt').chmod(0o600)
    (src / 'notes' / 'run.sh').chmod(0o755)

    # A single file as its own group: the shape the shipped config template leads with
    # (`~/.gitconfig`), and the one that takes restore's non-directory branch.
    (src / 'solo.conf').write_text('solo\n')
    (src / 'solo.conf').chmod(0o600)

    (src / 'real.conf').write_text('real\n')
    (src / 'linked.conf').symlink_to(src / 'real.conf')
    return src


def matrix_config(tmp_path, dest, source_tree, **extra):
    """The config the restore tests share: one group of each shape restore branches on."""
    return write_config(
        tmp_path,
        dest,
        back_up_paths=[
            {'path': str(source_tree / 'notes'), 'tags': ['docs']},
            {'path': str(source_tree / 'solo.conf'), 'tags': ['docs', 'secrets']},
            {'path': str(source_tree / 'linked.conf'), 'tags': ['docs']},
        ],
        **extra,
    )


# --- command surface ------------------------------------------------------------------


def test_bare_invocation_shows_help_and_writes_nothing(tmp_path, source_tree):
    """A tool with subcommands never does work bare — see cli-design.md, 'No args shows help'."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    result = run_safekeep('--config', str(config_path))
    assert result.returncode == 2  # usage error, matching every Typer tool's no_args_is_help
    assert not dest.exists()


def test_explicit_help_is_a_satisfied_request(tmp_path):
    """`--help` asked and got an answer; a bare invocation is an incomplete command line."""
    assert run_safekeep('--help').returncode == 0


def help_examples():
    """Every invocation a help screen offers as an example, from every command's epilog."""

    def epilogs(command):
        yield command.epilog or ''
        for child in getattr(command, 'commands', {}).values():
            yield from epilogs(child)

    found = []
    for epilog in epilogs(typer.main.get_command(app)):
        found += [shlex.split(example)[1:] for example in re.findall(r'`(safekeep [^`]+)`', epilog)]
    return found


def test_every_help_example_names_commands_and_flags_safekeep_has():
    """A trailing -h answers only once the line parses, so an unknown command or flag still fails."""
    runner = CliRunner()

    assert runner.invoke(app, ['restore', '--to', '/', '--frm', 'x', '-h']).exit_code == 2, 'a bad flag must fail through the -h'
    examples = help_examples()
    assert examples
    for example in examples:
        result = runner.invoke(app, [*example, '-h'])
        assert result.exit_code == 0, f'safekeep {shlex.join(example)}: {result.output}'


def test_restore_help_works_without_the_option_it_documents(tmp_path):
    """Every restore needs --to, and the screen that explains it answers without one."""
    assert run_safekeep('restore', '--help').returncode == 0


def test_config_is_a_namespace_and_a_bare_one_shows_its_own_help(tmp_path):
    """`config` names a resource; selecting nothing under it is an incomplete command line."""
    result = run_safekeep('config')
    assert result.returncode == 2
    for command in ('show', 'edit', 'init', 'example'):
        assert command in result.stdout


def test_config_example_prints_the_template_without_needing_a_config(tmp_path, monkeypatch):
    """Reading the annotated example is what you do *before* you have a config."""
    monkeypatch.setenv('HOME', str(tmp_path))
    result = subprocess.run([sys.executable, '-m', 'safekeep', 'config', 'example'], capture_output=True, text=True, env=os.environ)
    assert result.returncode == 0
    assert result.stdout == safekeep.CONFIG_TEMPLATE
    assert not (tmp_path / '.config' / 'safekeep').exists()


def test_bare_restore_shows_help_rather_than_an_error(tmp_path):
    """No args shows help, always — an incomplete command line gets the screen that completes
    it. `restore --all` with --to forgotten is the other case, tested below."""
    result = run_safekeep('restore')
    assert result.returncode == 2
    assert 'safekeep restore' in result.stdout
    assert result.stderr == ''


def test_unknown_command_is_a_usage_error(tmp_path):
    result = run_safekeep('bakup')
    assert result.returncode == 2


@pytest.mark.parametrize('namespace', ['backup', 'snapshots', 'files', 'tags', 'config'])
def test_a_bare_namespace_shows_its_own_help(tmp_path, namespace):
    """A namespace names a resource without selecting a verb, so it prints the screen that
    completes the command line rather than guessing which verb was meant."""
    result = run_safekeep(namespace)
    assert result.returncode == 2
    assert f'safekeep {namespace}' in result.stdout
    assert result.stderr == ''


def test_snapshots_show_and_tags_show_with_no_argument_list_what_they_could_take(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    run_safekeep('--config', str(config_path), 'backup', 'run')
    (snapshot,) = [d.name for d, _ in safekeep.list_snapshots(dest)]

    snapshots = run_safekeep('--config', str(config_path), 'snapshots', 'show')
    assert snapshots.returncode == 2
    assert 'Missing SNAPSHOT' in snapshots.stderr
    assert f'{snapshot}  (newest)' in snapshots.stderr

    tags = run_safekeep('--config', str(config_path), 'tags', 'show')
    assert tags.returncode == 2
    assert 'Missing NAME' in tags.stderr
    assert 'Tags: docs' in tags.stderr


# --- config loading -------------------------------------------------------------------


def test_missing_required_key_is_fatal(tmp_path):
    config_path = tmp_path / 'bad.toml'
    config_path.write_text('back_up_paths = []\n')
    with pytest.raises(SystemExit) as exc:
        safekeep.load_config(config_path)
    assert exc.value.code == 1


def test_invalid_toml_names_the_file_and_the_parse_error(tmp_path):
    config_path = tmp_path / 'bad.toml'
    config_path.write_text('back_up_to = \n')
    with pytest.raises(SystemExit) as exc:
        safekeep.load_config(config_path)
    assert exc.value.code == 1


def test_unknown_key_warns_and_loads(tmp_path):
    config_path = write_config(tmp_path, tmp_path / 'dest', pathz=['~/typo'])
    config, warnings = safekeep.load_config(config_path)
    assert config['back_up_to'] == str(tmp_path / 'dest')
    assert any('pathz' in w and 'unrecognized' in w for w in warnings)


def test_retired_key_carries_its_own_message(tmp_path):
    config_path = write_config(tmp_path, tmp_path / 'dest', keep=7)
    _, warnings = safekeep.load_config(config_path)
    assert any(w.startswith('keep:') and 'retention was removed' in w for w in warnings)


def test_renamed_key_is_fatal_rather_than_warned(tmp_path):
    """A warning would let the run continue and quietly back up no repos at all."""
    config_path = write_config(tmp_path, tmp_path / 'dest', git_untracked=['~/code/thing'])
    with pytest.raises(SystemExit) as exc:
        safekeep.load_config(config_path)
    assert exc.value.code == 1


def test_a_wholly_old_config_reports_the_renames_not_the_missing_key(tmp_path, capsys):
    """Every key changed, so 'back_up_to is missing' would be the least useful thing to say."""
    config_path = tmp_path / 'old.toml'
    config_path.write_text('dest = "/mnt/h"\npaths = ["~/notes"]\nmax_file_size_mb = 50\n')
    with pytest.raises(SystemExit):
        safekeep.load_config(config_path)
    err = plain(capsys.readouterr().err)
    assert 'was renamed' in err
    assert 'missing required key' not in err


def test_repo_options_without_repos_warn_that_they_do_nothing(tmp_path):
    config_path = write_config(tmp_path, tmp_path / 'dest', git={'back_up_ignored_files_matching': ['CLAUDE.md']})
    _, warnings = safekeep.load_config(config_path)
    assert any('back_up_ignored_files_matching' in w and 'does nothing' in w for w in warnings)


def test_unknown_repo_subkey_warns(tmp_path):
    config_path = write_config(tmp_path, tmp_path / 'dest', git={'repos': [], 'pathz': []})
    _, warnings = safekeep.load_config(config_path)
    assert any('git.pathz' in w and 'unrecognized' in w for w in warnings)


def test_repo_entries_reads_the_repos_and_what_to_take_from_them():
    repos, untracked, patterns = safekeep.repo_entries(
        {'git': {'repos': [{'path': '/a'}], 'back_up_ignored_files_matching': ['CLAUDE.md']}}
    )
    assert repos == [(Path('/a'), [])]
    assert untracked is True  # copying untracked files is the default the key documents
    assert patterns == ['CLAUDE.md']


def test_untracked_files_can_be_turned_off_leaving_only_the_ignored_patterns(tmp_path):
    config_path = write_config(
        tmp_path,
        tmp_path / 'dest',
        git={'repos': [{'path': '/a'}], 'back_up_untracked_files': False, 'back_up_ignored_files_matching': ['CLAUDE.md']},
    )
    config, _ = safekeep.load_config(config_path)
    _, untracked, patterns = safekeep.repo_entries(config)
    assert untracked is False
    assert patterns == ['CLAUDE.md']


def test_normalize_entries_reads_tables_with_optional_tags():
    entries = safekeep.normalize_entries([{'path': '/a'}, {'path': '/b', 'tags': ['windows']}])
    assert entries[0] == (Path('/a'), [])
    assert entries[1] == (Path('/b'), ['windows'])


def test_normalize_entries_expands_a_variable_in_the_path(monkeypatch):
    """A file whose location differs per machine is declared as a variable and set on each
    one, so the same config text backs up the right file everywhere."""
    monkeypatch.setenv('APP_CONFIG', '/per/machine/app.toml')
    entries = safekeep.normalize_entries([{'path': '$APP_CONFIG'}])
    assert entries[0] == (Path('/per/machine/app.toml'), [])


def test_normalize_entries_leaves_an_unset_variable_literal(monkeypatch):
    """Which makes the path not exist, reported as a missing path rather than passing
    silently. Substituting a default here would back up the wrong file and say nothing."""
    monkeypatch.delenv('REPOS_JSON', raising=False)
    entries = safekeep.normalize_entries([{'path': '$REPOS_JSON'}])
    assert entries[0] == (Path('$REPOS_JSON'), [])


def test_normalize_entries_expands_a_variable_before_the_tilde(monkeypatch):
    """Order matters: a variable holding a ~-relative path has to expand to a real one."""
    monkeypatch.setenv('REPOS_JSON', '~/declared/repos.json')
    entries = safekeep.normalize_entries([{'path': '$REPOS_JSON'}])
    assert entries[0] == (Path.home() / 'declared' / 'repos.json', [])


def test_normalize_entries_rejects_a_table_without_path():
    with pytest.raises(SystemExit):
        safekeep.normalize_entries([{'tags': ['oops']}])


def test_normalize_entries_rejects_a_bare_string():
    """An array of tables has one shape; a bare path was the JSON schema's second one."""
    with pytest.raises(SystemExit):
        safekeep.normalize_entries(['/a'])


def test_the_shipped_template_parses_and_warns_about_nothing(tmp_path):
    """`init` writes this verbatim, so it is the first config anyone runs."""
    config_path = tmp_path / 'template.toml'
    config_path.write_text(safekeep.CONFIG_TEMPLATE)
    config, warnings = safekeep.load_config(config_path)
    assert warnings == []
    assert safekeep.normalize_entries(config['back_up_paths'])
    repos, untracked, patterns = safekeep.repo_entries(config)
    assert repos and untracked is True and patterns


def test_the_shipped_template_demonstrates_repetition_not_one_of_each(tmp_path):
    """A one-of-each example teaches that one is the expected count — see documentation.md."""
    config_path = tmp_path / 'template.toml'
    config_path.write_text(safekeep.CONFIG_TEMPLATE)
    config, _ = safekeep.load_config(config_path)
    entries = safekeep.normalize_entries(config['back_up_paths'])
    repos, _, patterns = safekeep.repo_entries(config)
    assert len(entries) > 1
    assert len(repos) > 1
    assert len(patterns) > 1
    tags = [*chain.from_iterable(entry_tags for _, entry_tags in entries + repos)]
    assert len(tags) > len(set(tags))  # a tag reused across entries, which is how tags are used


def test_leftover_json_configs_are_named_rather_than_reported_as_absent(tmp_path, monkeypatch, capsys):
    """'no configs found' is bewildering when the config file is sitting right there."""
    config_dir = tmp_path / 'safekeep'
    config_dir.mkdir()
    (config_dir / 'work.json').write_text('{}')
    monkeypatch.setattr(safekeep, 'CONFIG_DIR', config_dir)
    with pytest.raises(SystemExit):
        safekeep.resolve_config(None)
    err = plain(capsys.readouterr().err)
    assert 'configs are TOML now' in err
    assert 'work.json -> work.toml' in err


def home_env(home, **extra):
    return {**os.environ, 'HOME': str(home), **extra}


def printed(command):
    """A command safekeep printed for the reader to run, as words, without the leading `safekeep`."""
    words = shlex.split(command)
    assert words[0] == 'safekeep', command
    return words[1:]


def printed_after(label, text):
    """The command after `label`: the rest of the line the label ends on, else the line below it.

    Prose wraps at the terminal's width, so the label may run across lines.
    """
    lines = [line.strip() for line in text.splitlines()]
    for end in range(len(lines)):
        so_far = ' '.join(lines[: end + 1])
        if label in so_far:
            rest = so_far.split(label, 1)[1].strip()
            return printed(rest or lines[end + 1])
    raise AssertionError(f'{label!r} not printed in:\n{text}')


def printed_line_containing(fragment, text):
    return printed(next(line for line in text.splitlines() if fragment in line))


def named_config(home, name, dest, **extra):
    config_dir = home / '.config' / 'safekeep'
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / f'{name}.toml').write_text(tomli_w.dumps({'back_up_to': str(dest), **extra}))


def test_a_directory_given_as_the_config_names_the_commands_that_read_its_snapshots(tmp_path, source_tree):
    """A new machine with only the drive: the first thing tried is pointing -c at the snapshots."""
    dest = tmp_path / 'drive'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    home = tmp_path / 'new-machine'
    home.mkdir()

    result = run_safekeep('-c', str(dest), 'snapshots', 'list', env=home_env(home))
    assert result.returncode == 2
    assert 'Traceback' not in result.stderr
    assert 'it holds snapshots' in result.stderr

    init, edit = (printed(line) for line in result.stderr.splitlines() if line.strip().startswith('safekeep '))
    assert run_safekeep(*init, env=home_env(home)).returncode == 0
    edited = run_safekeep(*edit, env={**editor_writing(tmp_path, f'back_up_to = "{dest}"\n'), 'HOME': str(home)})
    assert edited.returncode == 0, edited.stderr

    listed = run_safekeep(*edit[:2], 'snapshots', 'list', env=home_env(home))
    assert listed.returncode == 0, listed.stderr
    assert latest_snapshot(dest).name in listed.stdout


def test_a_config_named_by_a_missing_file_prints_the_command_that_writes_it_there(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    wanted = tmp_path / 'kept elsewhere.toml'

    result = run_safekeep('-c', str(wanted), 'snapshots', 'list', env=home_env(home))
    assert result.returncode == 1
    assert 'Traceback' not in result.stderr

    written = run_safekeep(*printed_after('write one there:', result.stderr), env=home_env(home))
    assert written.returncode == 0, written.stderr
    assert wanted.read_text() == safekeep.CONFIG_TEMPLATE


def test_restore_expands_a_tilde_in_to_that_no_shell_expanded(tmp_path, source_tree):
    """zsh leaves the ~ in `--to=~/restored` alone, and so does every shell when it is quoted."""
    dest = tmp_path / 'dest'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    home = tmp_path / 'home'
    home.mkdir()
    workdir = tmp_path / 'workdir'
    workdir.mkdir()

    result = run_safekeep(
        '--config', str(config_path), '--no-input', 'restore', '--to=~/restored', '--all', env=home_env(home), cwd=workdir
    )
    assert result.returncode == 0, result.stderr
    assert any((home / 'restored').rglob('plain.md'))
    assert not (workdir / '~').exists()


def test_configs_are_read_from_xdg_config_home_when_it_is_set(tmp_path):
    elsewhere = tmp_path / 'xdg-config'
    config_dir = elsewhere / 'safekeep'
    config_dir.mkdir(parents=True)
    (config_dir / 'only.toml').write_text(tomli_w.dumps({'back_up_to': str(tmp_path / 'dest')}))
    home = tmp_path / 'home'
    home.mkdir()

    result = run_safekeep('config', 'show', env=home_env(home, XDG_CONFIG_HOME=str(elsewhere)))
    assert result.returncode == 0, result.stderr
    assert str(config_dir / 'only.toml') in result.stdout


def test_an_unknown_config_name_lists_the_configs_there_are(tmp_path):
    home = tmp_path / 'home'
    named_config(home, 'work', tmp_path / 'dest')
    named_config(home, 'laptop', tmp_path / 'dest')

    result = run_safekeep('-c', 'wrok', 'snapshots', 'list', env=home_env(home))
    assert result.returncode == 1
    assert 'configs: laptop, work' in result.stderr


def test_with_several_configs_the_error_prints_the_command_again_naming_one(tmp_path, source_tree):
    home = tmp_path / 'home'
    named_config(home, 'laptop', tmp_path / 'dest', back_up_paths=paths(source_tree / 'notes'))
    named_config(home, 'work', tmp_path / 'other')
    run_safekeep('-c', 'laptop', 'backup', 'run', env=home_env(home))

    result = run_safekeep('--no-input', 'restore', '--tag', 'x', '-n', env=home_env(home))
    assert result.returncode == 2
    assert 'laptop, work' in result.stderr
    retried = printed(result.stderr.splitlines()[1])
    assert retried == ['-c', 'laptop', '--no-input', 'restore', '--tag', 'x', '-n']

    rehearsal = run_safekeep(*retried, env=home_env(home, COLUMNS='1000'))
    assert 'safekeep -c laptop --no-input restore --to' in rehearsal.stderr


def test_config_init_prints_commands_that_run_as_printed(tmp_path, source_tree):
    home = tmp_path / 'home'
    named_config(home, 'laptop', tmp_path / 'dest')

    result = run_safekeep('config', 'init', 'work', env=home_env(home))
    assert result.returncode == 0, result.stderr
    assert 'safekeep -c work …' in result.stdout, 'a second config says every command must now name one'

    edit = printed_line_containing('config edit', result.stdout)
    replacement = tomli_w.dumps({'back_up_to': str(tmp_path / 'dest'), 'back_up_paths': paths(source_tree / 'notes')})
    edited = run_safekeep(*edit, env={**editor_writing(tmp_path, replacement), 'HOME': str(home)})
    assert edited.returncode == 0, edited.stderr

    previewed = run_safekeep(*printed_line_containing('backup run -n', result.stdout), env=home_env(home))
    assert previewed.returncode == 0, previewed.stderr
    assert 'would' in previewed.stdout

    example = printed_after('every key, explained:', result.stdout)
    assert run_safekeep(*example, env=home_env(home)).stdout == safekeep.CONFIG_TEMPLATE


def test_config_init_writes_a_config_at_a_path_that_then_reads_by_that_path(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    target = tmp_path / 'drive.toml'

    result = run_safekeep('config', 'init', str(target), env=home_env(home))
    assert result.returncode == 0, result.stderr
    assert target.read_text() == safekeep.CONFIG_TEMPLATE
    assert not (home / '.config' / 'safekeep' / 'drive.toml').exists()

    again = run_safekeep('config', 'init', str(target), env=home_env(home))
    assert again.returncode == 1
    assert printed_after('change it:', again.stderr) == ['-c', str(target), 'config', 'edit']


def test_a_first_config_init_prints_its_commands_without_c(tmp_path):
    """config init is the root help's first step, and with one config -c is implied."""
    home = tmp_path / 'home'
    home.mkdir()

    result = run_safekeep('config', 'init', env=home_env(home))
    assert result.returncode == 0, result.stderr
    assert printed_line_containing('config edit', result.stdout) == ['config', 'edit']
    assert printed_line_containing('backup run -n', result.stdout) == ['backup', 'run', '-n']


def test_config_init_at_a_relative_path_prints_a_hint_that_runs_from_another_directory(tmp_path):
    home = tmp_path / 'home'
    (home / 'notes').mkdir(parents=True)
    (home / 'proj').mkdir()

    result = run_safekeep('config', 'init', 'notes/side.toml', env=home_env(home), cwd=home)
    assert result.returncode == 0, result.stderr
    edit = printed_line_containing('config edit', result.stdout)
    replacement = tomli_w.dumps({'back_up_to': str(tmp_path / 'dest')})
    edited = run_safekeep(*edit, env={**editor_writing(tmp_path, replacement), 'HOME': str(home)}, cwd=home / 'proj')
    assert edited.returncode == 0, edited.stderr
    assert (home / 'notes' / 'side.toml').read_text() == replacement


def test_a_config_typed_by_the_file_name_in_the_config_directory_is_offered_by_name(tmp_path):
    """The output names a config by what -c takes, and -c work.toml from elsewhere still finds work."""
    home = tmp_path / 'home'
    (tmp_path / 'dest').mkdir()
    named_config(home, 'work', tmp_path / 'dest')
    named_config(home, 'laptop', tmp_path / 'other')

    backup = run_safekeep('-c', 'work', 'backup', 'run', '-n', env=home_env(home), cwd=tmp_path)
    assert 'using config work' in backup.stdout

    result = run_safekeep('-c', 'work.toml', 'snapshots', 'list', env=home_env(home), cwd=tmp_path)
    assert result.returncode == 1
    assert 'config init' not in result.stderr
    retry = printed_after('is that file, by name:', result.stderr)
    assert retry == ['-c', 'work', 'snapshots', 'list']
    assert run_safekeep(*retry, env=home_env(home), cwd=tmp_path).returncode == 0


def test_a_config_path_in_a_missing_directory_offers_no_init_into_it(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    missing = tmp_path / 'nowhere' / 'side.toml'

    result = run_safekeep('-c', str(missing), 'snapshots', 'list', env=home_env(home))
    assert result.returncode == 1
    assert f'no directory {missing.parent} to write one in' in result.stderr
    assert 'config init' not in result.stderr


# --- surveying ------------------------------------------------------------------------


def test_survey_records_only_mode_deviations(source_tree):
    survey = safekeep.survey_tree(source_tree / 'notes', safekeep.DEFAULT_SKIP_NAMES, None)
    modes = survey['modes']
    assert safekeep.snapshot_rel(source_tree / 'notes' / 'secret.txt') in modes
    assert safekeep.snapshot_rel(source_tree / 'notes' / 'run.sh') in modes
    assert safekeep.snapshot_rel(source_tree / 'notes' / 'plain.md') not in modes


def test_restore_recreates_a_private_directory_at_its_own_mode(tmp_path):
    """A source that is itself a 0700 directory, such as ~/.config/gnupg, comes back at 0700
    through a destination that stores no modes. At the 0755 default, gpg refuses the homedir."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    private = tmp_path / 'gnupg'
    private.mkdir()
    private.chmod(0o700)
    (private / 'pubring.kbx').write_text('keys\n')

    config_path = write_config(tmp_path, dest, back_up_paths=paths(private))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    flatten_modes(next(d for d in dest.iterdir() if d.is_dir()))

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE((target / safekeep.snapshot_rel(private)).stat().st_mode) == 0o700


def test_survey_honors_excludes(source_tree):
    survey = safekeep.survey_tree(source_tree / 'notes', safekeep.DEFAULT_SKIP_NAMES, None)
    assert not any('.venv' in key for key in survey['modes'])
    assert survey['files'] == 3


def test_survey_records_symlink_targets(source_tree):
    survey = safekeep.survey_tree(source_tree / 'linked.conf', safekeep.DEFAULT_SKIP_NAMES, None)
    assert survey['symlinks'][safekeep.snapshot_rel(source_tree / 'linked.conf')] == str(source_tree / 'real.conf')


def test_survey_skips_oversized_files(tmp_path):
    big = tmp_path / 'big.bin'
    big.write_bytes(b'x' * (2 * 1024 * 1024))
    survey = safekeep.survey_tree(big, safekeep.DEFAULT_SKIP_NAMES, 1)
    assert survey['files'] == 0
    assert survey['skipped_large'][0]['path'] == str(big)


def test_survey_survives_symlink_cycle(tmp_path):
    root = tmp_path / 'loop'
    (root / 'inner').mkdir(parents=True)
    (root / 'inner' / 'file.txt').write_text('x\n')
    (root / 'inner' / 'back').symlink_to(root)
    survey = safekeep.survey_tree(root, safekeep.DEFAULT_SKIP_NAMES, None)
    assert survey['files'] >= 1


# --- backup ---------------------------------------------------------------------------


def test_backup_writes_manifest_with_groups_and_tags(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert result.returncode == 0, result.stderr

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())

    assert manifest['version'] == safekeep.MANIFEST_VERSION
    assert manifest['home'] == str(Path.home())
    # Which build wrote this, beside which format it wrote. A snapshot outlives
    # the machine, so a future format change has to be attributable to a release
    # rather than guessed at from the shape of the file.
    assert manifest['safekeep_version'] == safekeep.tool_version()
    group = manifest['groups'][0]
    assert group['kind'] == 'path'
    assert group['source'] == str(source_tree / 'notes')
    assert group['tags'] == ['docs']
    assert group['files'] == 3


def test_backup_narrows_to_the_sources_a_tag_covers(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']), (source_tree / 'real.conf', ['conf']))

    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'conf')
    assert result.returncode == 0, result.stderr

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert [group['source'] for group in manifest['groups']] == [str(source_tree / 'real.conf')]


def test_a_tag_on_a_repo_no_git_setting_takes_files_from_selects_nothing(tmp_path, source_tree):
    """With both git settings off, a backup copies nothing from the repo, so --tag naming only it
    is a selection that would back up nothing, and fails before writing a snapshot."""
    dest = tmp_path / 'dest'
    config_path = write_config(
        tmp_path,
        dest,
        back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}],
        git={'repos': [{'path': str(source_tree), 'tags': ['work']}], 'back_up_untracked_files': False},
    )
    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'work')
    assert result.returncode == 2, result.stderr
    assert not dest.exists() or not any(dest.iterdir())


def test_a_same_second_rerun_merges_rather_than_dropping_groups():
    """Two runs inside one second share a name. rsync never deletes, so a manifest naming only
    the second run's groups would leave the first run's files on disk and unrestorable — and the
    manifest is the only record."""
    existing = {
        'groups': [{'kind': 'path', 'source': '/a', 'tags': [], 'files': 1, 'bytes': 1}],
        'modes': {'a': '0600'},
        'symlinks': {},
        'skipped_large': [],
        'label': 'written by the first run',
    }
    incoming = {
        'groups': [{'kind': 'path', 'source': '/b', 'tags': [], 'files': 1, 'bytes': 1}],
        'modes': {},
        'symlinks': {},
        'skipped_large': [],
    }
    merged = safekeep.merge_manifest(existing, incoming)
    assert {group['source'] for group in merged['groups']} == {'/a', '/b'}
    assert merged['modes'] == {'a': '0600'}, 'the untouched group keeps the modes recorded for it'
    assert merged['label'] == 'written by the first run', 'an absent --label leaves the key out'


def labeled_snapshot(tmp_path, dest, source_tree, *extra):
    """Back up once with `extra` appended, and read the manifest it wrote."""
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    result = run_safekeep('--config', str(config_path), 'backup', 'run', *extra)
    assert result.returncode == 0, result.stderr
    return config_path, json.loads((latest_snapshot(dest) / safekeep.MANIFEST_NAME).read_text())


def test_a_label_says_why_the_backup_was_taken(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    _, manifest = labeled_snapshot(tmp_path, dest, source_tree, '--label', 'before moving wsl instance')
    assert manifest['label'] == 'before moving wsl instance'


def test_text_from_a_manifest_is_printed_with_no_sequence_a_terminal_would_act_on():
    """A manifest can be written on another machine or by hand. OSC 52 sets the clipboard, CSI 2J
    clears the screen, and a bare C1 CSI does what ESC [ does; newline and tab stay."""
    stored = 'before\x1b]52;c;ZWNobyBoaQ==\x07 the\x1b[2J move\x9b31m\x1b(B\x00\r\tdone\n'
    assert safekeep.strip_control_sequences(stored) == 'before the move\tdone\n'


def test_a_backup_without_a_label_records_none(tmp_path, source_tree):
    """Absent rather than empty: nothing reads the key, so a snapshot that was never labeled
    should not claim a field it has no answer for."""
    dest = tmp_path / 'dest'
    _, manifest = labeled_snapshot(tmp_path, dest, source_tree)
    assert 'label' not in manifest


def test_an_empty_label_records_none(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    _, manifest = labeled_snapshot(tmp_path, dest, source_tree, '--label', '')
    assert manifest['label'] is None


def test_each_run_that_day_carries_its_own_label(tmp_path, source_tree):
    """A snapshot is one run, so the note stays attached to the run it describes. The routine
    backup after the risky thing cannot overwrite the note the risky one wrote, because it is
    not writing into the same snapshot at all."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run', '--label', 'before the wsl move')
    before = earlier_run_today(dest)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    routine = latest_snapshot(dest)

    assert routine != before
    assert json.loads((before / safekeep.MANIFEST_NAME).read_text())['label'] == 'before the wsl move'
    assert 'label' not in json.loads((routine / safekeep.MANIFEST_NAME).read_text())


def test_a_backup_reports_the_label_it_recorded(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--label', 'before the wsl move')
    assert 'before the wsl move' in plain(result.stdout)


def test_a_dry_run_records_no_label(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    result = run_safekeep('--config', str(config_path), 'backup', 'run', '-n', '--label', 'never written')
    assert result.returncode == 0
    assert not dest.exists()


def test_backup_by_unknown_tag_is_a_usage_error(tmp_path, source_tree):
    """Backing up nothing reads exactly like backing up everything asked for, so a typo has to
    fail rather than succeed at covering nothing."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))

    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'nope')
    assert result.returncode == 2
    assert 'docs' in result.stderr
    assert not dest.exists()


def test_backup_by_unknown_group_lists_the_paths_there_are(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))

    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--source', 'zzz')
    assert result.returncode == 2
    assert str(source_tree / 'notes') in plain(result.stderr)


def test_backup_skips_a_path_that_does_not_exist_here(tmp_path, source_tree):
    """One config is shared across machines, so entries that exist on WSL and not on macOS are
    the normal case rather than an error. The run continues, says which path it skipped, and
    records no group for it — a group with no files would read as a backup that took nothing."""
    dest = tmp_path / 'dest'
    config_path = write_config(
        tmp_path,
        dest,
        back_up_paths=[{'path': str(source_tree / 'notes')}, {'path': '/mnt/c/Users/nobody/Documents'}],
    )
    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert result.returncode == 0, result.stderr
    assert 'not found' in plain(result.stdout)
    assert '/mnt/c/Users/nobody/Documents' in plain(result.stdout)

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert [group['source'] for group in manifest['groups']] == [str(source_tree / 'notes')]


def test_backup_skips_a_git_repo_that_does_not_exist_here(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(
        tmp_path,
        dest,
        back_up_paths=paths(source_tree / 'notes'),
        git={'repos': [{'path': str(tmp_path / 'no-such-repo')}], 'back_up_ignored_files_matching': ['*.env']},
    )
    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert result.returncode == 0, result.stderr
    assert 'not found' in plain(result.stdout)

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert {group['kind'] for group in manifest['groups']} == {'path'}


def test_backup_warns_when_a_listed_repo_is_not_a_git_repo(tmp_path, source_tree):
    """A directory that exists but was never `git init`ed: git fails, and the run has to say so
    rather than record an empty group that looks like a repo with nothing untracked."""
    dest = tmp_path / 'dest'
    not_a_repo = tmp_path / 'not-a-repo'
    not_a_repo.mkdir()
    (not_a_repo / 'file.txt').write_text('x\n')
    config_path = write_config(tmp_path, dest, git={'repos': [{'path': str(not_a_repo)}]})

    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert 'could not list untracked files' in plain(result.stdout)
    assert result.returncode == 1, 'its only source gave nothing, so the run backed up nothing'
    assert safekeep.snapshot_dirs(dest) == []


@pytest.mark.parametrize('flags', [(), ('-n',)])
def test_a_backup_of_a_config_with_no_sources_fails_and_writes_nothing(tmp_path, flags):
    """A config holding only back_up_to reads a drive. An empty snapshot from it would become the
    newest, and hide the real ones from every restore and tag listing."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest)
    assert run_safekeep('--config', str(config_path), 'backup', 'run', *flags).returncode == 2
    assert not dest.exists()


def test_backup_names_every_file_it_skipped_for_size(tmp_path, source_tree):
    """A short backup is never silently short: the oversized file stays out of the snapshot and
    is named in the manifest, so a restore that comes up missing has a written reason."""
    dest = tmp_path / 'dest'
    big = source_tree / 'notes' / 'big.bin'
    big.write_bytes(b'0' * (2 * 1024 * 1024))
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'), skip_files_over_mb=1)

    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert result.returncode == 0, result.stderr
    assert 'skipped 1 file over 1 MB' in plain(result.stdout)

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert [entry['path'] for entry in manifest['skipped_large']] == [str(big)]
    assert not (snapshot / safekeep.snapshot_rel(big)).exists()
    assert (snapshot / safekeep.snapshot_rel(source_tree / 'notes' / 'plain.md')).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason='root writes to a read-only directory anyway')
def test_backup_fails_fast_on_an_unwritable_destination(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    dest.mkdir()
    dest.chmod(0o555)
    try:
        config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
        result = run_safekeep('--config', str(config_path), 'backup', 'run')
        assert result.returncode == 1
        assert 'not writable' in result.stderr
        assert str(dest) in plain(result.stderr)
        assert printed_after('writable directory:', result.stderr) == ['-c', str(config_path), 'config', 'edit']
    finally:
        dest.chmod(0o755)


def test_backup_records_config_warnings_in_manifest(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'), keep=5)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert any('keep' in w for w in manifest['config_warnings'])


def test_a_backup_names_each_file_it_copies(tmp_path, source_tree):
    """The second run names only the file that changed, since the rest become links to the first."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    notes = source_tree / 'notes'

    first = run_safekeep('--config', str(config_path), 'backup', 'run').stdout
    named = {line.strip() for line in first.splitlines() if line.startswith('    ')}
    assert named == {str(notes / name) for name in ('plain.md', 'secret.txt', 'run.sh')}
    earlier = rename_latest_snapshot(dest, '2020-01-01')

    (notes / 'plain.md').write_text('changed\n')
    second = run_safekeep('--config', str(config_path), 'backup', 'run').stdout
    assert [line.strip() for line in second.splitlines() if line.startswith('    ')] == [str(notes / 'plain.md')]
    assert 'copied 1 file from 1 source' in second
    assert f'unchanged files: hard links into {earlier.name}' in second


def test_a_backup_onto_a_destination_refusing_hard_links_says_it_copied_unchanged_files_in_full(tmp_path, source_tree):
    """A destination that refuses link(), stood in for by a previous snapshot on another filesystem.
    rsync then copies every unchanged file in full, names none of them, and exits 0."""
    elsewhere = Path('/dev/shm')
    if not elsewhere.is_dir() or elsewhere.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip('needs a second filesystem at /dev/shm')
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)
    moved = Path(tempfile.mkdtemp(dir=elsewhere)) / previous.name
    try:
        shutil.move(previous, moved)
        previous.symlink_to(moved)
        backup = run_safekeep('--config', str(config_path), 'backup', 'run')
    finally:
        shutil.rmtree(moved.parent)

    assert backup.returncode == 0, backup.stderr
    assert 'unchanged files: copied in full, linked to no earlier snapshot' in backup.stdout


def test_dry_run_writes_nothing(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    result = run_safekeep('--config', str(config_path), 'backup', 'run', '--dry-run')
    assert result.returncode == 0, result.stderr
    assert not dest.exists()
    assert f'would create {dest}' in result.stdout


def test_backup_does_not_prune_old_snapshots(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    dest.mkdir()
    for old in ('2020-01-01', '2020-01-02', '2020-01-03'):
        (dest / old).mkdir()
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    assert (dest / '2020-01-01').exists()
    assert (dest / '2020-01-03').exists()


def latest_snapshot(dest):
    return max((d for d in dest.iterdir() if d.is_dir()), key=lambda d: d.name)


def rename_latest_snapshot(dest, to_name):
    """Rename the snapshot just written so the next run sees it as the previous one.

    do_backup names the directory for the second the run started, and this suite writes two
    backups well inside one second — so two distinct snapshots cannot be produced any other way.
    A sleep would be slower and still a race. Renaming exercises the real lookup rather than a
    stub, because previous_snapshot and resolve_snapshot only ever read directory names.
    """
    moved = dest / to_name
    latest_snapshot(dest).rename(moved)
    return moved


def age_todays_snapshot(dest, to_date='2020-01-01'):
    """Move the snapshot just written onto an earlier day."""
    return rename_latest_snapshot(dest, to_date)


def earlier_run_today(dest, at='00-00-00'):
    """Move the snapshot just written to an earlier time on its own day.

    The day comes off the existing name rather than the clock, so the test does not race a
    midnight rollover it has no reason to care about. The default is midnight because the time
    has to be earlier than whatever hour the suite actually runs at, and a fixed 09-00-00 is
    only earlier on a machine whose clock is past nine.
    """
    return rename_latest_snapshot(dest, f'{latest_snapshot(dest).name[:10]}T{at}')


def sources_of(snapshot_dir):
    manifest = json.loads((snapshot_dir / safekeep.MANIFEST_NAME).read_text())
    return {group['source'] for group in manifest['groups']}


def snapshot_copy_of(snapshot_dir, source_file):
    return snapshot_dir / safekeep.snapshot_rel(source_file)


def relocate_under_home(snapshot_dir, source, other_home):
    """Rewrite a one-source snapshot as though it was taken with `source` under another home.

    The manifest, the recorded modes and the stored tree all move, which is what a snapshot from
    a machine with another username looks like. Returns the source as that snapshot records it.
    """
    moved = f'{other_home}/{Path(source).name}'
    old_rel, new_rel = safekeep.snapshot_rel(source), safekeep.snapshot_rel(moved)

    manifest_path = snapshot_dir / safekeep.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest['home'] = other_home
    manifest['groups'][0]['source'] = moved
    manifest['modes'] = {
        (new_rel + key[len(old_rel) :] if key.startswith(old_rel) else key): mode for key, mode in manifest['modes'].items()
    }
    manifest_path.write_text(json.dumps(manifest))

    relocated = snapshot_dir / new_rel
    relocated.parent.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / old_rel).rename(relocated)
    return moved


def test_an_unchanged_file_is_hard_linked_into_the_next_snapshot(tmp_path, source_tree):
    """The dedup that made backup-incremental a separate tool, inside the tool with the manifest."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    plain = source_tree / 'notes' / 'plain.md'

    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    current = next(d for d in dest.iterdir() if d.is_dir() and d != previous)

    assert snapshot_copy_of(current, plain).stat().st_ino == snapshot_copy_of(previous, plain).stat().st_ino


def test_a_changed_file_is_copied_rather_than_linked(tmp_path, source_tree):
    """The hazard the linking creates: a shared inode must never carry a new version."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    plain = source_tree / 'notes' / 'plain.md'

    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)
    plain.write_text('edited\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    current = next(d for d in dest.iterdir() if d.is_dir() and d != previous)

    assert snapshot_copy_of(current, plain).read_text() == 'edited\n'
    assert snapshot_copy_of(previous, plain).read_text() == 'plain\n'
    assert snapshot_copy_of(current, plain).stat().st_ino != snapshot_copy_of(previous, plain).stat().st_ino


def test_the_manifest_names_the_snapshot_it_shares_inodes_with(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))

    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)
    assert json.loads((previous / safekeep.MANIFEST_NAME).read_text())['linked_from'] is None

    run_safekeep('--config', str(config_path), 'backup', 'run')
    current = next(d for d in dest.iterdir() if d.is_dir() and d != previous)
    assert json.loads((current / safekeep.MANIFEST_NAME).read_text())['linked_from'] == '2020-01-01'


def test_linked_from_reads_inodes_rather_than_the_rsync_flag(tmp_path, source_tree):
    """Passing --link-dest is not evidence it happened. A destination can refuse link() and leave
    rsync copying, and rsync reports nothing."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)

    # rsync links on a content match, so the link-dest copies are made to differ from the source.
    # --link-dest is still passed and still finds nothing to link, which is the shape of a
    # destination that refuses link().
    for stored in previous.rglob('*'):
        if stored.is_file() and stored.name != safekeep.MANIFEST_NAME:
            stored.write_text('different\n')

    run_safekeep('--config', str(config_path), 'backup', 'run')
    current = next(d for d in dest.iterdir() if d.is_dir() and d != previous)
    assert json.loads((current / safekeep.MANIFEST_NAME).read_text())['linked_from'] is None


def test_a_snapshot_says_whether_it_shares_storage(tmp_path, source_tree):
    """The field only answers the question if it is readable without opening the JSON."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    previous = age_todays_snapshot(dest)
    first = run_safekeep('--config', str(config_path), 'snapshots', 'show', previous.name).stdout
    assert 'unchanged files: copied in full, linked to no earlier snapshot' in first

    run_safekeep('--config', str(config_path), 'backup', 'run')
    current = next(d for d in dest.iterdir() if d.is_dir() and d != previous)
    shown = plain(run_safekeep('--config', str(config_path), 'snapshots', 'show', current.name).stdout)
    assert f'unchanged files: hard links into {previous.name}' in shown


def test_a_second_run_the_same_day_links_against_the_first(tmp_path, source_tree):
    """The previous snapshot is the previous run, not the previous day. That is what keeps a
    second backup on a busy day cheap, and it is the version the earlier run cannot lose:
    the morning's copy stays in the morning's snapshot with its own content."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    plain_md = source_tree / 'notes' / 'plain.md'
    secret = source_tree / 'notes' / 'secret.txt'

    run_safekeep('--config', str(config_path), 'backup', 'run')
    morning = earlier_run_today(dest)
    plain_md.write_text('afternoon edit\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    afternoon = latest_snapshot(dest)

    assert json.loads((afternoon / safekeep.MANIFEST_NAME).read_text())['linked_from'] == morning.name
    assert snapshot_copy_of(morning, plain_md).read_text() == 'plain\n', 'the morning version survives'
    assert snapshot_copy_of(afternoon, plain_md).read_text() == 'afternoon edit\n'
    # Untouched files cost a link rather than a copy, which is what makes per-run snapshots cheap.
    assert snapshot_copy_of(afternoon, secret).stat().st_ino == snapshot_copy_of(morning, secret).stat().st_ino


def git(*args: str, cwd: Path) -> None:
    """Run git in a throwaway repo with the ambient git environment scrubbed.

    Inheriting it makes these tests pass standalone and fail from inside a hook:
    pre-commit exports GIT_INDEX_FILE, so a subprocess here writes to the *outer*
    repo's index and then cannot build a tree, because the objects that index
    names do not exist in the temp repo.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    subprocess.run(['git', *args], cwd=cwd, check=True, env=env)


def git_commit_all(cwd: Path, *files: str) -> None:
    """Stage the named files and make the initial commit, identity supplied."""
    git('init', '-q', cwd=cwd)
    git('add', *files, cwd=cwd)
    git('-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'init', cwd=cwd)


def test_git_untracked_becomes_its_own_group(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'tracked.txt').write_text('tracked\n')
    git_commit_all(repo, 'tracked.txt')
    (repo / 'wip.txt').write_text('wip\n')

    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, git={'repos': [{'path': str(repo), 'tags': ['wip']}]})
    result = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert result.returncode == 0, result.stderr

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    group = manifest['groups'][0]
    assert group['kind'] == 'git_untracked'
    assert group['tags'] == ['wip']
    assert group['files'] == 1
    assert (snapshot / safekeep.snapshot_rel(repo / 'wip.txt')).exists()
    assert not (snapshot / safekeep.snapshot_rel(repo / 'tracked.txt')).exists()


# --- snapshots ------------------------------------------------------------------------


def test_a_snapshot_is_named_for_the_run_not_the_day(tmp_path, source_tree):
    """A file written and then mangled between two runs on one day keeps its good version in the
    earlier run's snapshot, which no other snapshot holds."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    wip = source_tree / 'notes' / 'wip.md'

    wip.write_text('GOOD\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    morning = earlier_run_today(dest)

    wip.write_text('MANGLED\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')

    assert snapshot_copy_of(morning, wip).read_text() == 'GOOD\n'
    assert snapshot_copy_of(latest_snapshot(dest), wip).read_text() == 'MANGLED\n'


def test_the_snapshot_name_carries_a_time_and_holds_no_colon(tmp_path, source_tree):
    """NTFS forbids a colon in a filename and the primary destination is SMB, which rules out
    strict ISO 8601 — its extended time separator is exactly what cannot be written."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    name = latest_snapshot(dest).name
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}', name), name
    assert ':' not in name


def test_a_listing_of_both_name_shapes_and_both_count_shapes_keeps_its_columns(tmp_path, source_tree):
    """A snapshot named for a bare date is ten characters against nineteen, and "1 file" is a
    character short of "3 files". Unpadded, either shifts every column after it."""
    dest = tmp_path / 'dest'
    run_safekeep('--config', str(write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'solo.conf'))), 'backup', 'run')
    age_todays_snapshot(dest)
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    host = os.uname().nodename
    rows = [r for r in run_safekeep('--config', str(config_path), 'snapshots', 'list').stdout.splitlines() if host in r]
    assert len(rows) == 2
    assert len({row.index(host) for row in rows}) == 1, rows


def test_a_date_reads_that_days_last_run(tmp_path, source_tree):
    """Nobody types a full timestamp from memory, and a date is what a person has. It resolves
    to the last run of the day, and every caller reports the name it resolved to."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    morning = earlier_run_today(dest)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    afternoon = latest_snapshot(dest)
    day = afternoon.name[:10]

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 't'), '--from', day, '--all')
    assert result.returncode == 0, result.stderr
    assert afternoon.name in plain(result.stdout)
    assert morning.name not in plain(result.stdout)

    shown = plain(run_safekeep('--config', str(config_path), 'snapshots', 'show', day).stdout)
    assert shown.startswith(afternoon.name)


def test_the_snapshot_picker_hides_a_typeable_name_behind_its_columns(tmp_path, source_tree, monkeypatch):
    """fzf renders a tab as a tab stop rather than aligning a column, so the visible half is one
    preformatted block and the name rides in field 2. Everything downstream opens that field, and
    a padded block is not a path."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    wanted = latest_snapshot(dest).name
    shutil.copytree(dest / wanted, dest / '2020-01-01')

    captured: dict[str, Any] = {}

    def fake_fzf(lines, args):
        captured.update(lines=lines, args=args)
        return [lines[0]]

    monkeypatch.setattr(safekeep, 'fzf', fake_fzf)
    assert safekeep.pick_snapshot(dest, config_path) == wanted

    shown = [line.split('\t')[0] for line in captured['lines']]
    assert len({block.index('source') for block in shown}) == 1, shown
    preview = captured['args'][captured['args'].index('--preview') + 1]
    assert preview.endswith('{2}'), 'the preview pane opens the name, not the padded block'


def test_the_restore_pickers_previews_read_a_config_passed_as_a_file(tmp_path, source_tree, monkeypatch):
    """The config here sits outside the config directory, so only its path finds it again."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    snapshot = latest_snapshot(dest).name

    previews = []

    def fake_fzf(lines, args):
        previews.append(args[args.index('--preview') + 1])
        return [lines[0]]

    monkeypatch.setattr(safekeep, 'fzf', fake_fzf)
    monkeypatch.setattr(safekeep, 'can_prompt', lambda no_input: True)
    monkeypatch.setattr(safekeep, 'require_fzf', lambda: None)
    config, _ = safekeep.load_config(config_path)
    request = safekeep.RestoreRequest(
        to=str(tmp_path / 'restored'),
        from_date=None,
        all=False,
        source=[],
        tag=[],
        on_conflict=safekeep.ConflictPolicy.BACKUP,
        skip_symlinked=False,
        dry_run=True,
        no_input=False,
    )
    safekeep.do_restore(config, config_path, request)

    assert len(previews) == 2, 'one pane for the snapshot, one for its sources'
    for preview, field in zip(previews, (snapshot, str(source_tree / 'notes')), strict=True):
        words = shlex.split(preview.replace('{2}', shlex.quote(field)))
        result = subprocess.run(words, capture_output=True, text=True, env=home_env(tmp_path / 'home'))
        assert result.returncode == 0, result.stderr
        assert 'no config' not in result.stderr


@pytest.mark.parametrize(
    'args',
    [
        ('snapshots', 'show', '2020-01-01'),
        ('snapshots', 'show', '2020-01-01', '--json'),
        ('snapshots', 'show', '2020-01-01', '--source', 'x'),
        ('files', 'list', '--from', '2020-01-01'),
        ('tags', 'list', '--from', '2020-01-01'),
        ('--no-input', 'restore', '--to', 'unused', '--from', '2020-01-01', '--all'),
    ],
)
def test_every_read_of_an_absent_snapshot_names_it_and_the_ones_there_are(tmp_path, source_tree, args):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    result = run_safekeep('--config', str(config_path), *args)
    assert result.returncode == 1, result.stderr
    assert f'no snapshot 2020-01-01 at {dest}' in result.stderr
    assert f'{latest_snapshot(dest).name}  (newest)' in result.stderr


@pytest.mark.parametrize(
    'args',
    [('snapshots', 'list'), ('snapshots', 'list', '--json'), ('files', 'list'), ('tags', 'list')],
)
def test_a_listing_fails_on_a_destination_that_does_not_exist_and_passes_on_an_empty_one(tmp_path, source_tree, args):
    """An unmounted drive has to differ from a drive holding nothing, for a script as for a person."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))

    absent = run_safekeep('--config', str(config_path), *args)
    assert (absent.returncode, absent.stdout) == (1, '')

    dest.mkdir()
    assert run_safekeep('--config', str(config_path), *args).returncode == 0


def test_a_source_the_snapshot_lacks_is_named_beside_the_ones_it_holds(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    result = run_safekeep('--config', str(config_path), 'snapshots', 'show', latest_snapshot(dest).name, '--source', '/nowhere')
    assert result.returncode == 1
    assert '/nowhere is not a source in' in result.stderr
    assert str(source_tree / 'solo.conf') in result.stderr


def test_with_two_configs_each_printed_hint_names_the_config_it_read(tmp_path, source_tree):
    home = tmp_path / 'home'
    named_config(home, 'laptop', tmp_path / 'dest', back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    named_config(home, 'work', tmp_path / 'other')
    env = home_env(home)
    run_safekeep('-c', 'laptop', 'backup', 'run', env=env)

    listed = run_safekeep('-c', 'laptop', 'tags', 'list', env=env)
    shown = run_safekeep(*printed_after('what one tag covers:', listed.stdout), env=env)
    assert shown.returncode == 0, shown.stderr

    restore = printed_after('restore it:', shown.stdout)
    assert restore[:2] == ['-c', 'laptop']
    rehearsed = run_safekeep(*restore, '-n', env=env)
    assert rehearsed.returncode == 0, rehearsed.stderr
    assert 'would restore 1 source' in rehearsed.stdout


def test_a_verbs_option_typed_before_the_verb_prints_the_command_with_it_after(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))

    result = run_safekeep('--config', str(config_path), 'backup', '--dry-run', env=home_env(tmp_path, COLUMNS='1000'))
    assert result.returncode == 2
    retry = next(line for line in result.stderr.splitlines() if 'backup run --dry-run' in line).strip('│ ')
    assert printed(retry) == ['--config', str(config_path), 'backup', 'run', '--dry-run']

    previewed = run_safekeep(*printed(retry))
    assert previewed.returncode == 0, previewed.stderr
    assert 'would hold' in previewed.stdout


@pytest.mark.parametrize('typed', [['backup', '-n', 'run'], ['tags', '--from', 'SNAPSHOT', 'list'], ['snapshots', '--json', 'list']])
def test_an_option_typed_before_a_verb_also_on_the_line_prints_one_retry_that_runs(tmp_path, source_tree, typed):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    run_safekeep('--config', str(config_path), 'backup', 'run')
    words = [latest_snapshot(dest).name if word == 'SNAPSHOT' else word for word in typed]

    result = run_safekeep('--config', str(config_path), *words, env={**os.environ, 'COLUMNS': '1000'})
    assert result.returncode == 2
    (retry,) = [line.strip('│ ') for line in result.stderr.splitlines() if line.strip('│ ').startswith('safekeep ')]
    ran = run_safekeep(*printed(retry))
    assert ran.returncode == 0, ran.stderr


@pytest.mark.parametrize(
    'typed',
    [
        ['snapshots', 'list', '-c', 'CONFIG'],
        ['-c', 'CONFIG', 'restore', '--to', 'TARGET', '--all', '-n', '--no-input'],
        ['config', 'show', '--json', 'CONFIG'],
    ],
)
def test_a_root_option_typed_after_the_command_prints_the_command_with_it_before(tmp_path, source_tree, typed):
    """The root help says -c goes before the command, so -c or --no-input after it is the expected slip.

    `config init NAME` takes the name after the verb, so a name after `config show` is the same slip.
    """
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    words = [{'CONFIG': str(config_path), 'TARGET': str(tmp_path / 'target')}.get(word, word) for word in typed]

    result = run_safekeep(*words, env={**os.environ, 'COLUMNS': '1000'})
    assert result.returncode == 2
    (retry,) = [line.strip('│ ') for line in result.stderr.splitlines() if line.strip('│ ').startswith('safekeep ')]
    ran = run_safekeep(*printed(retry))
    assert ran.returncode == 0, ran.stderr


def test_an_exact_name_beats_a_prefix(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    morning = earlier_run_today(dest)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    shown = plain(run_safekeep('--config', str(config_path), 'snapshots', 'show', morning.name).stdout)
    assert shown.startswith(morning.name)


def test_list_snapshots_is_newest_first(tmp_path):
    dest = tmp_path / 'dest'
    for name in ('2026-01-01', '2026-03-03', '2026-02-02'):
        (dest / name).mkdir(parents=True)
    names = [d.name for d, _ in safekeep.list_snapshots(dest)]
    assert names == ['2026-03-03', '2026-02-02', '2026-01-01']


def test_snapshots_flags_manifestless_directories(tmp_path):
    dest = tmp_path / 'dest'
    (dest / '2026-01-01').mkdir(parents=True)
    config_path = write_config(tmp_path, dest)
    result = run_safekeep('--config', str(config_path), 'snapshots', 'list')
    assert 'no manifest' in result.stdout


def test_both_snapshot_views_show_the_label(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path, _ = labeled_snapshot(tmp_path, dest, source_tree, '--label', 'before moving wsl instance')
    date = next(d for d in dest.iterdir() if d.is_dir()).name

    listed = plain(run_safekeep('--config', str(config_path), 'snapshots', 'list').stdout)
    assert 'before moving wsl instance' in listed
    assert date in listed.splitlines()[-1], 'the label goes after the columns, never onto its own row'

    shown = plain(run_safekeep('--config', str(config_path), 'snapshots', 'show', date).stdout)
    assert 'before moving wsl instance' in shown


def test_a_snapshot_without_a_label_renders_clean(tmp_path, source_tree):
    """No trailing separator, no empty column, nothing claiming a note that was never written."""
    dest = tmp_path / 'dest'
    config_path, manifest = labeled_snapshot(tmp_path, dest, source_tree)
    assert 'label' not in manifest
    date = next(d for d in dest.iterdir() if d.is_dir()).name

    row = plain(run_safekeep('--config', str(config_path), 'snapshots', 'list').stdout).splitlines()[-1]
    assert row == row.rstrip()
    assert row.endswith(os.uname().nodename)
    assert 'label' not in plain(run_safekeep('--config', str(config_path), 'snapshots', 'show', date).stdout)


LONG_LABEL = 'before moving the wsl instance to the new machine, ' + 'x' * 120


def test_a_long_label_survives_a_redirect_whole(tmp_path, source_tree):
    """The row is clipped to fit a terminal, and a redirected run has no width to fit — clip
    falls back to 80 columns rather than declining, so an unguarded call would truncate a
    captured log to a width nothing asked for."""
    dest = tmp_path / 'dest'
    config_path, _ = labeled_snapshot(tmp_path, dest, source_tree, '--label', LONG_LABEL)
    listed = plain(run_safekeep('--config', str(config_path), 'snapshots', 'list').stdout)
    assert LONG_LABEL in listed


def test_a_long_label_is_clipped_on_a_terminal(tmp_path, source_tree):
    """The other half of the gate above: on a terminal there is a width to fit, and a row that
    wraps is two rows — which is what stops a column of dates being scannable."""
    dest = tmp_path / 'dest'
    config_path, _ = labeled_snapshot(tmp_path, dest, source_tree, '--label', LONG_LABEL)

    primary, secondary = pty.openpty()
    command = [sys.executable, '-m', 'safekeep', '--config', str(config_path), 'snapshots', 'list']
    process = subprocess.Popen(command, stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
    os.close(secondary)
    output = b''
    try:
        while chunk := os.read(primary, 4096):
            output += chunk
    except OSError:
        pass
    process.wait()
    os.close(primary)

    row = next(line for line in plain(output.decode()).splitlines() if '2026' in line or 'x' in line)
    assert LONG_LABEL not in row


class Terminal:
    @staticmethod
    def isatty():
        return True


@pytest.mark.parametrize(
    ('columns', 'label', 'beneath'),
    [
        pytest.param(80, 'before the wsl move', True, id='80 columns leave too little room to read it'),
        pytest.param(140, 'before the wsl move', False, id='a wide terminal fits it on the row'),
        pytest.param(80, 'why', False, id='a label that fits the room left stays on the row'),
    ],
)
def test_a_label_the_row_would_cut_past_reading_goes_beneath_it(monkeypatch, columns, label, beneath):
    """A timestamped row with a short host fills 62 columns before its label."""
    monkeypatch.setattr(sys, 'stdout', Terminal())
    monkeypatch.setattr(shutil, 'get_terminal_size', lambda: os.terminal_size((columns, 24)))
    assert safekeep.label_goes_beneath(label, 62) is beneath


def test_a_restore_names_the_label_of_the_snapshot_it_reads(tmp_path, source_tree):
    """A date says when a snapshot was taken and nothing about why, which is the question being
    answered when an older one is picked on purpose."""
    dest = tmp_path / 'dest'
    config_path, _ = labeled_snapshot(tmp_path, dest, source_tree, '--label', 'before moving wsl instance')
    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 'target'), '--all')
    assert result.returncode == 0, result.stderr
    assert 'before moving wsl instance' in plain(result.stdout)


def test_a_label_reaching_the_picker_holds_no_tab(tmp_path):
    """Picker rows are split on tabs, so a label carrying one would shift every field after it
    and a selection would be read out of the wrong column."""
    assert safekeep.fzf_cell('before\tthe\nwsl  move') == 'before the wsl move'
    assert safekeep.fzf_cell(None) == ''
    assert safekeep.fzf_cell('') == ''


# --- tags -----------------------------------------------------------------------------


def tagged(tmp_path, dest, *entries):
    """A config of (path, tags) entries, rewritten in place so a test can retag between runs."""
    config_path = tmp_path / 'test.toml'
    config = {'back_up_to': str(dest), 'back_up_paths': [{'path': str(path), 'tags': tags} for path, tags in entries]}
    config_path.write_text(tomli_w.dumps(config))
    return config_path


def test_tags_lists_each_tag_with_what_it_would_restore(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs', 'rebuild']))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    result = run_safekeep('--config', str(config_path), 'tags', 'list')
    assert result.returncode == 0
    out = plain(result.stdout)
    assert '2 tags' in out
    assert 'docs' in out and 'rebuild' in out
    assert '3 files' in out, 'a tag is sized from the snapshot it would be restored from'


def test_tags_flags_a_tag_the_snapshot_predates(tmp_path, source_tree):
    """The failure this command exists for. Tagging an entry does not retag the snapshots that
    already exist, so `restore --tag` comes back empty while the config plainly carries the tag."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    tagged(tmp_path, dest, (source_tree / 'notes', ['docs']), (source_tree / 'real.conf', ['wsl']))
    out = plain(run_safekeep('--config', str(config_path), 'tags', 'list').stdout)
    assert re.search(r'wsl\s+1 source\s+restores nothing from this snapshot', out), out


def test_a_tag_added_to_a_source_the_snapshot_holds_offers_the_restore_by_path(tmp_path, source_tree):
    """The snapshot holds the files but not the tag, so a size alone would promise a restore that selects nothing."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    tagged(tmp_path, dest, (source_tree / 'notes', ['docs', 'wsl']))

    listed = run_safekeep('--config', str(config_path), 'tags', 'list').stdout
    assert re.search(r'wsl\s+1 source\s+restores nothing from this snapshot', listed), listed

    shown = run_safekeep('--config', str(config_path), 'tags', 'show', 'wsl')
    assert 'tagged in the config only' in shown.stdout
    assert '--tag wsl' not in shown.stdout
    by_path = printed_after('restore them by path:', shown.stdout)
    rehearsed = run_safekeep(*by_path, '-n', env=home_env(tmp_path / 'home'))
    assert rehearsed.returncode == 0, rehearsed.stderr
    assert 'would restore 1 source' in rehearsed.stdout


def test_tags_keeps_listing_a_tag_the_config_dropped(tmp_path, source_tree):
    """--tag selects on the snapshot, so a tag removed from the config is still the only name
    the snapshots taken before the removal answer to."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    tagged(tmp_path, dest, (source_tree / 'notes', ['rebuild']))
    assert 'docs' in plain(run_safekeep('--config', str(config_path), 'tags', 'list').stdout)
    detail = plain(run_safekeep('--config', str(config_path), 'tags', 'show', 'docs').stdout)
    assert 'tagged in the snapshot only' in detail


def test_tags_names_the_restore_that_would_bring_one_back(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    out = plain(run_safekeep('--config', str(config_path), 'tags', 'show', 'docs').stdout)
    assert str(source_tree / 'notes') in out
    rehearsed = run_safekeep(*printed_after('restore it:', out), '-n', env=home_env(tmp_path / 'home'))
    assert rehearsed.returncode == 0, rehearsed.stderr
    assert 'would restore 1 source' in rehearsed.stdout


def test_tags_from_sizes_against_the_snapshot_named(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    date = next(d.name for d, _ in safekeep.list_snapshots(dest))

    out = plain(run_safekeep('--config', str(config_path), 'tags', 'show', 'docs', '--from', date).stdout)
    assert f'--from {date}' in out, 'the restore it prints has to reach the snapshot it just sized'
    assert run_safekeep('--config', str(config_path), 'tags', 'list', '--from', '2020-01-01').returncode == 1


def test_unknown_tag_lists_the_ones_that_exist(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    dest.mkdir()
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    result = run_safekeep('--config', str(config_path), 'tags', 'show', 'nope')
    assert result.returncode == 2  # usage error: a name that was never valid
    assert 'docs' in result.stderr


def test_tags_counts_the_sources_no_tag_reaches(tmp_path, source_tree):
    """An untagged source is restorable only with --all or --source, which is worth knowing
    before a rebuild rather than during one. The count is the snapshot's, whose tags a restore reads."""
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']), (source_tree / 'real.conf', []))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    assert 'untagged in this snapshot: 1 source' in run_safekeep('--config', str(config_path), 'tags', 'list').stdout

    tagged(tmp_path, dest, (source_tree / 'notes', ['docs']), (source_tree / 'real.conf', ['wsl']))
    assert 'untagged in this snapshot: 1 source' in run_safekeep('--config', str(config_path), 'tags', 'list').stdout


def test_a_bare_string_tag_is_fatal(tmp_path, source_tree):
    """tags = "wsl" is a list of characters to Python, and the only symptom would be a restore
    selecting nothing from a snapshot whose config plainly carries the tag."""
    dest = tmp_path / 'dest'
    dest.mkdir()
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': 'wsl'}])
    result = run_safekeep('--config', str(config_path), 'tags', 'list')
    assert result.returncode == 1
    assert 'list of strings' in result.stderr


# --- files ----------------------------------------------------------------------------


def two_machines(tmp_path, source_tree):
    """An older snapshot holding files the source has since lost, then a newer one without them.

    The work-box case: one WSL image backed these up, the next never got them back, and every
    snapshot since was taken without them. One of them is nested deep, which is the shape that
    made a per-snapshot tree large for the few files that mattered.
    """
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    deep = source_tree / 'notes' / 'a' / 'b' / 'c' / 'deep.md'
    deep.parent.mkdir(parents=True)
    deep.write_text('deep\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    age_todays_snapshot(dest)

    shutil.rmtree(source_tree / 'notes' / 'a')
    (source_tree / 'notes' / 'secret.txt').unlink()
    (source_tree / 'notes' / 'plain.md').write_text('changed\n')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    return config_path, dest


def files_json(config_path, *args, env=None):
    result = run_safekeep('--config', str(config_path), 'files', 'list', '--json', *args, env=env)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_files_missing_names_what_only_an_older_snapshot_holds(tmp_path, source_tree):
    config_path, _ = two_machines(tmp_path, source_tree)
    rows = files_json(config_path, '--missing')
    assert {row['path'] for row in rows} == {
        str(source_tree / 'notes' / 'secret.txt'),
        str(source_tree / 'notes' / 'a' / 'b' / 'c' / 'deep.md'),
    }
    assert {row['snapshot'] for row in rows} == {'2020-01-01'}
    assert not any(row['here'] for row in rows)


def test_files_takes_each_file_from_the_newest_snapshot_holding_it(tmp_path, source_tree):
    config_path, dest = two_machines(tmp_path, source_tree)
    rows = {row['path']: row for row in files_json(config_path)}
    newest = rows[str(source_tree / 'notes' / 'plain.md')]
    assert newest['snapshot'] == latest_snapshot(dest).name
    assert newest['here']
    assert Path(newest['stored']).read_text() == 'changed\n'


def test_files_from_reads_only_the_snapshot_named(tmp_path, source_tree):
    config_path, _ = two_machines(tmp_path, source_tree)
    rows = files_json(config_path, '--from', '2020-01-01')
    assert {row['snapshot'] for row in rows} == {'2020-01-01'}
    older = next(row for row in rows if row['path'] == str(source_tree / 'notes' / 'plain.md'))
    assert Path(older['stored']).read_text() == 'plain\n'


def test_files_names_a_file_where_it_belongs_on_this_machine(tmp_path, source_tree):
    """A snapshot taken under another username still lines up with this machine's home, which is
    what decides whether the file is here."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    relocate_under_home(latest_snapshot(dest), source_tree / 'notes', '/home/someone-else')

    home = tmp_path / 'home'
    env = {**os.environ, 'HOME': str(home)}
    wanted = str(home / 'notes' / 'plain.md')
    assert not next(row for row in files_json(config_path, env=env) if row['path'] == wanted)['here']

    (home / 'notes').mkdir(parents=True)
    (home / 'notes' / 'plain.md').write_text('plain\n')
    assert next(row for row in files_json(config_path, env=env) if row['path'] == wanted)['here']


def test_files_hands_over_the_restore_that_brings_one_back(tmp_path, source_tree):
    """Run with -n added, so the proof that it runs as printed writes nothing."""
    config_path, _ = two_machines(tmp_path, source_tree)
    out = run_safekeep('--config', str(config_path), 'files', 'list', '--missing').stdout
    restore = printed_after('restore one:', out)
    assert restore[restore.index('--from') + 1] == '2020-01-01'

    rehearsed = run_safekeep(*restore, '-n')
    assert rehearsed.returncode == 0, rehearsed.stderr
    assert 'would restore 1 path inside a source' in rehearsed.stdout


def test_an_empty_files_listing_is_an_empty_array(tmp_path, source_tree):
    """Before the first backup, and after one that left nothing behind."""
    dest = tmp_path / 'dest'
    dest.mkdir()
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    assert files_json(config_path) == []
    run_safekeep('--config', str(config_path), 'backup', 'run')
    assert files_json(config_path, '--missing') == []


# --- json -----------------------------------------------------------------------------


def read_json(config_path, *args):
    result = run_safekeep('--config', str(config_path), *args, '--json')
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_snapshots_list_json_flags_a_snapshot_without_a_manifest(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    dest.mkdir()
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    assert read_json(config_path, 'snapshots', 'list') == []

    run_safekeep('--config', str(config_path), 'backup', 'run', '--label', 'why')
    (dest / '2020-01-01').mkdir()
    newest, bare = read_json(config_path, 'snapshots', 'list')
    assert (newest['label'], newest['source_count'], newest['files']) == ('why', 1, 3)
    assert (bare['snapshot'], bare['restorable'], bare['files']) == ('2020-01-01', False, None)


def test_snapshots_show_json_carries_its_sources_and_fails_on_an_absent_one(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    name = latest_snapshot(dest).name

    record = read_json(config_path, 'snapshots', 'show', name)
    assert [(row['source'], row['kinds'], row['files']) for row in record['sources']] == [(str(source_tree / 'notes'), ['path'], 3)]

    files = read_json(config_path, 'snapshots', 'show', name, '--source', str(source_tree / 'notes'))
    assert {row['path'] for row in files} == {str(source_tree / 'notes' / leaf) for leaf in ('plain.md', 'secret.txt', 'run.sh')}
    assert read_json(config_path, 'snapshots', 'show', name, '--source', 'notes') == files

    absent = run_safekeep('--config', str(config_path), 'snapshots', 'show', '2020-01-01', '--json')
    assert absent.returncode == 1
    assert absent.stdout == ''


def test_tags_json_sizes_each_tag_against_the_snapshot_it_names(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = tagged(tmp_path, dest, (source_tree / 'notes', ['docs']))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    (docs,) = read_json(config_path, 'tags', 'list')
    assert docs['tag'] == 'docs'
    assert docs['snapshot'] == latest_snapshot(dest).name
    assert [(row['source'], row['files'], row['note']) for row in docs['sources']] == [(str(source_tree / 'notes'), 3, None)]
    assert read_json(config_path, 'tags', 'show', 'docs') == docs


def test_config_show_json_is_the_config_as_resolved(tmp_path, source_tree):
    config_path = write_config(tmp_path, tmp_path / 'dest', back_up_paths=paths(source_tree / 'notes'), skip_files_over_mb=5, surprise=1)
    shown = read_json(config_path, 'config', 'show')
    assert shown['back_up_paths'] == [{'path': str(source_tree / 'notes'), 'tags': []}]
    assert shown['git']['back_up_untracked_files'] is True
    assert shown['skip_names_matching'] == safekeep.DEFAULT_SKIP_NAMES
    assert shown['skip_files_over_mb'] == 5
    assert shown['defaulted'] == ['skip_names_matching', 'git.back_up_untracked_files', 'git.back_up_ignored_files_matching']
    assert shown['warnings'] == ['surprise: unrecognized key, ignored']


# --- config edit ----------------------------------------------------------------------


def test_config_edit_reports_what_the_edit_introduced(tmp_path, source_tree):
    """The moment to learn a key is retired is while the editor is still in hand."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    env = editor_writing(tmp_path, f'back_up_to = "{dest}"\nkeep = 5\n')

    result = run_safekeep('--config', str(config_path), 'config', 'edit', env=env)
    assert result.returncode == 0
    assert 'retention was removed' in plain(result.stdout)


def test_config_edit_opens_a_config_that_no_longer_loads(tmp_path):
    """A config that fails to load is the main reason to open one, so edit resolves the path
    without loading it — loading first would exit before the editor could fix anything."""
    config_path = tmp_path / 'test.toml'
    config_path.write_text('back_up_to =\n')
    fixed = 'back_up_to = "/tmp/somewhere"\n'

    result = run_safekeep('--config', str(config_path), 'config', 'edit', env=editor_writing(tmp_path, fixed))
    assert result.returncode == 0, result.stderr
    assert config_path.read_text() == fixed


def test_config_edit_reports_an_edit_that_broke_the_file(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))

    result = run_safekeep('--config', str(config_path), 'config', 'edit', env=editor_writing(tmp_path, 'back_up_to =\n'))
    assert result.returncode == 1


def test_config_edit_interrupted_in_the_editor_reads_the_file_back_and_exits_130(tmp_path, source_tree):
    """Ctrl-C reaches safekeep as well as the editor, and the read-back is still owed. The read-back
    has no effect but its report, so the test looks for the path that report is built from."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    script = tmp_path / 'interrupted-editor.py'
    script.write_text('import os\nimport signal\n\nos.kill(os.getppid(), signal.SIGINT)\n')
    env = {key: value for key, value in os.environ.items() if key != 'VISUAL'}

    result = run_safekeep('--config', str(config_path), 'config', 'edit', env={**env, 'EDITOR': f'{sys.executable} {script}'})
    assert result.returncode == 130, result.stderr
    assert str(config_path) in result.stdout


def test_config_edit_with_no_editor_set_opens_vi(tmp_path, source_tree):
    """A blank $VISUAL counts as unset, and with no $EDITOR either the config opens in vi."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    edited = f'back_up_to = "{dest}"\n'
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    vi = bin_dir / 'vi'
    vi.write_text(f'#!{sys.executable}\nimport pathlib\nimport sys\n\npathlib.Path(sys.argv[1]).write_text({edited!r})\n')
    vi.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key != 'EDITOR'}
    env.update(VISUAL='  ', PATH=f'{bin_dir}{os.pathsep}{env["PATH"]}')

    result = run_safekeep('--config', str(config_path), 'config', 'edit', env=env)
    assert result.returncode == 0, result.stderr
    assert config_path.read_text() == edited


# --- restore --------------------------------------------------------------------------


def backup_and_restore(tmp_path, source_tree, *restore_args, config_extra=None):
    """Back up all three group shapes, then restore. The target does not exist beforehand,
    which is how a rehearsal is actually run and is half of what the file branch trips on."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree, **(config_extra or {}))
    backup = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert backup.returncode == 0, backup.stderr
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), *restore_args)
    return restore, target


def test_restore_with_a_selection_and_no_to_prints_a_rehearsal_that_runs_as_printed(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    run_safekeep('--config', str(config_path), 'backup', 'run')
    # Wide enough that the error panel holds the command on one line, as a terminal of that width would.
    wide = {**os.environ, 'COLUMNS': '1000'}

    result = run_safekeep('--config', str(config_path), 'restore', '--tag', 'docs', '-n', env=wide)
    assert result.returncode == 2
    assert 'Missing --to' in result.stderr
    lines = result.stderr.splitlines()
    (at,) = [i for i, line in enumerate(lines) if 'Rehearse this one first:' in line]
    printed = shlex.split(lines[at + 1].strip(' │'))
    assert printed[0] == 'safekeep'

    rehearsed = run_safekeep(*printed[1:])
    assert rehearsed.returncode == 0, rehearsed.stderr
    assert 'would restore 1 source' in rehearsed.stdout


def test_restore_without_selection_is_an_error_when_not_a_tty(tmp_path, source_tree):
    """The error names the snapshot it would read, and each source in it with its tags."""
    restore, _ = backup_and_restore(tmp_path, source_tree)
    assert restore.returncode == 1
    snapshot = latest_snapshot(tmp_path / 'dest').name
    assert f'which sources from {snapshot}?' in restore.stderr
    assert re.search(r'solo\.conf\s+docs secrets', restore.stderr), restore.stderr


def test_restore_all_reproduces_content_and_modes(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--all')
    assert restore.returncode == 0, restore.stderr

    restored = target / safekeep.snapshot_rel(source_tree / 'notes')
    assert (restored / 'plain.md').read_text() == 'plain\n'
    assert stat.S_IMODE((restored / 'secret.txt').stat().st_mode) == 0o600
    assert stat.S_IMODE((restored / 'run.sh').stat().st_mode) == 0o755
    assert stat.S_IMODE((restored / 'plain.md').stat().st_mode) == 0o644

    solo = target / safekeep.snapshot_rel(source_tree / 'solo.conf')
    assert solo.read_text() == 'solo\n'
    assert stat.S_IMODE(solo.stat().st_mode) == 0o600

    linked = target / safekeep.snapshot_rel(source_tree / 'linked.conf')
    assert linked.is_file() and not linked.is_symlink(), 'symlinks are dereferenced on backup'
    assert linked.read_text() == 'real\n'


def flatten_modes(snapshot):
    """Strip mode information the way an SMB/DrvFs destination does.

    A local test destination preserves modes, so rsync -a alone would reproduce them and
    the manifest replay would look correct while doing nothing. Flattening first is what
    makes the assertion about apply_modes rather than about rsync.
    """
    for path in snapshot.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)


def test_restore_repairs_modes_the_destination_could_not_store(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    flatten_modes(snapshot)
    stored = snapshot / safekeep.snapshot_rel(source_tree / 'notes')
    assert stat.S_IMODE((stored / 'secret.txt').stat().st_mode) == 0o644

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert result.returncode == 0, result.stderr

    restored = target / safekeep.snapshot_rel(source_tree / 'notes')
    assert stat.S_IMODE((restored / 'secret.txt').stat().st_mode) == 0o600
    assert stat.S_IMODE((restored / 'run.sh').stat().st_mode) == 0o755
    assert stat.S_IMODE((restored / 'plain.md').stat().st_mode) == 0o644


def test_restore_dry_run_reports_the_modes_it_would_set_not_zero(tmp_path, source_tree):
    """Nothing is written, so a count taken from the target would be zero and read as a restore
    that does not repair modes at all. secret.txt at 0600, run.sh at 0755 and solo.conf at 0600
    are the three deviations the manifest records — the rest take the defaults."""
    restore, _ = backup_and_restore(tmp_path, source_tree, '--all', '--dry-run')
    assert restore.returncode == 0, restore.stderr
    assert re.search(r'would set modes on \d+ paths:\n +3 as the snapshot recorded them, \d+ at the default 0644 or 0755\n', restore.stdout)


def test_restore_by_tag_selects_only_the_groups_carrying_it(tmp_path, source_tree):
    """'secrets' is on solo.conf alone, so the other two groups must stay out of the target —
    a tag on every group cannot show that the filter discriminates."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--tag', 'secrets')
    assert restore.returncode == 0, restore.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).read_text() == 'solo\n'
    assert not (target / safekeep.snapshot_rel(source_tree / 'notes')).exists()
    assert not (target / safekeep.snapshot_rel(source_tree / 'linked.conf')).exists()


def test_restore_by_tag_takes_every_group_carrying_it(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--tag', 'docs')
    assert restore.returncode == 0, restore.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()
    assert (target / safekeep.snapshot_rel(source_tree / 'linked.conf')).exists()


def test_a_config_holding_only_the_destination_lists_and_restores_every_snapshot(tmp_path, source_tree):
    """The new machine with only the drive: its config names no source, and the manifests carry the rest."""
    dest = tmp_path / 'dest'
    run_safekeep('--config', str(matrix_config(tmp_path, dest, source_tree)), 'backup', 'run')
    bare = tmp_path / 'bare'
    bare.mkdir()
    only_dest = write_config(bare, dest)

    listed = run_safekeep('--config', str(only_dest), 'snapshots', 'list')
    assert listed.returncode == 0, listed.stderr
    assert latest_snapshot(dest).name in listed.stdout

    target = tmp_path / 'target'
    restore = run_safekeep('--config', str(only_dest), 'restore', '--to', str(target), '--tag', 'secrets')
    assert restore.returncode == 0, restore.stderr
    solo = target / safekeep.snapshot_rel(source_tree / 'solo.conf')
    assert solo.read_text() == 'solo\n'
    assert stat.S_IMODE(solo.stat().st_mode) == 0o600


def test_restore_by_group_matches_the_source_path(tmp_path, source_tree):
    """--source is a substring of the source path, and it has to discriminate: select_groups was
    ever asserted against a hand-built manifest, never against one a backup wrote."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', 'solo.conf')
    assert restore.returncode == 0, restore.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()
    assert not (target / safekeep.snapshot_rel(source_tree / 'notes')).exists()


def test_restore_by_unknown_group_lists_the_sources_the_snapshot_has(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', 'nowhere')
    assert restore.returncode == 1
    assert str(source_tree / 'solo.conf') in plain(restore.stderr)
    assert not target.exists()


def test_restore_by_unknown_tag_says_which_tags_the_snapshot_has(tmp_path, source_tree):
    """A tag that nothing carries is a mistyped request, so it exits 2 and names the tags the
    snapshot does carry, which tells a typo from a tag added to the config after the snapshot."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--tag', 'nope')
    assert restore.returncode == 2
    assert 'nothing selected' in restore.stderr
    assert 'tags in this snapshot: docs' in plain(restore.stderr)
    assert not target.exists()
    compare = run_safekeep(*printed_after('compared with the config by:', restore.stderr))
    assert compare.returncode == 0, compare.stderr


def test_restore_by_a_tag_added_to_the_config_after_the_snapshot_is_a_miss_not_a_typo(tmp_path, source_tree):
    """The tag is real, the snapshot just predates it, so the request failed rather than was mistyped."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs']}])
    assert run_safekeep('--config', str(config_path), 'backup', 'run').returncode == 0
    write_config(tmp_path, dest, back_up_paths=[{'path': str(source_tree / 'notes'), 'tags': ['docs', 'later']}])
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 'target'), '--tag', 'later')
    assert restore.returncode == 1, restore.stderr


def narrowed_after_full(tmp_path, source_tree):
    """A full backup, then one narrowed to the secrets: the newest snapshot holds solo.conf alone.

    solo.conf changes between the two, so the full snapshot holds an older copy of it.
    """
    dest = tmp_path / 'dest'
    config_path = write_config(
        tmp_path,
        dest,
        back_up_paths=[
            {'path': str(source_tree / 'notes'), 'tags': ['notes']},
            {'path': str(source_tree / 'solo.conf'), 'tags': ['secrets']},
        ],
    )
    run_safekeep('--config', str(config_path), 'backup', 'run')
    full = age_todays_snapshot(dest).name
    (source_tree / 'solo.conf').write_text('changed\n')
    run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'secrets')
    return config_path, full


def test_a_selection_every_source_matches_writes_a_full_snapshot(tmp_path, source_tree):
    """Every source in the matrix config carries docs, so --tag docs leaves nothing out."""
    dest = tmp_path / 'dest'
    run = run_safekeep('--config', str(matrix_config(tmp_path, dest, source_tree)), 'backup', 'run', '--tag', 'docs')
    assert run.returncode == 0, run.stderr
    assert 'every source matches docs, so this snapshot is a full one' in run.stdout
    assert safekeep.read_manifest(latest_snapshot(dest))['narrowed_to'] is None


def test_two_runs_sharing_a_second_hold_everything_if_either_was_full():
    """`backup run && backup run --tag secrets` inside one second writes one snapshot holding both."""
    full: dict[str, Any] = {'groups': [], 'modes': {}, 'symlinks': {}, 'skipped_large': [], 'narrowed_to': None}
    secrets = full | {'narrowed_to': {'tags': ['secrets'], 'sources': []}}
    notes = full | {'narrowed_to': {'tags': [], 'sources': ['notes']}}
    assert safekeep.merge_manifest(full, secrets)['narrowed_to'] is None
    assert safekeep.merge_manifest(secrets, full)['narrowed_to'] is None
    assert safekeep.merge_manifest(secrets, notes)['narrowed_to'] == {'tags': ['secrets'], 'sources': ['notes']}


def test_every_listing_of_snapshots_marks_the_narrowed_one(tmp_path, source_tree, monkeypatch):
    config_path, full = narrowed_after_full(tmp_path, source_tree)
    dest = tmp_path / 'dest'
    narrowed = latest_snapshot(dest).name

    listed = run_safekeep('--config', str(config_path), 'snapshots', 'list')
    rows = {line.split()[0]: line for line in listed.stdout.splitlines() if line.startswith('  ')}
    assert 'narrowed' in rows[narrowed]
    assert 'narrowed' not in rows[full]
    host = os.uname().nodename
    assert rows[narrowed].index(host) == rows[full].index(host), 'the column after the mark lines up'

    as_json = json.loads(run_safekeep('--config', str(config_path), 'snapshots', 'list', '--json').stdout)
    assert {s['snapshot']: s['narrowed_to'] for s in as_json} == {narrowed: {'tags': ['secrets'], 'sources': []}, full: None}

    shown = run_safekeep('--config', str(config_path), 'snapshots', 'show', narrowed)
    assert 'narrowed to: --tag secrets, so it holds only the sources that matched' in shown.stdout

    captured: dict[str, Any] = {}

    def fake_fzf(lines, args):
        captured['lines'] = [line.split('\t') for line in lines]
        return [lines[0]]

    monkeypatch.setattr(safekeep, 'fzf', fake_fzf)
    safekeep.pick_snapshot(dest, config_path)
    picked = {name: block for block, name in captured['lines']}
    assert 'narrowed' in picked[narrowed]
    assert 'narrowed' not in picked[full]


def test_restore_all_from_a_narrowed_newest_snapshot_prints_the_restore_of_what_it_lacks(tmp_path, source_tree):
    """A new machine restoring everything gets what the narrowed run took, then the command for the rest.

    That command names the missing sources alone, so the older copy of solo.conf the full snapshot
    holds never replaces the newer one just restored.
    """
    config_path, full = narrowed_after_full(tmp_path, source_tree)
    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert restored.returncode == 1, 'a restore of part of --all is not a clean one'
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()
    assert not (target / safekeep.snapshot_rel(source_tree / 'notes')).exists()

    rest = printed_after('the newest snapshot holding it:', restored.stdout)
    assert rest[rest.index('--from') + 1] == full
    filled = run_safekeep(*rest)
    assert filled.returncode == 0, filled.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').read_text() == 'plain\n'
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).read_text() == 'changed\n'


def test_each_source_a_narrowed_snapshot_lacks_comes_from_the_newest_snapshot_holding_it(tmp_path, source_tree):
    """A full run, then one narrowed to the secrets, then one to the notes. The secrets come from the
    middle run, which holds the newer solo.conf, and the full one has nothing left to give."""
    config_path, full = narrowed_after_full(tmp_path, source_tree)
    dest = tmp_path / 'dest'
    middle = age_todays_snapshot(dest, '2021-01-01').name
    run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'notes')

    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert restored.returncode == 1, restored.stderr
    offered = [line for line in restored.stdout.splitlines() if 'it lacks from' in line]
    assert len(offered) == 1, offered
    rest = printed_after('the newest snapshot holding it:', restored.stdout)
    assert rest[rest.index('--from') + 1] == middle
    assert run_safekeep(*rest).returncode == 0
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).read_text() == 'changed\n'


def test_a_narrowed_snapshot_named_by_from_is_restored_without_offering_the_rest(tmp_path, source_tree):
    """--from chose this snapshot on purpose, so the restore names its narrowing and offers nothing else."""
    config_path, _ = narrowed_after_full(tmp_path, source_tree)
    narrowed = latest_snapshot(tmp_path / 'dest').name
    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--from', narrowed, '--all')
    assert restored.returncode == 0, restored.stderr
    assert 'taken by a run narrowed to --tag secrets' in restored.stdout
    assert 'it lacks' not in restored.stdout


def prefixed_sources(tmp_path, source_tree):
    """A config holding notes and notes-old, whose path the first one's is a prefix of."""
    (source_tree / 'notes-old').mkdir()
    (source_tree / 'notes-old' / 'kept.md').write_text('older\n')
    dest = tmp_path / 'dest'
    return dest, write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes', source_tree / 'notes-old'))


def test_a_backup_source_naming_an_entry_exactly_leaves_out_the_entry_it_prefixes(tmp_path, source_tree):
    dest, config_path = prefixed_sources(tmp_path, source_tree)
    run = run_safekeep('--config', str(config_path), 'backup', 'run', '--source', str(source_tree / 'notes'))
    assert run.returncode == 0, run.stderr
    assert sources_of(latest_snapshot(dest)) == {str(source_tree / 'notes')}


def test_the_restore_of_what_a_narrowed_snapshot_lacks_leaves_out_a_source_its_path_prefixes(tmp_path, source_tree):
    """The narrowed run took notes-old, so the printed --source for notes must not select notes-old
    from the older snapshot and put its older copy back."""
    dest, config_path = prefixed_sources(tmp_path, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    age_todays_snapshot(dest)
    # A different size, or rsync's quick check reads a change inside the same second as no change.
    (source_tree / 'notes-old' / 'kept.md').write_text('the newer copy\n')
    run_safekeep('--config', str(config_path), 'backup', 'run', '--source', str(source_tree / 'notes-old'))

    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert restored.returncode == 1, restored.stderr
    rest = printed_after('the newest snapshot holding it:', restored.stdout)
    assert run_safekeep(*rest).returncode == 0
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()
    assert (target / safekeep.snapshot_rel(source_tree / 'notes-old') / 'kept.md').read_text() == 'the newer copy\n'


def test_a_restore_naming_a_source_the_newest_snapshot_lacks_misses_rather_than_restoring_the_one_beside_it(tmp_path, source_tree):
    """After `backup run --source notes-old`, `restore --source notes` finds notes only in the snapshot before."""
    dest, config_path = prefixed_sources(tmp_path, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    full = age_todays_snapshot(dest).name
    run_safekeep('--config', str(config_path), 'backup', 'run', '--source', str(source_tree / 'notes-old'))

    target = tmp_path / 'target'
    missed = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--source', str(source_tree / 'notes'))
    assert missed.returncode == 1
    assert not target.exists()
    retry = printed_after('restore it from the newest snapshot that holds it:', missed.stderr)
    assert retry[retry.index('--from') + 1] == full


def test_a_backup_source_typed_with_a_trailing_slash_selects_that_source(tmp_path, source_tree):
    """Tab completion ends a directory with a slash, and `backup run --source ~/code/app/` is how it arrives."""
    dest, config_path = prefixed_sources(tmp_path, source_tree)
    run = run_safekeep('--config', str(config_path), 'backup', 'run', '--source', f'{source_tree / "notes"}/')
    assert run.returncode == 0, run.stderr
    assert sources_of(latest_snapshot(dest)) == {str(source_tree / 'notes')}


def test_a_tag_restore_from_a_narrowed_snapshot_prints_the_restore_of_the_tagged_sources_it_lacks(tmp_path, source_tree):
    """Both sources carry secrets and `backup run --source` took one, so `restore --tag secrets` brings
    back that one and prints the restore of the other."""
    dest = tmp_path / 'dest'
    secrets = [{'path': str(source_tree / name), 'tags': ['secrets']} for name in ('notes', 'solo.conf')]
    config_path = write_config(tmp_path, dest, back_up_paths=secrets)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    full = age_todays_snapshot(dest).name
    run_safekeep('--config', str(config_path), 'backup', 'run', '--source', str(source_tree / 'solo.conf'))

    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--tag', 'secrets')
    assert restored.returncode == 1, restored.stderr
    rest = printed_after('the newest snapshot holding it:', restored.stdout)
    assert rest[rest.index('--from') + 1] == full
    assert run_safekeep(*rest).returncode == 0
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').read_text() == 'plain\n'


def test_files_list_fails_when_a_snapshot_manifest_cannot_be_read(tmp_path, source_tree):
    """The older snapshot's files are still listed, but the listing cannot call itself whole."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    age_todays_snapshot(dest, '2021-01-01')
    run_safekeep('--config', str(config_path), 'backup', 'run')
    (latest_snapshot(dest) / safekeep.MANIFEST_NAME).write_text('{')

    listed = run_safekeep('--config', str(config_path), 'files', 'list', '--json')
    assert listed.returncode == 1
    assert {row['snapshot'] for row in json.loads(listed.stdout)} == {'2021-01-01'}


def without_narrowing_record(snapshot_dir):
    """A manifest as safekeep 2.2.0 and earlier wrote every one, with no narrowed_to key."""
    path = snapshot_dir / safekeep.MANIFEST_NAME
    manifest = json.loads(path.read_text())
    del manifest['narrowed_to']
    path.write_text(json.dumps(manifest))


def test_a_narrowed_snapshot_written_before_the_record_does_not_end_the_walk(tmp_path, source_tree):
    """A run narrowed to the secrets under 2.2.0 left no key, and another ran under this version. The
    notes are only in the full snapshot beyond both."""
    config_path, full = narrowed_after_full(tmp_path, source_tree)
    dest = tmp_path / 'dest'
    without_narrowing_record(age_todays_snapshot(dest, '2021-01-01'))
    run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'secrets')

    target = tmp_path / 'target'
    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert restored.returncode == 1, restored.stderr
    assert 'snapshots from 2021-01-01 back' in restored.stdout
    rest = printed_after('the newest snapshot holding it:', restored.stdout)
    assert rest[rest.index('--from') + 1] == full


def test_a_full_snapshot_ends_the_walk_so_a_source_dropped_before_it_is_not_offered(tmp_path, source_tree):
    """linked.conf was in the config for the oldest run, then dropped before the full one."""
    dest = tmp_path / 'dest'
    kept = [{'path': str(source_tree / 'notes'), 'tags': ['notes']}, {'path': str(source_tree / 'solo.conf'), 'tags': ['secrets']}]
    run_safekeep(
        '--config', str(write_config(tmp_path, dest, back_up_paths=[*kept, {'path': str(source_tree / 'linked.conf')}])), 'backup', 'run'
    )
    age_todays_snapshot(dest, '2019-01-01')
    config_path = write_config(tmp_path, dest, back_up_paths=kept)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    full = age_todays_snapshot(dest).name
    run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'secrets')

    restored = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 'target'), '--all')
    assert restored.returncode == 1, restored.stderr
    offered = [line for line in restored.stdout.splitlines() if 'it lacks from' in line]
    assert len(offered) == 1 and full in offered[0], offered
    assert 'linked.conf' not in restored.stdout


@pytest.mark.parametrize('selection', ['tag', 'source'])
def test_a_selection_a_narrowed_run_left_out_prints_the_restore_from_the_snapshot_holding_it(tmp_path, source_tree, selection):
    """A run narrowed by --tag leaves the newest snapshot without the other sources. The miss names
    the older snapshot that holds them, in a restore that runs as printed."""
    config_path, full = narrowed_after_full(tmp_path, source_tree)

    target = tmp_path / 'target'
    chosen = ['--tag', 'notes'] if selection == 'tag' else ['--source', str(source_tree / 'notes')]
    missed = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), *chosen)
    assert missed.returncode == 1
    retry = printed_after('restore it from the newest snapshot that holds it:', missed.stderr)
    assert retry[retry.index('--from') + 1] == full

    restored = run_safekeep(*retry)
    assert restored.returncode == 0, restored.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').read_text() == 'plain\n'


def test_tags_show_offers_the_older_snapshot_that_carries_a_tag_a_narrowed_run_left_out(tmp_path, source_tree):
    """Taking another snapshot is the advice only when no snapshot carries the tag."""
    config_path, full = narrowed_after_full(tmp_path, source_tree)

    shown = run_safekeep('--config', str(config_path), 'tags', 'show', 'notes')
    assert 'backup run' not in shown.stdout
    restore = printed_after('restore by the tag from the newest snapshot that carries it:', shown.stdout)
    assert restore[restore.index('--from') + 1] == full
    assert run_safekeep(*restore, '-n').returncode == 0

    # The listing sized against the narrowed snapshot says so, and offers the full one to list against.
    listed = run_safekeep('--config', str(config_path), 'tags', 'list', '--json')
    assert {tag['narrowed_to']['tags'][0] for tag in json.loads(listed.stdout)} == {'secrets'}
    every_tag = printed_after(
        'the tags of every source, from the newest full snapshot:', run_safekeep('--config', str(config_path), 'tags', 'list').stdout
    )
    assert every_tag[every_tag.index('--from') + 1] == full
    assert run_safekeep(*every_tag).returncode == 0


def test_tags_show_offers_the_older_snapshot_holding_a_tags_sources_untagged_after_a_narrowed_run(tmp_path, source_tree):
    """The tag was added after the full snapshot, then a narrowed run left the source out."""
    dest = tmp_path / 'dest'
    untagged: list[dict[str, Any]] = [{'path': str(source_tree / 'notes')}, {'path': str(source_tree / 'solo.conf'), 'tags': ['secrets']}]
    run_safekeep('--config', str(write_config(tmp_path, dest, back_up_paths=untagged)), 'backup', 'run')
    full = age_todays_snapshot(dest).name
    config_path = write_config(tmp_path, dest, back_up_paths=[untagged[0] | {'tags': ['notes']}, untagged[1]])
    run_safekeep('--config', str(config_path), 'backup', 'run', '--tag', 'secrets')

    # A home of its own, so the rehearsal the printed restore names lands inside the test.
    home = tmp_path / 'home'
    home.mkdir()
    shown = run_safekeep('--config', str(config_path), 'tags', 'show', 'notes', env=home_env(home))
    assert 'backup run' not in shown.stdout
    restore = printed_after('restore them by path from the newest snapshot that holds them, untagged:', shown.stdout)
    assert restore[restore.index('--from') + 1] == full
    ran = run_safekeep(*restore, env=home_env(home))
    assert ran.returncode == 0, ran.stderr
    rehearsal = home / '.cache' / 'safekeep' / 'rehearsal'
    assert (rehearsal / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()


def test_restore_dry_run_writes_nothing(tmp_path, source_tree):
    """The rehearsal: every group shape, into a target that does not exist yet. The exit code
    is half the assertion, because an empty target is also what a crash leaves behind. A
    single-file group is the shape that could crash: rsync cannot be given a file destination
    under a directory a dry run may not create."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--all', '--dry-run')
    assert restore.returncode == 0, restore.stderr
    assert 'would restore 3 sources' in plain(restore.stdout)
    assert not target.exists()


def conflicting(tmp_path, source_tree, policy, existing_text='mine\n', existing_age=None):
    """Restore over a target that already holds `existing_text`, under one conflict policy.

    Both shapes conflict: plain.md inside the directory group, and solo.conf as a group that is
    itself a file. rsync is given a different destination form for each, so a policy verified on
    one is not verified on the other.

    `existing_age` offsets the pre-existing file's mtime from now, in seconds. A --update test
    has to state which side is newer rather than inherit whatever ordering fell out of how long
    the backup took — the file is written after the snapshot, so by default it is the newer one.
    """
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    backup = run_safekeep('--config', str(config_path), 'backup', 'run')
    assert backup.returncode == 0, backup.stderr

    in_dir = target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md'
    as_file = target / safekeep.snapshot_rel(source_tree / 'solo.conf')
    for path in (in_dir, as_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing_text)
        if existing_age is not None:
            when = time.time() + existing_age
            os.utime(path, (when, when))

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all', '--on-conflict', policy)
    assert result.returncode == 0, result.stderr
    return in_dir, as_file


def test_restore_backs_up_conflicting_files_by_default(tmp_path, source_tree):
    in_dir, as_file = conflicting(tmp_path, source_tree, 'backup')
    assert in_dir.read_text() == 'plain\n'
    assert in_dir.with_name('plain.md.pre-restore').read_text() == 'mine\n'
    assert as_file.read_text() == 'solo\n'
    assert as_file.with_name('solo.conf.pre-restore').read_text() == 'mine\n'


def test_restore_skip_conflict_leaves_existing_alone(tmp_path, source_tree):
    in_dir, as_file = conflicting(tmp_path, source_tree, 'skip')
    assert in_dir.read_text() == 'mine\n'
    assert as_file.read_text() == 'mine\n'


def test_restore_overwrite_conflict_keeps_no_copy(tmp_path, source_tree):
    """overwrite is the policy with nothing to fall back on, so the absence of a .pre-restore
    file beside it is the assertion that matters."""
    in_dir, as_file = conflicting(tmp_path, source_tree, 'overwrite')
    assert in_dir.read_text() == 'plain\n'
    assert as_file.read_text() == 'solo\n'
    assert not in_dir.with_name('plain.md.pre-restore').exists()
    assert not as_file.with_name('solo.conf.pre-restore').exists()


def test_restore_newer_conflict_keeps_a_target_file_that_is_newer(tmp_path, source_tree):
    in_dir, as_file = conflicting(tmp_path, source_tree, 'newer', existing_age=60)
    assert in_dir.read_text() == 'mine\n'
    assert as_file.read_text() == 'mine\n'


def test_restore_newer_conflict_replaces_a_target_file_that_is_older(tmp_path, source_tree):
    """The other half: --update holds a file back only when it is genuinely the newer one, so
    the same policy over an older target has to write. Without this, 'newer' passes its test by
    never restoring anything."""
    in_dir, as_file = conflicting(tmp_path, source_tree, 'newer', existing_age=-3600)
    assert in_dir.read_text() == 'plain\n'
    assert as_file.read_text() == 'solo\n'


def test_restore_counts_and_sizes_each_source_in_path_order(tmp_path, source_tree):
    """A restore compares by checksum and then sets a mode per restored path, which on a real
    tree is minutes with nothing on screen. Each source names itself, its position, and the size
    the manifest recorded before rsync is called on it, so a wait belongs to a named source
    rather than to the tool as a whole.

    Path order, not config order: the manifest's order is only meaningful to whoever wrote the
    config, and these are the same three entries the config lists in another order entirely."""
    restore, _ = backup_and_restore(tmp_path, source_tree, '--all')
    out = plain(restore.stdout)
    for position, name in enumerate(['linked.conf', 'notes', 'solo.conf'], start=1):
        assert re.search(rf'\[{position}/3\] \S*{re.escape(name)}\s+\d+ files?\s+\d+ B', out), f'{name} is out of order or unsized'


def test_restore_writes_no_redraw_sequences_when_redirected(tmp_path, source_tree):
    """The live lines redraw with a carriage return, which collapses a captured log into one
    unreadable line — and a restore is exactly the thing run under tee. Off a terminal the
    per-group lines carry the whole report on their own."""
    restore, _ = backup_and_restore(tmp_path, source_tree, '--all')
    assert '\r' not in restore.stdout


def test_restore_skips_a_group_missing_from_the_snapshot(tmp_path, source_tree):
    """A manifest can name a group whose files are not there — a snapshot copied in part, or a
    manifest merged from a run whose files were later removed by hand."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    (snapshot / safekeep.snapshot_rel(source_tree / 'solo.conf')).unlink()

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert result.returncode == 0, result.stderr
    assert 'not present in snapshot' in plain(result.stdout)
    assert 'restored 2 sources' in plain(result.stdout)
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()


def test_restore_reports_dereferenced_symlinks(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--all')
    assert '1 restored path was a symlink when backed up, and is now a real file' in plain(restore.stdout)
    assert (target / safekeep.snapshot_rel(source_tree / 'linked.conf')).is_file()


def test_restore_skip_symlinked_omits_only_the_symlinked_group(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--all', '--skip-symlinked')
    assert restore.returncode == 0, restore.stderr
    assert 'was a symlink' in plain(restore.stdout)
    assert not (target / safekeep.snapshot_rel(source_tree / 'linked.conf')).exists()
    assert (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()


def config_dir_with_a_symlinked_subdir(tmp_path):
    """A path entry over a config directory whose nvim subdirectory is a symlink into a shared
    checkout, backed up. Returns the config, and the file under the link."""
    config = tmp_path / 'src' / 'config'
    config.mkdir(parents=True)
    (config / 'app.toml').write_text('app\n')
    shared = tmp_path / 'shared' / 'nvim'
    shared.mkdir(parents=True)
    (shared / 'init.lua').write_text('init\n')
    (config / 'nvim').symlink_to(shared)

    config_path = write_config(tmp_path, tmp_path / 'dest', back_up_paths=paths(config))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    return config_path, config / 'nvim' / 'init.lua'


def test_skip_symlinked_skips_a_file_restored_from_under_a_directory_that_was_a_symlink(tmp_path):
    """A path entry over a config dir whose nvim subdir was a symlink, restoring init.lua under
    it. Where that link still exists, rsync writes through it into the checkout it points at."""
    config_path, init = config_dir_with_a_symlinked_subdir(tmp_path)
    target = tmp_path / 'target'
    args = ('--config', str(config_path), 'restore', '--to', str(target), '--source', str(init), '--skip-symlinked')
    restore = run_safekeep(*args)
    assert restore.returncode == 0, restore.stderr
    assert 'which was a symlink' in plain(restore.stdout)
    assert not (target / safekeep.snapshot_rel(init)).exists()


def test_restoring_a_file_from_under_a_directory_that_was_a_symlink_names_the_link(tmp_path):
    """A path entry over a config dir whose nvim subdir was a symlink, restoring init.lua under
    it without --skip-symlinked: the file is restored, and the run names the link it sat under."""
    config_path, init = config_dir_with_a_symlinked_subdir(tmp_path)
    target = tmp_path / 'target'
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--source', str(init))
    assert restore.returncode == 0, restore.stderr
    assert (target / safekeep.snapshot_rel(init)).read_text() == 'init\n'
    out = plain(restore.stdout)
    assert 'a directory above these paths was a symlink' in out
    assert f'{init.parent} -> {tmp_path / "shared" / "nvim"}' in out


def test_restore_refuses_a_snapshot_without_a_manifest(tmp_path):
    dest = tmp_path / 'dest'
    (dest / '2026-01-01').mkdir(parents=True)
    config_path = write_config(tmp_path, dest)
    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 't'), '--from', '2026-01-01', '--all')
    assert result.returncode == 1
    assert 'no manifest' in result.stderr
    assert 'rsync' in result.stderr


def test_remap_home_rewrites_only_the_home_prefix():
    assert safekeep.remap_home('/home/old/notes', '/home/old', '/home/new') == '/home/new/notes'
    assert safekeep.remap_home('/home/old', '/home/old', '/home/new') == '/home/new'
    assert safekeep.remap_home('/mnt/c/docs', '/home/old', '/home/new') == '/mnt/c/docs'
    assert safekeep.remap_home('/home/older/x', '/home/old', '/home/new') == '/home/older/x'


def test_restore_remaps_a_different_home(tmp_path, source_tree):
    """A snapshot taken under another user's home lands under this one's."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    relocate_under_home(latest_snapshot(dest), source_tree / 'notes', '/home/someone-else')

    run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')

    landed = target / safekeep.snapshot_rel(str(Path.home()) + '/notes')
    assert (landed / 'plain.md').read_text() == 'plain\n'
    assert stat.S_IMODE((landed / 'secret.txt').stat().st_mode) == 0o600


def test_restore_source_names_a_single_file_source_under_this_machines_home(tmp_path, source_tree):
    """`files list` prints a single-file source under this machine's home, and the snapshot
    recorded it under the home it was taken in."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'solo.conf'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    relocate_under_home(latest_snapshot(dest), source_tree / 'solo.conf', '/home/someone-else')

    home = tmp_path / 'home'
    env = {**os.environ, 'HOME': str(home)}
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--source', str(home / 'solo.conf'), env=env)
    assert restore.returncode == 0, restore.stderr

    landed = target / safekeep.snapshot_rel(home / 'solo.conf')
    assert landed.read_text() == 'solo\n'
    assert stat.S_IMODE(landed.stat().st_mode) == 0o600


def test_restore_source_takes_a_whole_source_typed_with_a_trailing_slash(tmp_path, source_tree):
    """Tab completion ends a directory with a slash, so `~/.ssh/` is how a source gets typed."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', str(source_tree / 'notes') + '/')
    assert restore.returncode == 0, restore.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').read_text() == 'plain\n'


def test_restore_source_inside_a_source_restores_that_file_alone(tmp_path, source_tree):
    """`files list` prints one path per file, and that path is what gets handed to restore."""
    secret = source_tree / 'notes' / 'secret.txt'
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', str(secret))
    assert restore.returncode == 0, restore.stderr
    assert 'restored 1 path inside a source' in plain(restore.stdout)

    landed = target / safekeep.snapshot_rel(secret)
    assert landed.read_text() == 'secret\n'
    assert stat.S_IMODE(landed.stat().st_mode) == 0o600
    assert not (landed.parent / 'plain.md').exists()
    assert not (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()


def test_restore_source_inside_a_source_takes_a_whole_directory(tmp_path, source_tree):
    sub = source_tree / 'notes' / 'sub'
    sub.mkdir()
    (sub / 'one.md').write_text('one\n')
    (sub / 'two.md').write_text('two\n')
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', str(sub))
    assert restore.returncode == 0, restore.stderr

    landed = target / safekeep.snapshot_rel(sub)
    assert sorted(path.name for path in landed.iterdir()) == ['one.md', 'two.md']
    assert not (landed.parent / 'plain.md').exists()


def test_restoring_one_file_puts_back_the_modes_of_the_directories_it_creates(tmp_path, source_tree):
    """One file into a fresh ~/.ssh is exactly when that directory's 0700 has to come back. The
    whole-source restore always had the directory as an entry; one file inside it has to add it."""
    private = source_tree / 'notes' / 'private'
    private.mkdir()
    (private / 'key').write_text('key\n')
    private.chmod(0o700)
    (source_tree / 'notes').chmod(0o755)

    restore, target = backup_and_restore(tmp_path, source_tree, '--source', str(private / 'key'))
    assert restore.returncode == 0, restore.stderr
    assert stat.S_IMODE((target / safekeep.snapshot_rel(private)).stat().st_mode) == 0o700
    assert stat.S_IMODE((target / safekeep.snapshot_rel(source_tree / 'notes')).stat().st_mode) == 0o755


def test_restore_source_naming_nothing_the_snapshot_holds_fails(tmp_path, source_tree):
    restore, target = backup_and_restore(tmp_path, source_tree, '--source', str(source_tree / 'notes' / 'never.md'))
    assert restore.returncode == 1
    assert 'nothing at that path' in plain(restore.stderr)
    assert not target.exists()


def test_restore_source_finds_a_path_this_machine_names_under_another_home(tmp_path, source_tree):
    """The snapshot recorded the file under the home it was taken in, and the path handed over is
    under this machine's, so it is mapped back before being looked up."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    relocate_under_home(latest_snapshot(dest), source_tree / 'notes', '/home/someone-else')

    home = tmp_path / 'home'
    secret_here = home / 'notes' / 'secret.txt'
    env = {**os.environ, 'HOME': str(home)}
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--source', str(secret_here), env=env)
    assert restore.returncode == 0, restore.stderr

    landed = target / safekeep.snapshot_rel(secret_here)
    assert landed.read_text() == 'secret\n'
    assert stat.S_IMODE(landed.stat().st_mode) == 0o600
    assert not (landed.parent / 'plain.md').exists()


def test_restore_source_finds_a_path_inside_a_source_as_the_old_home_named_it(tmp_path, source_tree):
    """On a machine whose home differs, `snapshots show` lists a source as the snapshot recorded
    it, under the old home, and a path pasted from there names a file inside that source."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    recorded = relocate_under_home(latest_snapshot(dest), source_tree / 'notes', '/home/someone-else')

    home = tmp_path / 'home'
    env = {**os.environ, 'HOME': str(home)}
    restore = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--source', f'{recorded}/secret.txt', env=env)
    assert restore.returncode == 0, restore.stderr

    landed = target / safekeep.snapshot_rel(home / 'notes' / 'secret.txt')
    assert landed.read_text() == 'secret\n'
    assert not (landed.parent / 'plain.md').exists()


def test_snapshots_show_source_takes_a_source_as_this_machine_names_it(tmp_path, source_tree):
    """On a machine whose home differs, `files list` prints every path under this machine's home,
    and that is the form a source gets copied out of it in."""
    dest = tmp_path / 'dest'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')
    snapshot = latest_snapshot(dest)
    recorded = relocate_under_home(snapshot, source_tree / 'notes', '/home/someone-else')

    home = tmp_path / 'home'
    env = {**os.environ, 'HOME': str(home)}
    args = ('--config', str(config_path), 'snapshots', 'show', snapshot.name, '--source', str(home / 'notes'), '--json')
    result = run_safekeep(*args, env=env)
    assert result.returncode == 0, result.stderr

    plain_md = next(row for row in json.loads(result.stdout) if row['path'].endswith('plain.md'))
    assert (plain_md['path'], plain_md['recorded']) == (str(home / 'notes' / 'plain.md'), f'{recorded}/plain.md')


def test_repo_groups_sharing_a_subtree_are_restored_once(tmp_path):
    """The untracked and ignored groups come from the same repo, so the subtree copies once."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.gitignore').write_text('secrets.env\n')
    git_commit_all(repo, '.gitignore')
    (repo / 'wip.txt').write_text('wip\n')
    (repo / 'secrets.env').write_text('KEY=1\n')

    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, git={'repos': [{'path': str(repo)}], 'back_up_ignored_files_matching': ['secrets.env']})
    run_safekeep('--config', str(config_path), 'backup', 'run')

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    assert {g['kind'] for g in manifest['groups']} == {'git_untracked', 'git_ignored'}

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert result.returncode == 0, result.stderr
    restored = target / safekeep.snapshot_rel(repo)
    assert (restored / 'wip.txt').read_text() == 'wip\n'
    assert (restored / 'secrets.env').read_text() == 'KEY=1\n'
    assert 'restored 1 source ' in plain(result.stdout)


# --- what a restore says it is doing --------------------------------------------------


def repo_with_untracked_and_ignored(tmp_path):
    """A repo carrying one tracked file, one untracked, and one gitignored.

    tracked.sh is the file no snapshot holds and the one a restore must not touch — it is what
    a git clone puts back, and it is executable, so anything applying a default mode across the
    working tree shows up here as a lost +x bit.
    """
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / '.gitignore').write_text('secrets.env\n')
    (repo / 'tracked.sh').write_text('#!/bin/sh\n')
    (repo / 'tracked.sh').chmod(0o755)
    git_commit_all(repo, '.gitignore', 'tracked.sh')
    (repo / 'wip.txt').write_text('wip\n')
    (repo / 'secrets.env').write_text('KEY=1\n')
    return repo


def repo_config(tmp_path, dest, repo):
    return write_config(tmp_path, dest, git={'repos': [{'path': str(repo)}], 'back_up_ignored_files_matching': ['secrets.env']})


def test_restore_names_each_file_and_says_which_are_gitignored(tmp_path):
    """'restoring 2 files' says nothing about which two. The kind matters most for a repo, where
    an untracked file and a gitignored one land in the same subtree and are not the same thing
    to whoever is looking at the output."""
    dest = tmp_path / 'dest'
    repo = repo_with_untracked_and_ignored(tmp_path)
    config_path = repo_config(tmp_path, dest, repo)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(tmp_path / 'target'), '--all')
    assert result.returncode == 0, result.stderr
    out = plain(result.stdout)
    assert re.search(r'\+ wip\.txt\s+untracked', out), out
    assert re.search(r'\+ secrets\.env\s+ignored', out), out
    assert 'untracked + ignored' in out, 'the source line says what the repo contributes, not just its path'


def test_restore_leaves_the_modes_of_files_no_snapshot_holds(tmp_path):
    """For a repo, the target is the whole working tree, and the manifest has no mode for a
    tracked file it never saw. The mode pass walks only what the snapshot holds, so a tracked
    script keeps its +x and the count is of restored paths."""
    dest = tmp_path / 'dest'
    repo = repo_with_untracked_and_ignored(tmp_path)
    config_path = repo_config(tmp_path, dest, repo)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    target = tmp_path / 'target'
    standing = target / safekeep.snapshot_rel(repo)
    standing.mkdir(parents=True)
    (standing / 'tracked.sh').write_text('#!/bin/sh\n')
    (standing / 'tracked.sh').chmod(0o755)

    result = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE((standing / 'tracked.sh').stat().st_mode) == 0o755, 'a file the snapshot never held was chmodded'
    assert re.search(r'set modes on [1-9]\d? paths?', plain(result.stdout)), 'the count is of restored paths, not of the target tree'


def test_restore_says_which_files_it_replaced_and_kept_a_copy_of(tmp_path, source_tree):
    """The default policy renames what it replaces, and a .pre-restore file nobody was told about
    is indistinguishable from litter the next time the directory is read."""
    in_dir, _ = conflicting(tmp_path, source_tree, 'backup')
    assert in_dir.with_name('plain.md.pre-restore').exists()


def test_restore_reports_the_files_it_left_alone_as_unchanged(tmp_path, source_tree):
    """A second restore over an identical target transfers nothing, and silence there reads as a
    restore that failed to find its files rather than one with nothing to do."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')
    run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')

    again = run_safekeep('--config', str(config_path), 'restore', '--to', str(target), '--all')
    assert again.returncode == 0, again.stderr
    assert 'unchanged' in plain(again.stdout)
    assert '+ plain.md' not in plain(again.stdout), 'nothing was written, so nothing may claim to have been'


def test_restore_dry_run_names_the_files_it_would_write(tmp_path, source_tree):
    """A rehearsal into a directory that does not exist yet cannot ask rsync anything — the
    parent cannot be created without writing. The file list is what makes it a rehearsal."""
    restore, target = backup_and_restore(tmp_path, source_tree, '--all', '--dry-run')
    assert restore.returncode == 0, restore.stderr
    out = plain(restore.stdout)
    assert '+ plain.md' in out
    assert 'would be restored' in out
    assert not re.search(r'\d+ files? restored', out), 'nothing was written, so no total may say it was'
    assert not target.exists()


def test_ask_needs_something_to_ask(tmp_path, source_tree):
    """--on-conflict ask off a terminal would block on the first conflict with no way to answer,
    which on a restore is a hang holding an unfinished tree."""
    restore, _ = backup_and_restore(tmp_path, source_tree, '--all', '--on-conflict', 'ask')
    assert restore.returncode == 2
    assert 'this run cannot ask' in plain(restore.stderr)


def test_no_input_refuses_to_ask_even_on_a_terminal(tmp_path, source_tree):
    """The point of --no-input: rehearse the non-interactive path from a terminal, without
    having to fake a pipe to find out how the run would behave under cron."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    assert run_safekeep('--config', str(config_path), 'backup', 'run').returncode == 0

    primary, secondary = pty.openpty()
    command = [
        sys.executable,
        '-m',
        'safekeep',
        '--config',
        str(config_path),
        '--no-input',
        'restore',
        '--to',
        str(target),
        '--all',
        '--on-conflict',
        'ask',
    ]
    process = subprocess.Popen(command, stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
    os.close(secondary)
    output = b''
    try:
        while chunk := os.read(primary, 4096):
            output += chunk
    except OSError:
        pass
    assert process.wait(timeout=60) == 2
    os.close(primary)
    assert 'this run cannot ask' in plain(output.decode(errors='replace'))


def answering(tmp_path, config_path, target, answers, *extra):
    """Run a restore attached to a pty, feeding it `answers`, and return what it printed.

    A pty rather than a pipe because --on-conflict ask is gated on stdin being a terminal, and
    the gate is half of what is being tested.
    """
    primary, secondary = pty.openpty()
    command = [sys.executable, '-m', 'safekeep', '--config', str(config_path), 'restore', '--to', str(target), *extra]
    process = subprocess.Popen(command, stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
    os.close(secondary)
    os.write(primary, answers.encode())
    output = b''
    try:
        while chunk := os.read(primary, 4096):
            output += chunk
    except OSError:
        pass
    assert process.wait(timeout=60) == 0
    os.close(primary)
    return plain(output.decode(errors='replace'))


def test_ask_restores_the_files_answered_yes_and_keeps_the_rest(tmp_path, source_tree):
    """The alternative to a .pre-restore copy: decide per file, up front, and keep no copies —
    the decision was made, so there is nothing to fall back to."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    notes = target / safekeep.snapshot_rel(source_tree / 'notes')
    notes.mkdir(parents=True)
    for name in ('plain.md', 'run.sh', 'secret.txt'):
        (notes / name).write_text('mine\n')

    answering(tmp_path, config_path, target, 'y\nn\nn\n', '--source', 'notes', '--on-conflict', 'ask')
    assert (notes / 'plain.md').read_text() == 'plain\n', 'the file answered yes was not restored'
    assert (notes / 'run.sh').read_text() == 'mine\n', 'a file answered no was overwritten anyway'
    assert (notes / 'secret.txt').read_text() == 'mine\n'
    assert not list(notes.glob('*.pre-restore')), 'ask was answered, so there is nothing to keep a copy for'


def test_ask_can_be_answered_once_for_everything_remaining(tmp_path, source_tree):
    """Three prompts is fine and three hundred is not, so 'all' has to end the asking."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    notes = target / safekeep.snapshot_rel(source_tree / 'notes')
    notes.mkdir(parents=True)
    for name in ('plain.md', 'run.sh', 'secret.txt'):
        (notes / name).write_text('mine\n')

    answering(tmp_path, config_path, target, 'a\n', '--source', 'notes', '--on-conflict', 'ask')
    assert (notes / 'plain.md').read_text() == 'plain\n'
    assert (notes / 'run.sh').read_text() == '#!/bin/sh\necho hi\n'
    assert (notes / 'secret.txt').read_text() == 'secret\n'


def test_ask_quits_without_touching_what_it_had_not_reached(tmp_path, source_tree):
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = matrix_config(tmp_path, dest, source_tree)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    notes = target / safekeep.snapshot_rel(source_tree / 'notes')
    notes.mkdir(parents=True)
    for name in ('plain.md', 'run.sh', 'secret.txt'):
        (notes / name).write_text('mine\n')

    out = answering(tmp_path, config_path, target, 'q\n', '--all', '--on-conflict', 'ask')
    assert 'stopped here' in out
    assert (notes / 'plain.md').read_text() == 'mine\n'
    assert not (target / safekeep.snapshot_rel(source_tree / 'solo.conf')).exists()


def test_a_source_records_the_files_of_its_git_groups(tmp_path):
    """The manifest carries the file lists so a restore can label each file untracked or ignored
    without the repo being present — which on a rebuilt machine it is not."""
    dest = tmp_path / 'dest'
    repo = repo_with_untracked_and_ignored(tmp_path)
    config_path = repo_config(tmp_path, dest, repo)
    run_safekeep('--config', str(config_path), 'backup', 'run')

    snapshot = next(d for d in dest.iterdir() if d.is_dir())
    manifest = json.loads((snapshot / safekeep.MANIFEST_NAME).read_text())
    by_kind = {group['kind']: group for group in manifest['groups']}
    assert by_kind['git_untracked']['paths'] == [safekeep.snapshot_rel(repo / 'wip.txt')]
    assert by_kind['git_ignored']['paths'] == [safekeep.snapshot_rel(repo / 'secrets.env')]
    assert safekeep.file_kinds(manifest)[safekeep.snapshot_rel(repo / 'secrets.env')] == 'ignored'


def test_fzf_is_only_required_for_interactive_selection(tmp_path, source_tree):
    """Non-interactive restore must not depend on fzf being installed."""
    dest = tmp_path / 'dest'
    target = tmp_path / 'target'
    config_path = write_config(tmp_path, dest, back_up_paths=paths(source_tree / 'notes'))
    run_safekeep('--config', str(config_path), 'backup', 'run')

    bin_dir = tmp_path / 'fzf-less-bin'
    bin_dir.mkdir()
    for tool in ('rsync', 'git'):
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)

    result = subprocess.run(
        [sys.executable, '-m', 'safekeep', '--config', str(config_path), 'restore', '--to', str(target), '--all'],
        capture_output=True,
        text=True,
        env=dict(os.environ, PATH=str(bin_dir)),
    )
    assert result.returncode == 0, result.stderr
    assert (target / safekeep.snapshot_rel(source_tree / 'notes') / 'plain.md').exists()


# --- version and self-update ------------------------------------------------------------


def test_version_flag_prints_the_running_version():
    result = run_safekeep('--version')
    assert result.returncode == 0, result.stderr
    assert safekeep.tool_version() in result.stdout


def test_version_is_read_from_the_installed_metadata():
    """Not a constant in the source. The release tag is the version, and a copy in
    the module would be the one that goes stale."""
    assert safekeep.tool_version() != 'unknown', 'the test environment installs safekeep'
    assert 'safekeep' not in safekeep.tool_version()
