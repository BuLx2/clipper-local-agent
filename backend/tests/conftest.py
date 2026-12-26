import sys
from pathlib import Path

# backend/ has no package __init__.py -- every worker/module imports its
# siblings as plain top-level names (import database, from config import
# ...). "python -m pytest" run from backend/ already makes this work, but
# inserting it explicitly here means these tests also work regardless of
# invocation method or cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
