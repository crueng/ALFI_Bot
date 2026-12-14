"""Startet das Ticketsystem in einer lokalen virtuellen Python-Umgebung."""

import subprocess
import sys
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
ENV = FOLDER / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

# Diese Werte werden dem Bot als Kommandozeilenargumente übergeben.
PARAMETERS = [
    "--ticket-channel-id",
    "1582125368075354335",
    "--ticket-category-id",
    "1582136862984642652",
    "--archive-channel-id",
    "1582137011249225759",
    "--admin-id",
    "1582095766673952970",
]


def main() -> int:
    if not PYTHON.is_file():
        print("Richte die lokale Python-Umgebung ein …", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
    subprocess.run(
        [
            str(PYTHON),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-q",
            "-r",
            str(FOLDER / "requirements.txt"),
        ],
        check=True,
    )
    if sys.argv[1:] == ["--test"]:
        args = ["-m", "unittest", "-v"]
    else:
        args = ["ALFI.py", *PARAMETERS, *sys.argv[1:]]
    return subprocess.call([str(PYTHON), *args], cwd=FOLDER)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        print(
            "Installation fehlgeschlagen. Prüfe Python, venv und die Internetverbindung.", file=sys.stderr
        )
        raise SystemExit(error.returncode) from error
    except KeyboardInterrupt:
        raise SystemExit(130) from None
