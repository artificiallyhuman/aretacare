from sqlalchemy import Column, Integer, String, DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import validates
from datetime import datetime
from app.core.database import Base
from app.core.log_redaction import scrub_text


class ErrorLog(Base):
    __tablename__ = "error_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    level = Column(String(20), nullable=False, index=True)  # ERROR, WARNING, CRITICAL
    source = Column(String(255), nullable=False, index=True)  # Module/function name
    message = Column(Text, nullable=False)
    stack_trace = Column(Text, nullable=True)
    user_id = Column(String, nullable=True)  # If error is user-specific
    session_id = Column(String, nullable=True)  # If error is session-specific
    details = Column(JSONB, nullable=True)  # Additional context

    # Here rather than at each caller: exception text quotes emails, presigned links and
    # rejected values, whoever logs it.
    @validates("message", "stack_trace")
    def _scrub(self, _key, value):
        return scrub_text(value)
