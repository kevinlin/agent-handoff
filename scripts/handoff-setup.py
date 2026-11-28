#!/usr/bin/env python3
"""Configure agent-handoff identities and deterministic host artifacts."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from handoff_runtime import clean_claude_env

ROOT = SCRIPT_DIR.parent
CONFIG_SCRIPT = SCRIPT_DIR / "handoff-config.py"
SPEC = importlib.util.spec_from_file_location("handoff_config", CONFIG_SCRIPT)
if SPEC is None or SPEC.loader is None:  # pragma: no cover - installation failure
    raise RuntimeError(f"cannot load {CONFIG_SCRIPT}")
handoff_config = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = handoff_config
SPEC.loader.exec_module(handoff_config)

MAX_MODE_SCRIPT = SCRIPT_DIR / "cursor-max-mode.py"
MAX_MODE_SPEC = importlib.util.spec_from_file_location("cursor_max_mode", MAX_MODE_SCRIPT)
if MAX_MODE_SPEC is None or MAX_MODE_SPEC.loader is None:  # pragma: no cover - installation failure
    raise RuntimeError(f"cannot load {MAX_MODE_SCRIPT}")
cursor_max_mode = importlib.util.module_from_spec(MAX_MODE_SPEC)
sys.modules[MAX_MODE_SPEC.name] = cursor_max_mode
MAX_MODE_SPEC.loader.exec_module(cursor_max_mode)

IDENTITIES = handoff_config.IDENTITIES
CORE_IDENTITIES = handoff_config.CORE_IDENTITIES
OPTIONAL_IDENTITIES = handoff_config.OPTIONAL_IDENTITIES
RETIRED_IDENTITIES = handoff_config.RETIRED_IDENTITIES
identities_for = handoff_config.identities_for
ordered = handoff_config.ordered
BACKENDS = handoff_config.BACKENDS
PERMISSION_MODES = handoff_config.PERMISSION_MODES
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
# Copilot's own CLI enum, which is a superset: which efforts a given model
# accepts is decided per model, and that rejection surfaces as Copilot's own
# error rather than being downgraded here.
COPILOT_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# Cursor carries effort inside the model slug (claude-opus-5-5-high), so the
# one value means "set by the model id" and never reaches the command line.
CURSOR_EFFORTS = ("model",)
CURSOR_LOGIN_FIX = (
    "run `cursor-agent login`, or set HANDOFF_CURSOR_BIN to the Cursor CLI, then try again"
)
# The fixed endpoint the Cursor CLI itself reads its model catalogue from. It is
# the only place the Max Mode flags are published (research section 13).
CURSOR_MODELS_URL = "https://api2.cursor.sh/aiserver.v1.AiService/AvailableModels"
CURSOR_TOKEN_FIX = "run `cursor-agent login` (or set CURSOR_AUTH_TOKEN), then try again"
CURSOR_NETWORK_FIX = "check your network, then try again"
# agy has a real --effort flag, but it cannot be a routing field: the catalogue
# ids carry the effort (gemini-3.8-flash-low), an id plus --effort is refused
# before a session (MCONFLICT, MMAX), and Claude ids refuse the flag outright
# (MCLAUDE). So the one value means "set by the model id", as on Cursor.
ANTIGRAVITY_EFFORTS = ("model",)
ANTIGRAVITY_LOGIN_FIX = (
    "sign in to Antigravity CLI by running `agy`, or set HANDOFF_ANTIGRAVITY_BIN "
    "to the agy CLI, then try again"
)
# Backends whose effort is part of the model id: setup fills it in, never asks.
MODEL_EFFORT_BACKENDS = ("cursor", "antigravity")
# Backends where an identity must name a catalogue model: setup refuses an empty
# one, and refuses `auto`, which hands the choice back to the vendor.
MODEL_NAMED_BACKENDS = ("copilot", "cursor", "antigravity")
CURSOR_MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BACKEND_EFFORTS = {
    "claude": CLAUDE_EFFORTS,
    "codex": CODEX_EFFORTS,
    "copilot": COPILOT_EFFORTS,
    "cursor": CURSOR_EFFORTS,
    "antigravity": ANTIGRAVITY_EFFORTS,
}
BEGIN_MARKER = "<!-- BEGIN HANDOFF MANAGED ROUTING (do not edit; managed by agent-handoff) -->"
END_MARKER = "<!-- END HANDOFF MANAGED ROUTING -->"
HASH_PREFIX = "<!-- handoff-content-hash:sha256:"
ROUTING_LINES = {
    "deep_reasoner": "Route reasoning-intensive, ambiguous work to handoff-deep-reasoner.",
    "fast_worker": "Route mechanical, well-scoped execution to handoff-fast-worker.",
    "arbiter": "Route independent blind-solve arbitration to handoff-arbiter.",
    "e2e_tester": "Route acceptance-gate authoring and execution to handoff-e2e-tester.",
    "operator": "Route tool-running work (builds, renders, media and API calls) to handoff-operator.",
}


def routing_policy(names: Iterable[str]) -> str:
    return "".join(f"{ROUTING_LINES[name]}\n" for name in ordered(names))
MANAGED_COMMENT = '<!-- managed by agent-handoff - edit via /agent-handoff config -->'

# ``None`` means that the Codex model must be detected or explicitly supplied.
PRESETS: Dict[str, Dict[str, Tuple[str, Optional[str], str]]] = {
    "balanced": {
        "deep_reasoner": ("claude", "opus", "high"),
        "fast_worker": ("codex", None, "high"),
        "arbiter": ("codex", None, "xhigh"),
        "e2e_tester": ("codex", None, "xhigh"),
        "operator": ("codex", None, "high"),
    },
    "quality": {
        "deep_reasoner": ("claude", "opus", "high"),
        "fast_worker": ("claude", "opus", "high"),
        "arbiter": ("codex", None, "xhigh"),
        "e2e_tester": ("claude", "opus", "high"),
        "operator": ("codex", None, "high"),
    },
    "cost": {
        "deep_reasoner": ("codex", None, "xhigh"),
        "fast_worker": ("codex", None, "medium"),
        "arbiter": ("claude", "sonnet", "high"),
        "e2e_tester": ("codex", None, "high"),
        "operator": ("codex", None, "medium"),
    },
}

class SetupError(Exception):
    """A user-actionable setup failure."""


def validate_backend_efforts(identities: Mapping[str, Mapping[str, Any]]) -> None:
    for identity, values in identities.items():
        backend = values["backend"]
        effort = values["effort"]
        supported = BACKEND_EFFORTS[backend]
        if effort not in supported:
            raise SetupError(
                f"--role-effort for {identity} with backend={backend} must be one of "
                f"{', '.join(supported)}"
                + (
                    f"; {backend.capitalize()} carries effort in the model id"
                    if backend in MODEL_EFFORT_BACKENDS else ""
                )
            )


def validate_backend_models(identities: Mapping[str, Mapping[str, Any]]) -> None:
    """Require a named model on copilot, cursor, and antigravity, and a plain slug on cursor.

    Setup catches invalid choices before the first delegation.
    An identity is a deliberate backend+model+effort choice. With ``auto``
    the vendor picks the model per request, so the receipt would record what
    the vendor picked.
    """

    for identity, values in identities.items():
        backend = values["backend"]
        if backend not in MODEL_NAMED_BACKENDS:
            continue
        model = str(values.get("model") or "")
        if model.strip() == "auto":
            raise SetupError(
                f"--role-model for {identity} is 'auto', which is refused on {backend}: "
                "an identity is a deliberate backend+model+effort choice and 'auto' "
                "resolves per request. Name a concrete model, for example with "
                f"'handoff-config.py set --role {identity} --backend {backend} --model <model>'."
            )
        if not model.strip():
            # The refusal names its fix, as the `auto` one above does.
            if backend == "copilot":
                latitude = (
                    "(A role-less copilot job passes no --model and runs on the CLI's own "
                    "default; a configured identity must name a model.)"
                )
            elif backend == "cursor":
                latitude = (
                    "(Without --model, Cursor uses its saved selection, which can use the "
                    "1M context (Max Mode), so a role-less cursor job must name a model too.)"
                )
            else:
                latitude = (
                    "(Because agy carries no model over to a resume (RMODEL), a role-less "
                    "antigravity job must name a model too, and a resume passes it again.)"
                )
            raise SetupError(
                f"--role-model for {identity} with backend={backend} must name a model; "
                f"no model name is guessed. {latitude} Name one with "
                f"'handoff-config.py set --role {identity} --backend {backend} --model <model>'."
            )
        if backend == "cursor" and not CURSOR_MODEL_SLUG.fullmatch(model):
            raise SetupError(
                f"--role-model for {identity} with backend=cursor must be a plain slug. "
                "The bracket form can select Cursor's 1M context (Max Mode). "
                "Name a slug from 'cursor-agent models' with "
                f"'handoff-config.py set --role {identity} --backend cursor --model <slug>'."
            )


def is_github_copilot_bin(path: str, env: Mapping[str, str]) -> bool:
    """Mirror of ``is_github_copilot_bin`` in ``scripts/delegate-job.sh``.

    ``copilot`` is also the binary name of AWS Copilot CLI, an unrelated ECS
    deployment tool, and the two are distinguishable only by ``--version``
    output. One contract, checked identically here and in the shell, so setup
    cannot reject an install the worker would happily resolve.
    """

    try:
        result = subprocess.run(
            [path, "--version"],
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    first = (result.stdout or "").splitlines()[:1]
    return bool(first) and "GitHub Copilot CLI" in first[0]


def copilot_bin(env: Mapping[str, str]) -> Optional[str]:
    """Resolve GitHub Copilot CLI with delegate-job.sh's precedence.

    ``HANDOFF_COPILOT_BIN`` first, then every PATH match rather than only the
    first, so a GitHub Copilot CLI sitting behind AWS Copilot on PATH still
    resolves - and resolves to the same binary the worker will launch.
    """

    configured = env.get("HANDOFF_COPILOT_BIN", "")
    if configured:
        candidate = (
            configured
            if "/" in configured
            else shutil.which(configured, path=env.get("PATH"))
        )
        if not candidate or not os.access(candidate, os.X_OK):
            return None
        return candidate if is_github_copilot_bin(candidate, env) else None
    for directory in (env.get("PATH") or "").split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, "copilot")
        if os.access(candidate, os.X_OK) and is_github_copilot_bin(candidate, env):
            return candidate
    return None


def cursor_bin(env: Mapping[str, str]) -> Optional[str]:
    """Resolve Cursor's agent CLI with delegate-job.sh's precedence.

    ``HANDOFF_CURSOR_BIN`` first, then ``cursor-agent`` on PATH. Never
    ``cursor``, which is the Cursor IDE launcher, and never ``agent``.
    """

    configured = env.get("HANDOFF_CURSOR_BIN", "")
    if configured:
        candidate = (
            configured if "/" in configured
            else shutil.which(configured, path=env.get("PATH"))
        )
        return candidate if candidate and os.access(candidate, os.X_OK) else None
    return shutil.which("cursor-agent", path=env.get("PATH"))


def cursor_catalogue(binary: str, env: Mapping[str, str]) -> Tuple[List[Tuple[str, str]], str]:
    """Read ``cursor-agent models``: (slug, display name) pairs and an error.

    Free, and text only: a header, one ``slug - Display name`` line per model,
    then a tip line. ``auto`` is dropped because an identity never names it.
    The error is empty on success and otherwise ends with the fix.
    """

    try:
        result = subprocess.run(
            [binary, "models"], env=dict(env), text=True,
            capture_output=True, check=False, timeout=15,
        )
    except subprocess.TimeoutExpired:
        return [], f"cursor-agent models timed out after 15 seconds; {CURSOR_LOGIN_FIX}"
    except OSError as error:
        return [], f"cursor-agent models could not start: {error}; {CURSOR_LOGIN_FIX}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"cursor-agent models exited {result.returncode}"
        return [], f"{detail}; {CURSOR_LOGIN_FIX}"
    models = []
    for line in result.stdout.splitlines():
        slug, separator, name = line.strip().partition(" - ")
        if separator and slug != "auto" and CURSOR_MODEL_SLUG.fullmatch(slug):
            models.append((slug, name.strip()))
    if not models:
        return [], f"cursor-agent models listed no models; {CURSOR_LOGIN_FIX}"
    return models, ""


def _cursor_security_run(command: Sequence[str], env: Mapping[str, str], timeout: int):
    """Seam for the one macOS keychain read; tests replace it."""

    return subprocess.run(
        list(command), env=dict(env), text=True, capture_output=True, check=False, timeout=timeout,
    )


def cursor_auth_token(env: Mapping[str, str]) -> Optional[str]:
    """The Cursor access token, in the CLI's own precedence, or None.

    ``CURSOR_AUTH_TOKEN``; then on macOS the keychain item the login wrote,
    under a 5-second limit; then on Linux ``accessToken`` in ``auth.json``.
    The token stays in memory and goes only to ``CURSOR_MODELS_URL``.
    """

    token = (env.get("CURSOR_AUTH_TOKEN") or "").strip()
    if token:
        return token
    if sys.platform == "darwin":
        try:
            result = _cursor_security_run(
                ["security", "find-generic-password", "-s", "cursor-access-token",
                 "-a", "cursor-user", "-w"],
                env, 5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        found = (result.stdout or "").strip()
        return found if result.returncode == 0 and found else None
    if sys.platform.startswith("linux"):
        xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
        home = (env.get("HOME") or "").strip() or str(Path.home())
        base = Path(xdg) if xdg else Path(home) / ".config"
        try:
            data = json.loads((base / "cursor" / "auth.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        found = data.get("accessToken") if isinstance(data, dict) else None
        return found.strip() if isinstance(found, str) and found.strip() else None
    return None


class _NoCursorRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib forwards Authorization on redirects, even to another host.
        # The model API has one fixed endpoint; fail closed if it moves.
        return None


_cursor_urlopen = build_opener(_NoCursorRedirect()).open


def cursor_available_models(env: Mapping[str, str]) -> Tuple[Optional[List[Any]], str]:
    """Read Cursor's model API: (``models`` list, error).

    The error is empty on success and otherwise names the fix. No message
    carries the token. Any failure makes the whole catalogue unreadable.
    """

    token = cursor_auth_token(env)
    if not token:
        return None, f"no Cursor access token found; {CURSOR_TOKEN_FIX}"
    request = Request(
        CURSOR_MODELS_URL,
        data=json.dumps({"useModelParameters": True, "doNotUseMarkdown": True}).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
        },
        method="POST",
    )
    try:
        with _cursor_urlopen(request, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        code = error.code
        error.close()
        if code in (401, 403):
            return None, f"Cursor's model API refused the login (HTTP {code}); {CURSOR_TOKEN_FIX}"
        if 300 <= code < 400:
            return None, (f"Cursor's model API redirected the request (HTTP {code}), "
                          f"which Handoff refuses; {CURSOR_NETWORK_FIX}")
        return None, f"Cursor's model API failed (HTTP {code}); {CURSOR_NETWORK_FIX}"
    except OSError as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, TimeoutError):
            return None, f"Cursor's model API timed out after 10 seconds; {CURSOR_NETWORK_FIX}"
        return None, f"could not reach Cursor's model API; {CURSOR_NETWORK_FIX}"
    except ValueError:
        return None, "Cursor's model API returned a body that is not JSON; try again later"
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None, "Cursor's model API returned no `models` list; try again later"
    return models, ""


def _cursor_bool(container: Mapping[str, Any], key: str) -> Optional[bool]:
    """A protobuf-JSON boolean: absent is False, a non-boolean is None (unreadable)."""

    value = container.get(key, False)
    return value if isinstance(value, bool) else None


def _cursor_variant_context(variant: Mapping[str, Any]) -> str:
    """The variant's ``context`` parameter (such as ``300k``), upper-cased, or ``""``."""

    values = variant.get("parameterValues")
    if isinstance(values, dict):
        values = [{"id": key, "value": value} for key, value in values.items()]
    if not isinstance(values, list):
        return ""
    for item in values:
        if isinstance(item, dict) and item.get("id") == "context" and isinstance(item.get("value"), str):
            return item["value"].strip().upper()
    return ""


