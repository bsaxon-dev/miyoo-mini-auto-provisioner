"""PyInstaller entry point (absolute import so the frozen app resolves the package)."""
from miyoo_provisioner.cli import app

if __name__ == "__main__":
    app()
