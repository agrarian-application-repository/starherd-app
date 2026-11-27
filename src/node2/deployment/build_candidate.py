"""Prepare an allowlisted snapshot and build a local CDS candidate, without push.

The packaging probe checks Python/imports/model only. Database/network/recovery
acceptance of the exact image remains a separately selected validation step.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "src/node2/deployment"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
DEFAULT_MODEL = (Path.home() / ".cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2"
                 / "snapshots" / REVISION)
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def model_bundle(source, destination, lock):
    for name, expected in lock["files"].items():
        relative = Path(name)
        if relative.is_absolute() or relative.drive or ".." in relative.parts:
            raise ValueError("Unsafe model lock path")
        original = source / relative
        if not original.is_file() or sha256(original) != expected:
            raise ValueError("Model file differs from the pinned lock: " + name)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        if sha256(target) != expected:
            raise ValueError("Model changed during copying")
    write_json(destination / "model-manifest.json", lock)


def prepare(output, model):
    output = output.resolve()
    if not output.is_relative_to((ROOT / "generated").resolve()):
        raise ValueError("Candidate output must stay under this repository's ignored generated directory")
    output.mkdir(parents=True, exist_ok=False)
    context = output / "context"
    context.mkdir()
    files = {}

    def copy(source, destination):
        if source.is_symlink() or not source.is_file():
            raise ValueError("Build source must be a regular repository file")
        target = context / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        files[source.relative_to(ROOT).as_posix()] = sha256(target)

    # Reconstruct the validated internal Python package
    # from the Node 2-only public repository.

    for name in (
        "__init__.py", "main.py", "testbed.py",
        "cds_runtime.py",
    ):
        copy(
            ROOT / "src/node2" / name,
            Path("src/agrarian_app") / name
        )

    for name in (
        "answer_templates.py", "api_support.py",
        "version.py", "model3_question_rules.py",
        "time_range_filter.py", "model3_wire_bridge.py",
    ):
        copy(
            ROOT / "src/shared" / name,
            Path("src/agrarian_app") / name
        )

    for path in sorted(
        (ROOT / "src/node2/semantic_backend").glob("*.py")
    ):
        copy(
            path,
            Path("src/agrarian_app/semantic_backend") / path.name
        )

    copy(
        ROOT / "src/shared/data/question_palette.json",
        Path("src/agrarian_app/data/question_palette.json")
    )

    for path in sorted(
        (ROOT / "docs/schemas").glob("*.schema.json")
    ):
        copy(path, path.relative_to(ROOT))

    copy(ROOT / "src/app.py", Path("src/app.py"))
    copy(ROOT / "Dockerfile", Path("Dockerfile"))
    copy(ROOT / "requirements.txt", Path("requirements.txt"))
    copy(ROOT / "LICENSE", Path("licenses/LICENSE"))

    for name in ("MODEL-NOTICE.md", "APACHE-2.0.txt"):
        copy(
            ROOT / "docs/licenses" / name,
            Path("licenses") / name
        )

    lock = json.loads((PACKAGE / "model-lock.json").read_text(encoding="utf-8"))
    model_bundle(model.resolve(), context / "model", lock)
    for path in (PACKAGE / "model-lock.json", Path(__file__).resolve()):
        files[path.relative_to(ROOT).as_posix()] = sha256(path)
    snapshot = {"backend_file_sha256": files,
                "backend_source_sha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
                "model": lock}
    write_json(output / "source-snapshot.json", snapshot)
    return context, snapshot


def environment():
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("STAR_HERD_", "PG", "COMPOSE_"))}


def command(args, env, *, timeout=90):
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout,
                            creationflags=HIDDEN)
    if result.returncode:
        raise RuntimeError(f"Local {Path(args[0]).stem} operation failed (exit {result.returncode})")
    return result.stdout.strip()


def build(version, output, model, *, prepare_only=False):
    if not re.fullmatch(r"[0-9][A-Za-z0-9_.-]{0,63}", version):
        raise ValueError("Version must be a short Docker tag starting with a digit")
    context, snapshot = prepare(output, model)
    print("Allowlisted source/model snapshot prepared: " + str(output), flush=True)
    if prepare_only:
        return
    env = environment()
    if env.get("DOCKER_CONTEXT"):
        endpoint = command(["docker", "context", "inspect", env["DOCKER_CONTEXT"],
                            "--format", "{{.Endpoints.docker.Host}}"], env)
    elif env.get("DOCKER_HOST"):
        endpoint = env["DOCKER_HOST"]
    else:
        env["DOCKER_CONTEXT"] = command(["docker", "context", "show"], env)
        endpoint = command(["docker", "context", "inspect", env["DOCKER_CONTEXT"],
                            "--format", "{{.Endpoints.docker.Host}}"], env)
    if not endpoint.startswith(("npipe://", "unix://")):
        raise ValueError("Candidate builds require a local Docker engine")
    image = "star-herd-semantic-backend:" + version
    existing = subprocess.run(["docker", "image", "inspect", image], env=env,
                              capture_output=True, creationflags=HIDDEN, timeout=30)
    if existing.returncode == 0:
        raise ValueError("Image tag already exists; select a new version instead of overwriting it")
    commit = command(["git", "--no-optional-locks", "rev-parse", "HEAD"], env)
    dirty = bool(command(["git", "--no-optional-locks", "status", "--porcelain"], env))
    arguments = ["docker", "build", "--platform", "linux/amd64", "--progress", "plain",
                 "--tag", image, "--build-arg", "RELEASE_VERSION=" + version,
                 "--build-arg", "SOURCE_REVISION=" + commit,
                 "--build-arg", "SOURCE_TREE_SHA256=" + snapshot["backend_source_sha256"], str(context)]
    print("Building local image " + image + "; output goes to build.log", flush=True)
    with (output / "build.log").open("w", encoding="utf-8") as log:
        subprocess.run(arguments, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                       timeout=3600, check=True, creationflags=HIDDEN)
    inspection = json.loads(command(["docker", "image", "inspect", image], env))[0]
    command(["docker", "run", "--rm", "--pull", "never", "--network", "none",
             "--entrypoint", "pip", image, "check"], env)
    probe = (
        "import os,sys,json; from pathlib import Path; "
        "from agrarian_app.testbed import validate_model; "
        "from agrarian_app.cds_runtime import main; "
        "from agrarian_app.semantic_backend.cds import CdsStore; "
        "from agrarian_app.semantic_backend.embeddings import SentenceTransformerEmbeddingProvider as E; "
        "assert sys.version_info[:2]==(3,11); assert os.getuid()==10001; "
        "assert not Path('/app/src/agrarian_app/static').exists(); "
        "assert not Path('/app/src/agrarian_app/cds_gateway.py').exists(); "
        "assert not Path('/app/scripts').exists(); "
        "p=Path(os.environ['STAR_HERD_EMBEDDING_MODEL']); m=validate_model(p); "
        "v=E(str(p),local_files_only=True,model_identity=m['model_id']+'@'+m['revision']).embed(['packaging readiness']); "
        "assert len(v)==1 and len(v[0])==m['dimensions']; "
        "print(json.dumps({'python':sys.version.split()[0],'uid':os.getuid(),'dimensions':len(v[0]),'offline':True}))"
    )
    print("Checking packaged imports and pinned offline model (no database)...", flush=True)
    result = json.loads(command(["docker", "run", "--rm", "--pull", "never", "--network", "none",
        "--read-only", "--tmpfs", "/tmp:size=128m,mode=1777", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--entrypoint", "python", image, "-c", probe], env, timeout=180))
    manifest = {"release_version": version, "image": image, "image_id": inspection["Id"],
        "prepared_at": datetime.now(timezone.utc).isoformat(),
        "platform": inspection["Os"] + "/" + inspection["Architecture"], "image_size_bytes": inspection["Size"],
        "source_commit": commit, "working_tree_modified": dirty,
        "backend_source_sha256": snapshot["backend_source_sha256"], "model": snapshot["model"],
        "packaging_probe": result, "dependency_check": "PASS", "registry_publication": "not published",
        "exact_image_cds_acceptance": "pending separate validation step",
        "real_node_1_acceptance": "pending actual producer sample/handoff"}
    write_json(output / "candidate-manifest.json", manifest)
    (output / "runtime-requirements.txt").write_text(command(["docker", "run", "--rm", "--pull", "never",
        "--network", "none", "--entrypoint", "cat", image, "/opt/star-herd/runtime-requirements.txt"], env) + "\n", encoding="utf-8")
    checksums = {name: sha256(output / name) for name in
                 ("source-snapshot.json", "candidate-manifest.json", "runtime-requirements.txt")}
    write_json(output / "artifact-checksums.json", checksums)
    print("PASS local candidate prepared; exact-image CDS acceptance remains pending: " + image, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default="0.2.0-cds.1")
    parser.add_argument("--model-directory", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    output = (args.output or ROOT / "generated/cds-candidates" / args.version).resolve()
    try:
        build(args.version, output, args.model_directory, prepare_only=args.prepare_only)
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Candidate preparation failed: " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
