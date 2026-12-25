import pathlib, shutil, sqlite3, sys, datetime, re
PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
from models.db import Database
from models import schema as s

db_path = PROJECT_ROOT / "data" / "db" / "arthas.db"
resolved = db_path.resolve()

# 备份当前(已清理)状态
ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
bak = resolved.with_name(f"{resolved.name}.before_fix.{ts}.bak")
shutil.copy2(resolved, bak)
print("BACKUP", bak)

# 非破坏性补建：对所有 SCHEMA_STATEMENTS 执行 IF NOT EXISTS
Database.for_path(resolved).initialize()
print("INITIALIZE_DONE")

keep = set(re.findall(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z0-9_]+)", "\n".join(s.SCHEMA_STATEMENTS)))
con = sqlite3.connect(str(resolved))
actual = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
con.close()
user = [t for t in actual if not t.startswith("sqlite_")]
missing = [t for t in keep if t not in user]
extra = [t for t in user if t not in keep]
print("USER_TABLE_COUNT", len(user))
print("MISSING", missing)
print("EXTRA", extra)
print("ALIGNED", len(missing) == 0 and len(extra) == 0)
