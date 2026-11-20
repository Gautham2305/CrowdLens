import shutil
import zipfile
from pathlib import Path

zip_path = Path(r"d:\CrowdLens\.local\downloads\pgsql16.zip")
ext_dir = Path(r"d:\CrowdLens\.local\pgsql_ext")
target_dir = Path(r"d:\CrowdLens\.local\pgsql")

if not (target_dir / "bin" / "postgres.exe").exists():
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(ext_dir)
    inner = ext_dir / "pgsql"
    src = inner if inner.exists() else ext_dir
    if target_dir.exists():
        shutil.rmtree(target_dir, ignore_errors=True)
    shutil.move(str(src), str(target_dir))
    if ext_dir.exists():
        shutil.rmtree(ext_dir, ignore_errors=True)
print("EXTRACTED:", (target_dir / "bin" / "postgres.exe").exists())
