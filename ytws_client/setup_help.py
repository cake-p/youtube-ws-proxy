# First-run help: points the user to the README Worker section and generates example tokens.

import os
import secrets
import string

README_SECTION = "Развёртывание Cloudflare Worker"
README_URL = "https://github.com/cake-p/youtube-ws-proxy#cloudflare-worker-setup"
# Letters and digits only: the token is passed on the command line, in a URL query and in TOML,
# so it must never start with "-" (argparse would read it as an option) or need escaping.
_TOKEN_ALPHABET = string.ascii_letters + string.digits
TOKEN_LENGTH = 40
EXAMPLE_TOKEN_COUNT = 2


def generate_tokens(count=EXAMPLE_TOKEN_COUNT, length=TOKEN_LENGTH):
    """Return random tokens that the Worker accepts (it requires at least 32 characters)."""
    return ["".join(secrets.choice(_TOKEN_ALPHABET) for _ in range(length)) for _ in range(count)]


def project_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def missing_setup_message(missing, config_path):
    """Build the multi-line error shown when the Worker address and/or token is not configured.

    `missing` lists the absent options, for example ["--worker", "--token"].
    """
    readme_path = os.path.join(project_root(), "README.md")
    lines = ["не задан%s: %s" % ("ы" if len(missing) > 1 else "", " и ".join(missing))]
    if not os.path.exists(config_path):
        lines.append("Файл настроек не найден: %s" % os.path.abspath(config_path))
    lines += [
        "",
        "Что делать:",
        "  1. Разверните Cloudflare Worker по инструкции: README.md, раздел «%s»" % README_SECTION,
        "     %s" % readme_path,
        "     %s" % README_URL,
        "  2. Задайте токен: в секрете TOKEN у Worker и в клиенте (--token или token в youtube-ws-proxy.toml).",
        "     Примеры токенов (созданы сейчас случайным образом, подойдёт любой):",
    ]
    lines += ["       токен %d: %s" % (number, token) for number, token in enumerate(generate_tokens(), 1)]
    lines += [
        "  3. Скопируйте youtube-ws-proxy.toml.example как youtube-ws-proxy.toml и впишите worker и token,",
        "     либо запустите: python youtube-ws-proxy.py --worker https://NAME.SUBDOMAIN.workers.dev --token ТОКЕН",
    ]
    return "\n".join(lines)
