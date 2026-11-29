"""Extract and syntax-check the dashboard's embedded JavaScript with Node.js."""
from pathlib import Path
import re
import subprocess
import tempfile

source = Path("browser_dashboard/main.py").read_text(encoding="utf-8")
match = re.search(r'^HTML = r?"""(.*?)"""', source, re.MULTILINE | re.DOTALL)
if not match:
    raise SystemExit("Could not locate dashboard HTML raw string")
scripts = re.findall(r"<script>(.*?)</script>", match.group(1), re.DOTALL)
if not scripts:
    raise SystemExit("No embedded dashboard script found")
with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as handle:
    handle.write("\n".join(scripts))
    handle.flush()
    subprocess.run(["node", "--check", handle.name], check=True)
print(f"node --check passed for {len(scripts)} embedded dashboard script(s)")