def classify_cursor_slug(models: Sequence[Any], slug: str) -> Tuple[str, str]:
    """Apply the CLI's own rule: (``non_max`` | ``max`` | ``unclassifiable``, context).

    Walk the models in the order the API returns them and each model's variants
    in order; the first variant whose ``legacySlug`` or
    ``variantStringRepresentation`` equals the slug decides. It runs without Max
    Mode when its model has ``supportsNonMaxMode`` true and it has no
    ``isMaxMode``. An entry met on the way with the wrong shape, or a slug no
    variant names, is ``unclassifiable``: skipping it could pick a different
    variant than Cursor does, and the CLI would resolve an unnamed slug through
    saved parameters Handoff does not read. Callers treat it as Max Mode.
    """

    unclassifiable = ("unclassifiable", "")
    for model in models:
        if not isinstance(model, dict):
            return unclassifiable
        supports_non_max = _cursor_bool(model, "supportsNonMaxMode")
        variants = model.get("variants", [])
        if supports_non_max is None or not isinstance(variants, list):
            return unclassifiable
        for variant in variants:
            if not isinstance(variant, dict):
                return unclassifiable
            names = [variant.get("legacySlug"), variant.get("variantStringRepresentation")]
            is_max = _cursor_bool(variant, "isMaxMode")
            if is_max is None or any(name is not None and not isinstance(name, str) for name in names):
                return unclassifiable
            if slug in names:
                verdict = "non_max" if supports_non_max and not is_max else "max"
                return verdict, _cursor_variant_context(variant)
    return unclassifiable


