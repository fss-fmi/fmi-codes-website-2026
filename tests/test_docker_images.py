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
    lines = (raw.strip() for raw in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def _package_names(path: Path) -> set[str]:
    """Canonical names of the packages a requirements file lists, options such as -r left out."""
    names = set()
    for line in _requirement_lines(path):
        if line.startswith("-"):
            continue
        match = re.match(r"[A-Za-z0-9._-]+", line)
        assert match, f"{path.name}: cannot read a package name from {line!r}"
        names.add(re.sub(r"[-_.]+", "-", match[0]).lower())
    return names


def test_the_runtime_requirements_carry_no_test_tooling():
    names = _package_names(REQUIREMENTS)
    assert {"flask", "gunicorn"} <= names, f"runtime packages not found: {sorted(names)}"
    assert not names & TEST_TOOLING, (
        f"requirements.txt is what the image installs; move {sorted(names & TEST_TOOLING)} "
        "to requirements-dev.txt"
    )


def test_the_dev_requirements_add_the_tooling_on_top():
    """CI, the Sentinel stack and local venvs get the runtime packages plus the tooling."""
    lines = _requirement_lines(DEV_REQUIREMENTS)
    assert lines[0] == "-r requirements.txt"
    assert any(line.startswith("ruff==") for line in lines), (
        "ruff stays pinned to one exact version: its format style changes between releases"
    )
    assert {"pytest", "pytest-xdist", "pytest-flask"} <= _package_names(DEV_REQUIREMENTS)


def test_the_backend_image_installs_only_the_runtime_requirements():
    steps = _final_stage(DOCKERFILES[0].read_text(encoding="utf-8"))
    installs = [args for keyword, args in steps if keyword == "RUN" and "pip install" in args]
    assert len(installs) == 1, installs
    words = shlex.split(installs[0])
    files = [words[i + 1] for i, word in enumerate(words[:-1]) if word in {"-r", "--requirement"}]
    assert files == ["requirements.txt"], files
    copies = [f"{k} {a}" for k, a in steps if k in {"COPY", "ADD"} and "requirements-dev" in a]
    assert not copies, copies
    ignore = (ROOT / "backend" / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "requirements-dev.txt" in ignore, "COPY . . would put the dev file in the image"
