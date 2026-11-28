#!/usr/bin/env python3
"""Turn Cursor's saved Max Mode flag off before a cursor job or smoke run.

A headless `cursor-agent --model <slug>` run uses Max Mode when the saved
top-level `maxMode` in `cli-config.json` is `true`, and nothing on that path
turns the flag off, so one Max Mode run makes every later run request it.
This is the only write Handoff makes to Cursor's configuration.

    cursor-max-mode.py off [--dry-run]

Exit 0 prints `reset <path>`, `on <path>` (dry-run only) or `off <path>`.
A refusal exits 1 with the reason on stderr. `reset_off(env)` is the importable
form: it takes the environment mapping the Cursor process will get.
"""
import argparse
import json
import os
import pwd
import stat
import sys
import tempfile

MAX_TRIES = 3


class MaxModeError(Exception):
    """A refusal: the message names the path and the fix."""


def config_path(env):
    """Return the `cli-config.json` the Cursor CLI reads for this environment."""
    raw = env.get("CURSOR_CONFIG_DIR")
    if raw is not None and raw.strip():
        base, var = raw, "CURSOR_CONFIG_DIR"
    else:
        xdg = env.get("XDG_CONFIG_HOME")
        if xdg is not None and xdg.strip():
            base, var = os.path.join(xdg, "cursor"), "XDG_CONFIG_HOME"
            raw = xdg
        else:
            home = env.get("HOME")
            if home is None or not home.strip():
                home = pwd.getpwuid(os.getuid()).pw_dir
            base, var, raw = os.path.join(home, ".cursor"), "HOME", home
    # The CLI resolves a relative path against its own working directory (the
    # repo, a worktree not yet created, or smoke's target), so Handoff would
    # reset a different file than the one the run reads.
    if not os.path.isabs(base):
        raise MaxModeError(
            f"{var} is the relative path {raw!r}: the Cursor CLI resolves it against its own "
            "working directory, so Handoff cannot tell which cli-config.json it reads; "
            f"make {var} an absolute path"
        )
    return os.path.join(base, "cli-config.json")


def _read(target, path):
    try:
        with open(target, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise MaxModeError(f"cannot read {path}: {error.strerror or error}") from error


def _parse(path, raw):
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise MaxModeError(f"{path} is not valid JSON ({error}); fix it (it also holds your Cursor permission rules), then retry") from error
    if not isinstance(data, dict):
        raise MaxModeError(f"{path} is not a JSON object; fix it (it also holds your Cursor permission rules), then retry")
    return data


def _write_once(target, path, raw, data, after_temp):
    """Rewrite `target` from `data`. Return True when renamed, False when it changed under us."""
    if not os.access(target, os.W_OK):
        raise MaxModeError(f"{path} has maxMode set and is not writable; make it writable or set maxMode to false by hand")
    updated = dict(data)
    updated["maxMode"] = False
    if updated.get("maxModeAutoEnabled") is True:
        updated["maxModeAutoEnabled"] = False
    text = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
    mode = stat.S_IMODE(os.stat(target).st_mode)
    directory = os.path.dirname(target)
    # The temp file sits in the target's directory so the rename stays on one
    # filesystem and replaces the file atomically.
    try:
        fd, temp = tempfile.mkstemp(prefix=".cli-config.json.", dir=directory)
    except OSError as error:
        raise MaxModeError(f"cannot create a temporary file next to {path}: {error.strerror or error}") from error
    try:
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(text.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, mode)
            if after_temp is not None:
                after_temp()
            # Cursor takes no lock: re-read so a stale read cannot overwrite a
            # change another process just made to authInfo or permissions.
            if _read(target, path) != raw:
                return False
            os.replace(temp, target)
        except OSError as error:
            raise MaxModeError(f"cannot write {path}: {error.strerror or error}") from error
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)
    return True


def reset_off(env, dry_run=False, after_temp=None):
    """Turn a saved `maxMode: true` off. Return `(verb, path)`; raise MaxModeError on a refusal.

    `verb` is `reset`, `on` (dry-run only) or `off`. `after_temp` is a test seam
    called between writing the temp file and the re-read before the rename.
    """
    path = config_path(env)
    target = os.path.realpath(path)  # a symlinked file is followed; the link stays
    for _ in range(MAX_TRIES):
        raw = _read(target, path)
        if raw is None:
            return "off", path
        data = _parse(path, raw)
        # Only an exact `true` is Max Mode: Cursor reads "true" and 1 as off,
        # so rewriting them would change a file for no effect.
        if data.get("maxMode") is not True:
            return "off", path
        if dry_run:
            return "on", path
        if _write_once(target, path, raw, data, after_temp):
            return "reset", path
    raise MaxModeError(f"{path} kept changing while Handoff rewrote it ({MAX_TRIES} tries); stop other Cursor sessions and retry")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Turn Cursor's saved Max Mode flag off.")
    sub = parser.add_subparsers(dest="command", required=True)
    off = sub.add_parser("off", help="set maxMode (and maxModeAutoEnabled) to false when maxMode is true")
    off.add_argument("--dry-run", action="store_true", help="report the state and write nothing")
    args = parser.parse_args(argv)
    try:
        verb, path = reset_off(os.environ, dry_run=args.dry_run)
    except MaxModeError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(f"{verb} {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
