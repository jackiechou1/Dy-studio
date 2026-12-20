"""No site packages or PYTHONPATH from the caller; never install into the skill."""
import sys,os
from pathlib import Path
sys.dont_write_bytecode=True
sys.path.insert(0,str(Path(__file__).resolve().parent))
from portable import main
if __name__=='__main__':
    main()
