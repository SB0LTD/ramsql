"""Install the pinned Java, Node, Go and .NET drivers the client tests use.

  python tools/install_client_drivers.py --output DIR [--github-env FILE]

Reads tools/clients: jars by SHA-256, npm packages by the lock file's
integrity hashes, Go modules by go.sum, NuGet packages by SHA-512. Python
drivers come from tools/requirements-test.txt and tools/clients/requirements.txt.
Needs npm, go and dotnet on PATH. DIR must not exist. Prints, and with
--github-env exports, where a test finds them:

  RAMSQL_CLIENTS_JAVA    class path of both JDBC drivers (java -cp ... Test.java)
  RAMSQL_CLIENTS_NODE    node_modules directory (set NODE_PATH to it)
  RAMSQL_CLIENTS_GO      Go module that requires both drivers
  RAMSQL_CLIENTS_DOTNET  project that references both providers
A Go or .NET test copies that directory, adds its program and builds it there.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import urllib.request

CLIENTS = Path(__file__).resolve().parent / "clients"


def run(*command, cwd):
    executable = shutil.which(command[0])
    if executable is None:
        raise SystemExit(f"{command[0]} is not installed")
    subprocess.run([executable, *command[1:]], cwd=cwd, check=True)


def jars(pins, directory):
    directory.mkdir()
    for pin in pins:
        with urllib.request.urlopen(pin["url"], timeout=120) as response:
            data = response.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != pin["sha256"]:
            raise SystemExit(f"{pin['file']}: SHA-256 is {digest}, not the pinned {pin['sha256']}")
        (directory / pin["file"]).write_bytes(data)
    return os.pathsep.join(str(directory / pin["file"]) for pin in pins)


def check_nuget(pins, packages):
    for pin in pins:
        name, version = pin["id"], pin["version"]
        package = packages / name / version / f"{name}.{version}.nupkg"
        digest = base64.b64encode(hashlib.sha512(package.read_bytes()).digest()).decode("ascii")
        if digest != pin["sha512"]:
            raise SystemExit(f"{name} {version}: SHA-512 is {digest}, not the pinned {pin['sha512']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-env", type=Path)
    args = parser.parse_args()
    pins = json.loads((CLIENTS / "pins.json").read_text(encoding="utf-8"))
    output = args.output.resolve()
    output.mkdir(parents=True)
    found = {"RAMSQL_CLIENTS_JAVA": jars(pins["java"], output / "java")}
    for name in ("node", "go", "dotnet"):
        shutil.copytree(CLIENTS / name, output / name)
    run("npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=output / "node")
    run("go", "mod", "download", cwd=output / "go")
    run("go", "mod", "verify", cwd=output / "go")
    # A package directory of our own: the check below then reads exactly the
    # files this restore downloaded.
    packages = output / "nuget"
    run("dotnet", "restore", "--packages", str(packages), cwd=output / "dotnet")
    check_nuget(pins["nuget"], packages)
    found["RAMSQL_CLIENTS_NODE"] = str(output / "node" / "node_modules")
    found["RAMSQL_CLIENTS_GO"] = str(output / "go")
    found["RAMSQL_CLIENTS_DOTNET"] = str(output / "dotnet")
    found["NUGET_PACKAGES"] = str(packages)
    lines = "".join(f"{name}={value}\n" for name, value in found.items())
    print(lines, end="")
    if args.github_env:
        with args.github_env.open("a", encoding="utf-8", newline="\n") as file:
            file.write(lines)


if __name__ == "__main__":
    main()
