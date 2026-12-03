"""Configuration loading from sway_config.py."""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import LazyImportType, ModuleType

import typer


@dataclass
class SwayConfig:
    """Sway configuration."""

    models: list[str] = field(default_factory=list)
    dialect: str = "postgres"
    migrations_dir: str = "migrations"
    databases: dict[str, str] = field(default_factory=dict)
    # Schema that ensure_extension installs missing extensions into; None uses
    # the first schema in the search path.
    extension_schema: str | None = None

    def __post_init__(self) -> None:
        from sway.migrations.utils import validate_dialect

        validate_dialect(self.dialect)


def load_config() -> SwayConfig | None:
    """Load configuration from sway_config.py.

    Returns:
        SwayConfig if sway_config.py exists and is valid, None otherwise.
    """
    config_path = Path("sway_config.py")

    if not config_path.exists():
        return None

    # Add current directory to path for import
    if "." not in sys.path:
        sys.path.insert(0, ".")

    try:
        # Import the config module
        if "sway_config" in sys.modules:
            # Reload if already imported
            importlib.reload(sys.modules["sway_config"])
            config_module = sys.modules["sway_config"]
        else:
            config_module = importlib.import_module("sway_config")

        # Extract config values
        models = getattr(config_module, "MODELS", [])
        dialect = getattr(config_module, "DIALECT", "postgres")
        migrations_dir = getattr(config_module, "MIGRATIONS_DIR", "migrations")
        databases = getattr(config_module, "DATABASES", {})
        extension_schema = getattr(config_module, "EXTENSION_SCHEMA", None)

        return SwayConfig(
            models=models,
            dialect=dialect,
            migrations_dir=migrations_dir,
            databases=databases,
            extension_schema=extension_schema,
        )

    except Exception:
        return None


def _resolve_lazy_imports(module: ModuleType, seen: set[str]) -> None:
    """Resolve the lazy imports of a models module and its package submodules.

    Under ``-X lazy_imports=all``, a package that re-exports its models leaves
    the defining submodules unimported, so their models never register.
    """
    if module.__name__ in seen:
        return
    seen.add(module.__name__)
    package = module.__name__.partition(".")[0]
    for name, value in list(vars(module).items()):
        if isinstance(value, LazyImportType):
            value = getattr(module, name)
        if (
            isinstance(value, ModuleType)
            and value.__name__.partition(".")[0] == package
        ):
            _resolve_lazy_imports(value, seen)


def import_models(modules: list[str]) -> int:
    """Import modules to register models.

    Args:
        modules: List of module names to import.

    Returns:
        Number of successfully imported modules.
    """
    # Add current directory to path for local imports
    if "." not in sys.path:
        sys.path.insert(0, ".")

    imported = 0
    seen: set[str] = set()
    for module_name in modules:
        try:
            _resolve_lazy_imports(importlib.import_module(module_name), seen)
            imported += 1
        except ImportError as e:
            typer.secho(
                f"   ⚠️  Failed to import '{module_name}': {e}",
                fg=typer.colors.YELLOW,
            )

    return imported


def generate_config_file(
    models: list[str],
    dialect: str = "postgres",
    migrations_dir: str = "migrations",
    databases: dict[str, str] | None = None,
    extension_schema: str | None = None,
) -> str:
    """Generate sway_config.py content.

    Args:
        models: List of model modules.
        dialect: Database dialect.
        migrations_dir: Migrations directory.
        databases: Database connection URLs.
        extension_schema: Schema for missing extensions, or None.

    Returns:
        Generated Python file content.
    """
    from sway.migrations.utils import detect_dialect, validate_dialect

    validate_dialect(dialect)
    for url in (databases or {}).values():
        detect_dialect(url)
    if databases is None:
        databases = {"default": "postgresql://localhost/mydb"}

    models_str = ", ".join(f'"{m}"' for m in models)

    # Format databases dict
    db_lines = []
    for name, url in databases.items():
        db_lines.append(f'    "{name}": "{url}",')
    databases_str = "\n".join(db_lines)
    extension_schema_str = (
        "None" if extension_schema is None else f'"{extension_schema}"'
    )

    return f'''"""Sway ORM configuration."""

# List of Python modules containing Model classes
MODELS = [{models_str}]

# Database dialect: "postgres"
DIALECT = "{dialect}"

# Directory for migration files
MIGRATIONS_DIR = "{migrations_dir}"

# Database connections
# Keys are connection aliases, values are connection URLs
DATABASES = {{
{databases_str}
}}

# Schema that ensure_extension installs missing extensions into, such as
# "public". None installs into the first schema in the search path.
EXTENSION_SCHEMA = {extension_schema_str}
'''


def save_config(
    models: list[str],
    dialect: str = "postgres",
    migrations_dir: str = "migrations",
    databases: dict[str, str] | None = None,
    path: Path | None = None,
    extension_schema: str | None = None,
) -> Path:
    """Save configuration to sway_config.py.

    Args:
        models: List of model modules.
        dialect: Database dialect.
        migrations_dir: Migrations directory.
        databases: Database connection URLs.
        path: Path to config file. If None, uses current directory.
        extension_schema: Schema for missing extensions, or None.

    Returns:
        Path to the created config file.
    """
    if path is None:
        path = Path("sway_config.py")

    content = generate_config_file(
        models=models,
        dialect=dialect,
        migrations_dir=migrations_dir,
        databases=databases,
        extension_schema=extension_schema,
    )

    path.write_text(content, encoding="utf-8")
    return path


__all__ = [
    "SwayConfig",
    "load_config",
    "import_models",
    "generate_config_file",
    "save_config",
]
