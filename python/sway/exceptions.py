"""Exception hierarchy for Sway ORM.

Field and manager exceptions inherit from SwayError:

    try:
        user = await User.get(id=999)
    except SwayError as e:
        print(f"ORM error: {e}")

Exception hierarchy:
    SwayError (base)
    ├── FieldError                - Invalid field definition or access
    ├── FieldLookupError          - Unknown lookup operator (e.g., __xyz)
    │   └── FieldLookupValueError - Invalid value for lookup (e.g., __in=None)
    └── ManagerError              - Query execution errors
        ├── NotFoundError         - get() returned no rows
        ├── MultipleObjectsReturned - get() returned multiple rows
        └── IntegrityError        - Constraint violation
            ├── UniqueViolationError     - UNIQUE / PK constraint
            ├── ForeignKeyViolationError - FOREIGN KEY constraint
            ├── NotNullViolationError    - NOT NULL constraint
            ├── CheckViolationError      - CHECK constraint
            └── ExclusionViolationError  - EXCLUDE constraint

UnsupportedServerVersionError inherits from the Rust core's DatabaseError.
"""

from sway.core.wrapper import UnsupportedServerVersionError


class SwayError(Exception):
    """Base exception for all Sway-related errors."""


class FieldError(SwayError):
    """Raised when a model field is invalid or missing."""


class FieldLookupError(SwayError):
    """Raised when an unsupported field lookup is requested."""


class FieldLookupValueError(FieldLookupError):
    """Raised when the lookup value is not compatible with the operator."""


class ManagerError(SwayError):
    """Raised for issues inside the ORM manager layer."""


class NotFoundError(ManagerError):
    """Raised when a query expecting a single row finds none."""


class MultipleObjectsReturned(ManagerError):
    """Raised when a query expecting a single row finds more than one."""


class IntegrityError(ManagerError):
    """Raised when database integrity constraints are violated."""


class UniqueViolationError(IntegrityError):
    """Raised when a UNIQUE (or PRIMARY KEY) constraint is violated."""


class ForeignKeyViolationError(IntegrityError):
    """Raised when a FOREIGN KEY constraint is violated."""


class NotNullViolationError(IntegrityError):
    """Raised when a NOT NULL constraint is violated."""


class CheckViolationError(IntegrityError):
    """Raised when a CHECK constraint is violated."""


class ExclusionViolationError(IntegrityError):
    """Raised when an EXCLUDE constraint is violated."""


__all__ = [
    "SwayError",
    "FieldError",
    "FieldLookupError",
    "FieldLookupValueError",
    "ManagerError",
    "NotFoundError",
    "MultipleObjectsReturned",
    "IntegrityError",
    "UniqueViolationError",
    "ForeignKeyViolationError",
    "NotNullViolationError",
    "CheckViolationError",
    "ExclusionViolationError",
    "UnsupportedServerVersionError",
]
