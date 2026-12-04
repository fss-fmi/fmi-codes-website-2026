"""The k8s scripts: apply-config.sh against a cluster where Flux owns the app (#187), with
kubectl and flux stubbed, and the migrate Job's render and clear on a copy of the overlays (#338)."""

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
K8S = ROOT / "infra" / "k8s"
SCRIPTS = K8S / "scripts"
APPLY_CONFIG = SCRIPTS / "apply-config.sh"
RENDER_JOB = SCRIPTS / "render-migrate-job.sh"
CLEAR_JOB = SCRIPTS / "clear-migrate-job.sh"
JOB_LINE = re.compile(r"^\s*- db-migrate-job\.yaml\s*(#.*)?$")

# The managers kustomize-controller strips on every apply, matched as name prefixes.
FLUX_STRIPPED_PREFIXES = ("kubectl", "before-first-apply", "kustomize-controller")

RESTART = "kubectl -n fmi-codes-staging rollout restart deployment/backend --field-manager=fmi-codes-scripts"
RECONCILE = "flux reconcile kustomization fmi-codes-staging -n flux-system --with-source"

STAGING_PATCH = "infra/k8s/overlays/staging/backend-config-patch.yaml"
BASE = "infra/k8s/base/app/backend.yaml"
INHERITS = "Staging inherits the base value"

# The scripts read these from the environment; a caller's shell must not leak them in.
SCRIPT_ENV = ("ENV", "NAMESPACE", "CONFIGMAP", "RESTART", "APP_OVERLAY", "FLUX_KUSTOMIZATION")

# A reconcile with FAKE_BUMP=1 changes the backend's pod template, as an image bump on main would.
KUBECTL_STUB = """#!/usr/bin/env bash
printf 'kubectl %s\\n' "$*" >> "$FAKE_LOG"
case " $* " in
  *" get kustomizations.kustomize.toolkit.fluxcd.io "*)
    [ "$FAKE_FLUX" != none ] || exit 1
    case " $* " in *" -o "*) [ "$FAKE_FLUX" != suspended ] || printf true ;; esac ;;
  *" get deployment/backend "*)
    if [ -e "$FAKE_LOG.bumped" ]; then printf '{"image":"new"}'; else printf '{"image":"old"}'; fi ;;
esac
exit 0
"""

FLUX_STUB = """#!/usr/bin/env bash
printf 'flux %s\\n' "$*" >> "$FAKE_LOG"
[ "$FAKE_BUMP" != 1 ] || touch "$FAKE_LOG.bumped"
"""

