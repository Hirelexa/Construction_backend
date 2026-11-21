"""Constants shared by the tests."""

from app.modules.auth.service import AuditContext

SYSTEM = AuditContext(actor_label="support:test")
GOOD_PASSWORD = "correct horse battery staple"
