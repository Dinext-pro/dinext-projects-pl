"""Prepare the pinned liquidity dependencies and restore them for independent checks."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


APP = "dinext_projects_pl"
HOME = Path("/home/frappe")
RUNTIME = HOME / "liquidity-ci"
IMAGE_REPOSITORY = "ghcr.io/dinext-pro/dinext-projects-pl-ci-bench"
SHARED_REVISION = "6bfac99263af1a2c8ebcd4c37f179bd49ea58fdc"
LEGACY_REVISION = "ebf810420404d802ecd1d11bf5f331dd70ebe492"
RECIPE_FILES = (".github/ci/liquidity_bench.py", ".github/dinext-ci.json", ".github/workflows/dinext-acceptance.yml",
                ".github/workflows/dinext-validation.yml", "pyproject.toml", "setup.py", "setup.cfg",
                "requirements.txt", "package.json", "yarn.lock")


def key(source):
    inputs = {name: hashlib.sha256((source / name).read_bytes()).hexdigest()
              for name in RECIPE_FILES if (source / name).is_file()}
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def resolve(source):
    try:
        image = json.loads(os.getenv("DINEXT_LIQUIDITY_CI_IMAGE", ""))
        reference = image["image"]
        if (image["key"] == key(source)
                and re.fullmatch(re.escape(IMAGE_REPOSITORY) + r"@sha256:[0-9a-f]{64}", reference)
                and subprocess.run(["docker", "manifest", "inspect", reference], capture_output=True, timeout=20).returncode == 0):
            return reference
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
        pass
    return ""


def prepare(source):
    RUNTIME.mkdir()
    shutil.copytree("/inputs/shared", RUNTIME / "shared")
    shutil.copyfile("/inputs/legacy/site_seed.py", RUNTIME / "site_seed.py")
    sys.path.insert(0, str(RUNTIME / "shared"))
    from bench_tests import Bench, dependency_order
    from common_bench import BENCH, INPUTS, SITE, SNAPSHOT

    config = json.loads((source / ".github/dinext-ci.json").read_text())
    catalog = json.loads(Path("/inputs/legacy/public-apps.json").read_text())
    if config["app"] != APP or config["mode"] != "frappe-app":
        raise ValueError("Unexpected Liquidity CI profile")
    order = dependency_order(catalog, config)
    if any(not catalog[name].get("ci_sha") for name in set(order) | {"frappe"} if name != APP):
        raise ValueError("Liquidity dependencies must use pinned revisions")
    bench = Bench(BENCH, INPUTS)
    bench.prepare_sources(source, APP, catalog, order)
    bench.new_site()
    bench.install(order[:order.index(APP)])
    bench.run("bench", "build", "--apps", ",".join(name for name in ("frappe", *order) if name != APP))
    frappe = BENCH / "apps/frappe"
    bench.run("yarn", "add", "cypress@13.17.0", "@4tw/cypress-drag-drop@^2", "cypress-real-events",
              "@testing-library/cypress@^10", "@testing-library/dom@8.17.1", "@cypress/code-coverage@^3",
              "--no-lockfile", cwd=frappe)
    bench.run(frappe / "node_modules/.bin/cypress", "verify")
    bench.site("backup")
    snapshots = list((BENCH / "sites" / SITE / "private/backups").glob("*-database.sql.gz"))
    if len(snapshots) != 1:
        raise RuntimeError("Expected one liquidity dependency backup")
    snapshots[0].replace(SNAPSHOT)
    (RUNTIME / "recipe.json").write_text(json.dumps({"key": key(source), "order": order}))
    shutil.rmtree(INPUTS)
    shutil.rmtree("/tmp/ci-package-downloads", ignore_errors=True)


def restore(source):
    sys.path.insert(0, str(RUNTIME / "shared"))
    from bench_tests import Bench
    from common_bench import BENCH, INPUTS, SITE, SNAPSHOT, candidate_sha

    recipe = json.loads((RUNTIME / "recipe.json").read_text())
    if recipe["key"] != key(source):
        raise RuntimeError("The prepared liquidity Bench does not match the current inputs")
    bench = Bench(BENCH, INPUTS)
    checkout = BENCH / "apps" / APP
    revision = candidate_sha(source)
    bench.run("git", "-c", f"safe.directory={source}", "fetch", "--no-tags", "--depth=1", source, "HEAD", cwd=checkout)
    bench.run("git", "checkout", "--detach", revision, cwd=checkout)
    bench.site("restore", SNAPSHOT, "--db-root-password", "ci", "--force")
    bench.install(recipe["order"][recipe["order"].index(APP):])
    bench.finish_setup(app=APP)
    bench.run(BENCH / "env/bin/python", RUNTIME / "site_seed.py", SITE, cwd=BENCH / "sites")
    return bench


def run_unit(source, bench, reports):
    from parallel_ci import junit_cases

    report = reports / f"{APP}-unit.xml"
    arguments = ["run-tests", "--app", APP, f"--junit-xml-output={report}"]
    if json.loads((source / ".github/dinext-ci.json").read_text()).get("skip_test_records"):
        arguments.append("--skip-test-records")
    bench.site(*arguments)
    junit_cases(report, reject_skipped=False)


def main():
    operation, source, *args = sys.argv[1:]
    source = Path(source).resolve()
    if operation == "key":
        print(key(source))
        return
    if operation == "resolve":
        print(f"image={resolve(source)}")
        return
    if operation == "pins":
        print(f"shared={SHARED_REVISION}\nlegacy={LEGACY_REVISION}")
        return
    if os.environ.get("CI") != "true" or os.environ.get("DINEXT_DEPLOY_ENABLED") != "false":
        raise RuntimeError("Prepared liquidity Bench operations are restricted to disposable CI")
    if operation == "prepare":
        prepare(source)
        return
    if operation not in {"restore", "run", "unit"}:
        raise SystemExit("Unexpected liquidity CI operation")
    bench = restore(source)
    if operation == "unit":
        run_unit(source, bench, Path(args[0]))
    if operation == "run":
        bench.site("execute", "erpnext.setup.utils.before_tests")
        os.environ["LIQUIDITY_BENCH_DIR"] = str(bench.path)
        artifact = Path(os.environ["RUNNER_TEMP"])
        app = bench.path / "apps" / APP
        try:
            bench.run(sys.executable, source / ".github/ci/liquidity_ui.py", *args)
        finally:
            for directory in ("results", "screenshots"):
                output = app / "cypress" / directory
                if output.is_dir():
                    shutil.copytree(output, artifact / directory, dirs_exist_ok=True)


if __name__ == "__main__":
    main()
