"""Install Reki in an isolated environment, optionally index a music folder."""
import argparse
import hashlib
import os
import shutil
from pathlib import Path
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("edition", choices=["full", "lite"])
    parser.add_argument("--music", type=Path, help="Replace the local catalog with this folder")
    parser.add_argument("--vectors", choices=["cpu", "cuda"],
                        help="Build CLAP recommendations (full only, downloads model weights)")
    parser.add_argument("--start", action="store_true")
    args = parser.parse_args()
    music = args.music.resolve() if args.music else None
    if music and not music.is_dir():
        parser.error("Music folder unavailable")
    if args.vectors and (args.edition != "full" or not music or not shutil.which("ffmpeg")):
        parser.error("--vectors requires full, --music and ffmpeg on PATH")
    from app.config import settings
    data = settings.data_dir
    if music and settings.db_path.resolve() != (data / "tracks.db").resolve():
        parser.error("--music requires tracks.db in the configured data directory")
    if music and not args.vectors and (settings.ids_path.exists() or settings.embeddings_path.exists()):
        parser.error("Existing ML index. Omit --music to reuse it or rebuild with full --vectors cpu.")
    if args.vectors and (settings.ids_path.resolve() != (data / "ids.npy").resolve()
                         or settings.embeddings_path.resolve() != (data / "embeddings.npy").resolve()):
        parser.error("--vectors requires the default index paths inside the data directory")
    if args.start and not music and not settings.db_path.is_file():
        parser.error("First launch requires --music PATH")
    env = ROOT / ".venv" / args.edition
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.create(env, with_pip=True)

    def run(*cmd):
        subprocess.run([str(python), *cmd], cwd=ROOT, check=True)

    requirements = "requirements-lite.txt" if args.edition == "lite" else "requirements.txt"
    run("-m", "pip", "install", "-r", requirements)
    if music:
        manifest = data / "manifest.csv"
        run("scan_library.py", "--root", str(music), "--out", str(manifest))
        mode = ["--lite"]
        if args.vectors:
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()[:16]
            chunk = data / f"clap-{digest}.npz"
            run("extract.py", "--manifest", str(manifest), "--out", str(chunk),
                "--device", args.vectors, "--online")
            mode = ["--chunks", str(chunk)]
        run("merge.py", "--manifest", str(manifest), "--out-dir", str(data), *mode)
    server = ["-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", "8000"]
    if args.start:
        run(*server)
    else:
        print(python.relative_to(ROOT), *server)


if __name__ == "__main__":
    main()