needs_bash = pytest.mark.skipif(
    sys.platform == "win32", reason="runs the scripts under a POSIX bash"
)


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("kubectl", KUBECTL_STUB), ("flux", FLUX_STUB)):
        stub = bin_dir / name
        stub.write_text(body, newline="\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"

    def _run(*args, flux="none", bump=False, **env):
        log.write_text("")
        Path(f"{log}.bumped").unlink(missing_ok=True)
        base_env = {k: v for k, v in os.environ.items() if k not in SCRIPT_ENV}
        result = subprocess.run(
            ["bash", str(APPLY_CONFIG), *args],
            capture_output=True,
            text=True,
            env={
                **base_env,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_LOG": str(log),
                "FAKE_FLUX": flux,
                "FAKE_BUMP": "1" if bump else "0",
                "ENV": "staging",
                **env,
            },
        )
        result.calls = log.read_text().splitlines()
        return result

    return _run


def mutating(calls):
    return [c for c in calls if re.search(r" (patch|apply|rollout restart|reconcile) ", c)]


@needs_bash
class TestApplyConfigWithFlux:
    def test_a_patch_is_refused_and_names_the_file_to_edit(self, run):
        result = run("RATELIMIT_MULTIPLIER", "1", flux="active")
        assert result.returncode == 1
        assert f"Set RATELIMIT_MULTIPLIER in {STAGING_PATCH}." in result.stderr
        assert "flux suspend kustomization fmi-codes-staging -n flux-system" in result.stderr
        assert mutating(result.calls) == []

    def test_a_staging_change_never_points_at_the_base(self, run):
        # Staging's patch doesn't set it yet; the base value is prod's too.
        result = run("REQUIRE_EMAIL_VERIFICATION", "true", flux="active")
        assert result.returncode == 1
        assert f"Set REQUIRE_EMAIL_VERIFICATION in {STAGING_PATCH}." in result.stderr
        assert BASE not in result.stderr

    def test_a_prod_change_warns_when_staging_inherits_it(self, run):
        result = run("REQUIRE_EMAIL_VERIFICATION", "true", flux="active", ENV="prod")
        assert result.returncode == 1
        assert f"Set REQUIRE_EMAIL_VERIFICATION in {BASE}." in result.stderr
        assert INHERITS in result.stderr

    def test_a_prod_change_staging_overrides_has_no_warning(self, run):
        result = run("RATELIMIT_MULTIPLIER", "2", flux="active", ENV="prod")
        assert result.returncode == 1
        assert f"Set RATELIMIT_MULTIPLIER in {BASE}." in result.stderr
        assert INHERITS not in result.stderr

    def test_secrets_are_still_refused_as_secrets(self, run):
        result = run("JWT_SECRET_KEY", "x", flux="active")
        assert result.returncode == 1
        assert "is a secret" in result.stderr

    def test_a_patch_holds_while_suspended(self, run):
        result = run("REQUIRE_EMAIL_VERIFICATION", "true", flux="suspended")
        assert result.returncode == 0, result.stderr
        assert mutating(result.calls) == [
            "kubectl -n fmi-codes-staging patch configmap fmi-codes-backend-config "
            '--type merge -p {"data":{"REQUIRE_EMAIL_VERIFICATION":"true"}}',
            RESTART,
        ]
        assert "flux resume kustomization fmi-codes-staging -n flux-system" in result.stdout

    def test_no_arguments_applies_git_main_not_the_disk(self, run):
        result = run(flux="active")
        assert result.returncode == 0, result.stderr
        assert mutating(result.calls) == [RECONCILE, RESTART]

    def test_no_second_rollout_when_main_changed_the_deployment(self, run):
        result = run(flux="active", bump=True)
        assert result.returncode == 0, result.stderr
        assert mutating(result.calls) == [RECONCILE]
        assert result.calls[-1].endswith("rollout status deployment/backend --timeout=300s")

    def test_no_arguments_refuses_while_suspended(self, run):
        result = run(flux="suspended")
        assert result.returncode == 1
        assert "flux resume kustomization fmi-codes-staging -n flux-system" in result.stderr
        assert mutating(result.calls) == []


@needs_bash
class TestApplyConfigWithoutFlux:
    def test_a_patch_is_applied_live(self, run):
        result = run("REQUIRE_EMAIL_VERIFICATION", "true")
        assert result.returncode == 0, result.stderr
        assert [c for c in mutating(result.calls) if "patch configmap" in c]
        assert mutating(result.calls)[-1] == RESTART
        assert STAGING_PATCH in result.stdout

    def test_no_arguments_applies_the_overlay_from_disk(self, run):
        result = run()
        assert result.returncode == 0, result.stderr
        calls = mutating(result.calls)
        assert calls[0].startswith("kubectl apply -k ")
        assert calls[0].endswith("overlays/staging")
        assert calls[1:] == [RESTART]

    def test_restart_false_prints_a_restart_that_survives_flux(self, run):
        result = run("REQUIRE_EMAIL_VERIFICATION", "true", RESTART="false")
        assert result.returncode == 0, result.stderr
        assert not [c for c in result.calls if "rollout restart" in c]
        assert "--field-manager=fmi-codes-scripts" in result.stdout


def test_the_restart_field_manager_is_not_one_flux_strips():
    lib = (SCRIPTS / "lib" / "rollout.sh").read_text()
    manager = re.search(r'^ROLLOUT_FIELD_MANAGER="([^"]+)"', lib, re.M).group(1)
    assert not manager.startswith(FLUX_STRIPPED_PREFIXES)


def test_every_scripted_restart_sets_the_field_manager():
    command = re.compile(r"\bkubectl\b.*\brollout\s+restart\b")
    offenders = []
    for script in sorted(SCRIPTS.rglob("*.sh")):
        for n, line in enumerate(script.read_text().splitlines(), 1):
            if (
                command.search(line)
                and not line.lstrip().startswith("#")
                and "--field-manager" not in line
            ):
                offenders.append(f"{script.relative_to(ROOT)}:{n}")
    assert offenders == []


@pytest.fixture
def k8s(tmp_path):
    dest = tmp_path / "k8s"
    for part in ("overlays", "templates"):
        shutil.copytree(K8S / part, dest / part)
    return dest


def migrate_job(k8s, action, *args):
    script = RENDER_JOB if action == "render" else CLEAR_JOB
    return subprocess.run(["bash", str(script), *args, str(k8s)], capture_output=True, text=True)


def tree(path):
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def kustomization(k8s, env):
    return (k8s / "overlays" / env / "kustomization.yaml").read_text()


@needs_bash
@pytest.mark.parametrize("env", ["staging", "prod"])
class TestClearMigrateJob:
    def render(self, k8s, env, run_id="7"):
        result = migrate_job(k8s, "render", env, run_id, "1700000000-abc1234")
        assert result.returncode == 0, result.stderr

    def clear(self, k8s, env):
        result = migrate_job(k8s, "clear", env)
        assert result.returncode == 0, result.stderr
        return result

    def test_clearing_removes_the_job_and_only_its_line(self, k8s, env):
        # Staging already lists the Job on main; rendering keeps that line as it is.
        self.render(k8s, env)
        before_tree, before = tree(k8s), kustomization(k8s, env)

        result = self.clear(k8s, env)

        assert "Cleared db-migrate-7 from" in result.stdout
        after = kustomization(k8s, env)
        lines = before.splitlines()
        assert [line for line in lines if JOB_LINE.match(line)] != []
        assert after.splitlines() == [line for line in lines if not JOB_LINE.match(line)]
        assert after.count("$imagepolicy") == before.count("$imagepolicy")
        changed = {f"overlays/{env}/db-migrate-job.yaml", f"overlays/{env}/kustomization.yaml"}
        after_tree = tree(k8s)
        assert set(before_tree) - set(after_tree) == {f"overlays/{env}/db-migrate-job.yaml"}
        assert {k: v for k, v in after_tree.items() if k not in changed} == {
            k: v for k, v in before_tree.items() if k not in changed
        }

    def test_staging_keeps_its_image_policy_markers(self, k8s, env):
        self.render(k8s, env)
        self.clear(k8s, env)
        expected = 2 if env == "staging" else 0
        assert kustomization(k8s, env).count("$imagepolicy") == expected

    def test_render_then_clear_round_trips(self, k8s, env):
        self.clear(k8s, env)
        baseline = tree(k8s)
        self.render(k8s, env, "42")
        assert tree(k8s) != baseline
        self.clear(k8s, env)
        assert tree(k8s) == baseline

    def test_clearing_twice_is_a_no_op(self, k8s, env):
        self.clear(k8s, env)
        baseline = tree(k8s)
        result = self.clear(k8s, env)
        assert "nothing to clear" in result.stdout
        assert tree(k8s) == baseline

    def test_a_file_without_its_line_is_cleared(self, k8s, env):
        self.render(k8s, env)
        path = k8s / "overlays" / env / "kustomization.yaml"
        kept = [line for line in path.read_text().splitlines() if not JOB_LINE.match(line)]
        path.write_text("\n".join(kept) + "\n", newline="\n")
        self.clear(k8s, env)
        assert not (k8s / "overlays" / env / "db-migrate-job.yaml").exists()
        assert "db-migrate-job.yaml" not in kustomization(k8s, env)

    def test_a_line_without_its_file_is_cleared(self, k8s, env):
        self.render(k8s, env)
        (k8s / "overlays" / env / "db-migrate-job.yaml").unlink()
        result = self.clear(k8s, env)
        assert "Cleared the migration Job from" in result.stdout
        assert "db-migrate-job.yaml" not in kustomization(k8s, env)

    def test_a_comment_naming_the_file_is_not_its_line(self, k8s, env):
        self.clear(k8s, env)
        path = k8s / "overlays" / env / "kustomization.yaml"
        comment = "# db-migrate-job.yaml is added by render-migrate-job.sh"
        path.write_text(f"{comment}\n{path.read_text()}", newline="\n")

        self.render(k8s, env)
        assert any(JOB_LINE.match(line) for line in kustomization(k8s, env).splitlines())

        self.clear(k8s, env)
        lines = kustomization(k8s, env).splitlines()
        assert lines[0] == comment
        assert not any(JOB_LINE.match(line) for line in lines)
        assert not (k8s / "overlays" / env / "db-migrate-job.yaml").exists()

    def test_a_resource_line_with_a_comment_counts_as_listed(self, k8s, env):
        self.render(k8s, env)
        path = k8s / "overlays" / env / "kustomization.yaml"
        text = re.sub(r"(- db-migrate-job\.yaml)$", r"\1  # rendered", path.read_text(), flags=re.M)
        path.write_text(text, newline="\n")

        self.render(k8s, env, "8")
        assert kustomization(k8s, env).count("db-migrate-job.yaml") == 1

        self.clear(k8s, env)
        assert "db-migrate-job.yaml" not in kustomization(k8s, env)
        assert not (k8s / "overlays" / env / "db-migrate-job.yaml").exists()

    def test_an_unknown_environment_changes_nothing(self, k8s, env):
        self.render(k8s, env)
        baseline = tree(k8s)
        for bad in ("dev", "", "../prod"):
            result = migrate_job(k8s, "clear", bad)
            assert result.returncode != 0
            assert "environment must be 'staging' or 'prod'" in result.stderr
        assert tree(k8s) == baseline