def is_antigravity_bin(path: str, env: Mapping[str, str]) -> bool:
    """Mirror of ``is_antigravity_bin`` in ``scripts/delegate-job.sh``.

    An IDE launcher has been linked as ``agy`` before (Homebrew), and
    ``agy --version`` prints only a bare number (VERSION), so neither the name
    nor the version identifies the CLI. What does is the protocol Handoff
    depends on: its ``--help`` lists both ``--conversation`` and
    ``--dangerously-skip-permissions``, and the CLI prints that help on stderr
    (HELP), so both streams are read together. One rule, checked identically
    here and in the shell, so setup cannot accept an install the worker would
    refuse. The 10 second limit matches the shell's; the output goes to a file,
    not a pipe, so a launcher that hangs and leaves children behind cannot keep
    the call open after the kill.
    """

    with tempfile.TemporaryFile() as out:
        try:
            done = subprocess.run(
                [path, "--help"], env=dict(env), stdin=subprocess.DEVNULL,
                stdout=out, stderr=subprocess.STDOUT, check=False, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return (
        done.returncode == 0
        and "--conversation" in text
        and "--dangerously-skip-permissions" in text
    )


def antigravity_bin(env: Mapping[str, str]) -> Optional[str]:
    """Resolve Antigravity's CLI with delegate-job.sh's precedence.

    ``HANDOFF_ANTIGRAVITY_BIN`` first, which is refused when it fails the
    identity check, then every ``agy`` on PATH in order rather than only the
    first, so the real CLI behind an IDE launcher of the same name still
    resolves - to the same binary the worker will launch. Never
    ``antigravity``, which is the IDE launcher's own name.
    """

    configured = env.get("HANDOFF_ANTIGRAVITY_BIN", "")
    if configured:
        candidate = (
            configured
            if "/" in configured
            else shutil.which(configured, path=env.get("PATH"))
        )
        if not candidate or not os.access(candidate, os.X_OK):
            return None
        return candidate if is_antigravity_bin(candidate, env) else None
    for directory in (env.get("PATH") or "").split(os.pathsep):
        if not directory:
            continue
        candidate = os.path.join(directory, "agy")
        if (
            os.path.isfile(candidate)
            and os.access(candidate, os.X_OK)
            and is_antigravity_bin(candidate, env)
        ):
            return candidate
    return None


def antigravity_catalogue(binary: str, env: Mapping[str, str]) -> Tuple[List[Tuple[str, str]], str]:
    """Read ``agy --output-format json models``: (id, label) pairs and an error.

    Free, and about two seconds (MJSONGLOBAL). The output flag sits before the
    subcommand because after it the CLI refuses it with no stdout (MODELJSON).
    The JSON form needs no line parser: ``command.data.models[]`` carries ``id``
    and ``label``. ``auto`` and an empty id are dropped, because an identity
    never names them. Stdout that is not JSON is an error and never an empty
    list, so a launcher that prints something else cannot read as "no models".
    The error is empty on success and otherwise ends with the fix.
    """

    try:
        result = subprocess.run(
            [binary, "--output-format", "json", "models"], env=dict(env),
            stdin=subprocess.DEVNULL, text=True, capture_output=True, check=False,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return [], f"agy models timed out after 15 seconds; {ANTIGRAVITY_LOGIN_FIX}"
    except OSError as error:
        return [], f"agy models could not start: {error}; {ANTIGRAVITY_LOGIN_FIX}"
    if result.returncode != 0:
        # agy prints "Fetching available models..." on stderr before every
        # call, failed or not (MODELS), so the line is progress noise and the
        # error is whatever follows it.
        detail = "\n".join(
            line for line in (result.stderr or result.stdout).strip().splitlines()
            if line.strip() and line.strip() != "Fetching available models..."
        ) or f"agy models exited {result.returncode}"
        return [], f"{detail}; {ANTIGRAVITY_LOGIN_FIX}"
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return [], f"agy models printed something other than JSON; {ANTIGRAVITY_LOGIN_FIX}"
    command = payload.get("command") if isinstance(payload, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    entries = data.get("models") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return [], f"agy models printed JSON in an unexpected shape; {ANTIGRAVITY_LOGIN_FIX}"
    models: List[Tuple[str, str]] = []
    seen = set()
    for entry in entries:
        identifier = entry.get("id") if isinstance(entry, dict) else None
        if (
            not isinstance(identifier, str)
            or identifier == "auto"
            or identifier in seen
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", identifier)
        ):
            continue
        label = entry.get("label")
        seen.add(identifier)
        models.append((identifier, label.strip() if isinstance(label, str) else ""))
    if not models:
        return [], f"agy models listed no models; {ANTIGRAVITY_LOGIN_FIX}"
    return models, ""


def cli_available(backend: str, env: Mapping[str, str]) -> bool:
    """True when the backend's CLI resolves the way a job would resolve it.

    ``shutil.which`` is enough for codex and claude, which have no name
    collision, but it cannot tell the two ``copilot`` binaries apart, and
    for cursor the backend name is the Cursor IDE launcher's, so the agent
    is looked up as ``cursor-agent``. Antigravity's backend name is likewise
    the IDE launcher's, so its CLI is looked up as ``agy`` and must pass the
    ``--help`` identity check.
    """

    if backend == "copilot":
        return copilot_bin(env) is not None
    if backend == "cursor":
        return cursor_bin(env) is not None
    if backend == "antigravity":
        return antigravity_bin(env) is not None
    return shutil.which(backend, path=env.get("PATH")) is not None


@dataclass
class FileChange:
    path: Path
    old: str
    new: str
    existed: bool
    blocked: Optional[str] = None
    delete: bool = False

    @property
    def changed(self) -> bool:
        return not self.blocked and (not self.existed or self.old != self.new)

@dataclass
class Plan:
    changes: List[FileChange]
    notes: List[str]
    choices: Dict[str, Dict[str, str]]
    unavailable: List[str]

def read_text(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()

def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def home_path(env: Mapping[str, str]) -> Path:
    value = env.get("HOME")
    if not value:
        raise SetupError("HOME is unset; set HOME or pass an environment with an isolated home")
    return Path(value).expanduser()

def config_path(scope: str, repo: Path, env: Mapping[str, str]) -> Path:
    if scope == "project":
        return handoff_config.project_config_path(repo)
    return handoff_config.global_config_path(env)

def manifest_path(repo: Path) -> Path:
    return repo.resolve() / ".handoff" / ".generated-manifest"

def backup_root(repo: Path) -> Path:
    return repo.resolve() / ".handoff" / "backups"

def parse_identity_values(items: Sequence[str], option: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SetupError(f"{option} must be IDENTITY=VALUE; got {item!r}")
        identity, value = item.split("=", 1)
        if identity not in IDENTITIES:
            raise SetupError(
                f"{option} identity must be one of {', '.join(IDENTITIES)}; got {identity!r}"
            )
        if identity in values:
            raise SetupError(f"{option} repeats identity {identity!r}")
        if not value.strip() or value != value.strip() or any(ord(char) < 32 for char in value):
            raise SetupError(
                f"{option} value for {identity} must be non-empty and contain no control characters"
            )
        values[identity] = value
    return values

def _top_level_codex_values(path: Path) -> Dict[str, str]:
    """Read two top-level scalar strings from Codex TOML, failing open."""

    try:
        text = read_text(path)
    except (OSError, UnicodeError):
        return {}
    result: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            break
        match = re.match(
            r'^\s*(model|model_reasoning_effort)\s*=\s*("(?:\\.|[^"\\])*")\s*(?:#.*)?$',
            line,
        )
        if not match:
            continue
        try:
            value = json.loads(match.group(2))
        except (ValueError, TypeError):
            continue
        if isinstance(value, str) and value.strip():
            result[match.group(1)] = value
    return result

def detect_codex(env: Mapping[str, str]) -> Dict[str, str]:
    root = Path(env.get("CODEX_HOME") or home_path(env) / ".codex").expanduser()
    return _top_level_codex_values(root / "config.toml")

def _frontmatter_model(path: Path) -> Optional[str]:
    try:
        lines = read_text(path).splitlines()
    except (OSError, UnicodeError):
        return None
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = re.match(r"^model:\s*(.*?)\s*$", line)
        if match and match.group(1):
            raw = match.group(1)
            try:
                parsed = json.loads(raw) if raw.startswith('"') else raw
            except ValueError:
                return None
            return parsed if isinstance(parsed, str) and parsed.strip() else None
    return None

def detect_claude(env: Mapping[str, str]) -> Dict[str, str]:
    home = home_path(env)
    detected: Dict[str, str] = {}
    settings = home / ".claude" / "settings.json"
    try:
        data = json.loads(read_text(settings))
        native_env = data.get("env", {}) if isinstance(data, dict) else {}
        if isinstance(native_env, dict):
            if isinstance(native_env.get("ANTHROPIC_DEFAULT_OPUS_MODEL"), str):
                detected["deep_reasoner"] = native_env["ANTHROPIC_DEFAULT_OPUS_MODEL"]
            if isinstance(native_env.get("ANTHROPIC_DEFAULT_SONNET_MODEL"), str):
                detected["fast_worker"] = native_env["ANTHROPIC_DEFAULT_SONNET_MODEL"]
    except (OSError, UnicodeError, ValueError):
        pass
    agents = home / ".claude" / "agents"
    for identity in IDENTITIES:
        for name in (
            f"handoff-{identity.replace('_', '-')}.md",
            f"{identity.replace('_', '-')}.md",
        ):
            model = _frontmatter_model(agents / name)
            if model:
                detected[identity] = model
                break
    return detected

def desired_review(
    args: argparse.Namespace, env: Mapping[str, str], current: Mapping[str, Any]
) -> Dict[str, int]:
    """Explicit flags win, then this file's values, then what it inherits, then the default.

    A project file inherits the global caps, the same resolution the wizard
    seeds from, so a bare terminal apply never pins the defaults over them.
    """

    review = dict(handoff_config.DEFAULT_REVIEW)
    if args.scope == "project":
        global_path = handoff_config.global_config_path(env)
        if global_path.is_file():
            inherited = handoff_config.validate_config(read_text(global_path), path=global_path)
            review.update(inherited.get("review", {}))
    review.update(current)
    for key in handoff_config.REVIEW_FIELDS:
        value = getattr(args, key, None)
        if value is None:
            continue
        if value < 1:
            raise SetupError(f"--{key.replace('_', '-')} must be at least 1")
        review[key] = value
    return review


def choose_identities(
    args: argparse.Namespace,
    env: Mapping[str, str],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, str]], List[str]]:
    backends = parse_identity_values(args.role_backend, "--role-backend")
    models = parse_identity_values(args.role_model, "--role-model")
    efforts = parse_identity_values(args.role_effort, "--role-effort")
    permissions = parse_identity_values(args.role_permission_mode, "--role-permission-mode")
    for identity, permission in permissions.items():
        if permission not in PERMISSION_MODES:
            raise SetupError(f"--role-permission-mode for {identity} must be one of {', '.join(PERMISSION_MODES)}")
    for identity, backend in backends.items():
        if backend not in BACKENDS:
            raise SetupError(
                f"--role-backend for {identity} must be one of {', '.join(BACKENDS)}"
            )
    identities: Dict[str, Dict[str, Any]] = {}
    sources: Dict[str, Dict[str, str]] = {}
    notes: List[str] = []
    selected = identities_for(getattr(args, "with_e2e", False), getattr(args, "with_operator", False))
    if args.mode == "custom":
        for identity in selected:
            if identity not in backends or identity not in models or identity not in efforts:
                raise SetupError(
                    "custom mode requires --role-backend, --role-model, and "
                    f"--role-effort for: {', '.join(selected)}"
                )
            identities[identity] = {
                "backend": backends[identity],
                "model": models[identity],
                "effort": efforts[identity],
                "permission_mode": permissions.get(identity, "default"),
                "verified": False,
            }
            sources[identity] = {field: "custom" for field in ("backend", "model", "effort")}
        validate_backend_efforts(identities)
        validate_backend_models(identities)
        return identities, sources, notes

    codex_detected = detect_codex(env)
    detected_model = codex_detected.get("model")
    if codex_detected:
        notes.append(
            "Codex detected: "
            + ", ".join(f"{key}={value}" for key, value in sorted(codex_detected.items()))
        )
    missing_models: List[str] = []
    for identity in selected:
        preset_backend, preset_model, preset_effort = PRESETS[args.mode][identity]
        backend = backends.get(identity, preset_backend)
        if identity in backends and backend != preset_backend and identity not in models:
            raise SetupError(
                f"--role-backend changes {identity} from {preset_backend} to {backend}; "
                f"also pass --role-model {identity}=<model>"
                # A preset names no model for these backends, so this is the
                # refusal an empty model meets at the setup entry point, before
                # validate_backend_models runs. It names the same fix.
                + (
                    f" (no model name is guessed; the config equivalent is 'handoff-config.py "
                    f"set --role {identity} --backend {backend} --model <model>')"
                    if backend in MODEL_NAMED_BACKENDS else ""
                )
            )
        if identity in models:
            model = models[identity]
            model_source = "custom"
        elif backend == "codex":
            model = detected_model
            model_source = "detected"
            if not model:
                missing_models.append(identity)
        else:
            model = preset_model
            model_source = "built-in"
        identities[identity] = {
            "backend": backend,
            "model": model,
            "effort": efforts.get(identity, "model" if backend in MODEL_EFFORT_BACKENDS else preset_effort),
            "permission_mode": permissions.get(identity, "default"),
            "verified": False,
        }
        sources[identity] = {
            "backend": "custom" if identity in backends else "built-in",
            "model": model_source,
            "effort": "custom" if identity in efforts else "built-in",
        }
    if missing_models:
        examples = " ".join(
            f"--role-model {identity}=<model>" for identity in missing_models
        )
        raise SetupError(
            "Codex model was not detected. Set top-level model in "
            "${CODEX_HOME:-$HOME/.codex}/config.toml or pass "
            f"{examples}; no model name is guessed."
        )
    validate_backend_efforts(identities)
    validate_backend_models(identities)
    return identities, sources, notes

def preserve_verification(
    current: Mapping[str, Mapping[str, Any]],
    desired: Dict[str, Dict[str, Any]],
) -> None:
    for identity in desired:
        before = current.get(identity, {})
        after = desired[identity]
        if all(before.get(field) == after[field] for field in ("backend", "model", "effort")):
            if isinstance(before.get("verified"), bool):
                after["verified"] = before["verified"]
            if after["verified"] and isinstance(before.get("verified_at"), str):
                after["verified_at"] = before["verified_at"]

AGENT_TEXT = {
    "deep_reasoner": (
        "Handles reasoning-intensive architecture, diagnosis, and trade-off work.",
        "Investigate constraints deeply, challenge faulty premises, and return a concise conclusion with evidence and risks.",
    ),
    "fast_worker": (
        "Handles mechanical, well-scoped implementation and verification work.",
        "Execute the given specification precisely, verify the result, and report changed files, checks, and deviations.",
    ),
    "arbiter": (
        "Independent arbiter: the blind second solver for contested calls, and the judge "
        "of a review dispute that ran out of rounds.",
        "For a blind solve, solve the received problem independently and treat any packet containing another answer, conclusion, or hint as contaminated; report it instead of using it. For an escalation ruling the packet carries both sides on purpose: rule on the open findings, and start your answer with exactly `verdict: approve` or `verdict: reject`.",
    ),
    "e2e_tester": (
        "Writes the acceptance gate from a frozen specification and, in a separate job, runs it and returns a validated PASS, FAIL, or BLOCKED verdict.",
        "The packet says which stage this job is. Writing the gate: write Gherkin scenarios with stable IDs and executable tests tagged by those IDs, in the repo's detected e2e stack, and keep launch scaffolding out of spec files. Running the gate: execute the reviewed tests against the pinned commit and write the verdict artifact; repair launch and runner scaffolding only, and never change scenario meaning, expected values, or product code. In both stages commit on this worktree branch; do not merge, push, or remove the worktree.",
    ),
    "operator": (
        "Runs tools whose result is not a text diff: long builds, headless renders, media and model API calls.",
        "Run the tools the packet names, leave the evidence it asks for, and report each exit status and output path. Start a long command in the background and check it at least every two minutes. Never overwrite an existing file. Make a paid call only when the packet authorises it, stay within its cap, and record every call.",
    ),
}


def render_agent(identity: str, values: Mapping[str, Any]) -> str:
    slug = identity.replace("_", "-")
    description, body = AGENT_TEXT[identity]
    return (
        "---\n"
        f"name: handoff-{slug}\n"
        f"description: {description}\n"
        f"model: {json.dumps(values['model'], ensure_ascii=False)}\n"
        "---\n"
        f"{MANAGED_COMMENT}\n\n"
        f"Reasoning effort is advisory: work at {values['effort']} effort.\n\n"
        f"{body}\n"
    )

def render_managed_block(names: Iterable[str], newline: str = "\n") -> str:
    policy = routing_policy(names).replace("\n", newline)
    digest = sha256(policy)
    return newline.join((BEGIN_MARKER, f"{HASH_PREFIX}{digest} -->")) + newline + policy + END_MARKER + newline

def _managed_region(text: str, force: bool = False) -> Optional[Tuple[int, int, str]]:
    lines = text.splitlines(keepends=True)
    begins = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == BEGIN_MARKER]
    ends = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == END_MARKER]
    if len(begins) > 1 or len(ends) > 1:
        begin_lines = [value + 1 for value in begins]
        end_lines = [value + 1 for value in ends]
        raise SetupError(f"managed routing markers are duplicated; BEGIN lines={begin_lines}, END lines={end_lines}")
    if bool(begins) != bool(ends):
        present = begins[0] + 1 if begins else ends[0] + 1
        missing = "END" if begins else "BEGIN"
        raise SetupError(f"managed routing marker is incomplete at line {present}; missing {missing}. Remove the stray marker or restore the pair")
    if not begins:
        return None
    begin, end = begins[0], ends[0]
    if end < begin:
        raise SetupError(f"managed routing END at line {end + 1} precedes BEGIN at line {begin + 1}")
    inner = lines[begin + 1:end]
    if "".join(inner).strip() and not force:
        match = re.fullmatch(r"<!-- handoff-content-hash:sha256:([0-9a-f]{64}) -->", inner[0].rstrip("\r\n"))
        if not match:
            raise SetupError("managed routing content hash is missing; use --force to replace it or delete both markers to manage the text manually")
        actual = sha256("".join(inner[1:]))
        if actual != match.group(1):
            raise SetupError("managed routing content hash does not match; use --force to replace it or delete both markers to manage the text manually")
    start = sum(len(line) for line in lines[:begin])
    finish = sum(len(line) for line in lines[:end + 1])
    newline = "\r\n" if "\r\n" in text else "\n"
    return start, finish, newline

def update_managed_block(text: str, names: Iterable[str], force: bool = False) -> str:
    region = _managed_region(text, force)
    if region is None:
        newline = "\r\n" if "\r\n" in text else "\n"
        separator = newline if text else ""
        return text + separator + render_managed_block(names, newline)
    start, finish, newline = region
    return text[:start] + render_managed_block(names, newline) + text[finish:]

def remove_managed_block(text: str, force: bool = False) -> str:
    region = _managed_region(text, force)
    if region is None:
        return text
    start, finish, newline = region
    before, after = text[:start], text[finish:]
    # update_managed_block always adds one separator before a newly appended block.
    if before.endswith(newline):
        before = before[:-len(newline)]
    return before + after

def load_manifest(path: Path) -> Tuple[str, Dict[str, str]]:
    if not path.exists():
        return "", {}
    old = read_text(path)
    try:
        data = json.loads(old)
    except ValueError as error:
        raise SetupError(f"generated manifest is invalid JSON: {path}: {error}") from None
    if not isinstance(data, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in data.items()):
        raise SetupError(f"generated manifest must be a JSON path-to-sha256 object: {path}")
    return old, data

def _agent_paths(args: argparse.Namespace, env: Mapping[str, str]) -> Dict[str, Path]:
    root = args.repo.resolve() / ".claude" / "agents" if args.scope == "project" else home_path(env) / ".claude" / "agents"
    # The retired names are listed so the removal branch in build_plan, and
    # uninstall, clean up the agent files a 3.x setup generated for them.
    return {
        identity: root / f"handoff-{identity.replace('_', '-')}.md"
        for identity in IDENTITIES + RETIRED_IDENTITIES
    }

def _routing_path(args: argparse.Namespace, env: Mapping[str, str]) -> Path:
    if args.scope == "project":
        return args.repo.resolve() / "CLAUDE.md"
    return home_path(env) / ".claude" / "CLAUDE.md"

def _git_exclude_change(args: argparse.Namespace) -> Tuple[Optional[FileChange], Optional[str]]:
    if args.scope != "project":
        return None, None
    check = subprocess.run(
        ["git", "-C", str(args.repo), "check-ignore", "-q", "--", ".handoff/config.toml"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if check.returncode == 0:
        return None, "project config is already ignored by Git"
    inside = subprocess.run(
        ["git", "-C", str(args.repo), "rev-parse", "--is-inside-work-tree"],
        text=True, capture_output=True, check=False,
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None, "repository is not a Git work tree; exclude step skipped"
    if args.exclude_choice == "self":
        return None, "config is not ignored; add .handoff/config.toml to .gitignore yourself"
    if args.exclude_choice == "track":
        return None, "config is not ignored; explicit track choice accepted"
    location = subprocess.run(
        ["git", "-C", str(args.repo), "rev-parse", "--git-path", "info/exclude"],
        text=True, capture_output=True, check=False,
    )
    if location.returncode != 0:
        raise SetupError(f"cannot resolve .git/info/exclude: {location.stderr.strip()}")
    path = Path(location.stdout.strip())
    if not path.is_absolute():
        path = args.repo.resolve() / path
    old = read_text(path) if path.exists() else ""
    entry = ".handoff/config.toml"
    if entry in {line.strip() for line in old.splitlines()}:
        new = old
    else:
        new = old + ("" if not old or old.endswith(("\n", "\r")) else "\n") + entry + "\n"
    return FileChange(path, old, new, path.exists()), "config will be excluded through .git/info/exclude"

def _is_legacy_v1(text: str) -> bool:
    if re.search(r"(?m)^\s*schema_version\s*=\s*1\s*(?:#.*)?$", text):
        return True
    return any(
        chunk.name and re.match(r"^hosts\.[^.]+\.roles(?:\.|$)", chunk.name)
        for chunk in handoff_config.split_sections(text)
    )

def _cli_unavailable(
    desired: Mapping[str, Mapping[str, Any]],
    env: Mapping[str, str],
) -> List[str]:
    available = {backend: cli_available(backend, env) for backend in BACKENDS}
    return [
        identity
        for identity in desired
        if not available[str(desired[identity]["backend"])]
    ]

@dataclass
class ExistingConfig:
    """What one scope's config file holds before setup writes it."""

    text: str
    legacy: bool
    identities: Mapping[str, Mapping[str, Any]]
    review: Mapping[str, Any]
    retired: Mapping[str, Mapping[str, Any]]
    retired_headers: Sequence[str]


def existing_config(path: Path) -> ExistingConfig:
    text = read_text(path) if path.exists() else ""
    if not text:
        return ExistingConfig(text, False, {}, {}, {}, [])
    # A v1 document is a blank start, so nothing in it is read: its backup is
    # what keeps the old values, and read_retired never sees it.
    if _is_legacy_v1(text):
        return ExistingConfig(text, True, {}, {}, {}, [])
    parsed = handoff_config.validate_config(text, path=path)
    try:
        retired = handoff_config.read_retired(text, path)
    except handoff_config.ConfigError as error:
        raise SetupError(
            f"{str(error).rstrip('.')}. Fix that section in the config, then run "
            "setup again; nothing was written."
        ) from None
    return ExistingConfig(
        text,
        False,
        handoff_config.identities_of(parsed),
        parsed.get("review", {}),
        retired,
        handoff_config.retired_headers(text),
    )


def retired_source(
    retired: Mapping[str, Mapping[str, Any]]
) -> Optional[Tuple[str, Mapping[str, Any]]]:
    """The retired section e2e_tester is filled from: e2e_specifier, else e2e_verifier."""

    return next(((name, retired[name]) for name in RETIRED_IDENTITIES if name in retired), None)


def _optional_defaults(
    args: argparse.Namespace, existing: ExistingConfig
) -> Tuple[bool, bool]:
    """Resolve the two optional-identity toggles: an explicit flag wins, and an
    omitted one keeps what the file already has.

    Without that, a flagless second apply would drop an identity the first one
    wrote. e2e_tester also stays on while a retired section is present, because
    that section is what setup migrates into it.
    """

    with_e2e = getattr(args, "with_e2e", None)
    with_operator = getattr(args, "with_operator", None)
    return (
        ("e2e_tester" in existing.identities or bool(existing.retired))
        if with_e2e is None else with_e2e,
        "operator" in existing.identities if with_operator is None else with_operator,
    )


# The four fields a --role-* flag can name, with the Namespace list that holds each.
FILL_FIELDS = (
    ("backend", "role_backend"),
    ("model", "role_model"),
    ("effort", "role_effort"),
    ("permission_mode", "role_permission_mode"),
)


def _fill_optional(
    selected: argparse.Namespace, existing: ExistingConfig
) -> Dict[str, Tuple[str, List[str]]]:
    """Custom mode: give each optional identity the fields no flag names, from the file.

    An identity takes them from its own section. e2e_tester with no section of
    its own takes them from the retired e2e_specifier, else e2e_verifier, so a
    migrating user is never asked for values the file already holds. Returns
    identity -> (where the values came from, the fields filled).

    ``selected`` is a copy of the parsed arguments, and the role lists are
    replaced rather than appended to: apply_plan builds the plan twice from the
    same arguments, and a second append would repeat an identity.
    """

    lists = {attr: list(getattr(selected, attr)) for _, attr in FILL_FIELDS}
    named = {
        field: parse_identity_values(lists[attr], f"--role-{field.replace('_', '-')}")
        for field, attr in FILL_FIELDS
    }
    wanted = {"e2e_tester": selected.with_e2e, "operator": selected.with_operator}
    filled: Dict[str, Tuple[str, List[str]]] = {}
    for identity in OPTIONAL_IDENTITIES:
        if not wanted[identity]:
            continue
        retired = retired_source(existing.retired) if identity == "e2e_tester" else None
        if identity in existing.identities:
            origin, values = identity, existing.identities[identity]
        elif retired:
            origin, values = retired
        else:
            continue
        for field, attr in FILL_FIELDS:
            if identity in named[field] or field not in values:
                continue
            lists[attr].append(f"{identity}={values[field]}")
            filled.setdefault(identity, (origin, []))[1].append(field)
    for _, attr in FILL_FIELDS:
        setattr(selected, attr, lists[attr])
    return filled


def _triple(values: Mapping[str, Any]) -> str:
    return f"backend={values['backend']}, model={values['model']}, effort={values['effort']}"


def _retired_notes(
    args: argparse.Namespace,
    existing: ExistingConfig,
    desired: Mapping[str, Mapping[str, Any]],
    filled: Mapping[str, Tuple[str, List[str]]],
) -> List[str]:
    """Say what setup did with the retired sections, which it always removes."""

    if not existing.retired_headers:
        return []
    notes = [
        "retired sections removed: "
        + ", ".join(f"[{header}]" for header in existing.retired_headers)
    ]
    old = "; ".join(f"{name} ({_triple(values)})" for name, values in existing.retired.items())
    if "e2e_tester" not in desired:
        notes.append(
            "e2e_tester not configured because --no-with-e2e was given; "
            f"retired values not carried over: {old}"
        )
    elif args.mode != "custom":
        notes.append(
            f"e2e_tester takes the {args.mode} preset ({_triple(desired['e2e_tester'])}); "
            f"retired values not carried over: {old}"
        )
    elif "e2e_tester" in filled and filled["e2e_tester"][0] == "e2e_tester":
        notes.append(
            "existing [e2e_tester] wins over the retired sections; "
            f"retired values not carried over: {old}"
        )
    elif "e2e_tester" in filled:
        origin, fields = filled["e2e_tester"]
        notes.append(
            f"e2e_tester filled from retired {origin}: "
            + ", ".join(f"{field}={desired['e2e_tester'][field]}" for field in fields)
            + "; verified starts false"
        )
    else:
        notes.append(
            f"e2e_tester comes from the --role-* flags; retired values not carried over: {old}"
        )
    return notes


def build_plan(args: argparse.Namespace, env: Mapping[str, str]) -> Plan:
    path = config_path(args.scope, args.repo, env)
    # Read before the identities are chosen: the toggles and the fill both
    # depend on what the file already holds.
    existing = existing_config(path)
    old_config = existing.text
    selected = argparse.Namespace(**vars(args))
    selected.with_e2e, selected.with_operator = _optional_defaults(args, existing)
    filled = _fill_optional(selected, existing) if args.mode == "custom" else {}
    desired, sources, notes = choose_identities(selected, env)
    notes.extend(_retired_notes(args, existing, desired, filled))
    legacy = existing.legacy
    current_identities: Mapping[str, Mapping[str, Any]] = existing.identities
    current_review: Mapping[str, Any] = existing.review
    if legacy:
        # A v1 document has no v2 chunks worth keeping, so start from a blank
        # one; create_backup holds the original and --rollback restores it.
        notes.append(
            "v1 config replaced by a fresh schema v2 document; "
            "the old file is kept in the apply backup"
        )
    else:
        preserve_verification(current_identities, desired)
    review = desired_review(args, env, current_review)
    # Setup is the migration, so it drops retired sections whatever the toggles
    # say: they are ignored on read, and keeping them would leave the notice
    # printing on every command.
    new_config = handoff_config.update_host(
        "" if legacy else old_config, identities=desired, path=path, drop_retired=True
    )
    new_config = handoff_config.update_review(new_config, review, path=path)
    # update_review puts a blank line between the identity block and an
    # appended [review], and the next identity write drops that line. Converge
    # before the first write so the next identical apply is byte-idempotent.
    new_config = handoff_config.update_host(
        new_config, identities=desired, path=path, drop_retired=True
    )

    unavailable = _cli_unavailable(desired, env)
    for identity in desired:
        sources[identity]["backend_value"] = str(desired[identity]["backend"])
        sources[identity]["model_value"] = str(desired[identity]["model"])
        sources[identity]["effort_value"] = str(desired[identity]["effort"])
        sources[identity]["permission_mode_value"] = str(desired[identity]["permission_mode"])
        sources[identity]["availability"] = (
            "unavailable" if identity in unavailable else "available"
        )
    if unavailable:
        grouped = ", ".join(
            f"{identity}({desired[identity]['backend']})" for identity in unavailable
        )
        notes.append(
            f"CLI unavailable: {grouped}; install the corresponding CLI or change backend"
        )
    if desired["arbiter"]["backend"] == desired["deep_reasoner"]["backend"]:
        notes.append("blind-review value reduced (same-vendor)")
    changes = [FileChange(path, old_config, new_config, path.exists())]

    if args.write_agents:
        mpath = manifest_path(args.repo)
        old_manifest, manifest = load_manifest(mpath)
        updated_manifest = dict(manifest)
        for identity, agent_path in _agent_paths(args, env).items():
            old = read_text(agent_path) if agent_path.exists() else ""
            expected = manifest.get(str(agent_path))
            key = str(agent_path)
            # An identity absent from ``desired`` is unconfigured: it takes the
            # removal branch, so dropping --with-e2e cleans up its agent file.
            if desired.get(identity, {}).get("backend") == "claude":
                blocked = None
                if agent_path.exists() and (expected is None or sha256(old) != expected):
                    blocked = (
                        "refusing to overwrite a user-owned or modified agent file; "
                        "choose import, a different namespaced file, or skip in references/setup-wizard.md"
                    )
                rendered = render_agent(identity, desired[identity])
                changes.append(
                    FileChange(agent_path, old, rendered, agent_path.exists(), blocked)
                )
                if not blocked:
                    updated_manifest[key] = sha256(rendered)
            elif expected is not None:
                if not agent_path.exists():
                    updated_manifest.pop(key, None)
                elif sha256(old) == expected:
                    changes.append(
                        FileChange(agent_path, old, "", True, delete=True)
                    )
                    updated_manifest.pop(key, None)
                else:
                    changes.append(
                        FileChange(
                            agent_path,
                            old,
                            old,
                            True,
                            "refusing to delete an agent file modified since generation",
                        )
                    )
        new_manifest = json.dumps(updated_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        changes.append(FileChange(mpath, old_manifest, new_manifest, mpath.exists()))
    else:
        left = [
            str(agent_path)
            for identity, agent_path in _agent_paths(args, env).items()
            if identity in RETIRED_IDENTITIES and agent_path.exists()
        ]
        if left:
            notes.append(
                "retired agent files left in place because --no-write-agents was given: "
                + ", ".join(left)
            )

    if args.routing_block or args.remove_routing_block:
        rpath = _routing_path(args, env)
        old = read_text(rpath) if rpath.exists() else ""
        try:
            new = remove_managed_block(old, args.force) if args.remove_routing_block else update_managed_block(old, desired, args.force)
            changes.append(FileChange(rpath, old, new, rpath.exists()))
        except SetupError as error:
            changes.append(FileChange(rpath, old, old, rpath.exists(), str(error)))
    elif args.write_agents:
        # The apply above removes the retired agent files, and a managed block
        # that still routes to them would send work to agents that are gone. So
        # the block is refreshed without being asked, and the preview shows it.
        # A block that fails its hash check is blocked exactly as the explicit
        # flag blocks it.
        rpath = _routing_path(args, env)
        old = read_text(rpath) if rpath.exists() else ""
        if _names_retired_agent(old):
            try:
                changes.append(FileChange(rpath, old, update_managed_block(old, desired, args.force), True))
            except SetupError as error:
                changes.append(FileChange(rpath, old, old, True, str(error)))

    exclude, note = _git_exclude_change(args)
    if exclude:
        changes.append(exclude)
    if note:
        notes.append(note)
    return Plan(changes, notes, sources, unavailable)

def _names_retired_agent(text: str) -> bool:
    """Whether the routing file has a structurally valid managed block that
    routes to a retired agent. The hash is not checked here: a block that fails
    it still names the agent, and the caller reports it as blocked."""

    try:
        region = _managed_region(text, force=True)
    except SetupError:
        return False
    if region is None:
        return False
    block = text[region[0]:region[1]]
    return any(f"handoff-{name.replace('_', '-')}" in block for name in RETIRED_IDENTITIES)

def unified_diff(change: FileChange) -> str:
    before = change.old.splitlines(keepends=True)
    after = change.new.splitlines(keepends=True)
    fromfile = str(change.path) if change.existed else "/dev/null"
    lines = difflib.unified_diff(before, after, fromfile=fromfile, tofile=str(change.path))
    return "".join(lines) or "(no changes)\n"

def print_plan(plan: Plan) -> None:
    print("Selections:")
    for identity in plan.choices:
        selected = plan.choices[identity]
        print(
            f"  {identity}: backend={selected['backend_value']} [{selected['backend']}], "
            f"model={selected['model_value']} [{selected['model']}], "
            f"effort={selected['effort_value']} [{selected['effort']}], "
            f"permission={selected['permission_mode_value']}, "
            f"availability={selected['availability']}"
        )
    for note in plan.notes:
        print(f"NOTE: {note}")
    print("Files:")
    for change in plan.changes:
        state = "REFUSED" if change.blocked else (
            "DELETE" if change.delete and change.changed else (
                "WRITE" if change.changed else "UNCHANGED"
            )
        )
        print(f"  [{state}] {change.path}")
    for change in plan.changes:
        print(f"\nDiff: {change.path}")
        if change.blocked:
            print(f"REFUSED: {change.blocked}")
        print(unified_diff(change), end="")

def _backup_id(timestamp: Optional[str]) -> str:
    raw = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return re.sub(r"[^A-Za-z0-9_.-]", "-", raw)

def create_backup(repo: Path, changes: Sequence[FileChange], timestamp: Optional[str]) -> Optional[Path]:
    changed = [change for change in changes if change.changed]
    if not changed:
        return None
    root = backup_root(repo)
    candidate = root / _backup_id(timestamp)
    suffix = 2
    while candidate.exists():
        candidate = root / f"{_backup_id(timestamp)}-{suffix}"
        suffix += 1
    records: List[Dict[str, Any]] = []
    for index, change in enumerate(changed):
        backup_name: Optional[str] = None
        if change.existed:
            backup_name = f"files/{index:03d}-{change.path.name}"
            handoff_config.atomic_write(candidate / backup_name, change.old)
        records.append({"path": str(change.path), "existed": change.existed, "backup": backup_name})
    handoff_config.atomic_write(
        candidate / "manifest.json",
        json.dumps({"files": records}, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    directories = sorted(path for path in root.iterdir() if path.is_dir() and (path / "manifest.json").exists())
    for old in directories[:-3]:
        shutil.rmtree(str(old))
    return candidate

def _require_available(plan: Plan) -> None:
    if not plan.unavailable:
        return
    details = ", ".join(
        f"{identity}({plan.choices[identity]['backend_value']})"
        for identity in plan.unavailable
    )
    raise SetupError(
        f"required backend CLI unavailable: {details}; install the CLI or change backend"
    )

def validate_copilot_pair(
    binary: str,
    model: str,
    effort: str,
    egress_flags: Sequence[str],
    env: Mapping[str, str],
    *,
    cwd: Path,
) -> Tuple[bool, str]:
    """Check one copilot model-and-effort pair against the real CLI.

    ``egress_flags`` are the session-sync opt-out flags, taken from the
    ``copilot_egress=`` line of ``delegate-job.sh``'s dry-run. The rule that
    picks them from the CLI's own help lives only there.

    The cost is asymmetric. A wrong model, or an effort that model does not
    support, is refused at the CLI layer before any session exists: plain-text
    stderr, exit 1, a zeroed usage file, no premium request. A pair this
    account *can* use starts a real session and costs one premium request -
    the same cost profile ``smoke_claude_identity`` already has, which is why
    this runs on the smoke path and never on page load. Apply no longer runs
    it: the wizard offers only models the account's entitlement catalogue
    lists, at the efforts that model accepts, so the pair is settled before it
    is written.

    Rejection arrives at two different layers and only one of them writes
    stderr, so an API-layer refusal is read back out of the JSON stream. The
    CLI's own wording is returned verbatim: `Reasoning effort "max" is not
    supported for model "mai-code-1.1-flash".` names exactly what to change,
    and a Handoff-authored rewording would lose the pair.
    """

    command = [
        binary,
        "-p",
        "This is a configuration smoke test. Reply with exactly "
        "HANDOFF_SMOKE_OK and nothing else. Do not use tools.",
        "--output-format",
        "json",
        "--model",
        model,
        "--reasoning-effort",
        effort,
        "--mode",
        "plan",
        "--no-ask-user",
        *egress_flags,
        "--no-auto-update",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=dict(env),
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "copilot model check timed out after 120 seconds"
    except OSError as error:
        return False, f"copilot model check could not start: {error}"
    if result.returncode == 0:
        return True, ""
    detail = (result.stderr or "").strip()
    if not detail:
        detail = _copilot_stream_error(result.stdout)
    return False, detail or f"copilot CLI exited {result.returncode}"


def _copilot_stream_error(stdout: str) -> str:
    """Pull an API-layer ``session.error`` out of a copilot JSON stream.

    A CLI-layer rejection lands on stderr, but an API-layer one can arrive with
    stderr empty and the detail only here.
    """

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") != "session.error":
            continue
        data = event.get("data") or {}
        message = str(data.get("message") or "").strip()
        status = data.get("statusCode")
        if message:
            return f"{message} (statusCode {status})" if status else message
    return ""


def validate_cursor_model(
    binary: str,
    model: str,
    env: Mapping[str, str],
    *,
    cwd: Path,
) -> Tuple[bool, str]:
    """Smoke one cursor slug: membership, Max Mode check, flag reset, then one real run.

    Membership is free and comes first: Cursor accepts a base name outside the
    catalogue and quietly runs a variant it picks. A slug that needs Max Mode, or
    that Cursor's model API cannot classify, is refused next at no cost, and the
    saved Max Mode flag is turned off before the paid run. The run costs one small
    request when the slug is usable; Cursor refuses an unusable one before any
    session, at no cost, and its stderr is returned verbatim because it lists
    the models the account can use. ``--mode ask`` makes the run read-only; it
    does not make it tool-free. The pass rule is Claude smoke's: exit 0 and the
    sentinel in the last assistant message.
    """

    catalogue, error = cursor_catalogue(binary, env)
    if error:
        return False, error
    if model not in {slug for slug, _ in catalogue}:
        return False, (
            f"{model} is not in `cursor-agent models`; name a slug the catalogue "
            "lists (Cursor resolves a base name to a variant without saying so)"
        )
    models, error = cursor_available_models(env)
    if error:
        return False, error
    verdict, _ = classify_cursor_slug(models or [], model)
    if verdict == "max":
        return False, (
            f"{model} requires Cursor Max Mode, and Handoff runs cursor jobs with Max Mode off; "
            "name a slug the setup wizard offers"
        )
    if verdict != "non_max":
        return False, (
            f"{model} cannot be classified from Cursor's model API (no variant names it, or an "
            "entry has an unexpected shape), so it is treated as requiring Max Mode; "
            "name a slug the setup wizard offers"
        )
    try:
        cursor_max_mode.reset_off(env)
    except cursor_max_mode.MaxModeError as error:
        return False, str(error)
    command = [
        binary, "-p",
        "This is a configuration smoke test. Reply with exactly "
        "HANDOFF_SMOKE_OK and nothing else. Do not use tools.",
        "--output-format", "stream-json", "--trust", "--model", model, "--mode", "ask",
    ]
    try:
        result = subprocess.run(
            command, cwd=cwd, env=dict(env), text=True,
            capture_output=True, check=False, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "cursor smoke run timed out after 120 seconds"
    except OSError as error:
        return False, f"cursor smoke run could not start: {error}"
    if result.returncode != 0:
        return False, (result.stderr or "").strip() or f"cursor-agent exited {result.returncode}"
    if "HANDOFF_SMOKE_OK" not in _cursor_last_assistant_text(result.stdout):
        return False, "cursor smoke run returned an unexpected response"
    return True, ""


def _cursor_last_assistant_text(stdout: str) -> str:
    """The text of the last ``assistant`` event. Never ``result.result``,
    which runs every assistant message together."""

    text = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "assistant":
            blocks = (event.get("message") or {}).get("content") or []
            text = "".join(block.get("text") or "" for block in blocks if isinstance(block, dict))
    return text


def validate_antigravity_model(
    binary: str,
    model: str,
    env: Mapping[str, str],
    *,
    cwd: Path,
) -> Tuple[bool, str]:
    """Smoke one antigravity id: catalogue membership, then one real run.

    Membership is free and comes first, so a typed id from the terminal wizard
    or ``--role-model`` is caught before any paid call. The run takes no
    posture flag: in print mode the default posture denies every action that
    needs approval (P0), and the prompt asks only for a reply, so nothing here
    can write (DRV_SMOKE, about 12k input tokens on Flash). ``--mode plan`` is
    left out because it adds a planning instruction a one-line smoke has no
    use for and was never probed on a reply-only prompt. A pass needs exit 0,
    a ``result`` with status ``SUCCESS``, and the sentinel in the last
    ``agent_response`` step. An id agy refuses at launch fails before any
    session, at no cost, and its stderr is returned verbatim because it lists
    the models the account can use (MUNKNOWN).
    """

    catalogue, error = antigravity_catalogue(binary, env)
    if error:
        return False, error
    if model not in {identifier for identifier, _ in catalogue}:
        return False, (
            f"{model} is not in `agy models`; name an id the catalogue lists, "
            "with 'handoff-config.py set --role <identity> --backend antigravity "
            "--model <model>'"
        )
    command = [
        binary, "-p",
        "This is a configuration smoke test. Reply with exactly "
        "HANDOFF_SMOKE_OK and nothing else. Do not use tools.",
        "--output-format", "stream-json", "--model", model,
    ]
    try:
        result = subprocess.run(
            command, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, text=True,
            capture_output=True, check=False, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "antigravity smoke run timed out after 120 seconds"
    except OSError as error:
        return False, f"antigravity smoke run could not start: {error}"
    if result.returncode != 0:
        return False, (result.stderr or "").strip() or f"agy exited {result.returncode}"
    # The status is read as well as the exit code: agy reports a failed run as a
    # `result` of status ERROR (MUNKNOWN, RO1), and exit 0 alone is weak
    # evidence on this CLI, since a denial-stopped and a timed-out turn both
    # exit 0 with SUCCESS (P0, TIMEOUTR).
    final: Dict[str, Any] = {}
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result" \
                and isinstance(event.get("result"), dict):
            final = event["result"]
    if not final:
        return False, "antigravity smoke run ended without a result event"
    if final.get("status") != "SUCCESS":
        detail = final.get("error")
        return False, (
            f"antigravity smoke run ended with status {final.get('status')}"
            + (f": {detail}" if isinstance(detail, str) and detail else "")
        )
    if "HANDOFF_SMOKE_OK" not in _antigravity_last_agent_text(result.stdout):
        return False, "antigravity smoke run returned an unexpected response"
    return True, ""


def _antigravity_last_agent_text(stdout: str) -> str:
    """The text of the last ``agent_response`` step: its ``text_delta`` values
    joined in order. Never ``result.response``, which joins every agent
    message of the invocation (P3), and never an earlier step."""

    steps: Dict[int, List[str]] = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        update = event.get("step_update") if isinstance(event, dict) else None
        if not isinstance(update, dict) or event.get("event") != "step_update":
            continue
        index = update.get("step_index")
        if update.get("step_type") != "agent_response" \
                or not isinstance(index, int) or isinstance(index, bool):
            continue
        delta = update.get("text_delta")
        steps.setdefault(index, []).append(delta if isinstance(delta, str) else "")
    # The last step to appear, as `result` reads it: an empty last message is
    # still the last.
    return "".join(steps[list(steps)[-1]]) if steps else ""


def apply_plan(
    args: argparse.Namespace,
    env: Mapping[str, str],
    preflight: Optional[Plan] = None,
) -> int:
    plan = preflight or build_plan(args, env)
    _require_available(plan)
    lock_path = config_path(args.scope, args.repo, env)
    with handoff_config.ConfigLock(lock_path):
        plan = build_plan(args, env)
        _require_available(plan)
        # The notes are how apply reports a migration: the page shows apply's
        # stderr in its result box, so a stderr notice would tell the user to
        # migrate just after they did. Same line shape as print_plan.
        for note in plan.notes:
            print(f"NOTE: {note}")
        backup = create_backup(args.repo, plan.changes, args.timestamp)
        for change in plan.changes:
            if change.blocked:
                print(f"REFUSED {change.path}: {change.blocked}", file=sys.stderr)
            elif change.changed:
                if change.delete:
                    change.path.unlink(missing_ok=True)
                    print(f"REMOVED {change.path}")
                else:
                    handoff_config.atomic_write(change.path, change.new)
                    print(f"APPLIED {change.path}")
            else:
                print(f"UNCHANGED {change.path}")
        if backup:
            print(f"BACKUP {backup}")
    return 1 if any(change.blocked for change in plan.changes) else 0

def rollback(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    root = backup_root(args.repo)
    candidates = sorted(path for path in root.glob("*") if (path / "manifest.json").is_file()) if root.exists() else []
    if not candidates:
        raise SetupError(f"no apply backup found under {root}")
    selected = candidates[-1]
    data = json.loads(read_text(selected / "manifest.json"))
    records = data.get("files") if isinstance(data, dict) else None
    if not isinstance(records, list):
        raise SetupError(f"invalid backup manifest: {selected / 'manifest.json'}")
    lock_path = config_path(args.scope, args.repo, env)
    with handoff_config.ConfigLock(lock_path):
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("path"), str):
                raise SetupError(f"invalid file record in {selected / 'manifest.json'}")
            target = Path(record["path"])
            if record.get("existed"):
                backup_name = record.get("backup")
                if not isinstance(backup_name, str):
                    raise SetupError(f"backup payload is missing for {target}")
                handoff_config.atomic_write(target, read_text(selected / backup_name))
                print(f"RESTORED {target}")
            elif target.exists():
                target.unlink()
                print(f"REMOVED {target}")
    print(f"ROLLED_BACK {selected}")
    return 0

def show_status(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    resolved = handoff_config.resolve_config(args.repo, env=env)
    print(f"config_source={resolved['source']}")
    review = resolved["review"]
    print(
        f"review: spec_max_rounds={review['spec_max_rounds']} "
        f"implementation_max_rounds={review['implementation_max_rounds']}"
    )
    identities = handoff_config.identities_of(resolved)
    for identity in IDENTITIES:
        values = identities.get(identity, {})
        print(
            f"{identity}: backend={values.get('backend', '<unset>')} "
            f"model={values.get('model', '<unset>')} "
            f"effort={values.get('effort', '<unset>')} "
            f"permission={values.get('permission_mode', 'default')} "
            f"verified={str(values.get('verified', False)).lower()} "
            f"verified_at={values.get('verified_at', '<unset>')}"
        )
    return 0


def smoke_claude_identity(
    args: argparse.Namespace,
    env: Mapping[str, str],
    identity: str,
    values: Mapping[str, Any],
) -> Tuple[bool, str]:
    claude = shutil.which("claude", path=env.get("PATH"))
    if not claude:
        return False, "Claude CLI not found"
    command = [
        claude,
        "--print",
        "--no-session-persistence",
        "--no-chrome",
        "--permission-mode",
        "plan",
        "--tools",
        "",
        "--model",
        str(values["model"]),
        "--effort",
        str(values["effort"]),
    ]
    agent_path = _agent_paths(args, env)[identity]
    if agent_path.is_file():
        command.extend(("--agent", f"handoff-{identity.replace('_', '-')}"))
    command.append(
        "This is a configuration smoke test. Reply with exactly "
        "HANDOFF_SMOKE_OK and nothing else. Do not use tools."
    )
    try:
        result = subprocess.run(
            command,
            cwd=args.repo,
            env=clean_claude_env(env),
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "fresh Claude session timed out after 120 seconds"
    except OSError as error:
        return False, f"fresh Claude session could not start: {error}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return False, detail or f"Claude CLI exited {result.returncode}"
    if "HANDOFF_SMOKE_OK" not in result.stdout:
        return False, "fresh Claude session returned an unexpected response"
    return True, ""


def smoke(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    resolved = handoff_config.resolve_config(args.repo, env=env)
    configured = handoff_config.identities_of(resolved)
    missing = [identity for identity in CORE_IDENTITIES if identity not in configured]
    if missing:
        raise SetupError(
            f"identities are not configured: {', '.join(missing)}; run --apply first"
        )

    successes: List[str] = []
    failures = False
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md") as prompt:
        prompt.write("Resolve the configured identity only; this is a dry-run smoke check.\n")
        prompt.flush()
        for identity in configured:
            if configured[identity]["backend"] == "claude":
                passed, detail = smoke_claude_identity(
                    args, env, identity, configured[identity]
                )
                if passed:
                    successes.append(identity)
                    print(f"{identity}: PASS (fresh Claude session)")
                else:
                    failures = True
                    print(f"{identity}: FAIL\n{detail}", file=sys.stderr)
                continue
            result = subprocess.run(
                [
                    "bash", str(SCRIPT_DIR / "delegate-job.sh"), "submit",
                    "--repo", str(args.repo), "--prompt-file", prompt.name,
                    "--role", identity,
                    "--read-only", "--dry-run",
                ],
                cwd=ROOT, env=dict(env), text=True, capture_output=True, check=False,
            )
            if result.returncode != 0:
                failures = True
                print(f"{identity}: FAIL\n{result.stderr.rstrip()}", file=sys.stderr)
                continue
            if configured[identity]["backend"] == "copilot":
                # The dry-run above only exercises Handoff's own argument
                # handling. Ask the CLI whether this account can actually use
                # the configured pair, rather than leaving the user to find out
                # on their first real job.
                binary = copilot_bin(env)
                if not binary:
                    failures = True
                    print(
                        f"{identity}: FAIL\ncopilot CLI not found; install GitHub "
                        "Copilot CLI or set HANDOFF_COPILOT_BIN",
                        file=sys.stderr,
                    )
                    continue
                # The session-sync opt-out is spelled differently across CLI
                # releases, and the rule that picks it lives in delegate-job.sh
                # only; the dry-run prints what it picked.
                egress_flags = next(
                    (
                        line.partition("=")[2].split()
                        for line in result.stdout.splitlines()
                        if line.startswith("copilot_egress=")
                    ),
                    [],
                )
                if not egress_flags:
                    failures = True
                    print(
                        f"{identity}: FAIL\nthe delegate dry-run printed no "
                        "copilot_egress= flags, so the paid check was not run; "
                        "run 'copilot update', or point HANDOFF_COPILOT_BIN at a "
                        "GitHub Copilot CLI whose --help lists --sync-session or "
                        "--no-remote-export",
                        file=sys.stderr,
                    )
                    continue
                passed, detail = validate_copilot_pair(
                    binary,
                    str(configured[identity]["model"]),
                    str(configured[identity]["effort"]),
                    egress_flags,
                    env,
                    cwd=args.repo,
                )
                if not passed:
                    failures = True
                    print(f"{identity}: FAIL\n{detail}", file=sys.stderr)
                    continue
                successes.append(identity)
                print(f"{identity}: PASS (model and effort accepted by Copilot)")
                continue
            if configured[identity]["backend"] == "cursor":
                binary = cursor_bin(env)
                if not binary:
                    failures = True
                    print(f"{identity}: FAIL\ncursor-agent not found; install Cursor CLI "
                          "or set HANDOFF_CURSOR_BIN", file=sys.stderr)
                    continue
                passed, detail = validate_cursor_model(
                    binary, str(configured[identity]["model"]), env, cwd=args.repo)
                if not passed:
                    failures = True
                    print(f"{identity}: FAIL\n{detail}", file=sys.stderr)
                    continue
                successes.append(identity)
                print(f"{identity}: PASS (slug in cursor-agent models, runs without Max Mode, run accepted by Cursor)")
                continue
            if configured[identity]["backend"] == "antigravity":
                # The dry-run above only exercises Handoff's own argument
                # handling. Membership in the catalogue and one real reply tell
                # whether this account can run the id.
                binary = antigravity_bin(env)
                if not binary:
                    failures = True
                    print(f"{identity}: FAIL\nagy CLI not found; install Antigravity CLI "
                          "or set HANDOFF_ANTIGRAVITY_BIN", file=sys.stderr)
                    continue
                passed, detail = validate_antigravity_model(
                    binary, str(configured[identity]["model"]), env, cwd=args.repo)
                if not passed:
                    failures = True
                    print(f"{identity}: FAIL\n{detail}", file=sys.stderr)
                    continue
                successes.append(identity)
                print(f"{identity}: PASS (id in agy models, run accepted by Antigravity)")
                continue
            successes.append(identity)
            print(f"{identity}: PASS")
    if successes:
        timestamp = args.timestamp or utc_now()
        path = config_path(args.scope, args.repo, env)
        with handoff_config.ConfigLock(path):
            old = read_text(path) if path.exists() else ""
            parsed_identities = (
                handoff_config.identities_of(handoff_config.validate_config(old))
                if old else {}
            )
            identities = {
                identity: dict(values)
                for identity, values in parsed_identities.items()
            }
            for identity in configured:
                identities.setdefault(identity, dict(configured[identity]))
            for identity in successes:
                identities[identity]["verified"] = True
                identities[identity]["verified_at"] = timestamp
            handoff_config.atomic_write(
                path, handoff_config.update_host(old, identities=identities)
            )
    return 1 if failures else 0

def uninstall(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    """Remove only what Handoff generated: manifest-matched agent files, a
    structurally valid managed routing block, and (opt-in) the config
    identities. A file that drifted from its recorded hash is treated as
    user-owned and left in place, reported as skipped."""

    removed: List[str] = []
    skipped: List[str] = []
    lock_path = config_path(args.scope, args.repo, env)
    with handoff_config.ConfigLock(lock_path):
        mpath = manifest_path(args.repo)
        _, manifest = load_manifest(mpath)
        updated_manifest = dict(manifest)
        for agent_path in _agent_paths(args, env).values():
            key = str(agent_path)
            if key not in manifest:
                continue
            if not agent_path.exists():
                updated_manifest.pop(key, None)
                continue
            if sha256(read_text(agent_path)) != manifest[key]:
                skipped.append(f"{agent_path}: modified since generation; left in place")
                continue
            if not args.dry_run:
                agent_path.unlink()
                updated_manifest.pop(key, None)
            removed.append(str(agent_path))
        if not args.dry_run and updated_manifest != manifest:
            handoff_config.atomic_write(
                mpath, json.dumps(updated_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            )

        rpath = _routing_path(args, env)
        if rpath.exists():
            old = read_text(rpath)
            try:
                new = remove_managed_block(old, args.force)
            except SetupError as error:
                skipped.append(f"{rpath}: {error}")
            else:
                if new != old:
                    if not args.dry_run:
                        handoff_config.atomic_write(rpath, new)
                    removed.append(f"{rpath} (managed routing block)")

        if args.remove_config:
            cpath = config_path(args.scope, args.repo, env)
            if cpath.exists():
                old = read_text(cpath)
                cleared = handoff_config.update_host(old, identities={}, drop_retired=True)
                if cleared != old:
                    if not args.dry_run:
                        handoff_config.atomic_write(cpath, cleared)
                    removed.append(f"{cpath} (identities cleared)")

    prefix = "WOULD_REMOVE" if args.dry_run else "REMOVED"
    for line in removed:
        print(f"{prefix} {line}")
    for line in skipped:
        print(f"SKIPPED {line}", file=sys.stderr)
    if not removed and not skipped:
        print("nothing to remove")
    return 0

def interactive(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    if not sys.stdin.isatty():
        raise SetupError("--interactive requires a TTY; use --preview/--apply with explicit parameters")
    print(
        "Available CLIs: "
        + ", ".join(f"{backend}={cli_available(backend, env)}" for backend in BACKENDS)
    )
    native = detect_claude(env)
    print(
        "Detected native values: "
        + (", ".join(f"{key}={value} [detected]" for key, value in sorted(native.items())) or "none")
    )
    mode_values = {"1": "balanced", "2": "quality", "3": "cost", "4": "custom"}
    mode = mode_values.get(input("Mode [1 balanced/2 quality/3 cost/4 custom] (1): ").strip() or "1")
    if not mode:
        raise SetupError("invalid mode selection")
    scope = "global" if (input("Scope [1 project/2 global] (1): ").strip() or "1") == "2" else "project"
    write_agents = input("Generate handoff agents? [Y/n]: ").strip().lower() not in ("n", "no")
    routing = input("Write managed routing block? [y/N]: ").strip().lower() in ("y", "yes")
    def review_passes(gate: str) -> Optional[int]:
        answer = input(f"{gate} review passes before the arbiter rules (Enter keeps the current value): ").strip()
        if not answer:
            return None
        if not answer.isdigit():
            raise SetupError(f"{gate} review passes must be a whole number")
        return int(answer)

    spec_max_rounds = review_passes("Spec")
    implementation_max_rounds = review_passes("Implementation")
    identity_backends: List[str] = []
    identity_models: List[str] = []
    identity_efforts: List[str] = []
    identity_permissions: List[str] = []
    # Left as given in a preset: build_plan resolves an omitted toggle itself.
    with_e2e = getattr(args, "with_e2e", None)
    with_operator = getattr(args, "with_operator", None)
    if mode == "custom":
        # Plain Enter takes the value build_plan would resolve for this scope,
        # so answering nothing never drops an identity the file already has.
        default_e2e, default_operator = _optional_defaults(
            args, existing_config(config_path(scope, args.repo, env))
        )

        def ask(identity: str, default: bool) -> bool:
            answer = input(
                f"Also configure the optional {identity} identity? [{'Y/n' if default else 'y/N'}]: "
            ).strip().lower()
            if answer in ("y", "yes"):
                return True
            return False if answer in ("n", "no") else default

        with_e2e = ask("e2e_tester", default_e2e)
        with_operator = ask("operator", default_operator)
        for identity in identities_for(with_e2e, with_operator):
            backend = input(f"{identity} backend [claude/codex/copilot/cursor/antigravity]: ").strip()
            identity_backends.append(f"{identity}={backend}")
            identity_models.append(f"{identity}={input(f'{identity} model: ').strip()}")
            if backend in MODEL_EFFORT_BACKENDS:
                # Cursor carries effort in the model slug, and Antigravity in the
                # model id; there is nothing to ask.
                print(f"{identity} effort: model (set by the {backend.capitalize()} model id)")
                effort = "model"
            else:
                effort = input(f"{identity} effort: ").strip()
            identity_efforts.append(f"{identity}={effort}")
            permission = input(f"{identity} permission [default/allow-all] (default): ").strip() or "default"
            identity_permissions.append(f"{identity}={permission}")
    selected = argparse.Namespace(**vars(args))
    selected.mode, selected.scope = mode, scope
    selected.with_e2e, selected.with_operator = with_e2e, with_operator
    selected.spec_max_rounds, selected.implementation_max_rounds = spec_max_rounds, implementation_max_rounds
    selected.write_agents, selected.routing_block = write_agents, routing
    selected.role_permission_mode = identity_permissions
    selected.role_backend = identity_backends
    selected.role_model, selected.role_effort = identity_models, identity_efforts
    plan = build_plan(selected, env)
    print_plan(plan)
    if input("Apply these changes? [y/N]: ").strip().lower() not in ("y", "yes"):
        print("No changes applied.")
        return 0
    status = apply_plan(selected, env, plan)
    print("Next: run handoff-setup.py --smoke --repo " + str(args.repo))
    return status

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Preview, apply, inspect, smoke-test, or roll back agent-handoff setup.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--status", action="store_true", help="Show resolved identity values and verification state.")
    action.add_argument("--preview", action="store_true", help="Print exact target paths and unified diffs without writing.")
    action.add_argument("--apply", action="store_true", help="Atomically apply the same plan shown by --preview.")
    action.add_argument("--interactive", action="store_true", help="Run the pure-terminal fallback wizard.")
    action.add_argument("--rollback", action="store_true", help="Restore the newest apply backup.")
    action.add_argument("--smoke", action="store_true", help="Smoke-check configured identities and record successful backend checks.")
    action.add_argument("--uninstall", action="store_true", help="Remove manifest-tracked generated files, the managed routing block, and optionally the config identities.")
    parser.add_argument("--scope", choices=("project", "global"), default="project", help="Config/artifact scope (default: project).")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Repository root (default: current directory).")
    parser.add_argument("--mode", choices=("balanced", "quality", "cost", "custom"), default="balanced", help="Identity preset (default: balanced).")
    parser.add_argument("--role-backend", action="append", default=[], metavar="IDENTITY=BACKEND", help="Override an identity backend; repeat per identity. Required for all identities in custom mode.")
    parser.add_argument("--role-model", action="append", default=[], metavar="IDENTITY=MODEL", help="Override an identity model; repeat per identity. Required for all identities in custom mode.")
    parser.add_argument("--role-permission-mode", action="append", default=[], metavar="IDENTITY=VALUE", help="Identity permission posture: default or allow-all.")
    parser.add_argument("--role-effort", action="append", default=[], metavar="IDENTITY=EFFORT", help="Override an identity effort; repeat per identity. Required for all identities in custom mode.")
    e2e = parser.add_mutually_exclusive_group()
    e2e.add_argument(
        "--with-e2e",
        dest="with_e2e",
        action="store_true",
        help="Also configure the optional e2e_tester identity (default: keep it if the config has it or a retired e2e section).",
    )
    e2e.add_argument("--no-with-e2e", dest="with_e2e", action="store_false")
    # None, not False: an omitted flag keeps what the config file has, and only
    # --no-with-e2e removes it.
    parser.set_defaults(with_e2e=None)
    operator = parser.add_mutually_exclusive_group()
    operator.add_argument(
        "--with-operator",
        dest="with_operator",
        action="store_true",
        help="Also configure the optional operator identity (default: keep it if the config has it).",
    )
    operator.add_argument("--no-with-operator", dest="with_operator", action="store_false")
    parser.set_defaults(with_operator=None)
    parser.add_argument("--spec-max-rounds", type=int, metavar="N", help="Spec review passes before the arbiter rules on a declined blocking finding (default: keep the current value, else 1).")
    parser.add_argument("--implementation-max-rounds", type=int, metavar="N", help="Driver review passes on a delegated diff before the arbiter rules (default: keep the current value, else 3).")
    agents = parser.add_mutually_exclusive_group()
    agents.add_argument("--write-agents", dest="write_agents", action="store_true", help="Generate namespaced Claude agents (default).")
    agents.add_argument("--no-write-agents", dest="write_agents", action="store_false", help="Skip Claude agent generation.")
    parser.set_defaults(write_agents=True)
    routing = parser.add_mutually_exclusive_group()
    routing.add_argument("--routing-block", action="store_true", help="Add or refresh the managed routing block.")
    routing.add_argument("--remove-routing-block", action="store_true", help="Remove a valid managed routing block.")
    parser.add_argument("--force", action="store_true", help="Skip managed-content hash validation only; structural checks still apply.")
    parser.add_argument("--exclude-choice", choices=("git-exclude", "self", "track"), default="git-exclude", help="Project config Git handling (default: git-exclude).")
    parser.add_argument("--timestamp", help="Explicit smoke verified_at value; also gives deterministic backup IDs in tests.")
    parser.add_argument("--remove-config", action="store_true", help="With --uninstall, also clear the identities from the config (comments, other sections, and top-level fields untouched).")
    parser.add_argument("--dry-run", action="store_true", help="With --uninstall, report what would be removed without writing anything.")
    return parser

def main(argv: Optional[Sequence[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    environ = os.environ if env is None else env
    args.repo = args.repo.resolve()
    try:
        if args.status or args.smoke:
            # Preview and apply carry this in their plan notes on stdout.
            handoff_config.warn_retired(
                handoff_config.global_config_path(environ),
                handoff_config.project_config_path(args.repo),
            )
        if args.interactive:
            return interactive(args, environ)
        if args.status:
            return show_status(args, environ)
        if args.rollback:
            return rollback(args, environ)
        if args.smoke:
            return smoke(args, environ)
        if args.uninstall:
            return uninstall(args, environ)
        plan = build_plan(args, environ)
        if args.preview:
            print_plan(plan)
            return 1 if any(change.blocked for change in plan.changes) else 0
        return apply_plan(args, environ, plan)
    except (SetupError, handoff_config.ConfigError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
