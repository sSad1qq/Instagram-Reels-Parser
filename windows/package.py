"""Сборка публичного ZIP и проверка соответствия EXE исходникам без запуска."""

import argparse
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
ARCHIVE = HERE.parent / "Install-Reels-Windows.zip"
EXE = "Install Reels.exe"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="только проверить готовый ZIP")
    args = parser.parse_args()
    subprocess.run(["dotnet", "build", "Installer.csproj", "-c", "Release"], cwd=HERE, check=True)
    data = (HERE / "bin" / "Release" / "net48" / EXE).read_bytes()
    if not args.check:
        with ZipFile(ARCHIVE, "w") as archive:
            archive.writestr(ZipInfo(EXE), data, compress_type=ZIP_DEFLATED)
    with ZipFile(ARCHIVE) as archive:
        if archive.namelist() != [EXE] or archive.read(EXE) != data:
            raise SystemExit("Пересоберите установщик с помощью python windows/package.py")


if __name__ == "__main__":
    main()
