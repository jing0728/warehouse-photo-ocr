"""Delete demo jobs, photos and accounts (stop the server first). Sample master data is regenerated on start."""
import shutil
from pathlib import Path
data = Path(__file__).resolve().parent / "data"
if data.exists():
    shutil.rmtree(data)
print("demo data reset")
