"""Shared FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.mailer import EmailSender
from app.core.security.encryption import FieldCipher
from app.core.security.passwords import PasswordService
from app.core.security.tokens import TokenService
from app.db.session import get_session

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_email_sender(request: Request) -> EmailSender:
    sender: EmailSender = request.app.state.email_sender
    return sender


def get_password_service(request: Request) -> PasswordService:
    service: PasswordService = request.app.state.password_service
    return service


def get_field_cipher(request: Request) -> FieldCipher:
    cipher: FieldCipher = request.app.state.field_cipher
    return cipher


def get_token_service(request: Request) -> TokenService:
    service: TokenService = request.app.state.token_service
    return service


EmailSenderDep = Annotated[EmailSender, Depends(get_email_sender)]
PasswordServiceDep = Annotated[PasswordService, Depends(get_password_service)]
TokenServiceDep = Annotated[TokenService, Depends(get_token_service)]
FieldCipherDep = Annotated[FieldCipher, Depends(get_field_cipher)]
