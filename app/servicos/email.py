"""Envio de e-mail por SMTP (resumo diário dos alertas).

Texto simples, sem anexos. O conteúdo é montado pelo chamador e não pode ter
dado pessoal: só IDs, etapas, dias e faixas.
"""

import smtplib
import ssl
from email.message import EmailMessage

from app.config import Settings


def enviar_email(settings: Settings, destinatarios: list[str], assunto: str, texto: str) -> None:
    mensagem = EmailMessage()
    mensagem["From"] = settings.smtp_remetente
    mensagem["To"] = ", ".join(destinatarios)
    mensagem["Subject"] = assunto
    mensagem.set_content(texto)

    contexto = ssl.create_default_context()
    if settings.smtp_seguranca == "ssl":
        conexao: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_porta, context=contexto, timeout=30
        )
    else:
        conexao = smtplib.SMTP(settings.smtp_host, settings.smtp_porta, timeout=30)
    with conexao:
        if settings.smtp_seguranca == "starttls":
            conexao.starttls(context=contexto)
        if settings.smtp_usuario and settings.smtp_senha and settings.smtp_senha.get_secret_value():
            conexao.login(settings.smtp_usuario, settings.smtp_senha.get_secret_value())
        conexao.send_message(mensagem)
