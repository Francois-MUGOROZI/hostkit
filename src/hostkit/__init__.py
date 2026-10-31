"""hostkit: run Docker servers with Ansible."""
from pathlib import Path

HOME = Path(__file__).resolve().parent
__version__ = (HOME / "VERSION").read_text().strip()
