"""The images hold only what production runs, and each deploy pulls only what changed.

A `chown -R` or `chmod -R` over files an earlier `COPY` added writes every one of them into a
new layer, so the image ships them twice and each deploy pulls them twice. A shared GitHub
Actions cache scope makes each build overwrite the other's cache, so the backend reinstalls
its dependencies into a new layer every time. On a slow link either one pushes an image pull
past the Deployment's 10-minute progress deadline.

The backend image installs `requirements.txt` alone. The test tooling (ruff, pytest and its
plugins) lives in `requirements-dev.txt`, which the build context ignores, so the public
production image never carries it (#334).
"""

import json
import re
import shlex
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = [ROOT / "backend" / "Dockerfile", ROOT / "frontend" / "Dockerfile"]
WORKFLOW = ROOT / ".github" / "workflows" / "docker-cd.yaml"
RECURSIVE = {"-R", "--recursive"}
REQUIREMENTS = ROOT / "backend" / "requirements.txt"
DEV_REQUIREMENTS = ROOT / "backend" / "requirements-dev.txt"
TEST_TOOLING = {"ruff", "pytest", "pytest-xdist", "pytest-flask", "execnet"}
PIP_INSTALL = re.compile(r"\bpip(?:3(?:\.\d+)?)?\s+install\b")
PIP_OPTIONS_WITH_VALUE = {
    "-r",
    "--requirement",
    "-c",
    "--constraint",
    "-e",
    "--editable",
    "-i",
    "--index-url",
    "--extra-index-url",
    "-f",
    "--find-links",
    "-t",
    "--target",
    "--prefix",
    "--root",
}


def _instructions(text: str) -> list[tuple[str, str]]:
    """(KEYWORD, arguments) per instruction, continuations joined and comments dropped."""
    result, pending = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        keyword, _, args = (pending + line).partition(" ")
        result.append((keyword.upper(), args.strip()))
        pending = ""
    assert not pending, "unterminated line continuation"
    return result


def _final_stage(text: str) -> list[tuple[str, str]]:
    steps = _instructions(text)
    last_from = max(i for i, (keyword, _) in enumerate(steps) if keyword == "FROM")
    return steps[last_from + 1 :]


def _resolve(path: str, workdir: PurePosixPath) -> PurePosixPath:
    return PurePosixPath(path) if path.startswith("/") else workdir / path


def _overlaps(a: PurePosixPath, b: PurePosixPath) -> bool:
    return a == b or a in b.parents or b in a.parents


def _recursive_targets(command: str) -> list[str]:
    """Paths a shell command chowns, chgrps or chmods recursively."""
    targets = []
    for part in re.split(r"&&|\|\||;", command):
        words = shlex.split(part)
        if not words or words[0] not in {"chown", "chgrp", "chmod"}:
            continue
        flags = [w for w in words[1:] if w.startswith("-")]
        if not any(f in RECURSIVE or (not f.startswith("--") and "R" in f) for f in flags):
            continue
        operands = [w for w in words[1:] if not w.startswith("-")]
        targets.extend(operands[1:])
    return targets


def _rewrites_copied_files(text: str) -> list[str]:
    workdir = PurePosixPath("/")
    copied: list[PurePosixPath] = []
    problems = []
    for keyword, args in _final_stage(text):
        if keyword == "WORKDIR":
            workdir = _resolve(args, workdir)
        elif keyword in {"COPY", "ADD"}:
            copied.append(_resolve(shlex.split(args)[-1], workdir))
        elif keyword == "RUN":
            for target in _recursive_targets(args):
                path = _resolve(target, workdir)
                problems += [
                    f"{path} after COPY to {dest}" for dest in copied if _overlaps(path, dest)
                ]
    return problems


@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda p: p.parent.name)
def test_no_layer_rewrites_copied_files(dockerfile):
    problems = _rewrites_copied_files(dockerfile.read_text(encoding="utf-8"))
    assert not problems, (
        f"{dockerfile.relative_to(ROOT)}: a recursive chown/chmod stores the copied files a "
        f"second time; use COPY --chown (or run it before the COPY): {problems}"
    )


@pytest.mark.parametrize(
    ("dockerfile", "copy"),
    [
        (DOCKERFILES[0], "COPY --chown=app:app . ."),
        (DOCKERFILES[1], "COPY --from=builder --chown=nginx:nginx /app/dist "),
    ],
    ids=["backend", "frontend"],
)
def test_the_app_is_copied_owned_by_the_runtime_user(dockerfile, copy):
    """The files stay owned by the user the container runs as, as they were before."""
    steps = _final_stage(dockerfile.read_text(encoding="utf-8"))
    assert any(f"{k} {a}".startswith(copy) for k, a in steps), f"{copy!r} not found"


