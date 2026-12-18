# Installation

## Requirements

- PostgreSQL 18+
- Python 3.15+
- Rust 1.100+ (for building from source)

## Install from PyPI

Install into a Python 3.15 virtual environment.

```bash
pip install 'sway-orm[binary]'
```

`sway-orm` installs the Python ORM and its Rust extension together.
Import the ORM as `sway` and the extension as `sway._sway_core`. The CLI
command is `sway`.

Native wheel builds cover CPython 3.15 and free-threaded CPython 3.15 on
Linux (glibc and musl, x86_64 and ARM64), macOS (Apple Silicon), and
Windows (x86_64). If no compatible wheel is available, installation builds
the core from source and requires Rust.

## Install from Source

If you need to build from source (e.g., for development or customization):

### 1. Clone the Repository

```bash
git clone https://github.com/ebrake/sway-orm.git
cd sway-orm
```

### 2. Create Virtual Environment

```bash
python3.15 -m venv .venv
source .venv/bin/activate  # Linux/macOS
# or
.venv\Scripts\activate     # Windows
```

### 3. Build and Install the Package

```bash
# Run from the repository root. rust-toolchain.toml pins the Rust toolchain.
python -m pip install maturin
maturin develop --release
```

## Verify Installation

```python
import sway
import sway._sway_core
print(sway.__version__)
```

## Database Drivers

Sway uses Psycopg 3 as its PostgreSQL driver. The `binary` extra installs
Psycopg's compiled implementation and bundled libpq. On free-threaded Python,
install system libpq and use `pip install sway-orm`.

On Windows, run async database code on a selector event loop. For a script,
use `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)`.

| Database | Connection URL |
|----------|----------------|
| PostgreSQL | `postgresql://user:pass@host:5432/db` |
| PostgreSQL | `postgres://user:pass@host:5432/db` |


## Next Steps

- [Quick Start](quickstart.md) — Build your first app in 5 minutes
- [First Project](first-project.md) — Complete tutorial with a real example
- [Expressions](../guide/expressions.md) — Scalar annotations and atomic updates
- [Changelog](https://github.com/ebrake/sway-orm/blob/main/CHANGELOG.md) — Release and upgrade notes
