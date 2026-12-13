"""ORM models, imported here so Alembic sees the complete metadata."""

from booksync.models.annotations import Annotation, BookState
from booksync.models.auth import Device, SyncState, Token, User
from booksync.models.collections import Collection, CollectionMember
from booksync.models.device_library import (
    DeviceLibraryActivity,
    DeviceLibraryIntent,
    DeviceLibraryReport,
    RequestBudget,
)
from booksync.models.diagnostics import Diagnostic, DiagnosticBatch
from booksync.models.library import Blob, Book, BookFile, Upload
from booksync.models.prefs import UserPref
from booksync.models.search import BookText
from booksync.models.sessions import ReadingSession
from booksync.models.sync import AppliedOp, DevicePosition, Position
from booksync.models.tenants import TeamVisibilityTombstone, Tenant

__all__ = [
    "Collection",
    "CollectionMember",
    "DeviceLibraryIntent",
    "DeviceLibraryReport",
    "DeviceLibraryActivity",
    "RequestBudget",
    "Annotation",
    "BookState",
    "AppliedOp",
    "DevicePosition",
    "Position",
    "ReadingSession",
    "Blob",
    "Book",
    "BookFile",
    "BookText",
    "Device",
    "Diagnostic",
    "DiagnosticBatch",
    "SyncState",
    "TeamVisibilityTombstone",
    "Tenant",
    "Token",
    "Upload",
    "User",
    "UserPref",
]