@pytest.mark.parametrize(
    ("dockerfile", "chown"),
    [
        (DOCKERFILES[0], "chown app:app /app"),
        (DOCKERFILES[1], "chown -R nginx:nginx /usr/share/nginx/html "),
    ],
    ids=["backend", "frontend"],
)
def test_the_copy_destination_stays_owned_by_the_runtime_user(dockerfile, chown):
    """COPY --chown leaves a directory that already exists owned by root, so it is chowned first."""
    steps = _final_stage(dockerfile.read_text(encoding="utf-8"))
    first_app_copy = next(i for i, (k, a) in enumerate(steps) if k == "COPY" and "--chown" in a)
    assert any(k == "RUN" and chown in a for k, a in steps[:first_app_copy])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("FROM x\nCOPY . /app\nRUN chown -R a:a /app", 1),
        ("FROM x\nWORKDIR /app\nCOPY . .\nRUN chown -R a:a /app", 1),
        ("FROM x\nWORKDIR /app\nCOPY . .\nRUN chmod -Rf 755 .", 1),
        ("FROM x\nCOPY dist /srv/html\nRUN true \\\n    && chown --recursive a /srv", 1),
        ("FROM x\nCOPY dist /srv/html\nRUN chown -R a /srv/html/assets", 1),
        ("FROM x\nRUN chown -R a /srv/html\nCOPY dist /srv/html", 0),
        ("FROM x\nCOPY dist /srv/html\nRUN chown -R a /var/cache/nginx", 0),
        ("FROM x\nCOPY . /app\nRUN chown a:a /app", 0),
        (
            "FROM b AS build\nCOPY . /app\nRUN chown -R a /app\nFROM x\nCOPY --from=build /app /app",
            0,
        ),
    ],
)
def test_the_rewrite_check_itself(text, expected):
    assert len(_rewrites_copied_files(text)) == expected


def _build_steps() -> dict[str, dict[str, str]]:
    text = WORKFLOW.read_text(encoding="utf-8")
    steps = {}
    for block in re.split(r"^      - name: ", text, flags=re.MULTILINE)[1:]:
        if "docker/build-push-action" not in block:
            continue
        name = block.splitlines()[0]
        steps[name] = dict(re.findall(r"^          ([\w-]+): (.+)$", block, re.MULTILINE))
    assert len(steps) == 2, f"expected the backend and frontend builds, found {list(steps)}"
    return steps


def _scope(cache: str) -> str | None:
    match = re.search(r"(?:^|,)scope=([\w.-]+)", cache)
    return match[1] if match else None


def test_each_build_has_its_own_cache_scope():
    scopes = []
    for name, inputs in _build_steps().items():
        assert inputs.get("cache-from", "").startswith("type=gha"), name
        assert inputs.get("cache-to", "").startswith("type=gha"), name
        scope = _scope(inputs["cache-from"])
        assert scope, f"{name}: without a scope the builds overwrite each other's cache"
        assert _scope(inputs["cache-to"]) == scope, f"{name}: writes a cache it never reads"
        scopes.append(scope)
    assert len(set(scopes)) == len(scopes), f"builds share a cache scope: {scopes}"


def test_the_monthly_rebuild_skips_the_cache():
    """Unpinned dependencies (`>=` in requirements.txt) refresh at least once a month."""
    for name, inputs in _build_steps().items():
        assert inputs.get("no-cache") == "${{ github.event_name == 'schedule' }}", name
    assert re.search(r"^  schedule:\n    - cron: ", WORKFLOW.read_text(encoding="utf-8"), re.M)


