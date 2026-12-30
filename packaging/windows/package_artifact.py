"""Package the frozen onedir distribution and write a non-sensitive build receipt."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--linux-rehearsal", action="store_true", help="explicit non-Windows artifact for local packaging rehearsal")
    args = p.parse_args()
    bundle, output, manifest = (x.resolve() for x in (args.bundle, args.output, args.manifest))
    platform = "linux_rehearsal" if args.linux_rehearsal else "windows_x64"
    if (args.linux_rehearsal and sys.platform != "linux") or (not args.linux_rehearsal and sys.platform != "win32"):
        p.error("Windows artifact must be built on Windows; Linux rehearsal must be explicit")
    exe = bundle / ("КредитныйСкоринг" if args.linux_rehearsal else "КредитныйСкоринг.exe")
    if bundle.name != "CreditDSS" or not exe.is_file() or output.exists() or manifest.exists() or (bundle / "data").exists():
        p.error("fresh frozen CreditDSS directory and new destinations required")
    if any((bundle / name).exists() for name in ("README.txt", "LICENSE.txt")):
        p.error("stale package: reserved document files already exist")
    shutil.copyfile(ROOT / "packaging/windows/README.txt", bundle / "README.txt")
    shutil.copyfile(ROOT / "LICENSE", bundle / "LICENSE.txt")
    for f in bundle.rglob("*"):
        if f.is_symlink() and (not args.linux_rehearsal or not f.resolve().is_relative_to(bundle) or not f.resolve().is_file()):
            p.error("unexpected linked file in package")
        if f.name.casefold() in {".env", "secret.key", "creditdss.db"} or f.suffix.casefold() in {".db", ".sqlite", ".sqlite3", ".dump"}:
            p.error("unexpected sensitive or linked file in package")
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for f in sorted(bundle.rglob("*")):
            if f.is_file():
                archive.write(f, (Path(bundle.name) / f.relative_to(bundle)).as_posix())
    import PyInstaller
    from creditdss import __version__
    lock = ROOT / ("backend/requirements-runtime-linux.lock" if args.linux_rehearsal else "backend/requirements-windows-build.lock")
    receipt = {"platform": platform, "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
               "application_version": __version__, "python_version": sys.version.split()[0], "pyinstaller_version": PyInstaller.__version__,
               "node_version": subprocess.check_output(["node", "--version"], cwd=ROOT, text=True).strip(),
               "runtime_lock_sha256": sha256(lock), "frontend_lock_sha256": sha256(ROOT / "frontend/package-lock.json"),
               "archive_sha256": sha256(output), "archive_size_bytes": output.stat().st_size}
    with manifest.open("x", encoding="utf-8") as f:
        json.dump(receipt, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
