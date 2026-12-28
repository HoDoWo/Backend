"""Roles carried by the Firebase ID token as custom claims.

    admin          ``admin: true`` or ``role: "admin"``: moderates the forum,
                   manages every partner's catalogue and campaigns
    partner        ``role: "partner"`` and ``partner_id: "<partners doc id>"``:
                   manages that partner's products and campaigns
    partner_admin / partner_editor
                   partner accounts that can write for their own partner (#94);
                   accepted as aliases of the full partner role
    partner_viewer partner read-only access (#94): can read the partner's data
                   but every write is refused

Custom claims are set only with the Admin SDK (``scripts/set_user_role.py``),
so a client cannot give itself a role. Everyone else is a regular user.
"""

from __future__ import annotations

from typing import Any

PARTNER_ROLES = ("partner", "partner_admin", "partner_editor", "partner_viewer")
PARTNER_WRITE_ROLES = ("partner", "partner_admin", "partner_editor")


def is_admin(user: dict[str, Any]) -> bool:
    return user.get("admin") is True or user.get("role") == "admin"


def partner_role_of(user: dict[str, Any]) -> str | None:
    """The partner role claim, or None for regular users and admins."""
    role = str(user.get("role") or "")
    return role if role in PARTNER_ROLES else None


def partner_id_of(user: dict[str, Any]) -> str | None:
    """The partner an account acts for; None for everyone else."""
    if partner_role_of(user) is None:
        return None
    partner_id = str(user.get("partner_id") or "").strip()
    return partner_id or None


def can_write_partner(user: dict[str, Any]) -> bool:
    """True for admins and write-capable partner accounts (not viewers)."""
    if is_admin(user):
        return True
    return partner_role_of(user) in PARTNER_WRITE_ROLES and partner_id_of(user) is not None
