"""Who may use the panel (DESIGN §1.12, §6.4)."""

from ..types import Role

GROUPS: tuple[tuple[str, Role], ...] = (
    ('billing_owner', 'owner'), ('billing_manager', 'manager'), ('billing_panel', 'agent'))


def role_of(user) -> Role | None:
    """The highest role of an active staff login; a superuser is an owner."""
    if not user.is_active or not user.is_authenticated:
        return None
    if user.is_superuser:
        return 'owner'
    if not user.is_staff:
        return None
    names = set(user.groups.values_list('name', flat=True))
    return next((role for group, role in GROUPS if group in names), None)


def is_manager(role: Role | None) -> bool:
    return role in ('manager', 'owner')
