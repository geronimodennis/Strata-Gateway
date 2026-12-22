"""Validate release files locally; --published also checks the exact PyPI release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.request
import venv
import zipfile
from email.parser import Parser


def check_description(content_type, text, readme):
    if (content_type or "").split(";")[0] != "text/markdown":
        raise ValueError("Expected a Markdown package description")
    if not readme.strip() or text.strip().splitlines() != readme.strip().splitlines():
        raise ValueError("Package description differs from README.md")


def check_files(dist, version, readme):
    hashes = {}
    for path in dist.iterdir():
        if path.name.endswith(".whl"):
            with zipfile.ZipFile(path) as archive:
                raw = archive.read(f"strata_gateway-{version}.dist-info/METADATA")
        elif path.name.endswith(".tar.gz"):
            with tarfile.open(path) as archive:
                raw = archive.extractfile(f"strata_gateway-{version}/PKG-INFO").read()
        else:
            raise ValueError(f"Unexpected distribution file: {path}")
        metadata = Parser().parsestr(raw.decode("utf-8"))
        if metadata["Name"] != "strata-gateway" or metadata["Version"] != version:
            raise ValueError(f"Wrong project or version: {path}")
        check_description(metadata["Description-Content-Type"], metadata.get_payload(), readme)
        hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    if len(hashes) != 2 or {Path(name).suffix for name in hashes} != {".whl", ".gz"}:
        raise ValueError("Expected exactly one wheel and one source distribution")
    return hashes


def check_index(version, readme, hashes):
    url = f"https://pypi.org/pypi/strata-gateway/{version}/json"
    # PyPI's project metadata and package index can become visible at different times.
    for attempt in range(12):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                data = json.load(response)
            info = data["info"]
            check_description(info["description_content_type"], info["description"], readme)
            files = {f["filename"]: f["digests"]["sha256"] for f in data["urls"] if not f["yanked"]}
            if info["version"] != version or files != hashes:
                raise ValueError("PyPI version or distribution hashes do not match")
            return
        except (OSError, ValueError) as exc:
            if attempt == 11:
                raise
            print(f"Retrying PyPI verification: {exc}", flush=True)
            time.sleep(10)


def check_install(version):
    with tempfile.TemporaryDirectory() as folder:
        venv.create(folder, with_pip=True)
        scripts = Path(folder) / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        cli = scripts / ("strata-gateway.exe" if os.name == "nt" else "strata-gateway")
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)

        def run(*args):
            subprocess.run(args, check=True, cwd=folder, env=env, timeout=120)

        for attempt in range(6):
            try:
                run(python, "-m", "pip", "--isolated", "install", "--no-cache-dir",
                    "--index-url", "https://pypi.org/simple", f"strata-gateway=={version}")
                break
            except subprocess.CalledProcessError:
                if attempt == 5:
                    raise
                time.sleep(10)
        run(python, "-m", "pip", "check")
        run(cli, "--help")
        run(python, "-m", "gateway", "--help")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--published", action="store_true")
    args = parser.parse_args()
    version = tomllib.loads(Path("pyproject.toml").read_text("utf-8"))["project"]["version"]
    readme = Path("README.md").read_text("utf-8")
    hashes = check_files(args.dist, version, readme)
    print(f"Verified wheel and source metadata for {version}")
    if args.published:
        check_index(version, readme, hashes)
        check_install(version)
        message = (f"Verified [strata-gateway {version}](https://pypi.org/project/strata-gateway/"
                   f"{version}/): README, both SHA-256 hashes, clean install and both CLI entry points.")
        print(message)
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as stream:
                print(message, file=stream)


if __name__ == "__main__":
    main()