def test_the_public_backend_image_never_carries_the_real_mentor_seed():
    """A local copy of the seed (personal data) must not reach Docker Hub (#274)."""
    contexts = {inputs.get("context") for inputs in _build_steps().values()}
    assert "./backend" in contexts
    ignore = (ROOT / "backend" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "database/seeds/mentors*.json" in ignore
    assert "!database/seeds/mentors.dev.json" in ignore


def _requirement_lines(path: Path) -> list[str]:
    """Lines without comments: pip reads a # at the start or after whitespace as one."""
    lines = (re.sub(r"(^|\s)#.*", "", raw).strip() for raw in path.read_text("utf-8").splitlines())
    return [line for line in lines if line]


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_test_tooling(name: str) -> bool:
    """Any pytest plugin counts, not only the ones listed today (pytesseract does not)."""
    return name in TEST_TOOLING or name.startswith("pytest-")


def _package_names(path: Path) -> set[str]:
    """Canonical names of the packages a requirements file lists, options such as -r left out."""
    names = set()
    for line in _requirement_lines(path):
        if line.startswith("-"):
            continue
        match = re.match(r"[A-Za-z0-9._-]+", line)
        assert match, f"{path.name}: cannot read a package name from {line!r}"
        names.add(_canonical(match[0]))
    return names


def _shell(args: str) -> str:
    """A RUN's command as one shell line, an exec-form ["pip", "install", ...] included."""
    return shlex.join(json.loads(args)) if args.startswith("[") else args


def _included_files(command: str) -> list[str]:
    """Files named by -r, -rFILE, --requirement or --requirement=, with ./x read as x."""
    words = shlex.split(command)
    files = []
    for i, word in enumerate(words):
        if word in {"-r", "--requirement"} and i + 1 < len(words):
            files.append(words[i + 1])
        elif word.startswith("--requirement="):
            files.append(word.partition("=")[2])
        elif word.startswith("-r") and len(word) > 2:
            files.append(word[2:])
    return [str(PurePosixPath(f)) for f in files]


def _tooling_named(command: str) -> list[str]:
    """Test tooling each `pip install` in a shell command names as a package of its own."""
    names = set()
    for part in re.split(r"&&|\|\||;|\|", command):
        match = PIP_INSTALL.search(part)
        if not match:
            continue
        words = iter(shlex.split(part[match.end() :]))
        for word in words:
            if word in PIP_OPTIONS_WITH_VALUE:
                next(words, None)
            elif not word.startswith("-") and (name := re.match(r"[A-Za-z0-9._-]+", word)):
                names.add(_canonical(name[0]))
    return sorted(name for name in names if _is_test_tooling(name))


@pytest.mark.parametrize(
    "command, expected",
    [
        ("pip install --no-cache-dir -r requirements.txt", ["requirements.txt"]),
        ("pip install --requirement ./requirements.txt", ["requirements.txt"]),
        ("pip install --requirement=requirements.txt -rdev.txt", ["requirements.txt", "dev.txt"]),
        ('["pip", "install", "-r", "requirements.txt"]', ["requirements.txt"]),
        ("pip install flask", []),
    ],
)
def test_included_files_reads_every_spelling(command, expected):
    assert _included_files(_shell(command)) == expected


@pytest.mark.parametrize(
    "command, expected",
    [
        ("pip install --no-cache-dir -r requirements.txt", []),
        ("pip install -r requirements.txt pytest-flask", ["pytest-flask"]),
        ("pip3 install ruff==0.15.5", ["ruff"]),
        ("uv pip install pytest_mock>=3.12 && echo done", ["pytest-mock"]),
        ("pip install pytesseract -c constraints.txt pytest", ["pytest"]),
        ("pip uninstall -y pytest && python -c 'import ruff' || true", []),
    ],
)
def test_tooling_named_finds_a_package_installed_by_name(command, expected):
    assert _tooling_named(command) == expected


def test_the_runtime_requirements_carry_no_test_tooling():
    names = _package_names(REQUIREMENTS)
    assert {"flask", "gunicorn"} <= names, f"runtime packages not found: {sorted(names)}"
    tooling = sorted(name for name in names if _is_test_tooling(name))
    assert not tooling, (
        f"requirements.txt is what the image installs; move {tooling} to requirements-dev.txt"
    )


def test_the_dev_requirements_add_the_tooling_on_top():
    """CI, the Sentinel stack and local venvs get the runtime packages plus the tooling."""
    lines = _requirement_lines(DEV_REQUIREMENTS)
    included = [f for line in lines if line.startswith("-") for f in _included_files(line)]
    assert "requirements.txt" in included, (
        "requirements-dev.txt must include the runtime packages with -r requirements.txt"
    )
    assert any(line.startswith("ruff==") for line in lines), (
        "ruff stays pinned to one exact version: its format style changes between releases"
    )
    assert {"pytest", "pytest-xdist", "pytest-flask"} <= _package_names(DEV_REQUIREMENTS)


def test_the_backend_image_installs_only_the_runtime_requirements():
    text = DOCKERFILES[0].read_text(encoding="utf-8")
    steps = _final_stage(text)
    runs = [_shell(args) for keyword, args in steps if keyword == "RUN"]
    installs = [command for command in runs if PIP_INSTALL.search(command)]
    assert len(installs) == 1, installs
    assert _included_files(installs[0]) == ["requirements.txt"], installs[0]
    every_stage = [_shell(args) for keyword, args in _instructions(text) if keyword == "RUN"]
    named = [name for command in every_stage for name in _tooling_named(command)]
    assert not named, f"a build stage installs test tooling by name: {named}"
    copies = [f"{k} {a}" for k, a in steps if k in {"COPY", "ADD"} and "requirements-dev" in a]
    assert not copies, copies
    ignore = (ROOT / "backend" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "requirements-dev.txt" in ignore, "COPY . . would put the dev file in the image"
