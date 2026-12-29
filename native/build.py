"""Rebuild the bundled Linux x86-64 pipe worker using Go 1.26.8 and Magpie's go.sum."""

from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile


HERE = Path(__file__).resolve().parent
DEST = HERE.parent / "src/agymr/vendor"
TAG = "0.1.6009"
URL = f"https://codeload.github.com/yetone/magpie/zip/refs/tags/v{TAG}"
SHA256 = "aa8799c2af09cb1b30d990783b98f3b1512a6124430c369401aecf50ccfd81df"


def build(work):
    archive = work / "magpie.zip"
    if len(sys.argv) == 2:
        archive = Path(sys.argv[1])
    else:
        urllib.request.urlretrieve(URL, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise RuntimeError("Unexpected Magpie source archive")
    with zipfile.ZipFile(archive) as source:
        source.extractall(work)
    root = work / f"magpie-{TAG}"
    cmd = root / "cmd/agymr-filter"
    cmd.mkdir(parents=True)
    sys.path.insert(0, str(HERE.parent / "src"))
    from agymr.rules import magpie_settings

    shutil.copyfile(HERE / "main.go", cmd / "main.go")
    (cmd / "settings.json").write_text(json.dumps(magpie_settings()), encoding="utf-8")
    env = dict(os.environ, GOOS="linux", GOARCH="amd64", CGO_ENABLED="0", GOWORK="off")

    def go(*args):
        return subprocess.check_output(["go", *args], cwd=root, env=env, text=True)

    options = ["-mod=readonly", "-buildvcs=false"]
    DEST.mkdir(exist_ok=True)
    go("build", *options, "-trimpath", "-ldflags=-s -w -buildid=",
       "-o", str(DEST / "filter-linux-amd64"), "./cmd/agymr-filter")

    licenses = defaultdict(list)
    goroot = Path(go("env", "GOROOT").strip())
    licenses[(goroot / "LICENSE").read_text()].append("Go " + go("env", "GOVERSION").strip())
    modules = go("list", *options, "-deps", "-f", "{{with .Module}}{{.Path}} {{.Dir}}{{end}}",
                 "./cmd/agymr-filter")
    for line in sorted(set(modules.splitlines())):
        if not line:
            continue
        name, directory = line.split(" ", 1)
        for file in ("LICENSE", "NOTICE", "NOTICE.txt", "THIRD_PARTY_NOTICES"):
            path = Path(directory) / file
            if file == "LICENSE" or path.is_file():
                licenses[path.read_text()].append(name)
    with (DEST / "NOTICES.txt").open("w", encoding="utf-8") as out:
        print(f"Magpie v{TAG}  {URL}\n", file=out)
        for license_text, projects in licenses.items():
            print("\n".join(projects), license_text.strip(), "", sep="\n\n", file=out)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        build(Path(temp))
