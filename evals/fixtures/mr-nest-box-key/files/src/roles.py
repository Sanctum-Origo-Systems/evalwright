"""What a key may do. A key gets a set of permissions, often that of a role."""

PERMISSIONS = frozenset(
    {"photos:read", "photos:add", "photos:delete", "members:read", "members:change"}
)

ROLES = {
    "visitor": frozenset({"photos:read"}),
    # Helpers sort the album and call the members about the yearly meeting.
    "helper": frozenset({"photos:read", "photos:add", "photos:delete", "members:read"}),
    "keeper": PERMISSIONS,
}
