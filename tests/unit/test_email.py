import pytest

from app.config import Settings
from app.servicos import email


class SMTPFalso:
    instancias: list["SMTPFalso"] = []

    def __init__(self, host, porta, **kwargs):
        self.host, self.porta, self.kwargs = host, porta, kwargs
        self.passos: list[str] = []
        self.mensagem = None
        SMTPFalso.instancias.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.passos.append("quit")

    def starttls(self, context):
        self.passos.append("starttls")

    def login(self, usuario, senha):
        self.passos.append(f"login:{usuario}:{senha}")

    def send_message(self, mensagem):
        self.passos.append("send")
        self.mensagem = mensagem


@pytest.fixture(autouse=True)
def _smtp(monkeypatch):
    SMTPFalso.instancias = []
    monkeypatch.setattr(email.smtplib, "SMTP", SMTPFalso)
    monkeypatch.setattr(email.smtplib, "SMTP_SSL", SMTPFalso)


def _settings(**kw):
    base = {"smtp_host": "smtp.exemplo.com", "smtp_remetente": "alertas@exemplo.com"}
    return Settings(_env_file=None, database_url="x", **{**base, **kw})


def test_starttls_com_login():
    email.enviar_email(
        _settings(smtp_usuario="u", smtp_senha="s"), ["a@x.com", "b@x.com"], "Assunto", "Texto"
    )
    smtp = SMTPFalso.instancias[0]
    assert (smtp.host, smtp.porta) == ("smtp.exemplo.com", 587)
    assert smtp.passos == ["starttls", "login:u:s", "send", "quit"]
    assert smtp.mensagem["To"] == "a@x.com, b@x.com"
    assert smtp.mensagem["From"] == "alertas@exemplo.com"
    assert smtp.mensagem.get_content().strip() == "Texto"


def test_ssl_sem_login():
    email.enviar_email(_settings(smtp_seguranca="ssl", smtp_porta=465), ["a@x.com"], "A", "T")
    smtp = SMTPFalso.instancias[0]
    assert "context" in smtp.kwargs
    assert smtp.passos == ["send", "quit"]
