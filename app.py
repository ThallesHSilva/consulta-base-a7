from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import smtplib
import time
import textwrap
import threading
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from email.parser import BytesParser
from email.policy import default as email_policy
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CACHE_DIR = ROOT / ".cache"
DB_PATH = CACHE_DIR / "consulta_base.sqlite3"
AUTH_DB_PATH = CACHE_DIR / "auth.sqlite3"
STATIC_DIR = ROOT / "static"
DEFAULT_ORGANIZATION_SLUG = os.environ.get("DEFAULT_ORGANIZATION_SLUG", "a7-connect").strip().lower() or "a7-connect"
SEARCH_LIMIT = 500
SESSION_COOKIE = "consulta_base_session"
SESSION_DURATION_HOURS = 2
PASSWORD_RESET_MINUTES = 30
PASSWORD_RESET_WINDOW_SECONDS = 15 * 60
PASSWORD_RESET_EMAIL_LIMIT = 3
PASSWORD_RESET_IP_LIMIT = 10
EMAIL_VERIFICATION_HOURS = 24
EMAIL_VERIFICATION_WINDOW_SECONDS = 15 * 60
EMAIL_VERIFICATION_EMAIL_LIMIT = 3
EMAIL_VERIFICATION_IP_LIMIT = 10
PASSWORD_HASH_ITERATIONS = 260_000
AUTH_STATUSES = {"PENDENTE_APROVACAO", "ATIVO", "BLOQUEADO", "CANCELADO"}
AUTH_PROFILES = {"CONTROLE", "ADMIN", "GESTOR", "SUPERVISOR", "USUARIO"}
REPORT_PROFILES = {"CONTROLE", "ADMIN", "GESTOR", "SUPERVISOR"}
TRUE_ENV_VALUES = {"1", "true", "sim", "yes", "on"}
GENERIC_RESET_MESSAGE = (
    "Se o e-mail estiver cadastrado, enviaremos as instruções para redefinição de senha."
)
GENERIC_VERIFICATION_MESSAGE = (
    "Se o e-mail estiver cadastrado e ainda não confirmado, enviaremos um novo link de validação."
)
DB_TIMEOUT_SECONDS = 30
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(300 * 1024 * 1024)))
MAX_LOGO_UPLOAD_BYTES = int(os.environ.get("MAX_LOGO_UPLOAD_BYTES", str(5 * 1024 * 1024)))
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "America/Sao_Paulo")
SESSION_COOKIE_SECURE_MODE = os.environ.get("SESSION_COOKIE_SECURE", "auto").strip().lower() or "auto"

DATA_FILES = [
    {
        "key": "mapa_parque",
        "label": "MAPA PARQUE",
        "path": DATA_DIR / "MAPA PARQUE.csv",
        "cnpj_columns": ["NR_CNPJ"],
        "cliente_columns": ["NM_CLIENTE"],
    },
    {
        "key": "parque_movel",
        "label": "PARQUE MOVEL",
        "path": DATA_DIR / "PARQUE MOVEL.csv",
        "cnpj_columns": ["CNPJ_CLIENTE"],
        "cliente_columns": ["CLIENTE", "NM_CLIENTE"],
        "line_columns": ["NR_TELEFONE"],
    },
    {
        "key": "parque_fixa",
        "label": "PARQUE FIXA",
        "path": DATA_DIR / "PARQUE FIXA.csv",
        "cnpj_columns": ["DOCUMENTO"],
        "cliente_columns": ["NM_CLIENTE", "CLIENTE"],
    },
    {
        "key": "recomendacao_fixa",
        "label": "RECOMENDACAO FIXA",
        "path": DATA_DIR / "RECOMENDAÇÃO FIXA.csv",
        "cnpj_columns": ["DOCUMENTO"],
        "cliente_columns": [],
        "required": False,
    },
    {
        "key": "recomendacao_movel",
        "label": "RECOMENDACAO MOVEL",
        "path": DATA_DIR / "RECOMENDAÇÃO MÓVEL.csv",
        "cnpj_columns": ["NR_DOCUMENTO"],
        "cliente_columns": ["NM_CLIENTE"],
        "line_columns": ["NR_LINHA"],
        "required": False,
    },
]
DATA_FILE_BY_KEY = {data_file["key"]: data_file for data_file in DATA_FILES}

APP_STATE: dict[str, Any] = {
    "ready": False,
    "missing_files": [],
    "sources": [],
    "message": "Base ainda nao inicializada.",
}
APP_STATES: dict[int, dict[str, Any]] = {}
DATA_LOCKS: dict[int, threading.RLock] = {}


def organization_data_lock(organization_id: int | None) -> threading.RLock:
    key = int(organization_id or 1)
    lock = DATA_LOCKS.get(key)
    if lock is None:
        lock = threading.RLock()
        DATA_LOCKS[key] = lock
    return lock


def normalize_organization_slug(value: Any) -> str:
    slug = clean_cell(value).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")
    return slug[:60]


def organization_data_dir(organization_id: int | None) -> Path:
    if organization_id in (None, 1):
        return DATA_DIR
    return DATA_DIR / "organizations" / str(int(organization_id))


def organization_db_path(organization_id: int | None) -> Path:
    if organization_id in (None, 1):
        return DB_PATH
    return CACHE_DIR / "organizations" / str(int(organization_id)) / "consulta_base.sqlite3"


def organization_data_files(organization_id: int | None) -> list[dict[str, Any]]:
    if organization_id in (None, 1):
        return DATA_FILES
    data_dir = organization_data_dir(organization_id)
    return [
        {**item, "path": data_dir / item["path"].name}
        for item in DATA_FILES
    ]


def organization_data_file_by_key(organization_id: int | None) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in organization_data_files(organization_id)}


def organization_branding_dir(organization_id: int | None) -> Path:
    return organization_data_dir(organization_id) / "branding"


def detect_logo_image(content: bytes, declared_content_type: Any = "") -> tuple[str, str]:
    declared = clean_cell(declared_content_type).split(";", 1)[0].lower()
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = ("image/png", ".png")
    elif content.startswith(b"\xff\xd8\xff"):
        detected = ("image/jpeg", ".jpg")
    elif len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        detected = ("image/webp", ".webp")
    else:
        raise ValueError("Envie uma logo válida em PNG, JPG ou WebP.")
    if declared and declared not in {detected[0], "application/octet-stream"}:
        raise ValueError("O formato informado não corresponde ao conteúdo da imagem.")
    return detected


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="seconds")


def app_zoneinfo() -> ZoneInfo:
    try:
        return ZoneInfo(APP_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def parse_iso_datetime(value: Any) -> datetime | None:
    raw = clean_cell(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def elapsed_label(value: Any, now: datetime | None = None) -> str:
    parsed = parse_iso_datetime(value)
    if not parsed:
        return "Nunca"

    current = now or utc_now()
    seconds = max(0, int((current - parsed.astimezone(timezone.utc)).total_seconds()))
    if seconds < 60:
        return "Agora"

    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"

    hours = minutes // 60
    if hours < 24:
        remaining_minutes = minutes % 60
        return f"{hours}h {remaining_minutes}min" if remaining_minutes else f"{hours}h"

    days = hours // 24
    if days < 30:
        return f"{days} dia" if days == 1 else f"{days} dias"

    months = days // 30
    if months < 12:
        return f"{months} mês" if months == 1 else f"{months} meses"

    years = days // 365
    return f"{years} ano" if years == 1 else f"{years} anos"


def normalize_email(value: Any) -> str:
    return clean_cell(value).lower()


def hash_token(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PASSWORD_HASH_ITERATIONS,
    )
    return (
        f"pbkdf2_sha256${PASSWORD_HASH_ITERATIONS}$"
        f"{salt.hex()}${digest.hex()}"
    )


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations_text, salt_hex, digest_hex = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iterations_text)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False

    actual = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return hmac.compare_digest(actual, expected)


def validate_password_strength(password: str) -> str:
    if len(password) < 8:
        return "A senha deve ter no mínimo 8 caracteres."
    if not re.search(r"[A-Za-zÀ-ÿ]", password):
        return "A senha deve conter ao menos uma letra."
    if not re.search(r"\d", password):
        return "A senha deve conter ao menos um número."
    return ""


def public_user(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "nome_completo": row["nome_completo"],
        "email": row["email"],
        "perfil": row["perfil"],
        "status": row["status"],
        "data_criacao": row["data_criacao"],
        "data_aprovacao": row["data_aprovacao"],
        "aprovado_por": row["aprovado_por"],
        "data_bloqueio": row["data_bloqueio"],
        "data_cancelamento": row["data_cancelamento"],
        "ultimo_login": row["ultimo_login"],
        "email_confirmado_em": row["email_confirmado_em"],
        "email_confirmado": bool(row["email_confirmado_em"]),
        "equipe_id": row["equipe_id"],
        "equipe_nome": row["equipe_nome"] if "equipe_nome" in row.keys() else "",
        "gestor_id": row["gestor_id"] if "gestor_id" in row.keys() else None,
        "gestor_nome": row["gestor_nome"] if "gestor_nome" in row.keys() else "",
        "organization_id": row["organization_id"] if "organization_id" in row.keys() else 1,
        "organization_name": row["organization_name"] if "organization_name" in row.keys() else "",
        "organization_slug": row["organization_slug"] if "organization_slug" in row.keys() else "",
        "is_platform_admin": bool(row["is_platform_admin"]) if "is_platform_admin" in row.keys() else False,
    }


def is_control_user(user: dict[str, Any] | None) -> bool:
    """Return whether the user has global control access.

    ``is_platform_admin`` is retained as a backward-compatible marker for
    installations created before the CONTROLE profile was introduced.
    """
    return bool(user and (user.get("is_platform_admin") or user.get("perfil") == "CONTROLE"))


def relative_display(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def clean_cell(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()


def secure_cookie_enabled(mode: Any, proto: Any) -> bool:
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode in {"", "auto"}:
        normalized_proto = str(proto or "").split(",", 1)[0].strip().lower()
        return normalized_proto == "https"
    return normalized_mode in TRUE_ENV_VALUES


def cnpj_digits(value: Any) -> str:
    raw = clean_cell(value)
    if not raw:
        return ""

    compact = raw.replace(" ", "")
    if re.fullmatch(r"[-+]?\d+(?:[,.]\d+)?[eE][-+]?\d+", compact):
        try:
            number = Decimal(compact.replace(",", "."))
            if number == number.to_integral_value():
                return f"{int(number):d}"
        except (InvalidOperation, ValueError):
            pass

    return re.sub(r"\D", "", raw)


def cnpj_key(value: Any) -> str:
    digits = cnpj_digits(value)
    return digits.lstrip("0") or ("0" if digits else "")


def format_cnpj_display(value: Any) -> str:
    digits = cnpj_digits(value)
    if not digits:
        return ""
    if len(digits) <= 14:
        digits = digits.zfill(14)
    if len(digits) != 14:
        return digits
    return (
        f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/"
        f"{digits[8:12]}-{digits[12:]}"
    )


def mobile_line_key(value: Any) -> str:
    raw = clean_cell(value)
    if not raw:
        return ""
    compact = raw.replace(" ", "")
    if re.fullmatch(r"\d+[,.]0+", compact):
        compact = re.split(r"[,.]", compact, maxsplit=1)[0]
    digits = cnpj_digits(compact)
    return digits[-11:] if len(digits) > 11 else digits


def first_value(row: dict[str, str], columns: list[str]) -> str:
    for column in columns:
        value = clean_cell(row.get(column))
        if value:
            return value
    return ""


def parse_decimal(value: Any) -> Decimal:
    raw = clean_cell(value)
    if not raw:
        return Decimal("0")

    normalized = re.sub(r"[^\d,.\-]", "", raw)
    if not normalized:
        return Decimal("0")

    if "," in normalized and "." in normalized:
        normalized = normalized.replace(".", "").replace(",", ".")
    elif "," in normalized:
        normalized = normalized.replace(",", ".")

    try:
        return Decimal(normalized)
    except InvalidOperation:
        return Decimal("0")


def decimal_to_json_number(value: Decimal) -> int | float:
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def decimal_to_brl(value: Decimal) -> str:
    quantized = value.quantize(Decimal("0.01"))
    integer_part, decimal_part = f"{quantized:.2f}".split(".")
    grouped = f"{int(integer_part):,}".replace(",", ".")
    return f"R$ {grouped},{decimal_part}"


def number_to_brl(value: Any) -> str:
    try:
        return decimal_to_brl(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return "-"


def number_to_gb(value: Any) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return "-"
    if number == number.to_integral_value():
        return f"{int(number)} GB"
    return f"{str(number).replace('.', ',')} GB"


def extract_brl_value(value: Any) -> str:
    raw = clean_cell(value)
    if not raw:
        return ""

    match = re.search(r"R\$\s*([0-9][0-9.,]*)(?:\s*(mil)\b)?", raw, flags=re.IGNORECASE)
    if not match:
        return ""

    amount_text = match.group(1)
    if "," not in amount_text and "." in amount_text:
        parts = amount_text.split(".")
        if all(len(part) == 3 for part in parts[1:]):
            amount_text = "".join(parts)

    amount = parse_decimal(amount_text)
    if match.group(2):
        amount *= 1000
    if amount <= 0:
        return ""
    return decimal_to_brl(amount)


def is_dados_product(value: Any) -> bool:
    return clean_cell(value).upper() == "DADOS"


def broadband_unique_key(payload: dict[str, Any], row_number: int | None = None) -> str:
    designator = clean_cell(payload.get("DESIGNADOR"))
    if designator:
        return designator.upper()
    return f"__row_{row_number}" if row_number is not None else ""


def recommendation_label(value: Any) -> str:
    raw = clean_cell(value)
    if not raw:
        return ""
    parts = [clean_cell(part) for part in re.split(r"\s+-\s+", raw) if clean_cell(part)]
    return parts[1] if len(parts) >= 3 else raw


def m_range_key(value: Any) -> str:
    number = parse_decimal(value)
    if number < 0:
        return ""
    if number <= 16:
        return "m0_m16"
    if number == 17:
        return "m17"
    return "above_m17"


def detect_encoding(path: Path) -> str:
    sample = path.read_bytes()[:65536]
    try:
        sample.decode("utf-8-sig")
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp1252"


def sanitize_headers(headers: list[str]) -> list[str]:
    result: list[str] = []
    seen: dict[str, int] = {}
    for index, header in enumerate(headers, start=1):
        name = clean_cell(header) or f"COLUNA_{index}"
        count = seen.get(name, 0) + 1
        seen[name] = count
        if count > 1:
            name = f"{name}_{count}"
        result.append(name)
    return result


def iter_csv_rows(path: Path):
    encoding = detect_encoding(path)
    with path.open("r", encoding=encoding, errors="replace", newline="") as file:
        reader = csv.reader(file, delimiter=";")
        try:
            headers = sanitize_headers(next(reader))
        except StopIteration:
            return

        for row_number, row in enumerate(reader, start=2):
            if not any(clean_cell(cell) for cell in row):
                continue

            record: dict[str, str] = {}
            for index, value in enumerate(row):
                if index < len(headers):
                    key = headers[index]
                else:
                    key = f"EXTRA_{index - len(headers) + 1}"
                record[key] = clean_cell(value)
            yield row_number, record


def detect_upload_encoding(content: bytes) -> str:
    sample = content[:65536]
    try:
        sample.decode("utf-8-sig")
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp1252"


def uploaded_csv_headers(content: bytes) -> list[str]:
    if not content:
        raise ValueError("O arquivo enviado está vazio.")

    encoding = detect_upload_encoding(content)
    text = content[:65536].decode(encoding, errors="replace")
    reader = csv.reader(io.StringIO(text), delimiter=";")
    try:
        return sanitize_headers(next(reader))
    except StopIteration as exc:
        raise ValueError("O arquivo enviado está vazio.") from exc


def validate_uploaded_csv_headers(content: bytes, data_file: dict[str, Any]) -> list[str]:
    headers = uploaded_csv_headers(content)

    expected_columns = data_file["cnpj_columns"]
    if not any(column in headers for column in expected_columns):
        expected = ", ".join(expected_columns)
        raise ValueError(
            f"O arquivo {data_file['label']} deve conter a coluna {expected}."
        )
    return headers


def normalize_upload_identifier(value: Any) -> str:
    normalized = unicodedata.normalize("NFKD", clean_cell(value))
    normalized = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", normalized.lower())


def identify_uploaded_data_file(
    part: dict[str, Any],
    data_file_by_key: dict[str, dict[str, Any]],
) -> str:
    explicit_key = clean_cell(part.get("name"))
    if explicit_key in data_file_by_key:
        return explicit_key

    filename = clean_cell(part.get("filename"))
    identifier = normalize_upload_identifier(Path(filename).stem)
    if "mapa" in identifier and "parque" in identifier:
        return "mapa_parque"
    if "recomend" in identifier or "oferta" in identifier or "upgrade" in identifier:
        if "mov" in identifier:
            return "recomendacao_movel"
        if "fix" in identifier:
            return "recomendacao_fixa"
    if "parque" in identifier or "base" in identifier or "mov" in identifier or "fix" in identifier:
        if "mov" in identifier:
            return "parque_movel"
        if "fix" in identifier:
            return "parque_fixa"

    headers = uploaded_csv_headers(part.get("content", b""))
    header_set = set(headers)
    if "NR_CNPJ" in header_set:
        return "mapa_parque"
    if "CNPJ_CLIENTE" in header_set:
        return "parque_movel"
    if "NR_DOCUMENTO" in header_set:
        return "recomendacao_movel"
    if "DOCUMENTO" in header_set:
        has_client_column = any(column in header_set for column in ("NM_CLIENTE", "CLIENTE"))
        return "parque_fixa" if has_client_column else "recomendacao_fixa"

    expected_names = ", ".join(
        data_file["label"] for data_file in data_file_by_key.values()
    )
    raise ValueError(
        f"Não foi possível identificar o arquivo '{filename}'. "
        f"Use o nome da base ou confira as colunas do CSV ({expected_names})."
    )


def parse_multipart_form(content_type: str, body: bytes) -> list[dict[str, Any]]:
    if "multipart/form-data" not in content_type.lower():
        raise ValueError("Envie os arquivos usando multipart/form-data.")

    message_bytes = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        + body
    )
    message = BytesParser(policy=email_policy).parsebytes(message_bytes)
    if not message.is_multipart():
        raise ValueError("Requisição de upload inválida.")

    parts = []
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        name = clean_cell(part.get_param("name", header="content-disposition"))
        filename = clean_cell(part.get_filename())
        payload = part.get_payload(decode=True) or b""
        if name and filename:
            parts.append({"name": name, "filename": filename, "content": payload})
    return parts


def save_uploaded_data_files(
    parts: list[dict[str, Any]],
    refresh_after_upload: bool = True,
    organization_id: int | None = None,
    uploaded_by: int | None = None,
) -> tuple[HTTPStatus, dict[str, Any]]:
    data_file_by_key = organization_data_file_by_key(organization_id)
    selected_parts: dict[str, dict[str, Any]] = {}

    for part in parts:
        filename = clean_cell(part.get("filename"))
        if not filename.lower().endswith(".csv"):
            return (
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "message": f"O arquivo {filename or 'enviado'} deve estar em CSV."},
            )
        try:
            key = identify_uploaded_data_file(part, data_file_by_key)
        except ValueError as error:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(error)}
        if key in selected_parts:
            return (
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "message": (
                        f"Mais de um arquivo foi identificado como "
                        f"{data_file_by_key[key]['label']}. Envie somente uma versão dessa base."
                    ),
                },
            )
        selected_parts[key] = part

    if not selected_parts:
        return (
            HTTPStatus.BAD_REQUEST,
            {"ok": False, "message": "Selecione ao menos um arquivo CSV para atualizar."},
        )

    upload_plan = []
    for key, part in selected_parts.items():
        data_file = data_file_by_key[key]
        content = part["content"]
        try:
            validate_uploaded_csv_headers(content, data_file)
        except ValueError as error:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(error)}

        if not part["filename"].lower().endswith(".csv"):
            return (
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "message": f"O arquivo {data_file['label']} deve estar em CSV."},
            )

        upload_plan.append(
            {
                "key": key,
                "label": data_file["label"],
                "target": data_file["path"],
                "filename": part["filename"],
                "content": content,
                "size": len(content),
            }
        )

    organization_data_dir(organization_id).mkdir(parents=True, exist_ok=True)
    temp_paths: list[Path] = []
    uploaded = []
    try:
        for item in upload_plan:
            target = item["target"]
            temp_path = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
            temp_path.write_bytes(item["content"])
            temp_paths.append(temp_path)
            item["temp_path"] = temp_path

        for item in upload_plan:
            if item["target"].is_file():
                version_dir = (
                    organization_data_dir(organization_id)
                    / ".versions"
                    / item["key"]
                )
                version_dir.mkdir(parents=True, exist_ok=True)
                version_name = (
                    utc_now().strftime("%Y%m%dT%H%M%S%fZ")
                    + "-"
                    + item["target"].name
                )
                shutil.copy2(item["target"], version_dir / version_name)
            os.replace(item["temp_path"], item["target"])
            uploaded.append(
                {
                    "key": item["key"],
                    "label": item["label"],
                    "file_name": relative_display(item["target"]),
                    "original_name": item["filename"],
                    "size": item["size"],
                }
            )
    finally:
        for temp_path in temp_paths:
            if temp_path.exists():
                temp_path.unlink()

    if organization_id is not None:
        with open_auth_db() as conn:
            conn.executemany(
                """
                INSERT INTO data_uploads (
                    organization_id, source_key, original_name, stored_name,
                    size, uploaded_by, data_upload
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(organization_id),
                        item["key"],
                        item["filename"],
                        relative_display(item["target"]),
                        item["size"],
                        uploaded_by,
                        utc_iso(),
                    )
                    for item in upload_plan
                ],
            )
            conn.commit()

    if not refresh_after_upload:
        pending_files = missing_files(organization_data_files(organization_id))
        return (
            HTTPStatus.OK,
            {
                "ok": True,
                "message": (
                    "Arquivo recebido e salvo com sucesso."
                    if not pending_files
                    else (
                        "Arquivo recebido e salvo. Bases obrigatórias pendentes: "
                        + ", ".join(pending_files)
                    )
                ),
                "uploaded": uploaded,
                "ready": False,
                "missing_files": pending_files,
                "sources": [],
            },
        )

    state = refresh_data(force_rebuild=True, organization_id=organization_id)
    missing = state.get("missing_files", [])
    return (
        HTTPStatus.OK,
        {
            "ok": True,
            "message": (
                "Arquivos enviados e base atualizada com sucesso."
                if state.get("ready")
                else (
                    "Arquivos salvos. Para liberar as consultas, envie também: "
                    + ", ".join(missing)
                )
            ),
            "uploaded": uploaded,
            "ready": bool(state.get("ready")),
            "missing_files": state.get("missing_files", []),
            "sources": state.get("sources", []),
        },
    )


def file_signature(data_files: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    signature = []
    for data_file in data_files or DATA_FILES:
        path = data_file["path"]
        item = {"path": relative_display(path), "exists": path.is_file()}
        if path.is_file():
            stat = path.stat()
            item.update({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
        signature.append(item)
    return signature


def missing_files(data_files: list[dict[str, Any]] | None = None) -> list[str]:
    return [
        relative_display(data_file["path"])
        for data_file in data_files or DATA_FILES
        if data_file.get("required", True) and not data_file["path"].is_file()
    ]


def database_is_current(
    db_path: Path | None = None,
    data_files: list[dict[str, Any]] | None = None,
) -> bool:
    target_db_path = db_path or DB_PATH
    selected_data_files = data_files or DATA_FILES
    if not target_db_path.is_file():
        return False
    try:
        with closing(sqlite3.connect(target_db_path, timeout=DB_TIMEOUT_SECONDS)) as conn:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'file_signature'"
            ).fetchone()
            if not row:
                return False
            return json.loads(row[0]) == file_signature(selected_data_files)
    except (sqlite3.Error, json.JSONDecodeError, OSError):
        return False


@contextmanager
def open_auth_db() -> Iterator[sqlite3.Connection]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(AUTH_DB_PATH, timeout=DB_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {DB_TIMEOUT_SECONDS * 1000}")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def initialize_auth_database() -> None:
    with open_auth_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS organizations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                slug TEXT NOT NULL COLLATE NOCASE UNIQUE,
                status TEXT NOT NULL DEFAULT 'ATIVA',
                data_criacao TEXT NOT NULL,
                criado_por INTEGER,
                logo_filename TEXT,
                logo_content_type TEXT,
                logo_atualizada_em TEXT,
                logo_atualizada_por INTEGER
            );

            CREATE TABLE IF NOT EXISTS equipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL COLLATE NOCASE,
                data_criacao TEXT NOT NULL,
                organization_id INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (organization_id) REFERENCES organizations(id),
                UNIQUE (organization_id, nome)
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome_completo TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                email_confirmado_em TEXT,
                senha_hash TEXT NOT NULL,
                perfil TEXT NOT NULL,
                status TEXT NOT NULL,
                data_criacao TEXT NOT NULL,
                data_aprovacao TEXT,
                aprovado_por INTEGER,
                data_bloqueio TEXT,
                data_cancelamento TEXT,
                ultimo_login TEXT,
                equipe_id INTEGER,
                gestor_id INTEGER,
                organization_id INTEGER NOT NULL DEFAULT 1,
                is_platform_admin INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (aprovado_por) REFERENCES users(id),
                FOREIGN KEY (equipe_id) REFERENCES equipes(id),
                FOREIGN KEY (gestor_id) REFERENCES users(id),
                FOREIGN KEY (organization_id) REFERENCES organizations(id)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                data_criacao TEXT NOT NULL,
                data_expiracao TEXT NOT NULL,
                ultimo_uso TEXT,
                ip TEXT,
                user_agent TEXT,
                ativo INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                data_criacao TEXT NOT NULL,
                data_expiracao TEXT NOT NULL,
                data_utilizacao TEXT,
                utilizado INTEGER NOT NULL DEFAULT 0,
                ip_solicitacao TEXT,
                user_agent TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS password_reset_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                ip_solicitacao TEXT,
                user_agent TEXT,
                data_criacao TEXT NOT NULL,
                aceito INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS email_verification_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                data_criacao TEXT NOT NULL,
                data_expiracao TEXT NOT NULL,
                data_utilizacao TEXT,
                utilizado INTEGER NOT NULL DEFAULT 0,
                ip_solicitacao TEXT,
                user_agent TEXT,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS email_verification_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                ip_solicitacao TEXT,
                user_agent TEXT,
                data_criacao TEXT NOT NULL,
                aceito INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                cnpj_key TEXT NOT NULL,
                cnpj_display TEXT NOT NULL,
                company_name TEXT,
                data_consulta TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                organization_id INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS search_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                cnpj_key TEXT NOT NULL,
                cnpj_display TEXT NOT NULL,
                company_name TEXT,
                data_consulta TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                organization_id INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS data_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                organization_id INTEGER NOT NULL,
                source_key TEXT NOT NULL,
                original_name TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                size INTEGER NOT NULL,
                uploaded_by INTEGER,
                data_upload TEXT NOT NULL,
                FOREIGN KEY (organization_id) REFERENCES organizations(id),
                FOREIGN KEY (uploaded_by) REFERENCES users(id)
            );

            CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
            CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);
            CREATE INDEX IF NOT EXISTS idx_sessions_hash ON sessions(token_hash);
            CREATE INDEX IF NOT EXISTS idx_reset_hash ON password_reset_tokens(token_hash);
            CREATE INDEX IF NOT EXISTS idx_reset_requests_email ON password_reset_requests(email, data_criacao);
            CREATE INDEX IF NOT EXISTS idx_reset_requests_ip ON password_reset_requests(ip_solicitacao, data_criacao);
            CREATE INDEX IF NOT EXISTS idx_email_verification_hash
                ON email_verification_tokens(token_hash);
            CREATE INDEX IF NOT EXISTS idx_email_verification_requests_email
                ON email_verification_requests(email, data_criacao);
            CREATE INDEX IF NOT EXISTS idx_email_verification_requests_ip
                ON email_verification_requests(ip_solicitacao, data_criacao);
            CREATE INDEX IF NOT EXISTS idx_search_history_user_date
                ON search_history(user_id, data_consulta);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_search_history_user_cnpj
                ON search_history(user_id, cnpj_key);
            CREATE INDEX IF NOT EXISTS idx_search_events_user_date
                ON search_events(user_id, data_consulta);
            CREATE INDEX IF NOT EXISTS idx_search_events_date
                ON search_events(data_consulta);
            CREATE INDEX IF NOT EXISTS idx_uploads_organization_date
                ON data_uploads(organization_id, data_upload);
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO organizations (id, nome, slug, status, data_criacao)
            VALUES (1, ?, ?, 'ATIVA', ?)
            """,
            (
                clean_cell(os.environ.get("DEFAULT_ORGANIZATION_NAME")) or "A7 Connect",
                DEFAULT_ORGANIZATION_SLUG,
                utc_iso(),
            ),
        )
        organization_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(organizations)")
        }
        for column_name, column_type in (
            ("logo_filename", "TEXT"),
            ("logo_content_type", "TEXT"),
            ("logo_atualizada_em", "TEXT"),
            ("logo_atualizada_por", "INTEGER"),
        ):
            if column_name not in organization_columns:
                conn.execute(
                    f"ALTER TABLE organizations ADD COLUMN {column_name} {column_type}"
                )
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "email_confirmado_em" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN email_confirmado_em TEXT")
            conn.execute(
                """
                UPDATE users
                SET email_confirmado_em = COALESCE(data_aprovacao, data_criacao, ?)
                """,
                (utc_iso(),),
            )
        if "equipe_id" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN equipe_id INTEGER REFERENCES equipes(id)")
        if "gestor_id" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN gestor_id INTEGER REFERENCES users(id)")
        if "organization_id" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN organization_id INTEGER NOT NULL DEFAULT 1")
        if "is_platform_admin" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN is_platform_admin INTEGER NOT NULL DEFAULT 0")
        team_columns = {row["name"] for row in conn.execute("PRAGMA table_info(equipes)")}
        if "organization_id" not in team_columns:
            conn.execute("ALTER TABLE equipes ADD COLUMN organization_id INTEGER NOT NULL DEFAULT 1")
        for table_name in ("search_history", "search_events"):
            columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})")}
            if "organization_id" not in columns:
                conn.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN organization_id INTEGER NOT NULL DEFAULT 1"
                )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_equipe ON users(equipe_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_gestor ON users(gestor_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_organization ON users(organization_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_equipes_organization ON equipes(organization_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_search_events_organization_date ON search_events(organization_id, data_consulta)")
        conn.execute("UPDATE users SET organization_id = 1 WHERE organization_id IS NULL")
        conn.execute("UPDATE equipes SET organization_id = 1 WHERE organization_id IS NULL")
        conn.execute("UPDATE search_history SET organization_id = 1 WHERE organization_id IS NULL")
        conn.execute("UPDATE search_events SET organization_id = 1 WHERE organization_id IS NULL")
        conn.commit()
        backfill_search_events(conn)
        ensure_initial_admin(conn)
        platform_admin_count = conn.execute(
            "SELECT COUNT(*) FROM users WHERE is_platform_admin = 1"
        ).fetchone()[0]
        if not platform_admin_count:
            first_admin = conn.execute(
                "SELECT id FROM users WHERE perfil = 'ADMIN' ORDER BY id LIMIT 1"
            ).fetchone()
            if first_admin:
                conn.execute(
                    "UPDATE users SET is_platform_admin = 1 WHERE id = ?",
                    (first_admin["id"],),
                )
                conn.commit()


def backfill_search_events(conn: sqlite3.Connection) -> None:
    events_count = conn.execute("SELECT COUNT(*) FROM search_events").fetchone()[0]
    if events_count:
        return

    conn.execute(
        """
        INSERT INTO search_events (
            user_id, cnpj_key, cnpj_display, company_name, data_consulta, total
        )
        SELECT user_id, cnpj_key, cnpj_display, company_name, data_consulta, total
        FROM search_history
        """
    )
    conn.commit()


def ensure_initial_admin(conn: sqlite3.Connection) -> None:
    total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if total_users:
        return

    name = clean_cell(os.environ.get("ADMIN_NAME")) or "Administrador A7 Connect"
    email = normalize_email(os.environ.get("ADMIN_EMAIL")) or "admin@a7connect.local"
    configured_password = str(os.environ.get("ADMIN_PASSWORD") or "")
    password = configured_password or secrets.token_urlsafe(18)
    now = utc_iso()
    conn.execute(
        """
        INSERT INTO users (
            nome_completo, email, email_confirmado_em, senha_hash, perfil, status, data_criacao,
            data_aprovacao, aprovado_por, organization_id, is_platform_admin
        ) VALUES (?, ?, ?, ?, 'ADMIN', 'ATIVO', ?, ?, NULL, 1, 1)
        """,
        (name, email, now, hash_password(password), now, now),
    )
    conn.commit()

    if not configured_password:
        credentials_path = CACHE_DIR / "admin_credentials.txt"
        credentials_path.write_text(
            "\n".join(
                [
                    "Credenciais iniciais do administrador A7 Connect",
                    "Altere a senha após o primeiro acesso.",
                    f"E-mail: {email}",
                    f"Senha: {password}",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        print(
            "Administrador inicial criado. "
            f"Credenciais em {relative_display(credentials_path)}"
        )


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS records;
        DROP TABLE IF EXISTS sources;
        DROP TABLE IF EXISTS metadata;

        CREATE TABLE records (
            id INTEGER PRIMARY KEY,
            source_key TEXT NOT NULL,
            source_label TEXT NOT NULL,
            row_number INTEGER NOT NULL,
            cnpj_key TEXT NOT NULL,
            cnpj_digits TEXT NOT NULL,
            cnpj_original TEXT NOT NULL,
            line_key TEXT NOT NULL,
            cliente TEXT,
            payload_json TEXT NOT NULL
        );

        CREATE TABLE sources (
            source_key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            file_name TEXT NOT NULL,
            row_count INTEGER NOT NULL,
            indexed_count INTEGER NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL
        );

        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def rebuild_database(
    db_path: Path | None = None,
    data_files: list[dict[str, Any]] | None = None,
) -> None:
    target_db_path = db_path or DB_PATH
    selected_data_files = data_files or DATA_FILES
    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target_db_path.with_suffix(".tmp")
    if temp_path.exists():
        temp_path.unlink()

    conn = sqlite3.connect(temp_path, timeout=DB_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        create_schema(conn)

        for data_file in selected_data_files:
            source_key = data_file["key"]
            source_label = data_file["label"]
            path = data_file["path"]
            if not path.is_file():
                continue
            row_count = 0
            indexed_count = 0
            batch: list[tuple[str, str, int, str, str, str, str, str, str]] = []

            for row_number, record in iter_csv_rows(path):
                row_count += 1
                original_cnpj = first_value(record, data_file["cnpj_columns"])
                digits = cnpj_digits(original_cnpj)
                key = cnpj_key(original_cnpj)
                if not key:
                    continue

                indexed_count += 1
                normalized_line = mobile_line_key(
                    first_value(record, data_file.get("line_columns", []))
                )
                cliente = first_value(record, data_file["cliente_columns"])
                payload = {k: v for k, v in record.items() if clean_cell(v)}
                batch.append(
                    (
                        source_key,
                        source_label,
                        row_number,
                        key,
                        digits,
                        original_cnpj,
                        normalized_line,
                        cliente,
                        json.dumps(payload, ensure_ascii=False),
                    )
                )

                if len(batch) >= 5000:
                    conn.executemany(
                        """
                        INSERT INTO records (
                            source_key, source_label, row_number, cnpj_key,
                            cnpj_digits, cnpj_original, line_key, cliente, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch,
                    )
                    batch.clear()

            if batch:
                conn.executemany(
                    """
                    INSERT INTO records (
                        source_key, source_label, row_number, cnpj_key,
                        cnpj_digits, cnpj_original, line_key, cliente, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )

            stat = path.stat()
            conn.execute(
                """
                INSERT INTO sources (
                    source_key, label, file_name, row_count, indexed_count,
                    size, mtime_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    source_label,
                    relative_display(path),
                    row_count,
                    indexed_count,
                    stat.st_size,
                    stat.st_mtime_ns,
                ),
            )

        conn.execute("CREATE INDEX idx_records_cnpj ON records(cnpj_key)")
        conn.execute(
            "CREATE INDEX idx_records_source_cnpj ON records(source_key, cnpj_key)"
        )
        conn.execute(
            "CREATE INDEX idx_records_source_line ON records(source_key, line_key)"
        )
        conn.execute(
            "INSERT INTO metadata (key, value) VALUES ('file_signature', ?)",
            (json.dumps(file_signature(selected_data_files), ensure_ascii=False, sort_keys=True),),
        )
        conn.commit()
    finally:
        conn.close()

    os.replace(temp_path, target_db_path)


def load_sources(db_path: Path | None = None) -> list[dict[str, Any]]:
    target_db_path = db_path or DB_PATH
    with closing(sqlite3.connect(target_db_path, timeout=DB_TIMEOUT_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT source_key, label, file_name, row_count, indexed_count, size
            FROM sources
            ORDER BY label
            """
        ).fetchall()
        return [dict(row) for row in rows]


def load_cnpj_metrics(conn: sqlite3.Connection, key: str) -> dict[str, int]:
    mobile_lines = conn.execute(
        """
        SELECT COUNT(*)
        FROM records
        WHERE source_key = 'parque_movel'
          AND cnpj_key = ?
        """,
        (key,),
    ).fetchone()[0]

    fixed_rows = conn.execute(
        """
        SELECT row_number, payload_json
        FROM records
        WHERE source_key = 'parque_fixa'
          AND cnpj_key = ?
        """,
        (key,),
    ).fetchall()
    broadband_designators: set[str] = set()
    for row in fixed_rows:
        payload = json.loads(row["payload_json"])
        if is_dados_product(payload.get("DS_TIPO_PRODUTO")):
            broadband_designators.add(broadband_unique_key(payload, row["row_number"]))

    return {
        "mobile_lines": mobile_lines,
        "broadband_lines": len(broadband_designators),
    }


def load_company_name(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute(
        """
        SELECT cliente
        FROM records
        WHERE cnpj_key = ?
          AND cliente IS NOT NULL
          AND TRIM(cliente) <> ''
        ORDER BY
          CASE source_key
            WHEN 'mapa_parque' THEN 0
            WHEN 'parque_fixa' THEN 1
            WHEN 'parque_movel' THEN 2
            ELSE 3
          END,
          row_number
        LIMIT 1
        """,
        (key,),
    ).fetchone()
    return clean_cell(row["cliente"]) if row else ""


def load_client_profile(conn: sqlite3.Connection, key: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT payload_json
        FROM records
        WHERE source_key = 'mapa_parque'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    status = ""
    portfolio = ""
    posse = ""
    primeira_oferta = ""
    digital = ""
    fixa_basica = ""
    vivo_tech = ""
    avancada = ""
    movel = ""
    vvn = ""
    contact_manager = ""
    contact_email = ""
    contact_mobile = ""
    for row in rows:
        payload = json.loads(row["payload_json"])
        if not status:
            status = clean_cell(payload.get("SITUACAO_RECEITA"))
        if not portfolio:
            portfolio = clean_cell(payload.get("ADABASMOVEL"))
        if not posse:
            posse = clean_cell(payload.get("POSSE"))
        if not primeira_oferta:
            primeira_oferta = clean_cell(payload.get("PRIMEIRA_OFERTA"))
        if not digital:
            digital = clean_cell(payload.get("DIGITAL_1"))
        if not fixa_basica:
            fixa_basica = clean_cell(payload.get("FIXA_BASICA"))
        if not vivo_tech:
            vivo_tech = clean_cell(payload.get("VIVO_TECH"))
        if not avancada:
            avancada = clean_cell(payload.get("AVANCADOS"))
        if not movel:
            movel = clean_cell(payload.get("MOVEL"))
        if not vvn:
            vvn = clean_cell(payload.get("VVN"))
        if not contact_manager:
            contact_manager = clean_cell(payload.get("NM_CONTATO_SFA"))
        if not contact_email:
            contact_email = clean_cell(payload.get("EMAIL_CONTATO_PRINCIPAL_SFA"))
        if not contact_mobile:
            contact_mobile = clean_cell(payload.get("CELULAR_CONTATO_PRINCIPAL_SFA"))
        if (
            status
            and portfolio
            and posse
            and primeira_oferta
            and digital
            and fixa_basica
            and vivo_tech
            and avancada
            and movel
            and vvn
            and contact_manager
            and contact_email
            and contact_mobile
        ):
            break

    return {
        "status": status,
        "portfolio": portfolio,
        "posse": posse,
        "primeira_oferta": primeira_oferta,
        "digital": digital,
        "fixa_basica": fixa_basica,
        "vivo_tech": vivo_tech,
        "avancada": avancada,
        "movel": movel,
        "vvn": vvn,
        "contact_manager": contact_manager,
        "contact_email": contact_email,
        "contact_mobile": contact_mobile,
    }


def load_device_credit(conn: sqlite3.Connection, key: str) -> str:
    rows = conn.execute(
        """
        SELECT payload_json
        FROM records
        WHERE source_key = 'mapa_parque'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    for row in rows:
        payload = json.loads(row["payload_json"])
        credit = extract_brl_value(payload.get("APARELHOS"))
        if credit:
            return credit

    return "Sem crédito liberado"


def load_broadband_availability(conn: sqlite3.Connection, key: str) -> str:
    rows = conn.execute(
        """
        SELECT payload_json
        FROM records
        WHERE source_key = 'mapa_parque'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    for row in rows:
        payload = json.loads(row["payload_json"])
        availability = clean_cell(payload.get("DS_DISPONIBILIDADE"))
        if availability:
            return availability

    return "Sem informação de disponibilidade"


def load_mobile_info(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT payload_json
        FROM records
        WHERE source_key = 'parque_movel'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    due_dates: list[str] = []
    invoice_amount = Decimal("0")
    contracted_internet = Decimal("0")
    m_ranges = {
        "m0_m16": 0,
        "m17": 0,
        "above_m17": 0,
    }

    for row in rows:
        payload = json.loads(row["payload_json"])
        due_date = clean_cell(payload.get("DT_VENC_FAT"))
        if due_date and due_date not in due_dates:
            due_dates.append(due_date)

        invoice_amount += parse_decimal(payload.get("FAT_MEDIO_03_MESES"))
        contracted_internet += parse_decimal(payload.get("QTD_GB_CONTRATADO_DADOS"))

        bucket = m_range_key(payload.get("M"))
        if bucket:
            m_ranges[bucket] += 1

    return {
        "invoice_due": ", ".join(due_dates),
        "invoice_amount": decimal_to_json_number(invoice_amount),
        "contracted_internet_gb": decimal_to_json_number(contracted_internet),
        "m_ranges": [
            {"label": "M0 A M16", "count": m_ranges["m0_m16"]},
            {"label": "M17", "count": m_ranges["m17"]},
            {"label": "ACIMA DE M17", "count": m_ranges["above_m17"]},
        ],
    }


def load_mobile_info_empty() -> dict[str, Any]:
    return {
        "invoice_due": "",
        "invoice_amount": 0,
        "contracted_internet_gb": 0,
        "m_ranges": [
            {"label": "M0 A M16", "count": 0},
            {"label": "M17", "count": 0},
            {"label": "ACIMA DE M17", "count": 0},
        ],
    }


def load_mobile_recommendations(
    conn: sqlite3.Connection,
    line_keys: list[str],
) -> dict[str, list[dict[str, str]]]:
    unique_keys = list(dict.fromkeys(key for key in line_keys if key))
    recommendations: dict[str, list[dict[str, str]]] = {}

    for start in range(0, len(unique_keys), 500):
        chunk = unique_keys[start : start + 500]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT line_key, payload_json
            FROM records
            WHERE source_key = 'recomendacao_movel'
              AND line_key IN ({placeholders})
            ORDER BY row_number
            """,
            chunk,
        ).fetchall()

        for row in rows:
            payload = json.loads(row["payload_json"])
            offers = []
            recommended_plan = clean_cell(payload.get("PLANO_RECOMENDADO"))
            upgraded_plan = clean_cell(payload.get("PLANO_RECOMENDADO_UP"))
            if recommended_plan:
                offers.append(
                    {"offer": "Plano recomendado", "plan": recommended_plan}
                )
            if upgraded_plan:
                offers.append(
                    {"offer": "Plano recomendado UP", "plan": upgraded_plan}
                )
            if offers:
                recommendations.setdefault(row["line_key"], offers)

    return recommendations


def load_mobile_detail(conn: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT row_number, line_key, payload_json
        FROM records
        WHERE source_key = 'parque_movel'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    recommendations = load_mobile_recommendations(
        conn,
        [clean_cell(row["line_key"]) for row in rows],
    )
    detail = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        line_key = clean_cell(row["line_key"]) or mobile_line_key(
            payload.get("NR_TELEFONE")
        )
        detail.append(
            {
                "row_number": row["row_number"],
                "line": clean_cell(payload.get("NR_TELEFONE")),
                "plan": clean_cell(payload.get("PLANO")),
                "m": clean_cell(payload.get("M")),
                "average_billing": decimal_to_json_number(
                    parse_decimal(payload.get("FAT_MEDIO_03_MESES"))
                ),
                "offers": recommendations.get(line_key, []),
            }
        )
    return detail


def load_fixed_recommendations(
    conn: sqlite3.Connection,
    key: str,
) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute(
        """
        SELECT row_number, payload_json
        FROM records
        WHERE source_key = 'recomendacao_fixa'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    accounts: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        account_number = clean_cell(payload.get("CONTA_COBRANCA"))
        recommendation = clean_cell(payload.get("RECOMENDACAO"))
        if not account_number or not recommendation:
            continue

        account = accounts.setdefault(account_number, {})
        offer = account.setdefault(
            recommendation,
            {
                "recommendation": recommendation,
                "offer_names": [],
                "plans": [],
                "recommendation_labels": [],
                "recommendation_total_decimal": Decimal("0"),
                "mobile_amount_decimal": Decimal("0"),
            },
        )

        offer_name = clean_cell(payload.get("DS_TIPO_PRECO"))
        if offer_name and offer_name not in offer["offer_names"]:
            offer["offer_names"].append(offer_name)

        plan = clean_cell(payload.get("PLANO"))
        if plan and plan not in offer["plans"]:
            offer["plans"].append(plan)

        label = recommendation_label(payload.get("DS_RECOMENDACAO"))
        if label and label not in offer["recommendation_labels"]:
            offer["recommendation_labels"].append(label)

        offer["recommendation_total_decimal"] += parse_decimal(
            payload.get("VL_RECOMENDACAO")
        )
        mobile_amount = parse_decimal(payload.get("VL_CONSUMO_MOVEL"))
        if mobile_amount > offer["mobile_amount_decimal"]:
            # The mobile amount repeats on every row of the same recommendation.
            offer["mobile_amount_decimal"] = mobile_amount

    result: dict[str, list[dict[str, Any]]] = {}
    for account_number, account_offers in accounts.items():
        result[account_number] = []
        for offer in account_offers.values():
            plans = list(offer["plans"])
            mobile_amount = offer["mobile_amount_decimal"]
            if mobile_amount > 0 and "Móvel" not in plans:
                plans.append("Móvel")

            total = offer["recommendation_total_decimal"] + mobile_amount
            result[account_number].append(
                {
                    "recommendation": offer["recommendation"],
                    "offer": " + ".join(offer["offer_names"]) or "-",
                    "plan": " + ".join(plans) or "-",
                    "recommendation_label": (
                        " + ".join(offer["recommendation_labels"]) or "-"
                    ),
                    "value": decimal_to_json_number(total),
                }
            )

    return result


def load_broadband_detail(conn: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
    fixed_recommendations = load_fixed_recommendations(conn, key)
    rows = conn.execute(
        """
        SELECT row_number, payload_json
        FROM records
        WHERE source_key = 'parque_fixa'
          AND cnpj_key = ?
        ORDER BY row_number
        """,
        (key,),
    ).fetchall()

    accounts: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        account_number = clean_cell(payload.get("CONTA_COBRANCA")) or "Sem conta"
        product = clean_cell(payload.get("DS_PRODUTO")) or "Sem produto"
        designator = clean_cell(payload.get("DESIGNADOR"))
        billing = parse_decimal(payload.get("VL_FAT_BRUTO"))
        account_m = clean_cell(payload.get("M"))
        address = clean_cell(payload.get("ENDERECO"))

        account = accounts.setdefault(
            account_number,
            {
                "account": account_number,
                "m": "",
                "addresses": [],
                "total_billing_decimal": Decimal("0"),
                "products": {},
            },
        )
        if not account["m"] and account_m:
            account["m"] = account_m
        if address and address not in account["addresses"]:
            account["addresses"].append(address)

        product_key = designator or f"__row_{row['row_number']}"
        product_row = account["products"].setdefault(
            product_key,
            {
                "designator": designator,
                "product_names": [],
                "billing_decimal": Decimal("0"),
            },
        )
        if product not in product_row["product_names"]:
            product_row["product_names"].append(product)

        product_row["billing_decimal"] += billing

    detail = []
    for account in accounts.values():
        products = []
        total_billing = Decimal("0")
        for product in account["products"].values():
            total_billing += product["billing_decimal"]
            products.append(
                {
                    "designator": product["designator"],
                    "product": " / ".join(product["product_names"]),
                    "billing": decimal_to_json_number(product["billing_decimal"]),
                }
            )

        detail.append(
            {
                "account": account["account"],
                "m": account["m"],
                "address": " / ".join(account["addresses"]),
                "total_billing": decimal_to_json_number(total_billing),
                "products": products,
                "offers": fixed_recommendations.get(account["account"], []),
            }
        )
    return detail


def query_detail(
    value: str,
    detail_type: str,
    db_path: Path | None = None,
) -> dict[str, Any]:
    key = cnpj_key(value)
    if not key:
        return {
            "query": value,
            "cnpj": "",
            "normalized": "",
            "type": detail_type,
            "company_name": "",
            "items": [],
            "message": "Informe um CNPJ valido.",
        }

    target_db_path = db_path or DB_PATH
    with closing(sqlite3.connect(target_db_path, timeout=DB_TIMEOUT_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        company_name = load_company_name(conn, key)
        if detail_type == "mobile":
            items = load_mobile_detail(conn, key)
        elif detail_type == "broadband":
            items = load_broadband_detail(conn, key)
        else:
            return {
                "query": value,
                "cnpj": format_cnpj_display(key),
                "normalized": key,
                "type": detail_type,
                "company_name": company_name,
                "items": [],
                "message": "Tipo de detalhamento invalido.",
            }

    return {
        "query": value,
        "cnpj": format_cnpj_display(key),
        "normalized": key,
        "type": detail_type,
        "company_name": company_name,
        "items": items,
    }


def initialize_data(
    force_rebuild: bool = False,
    organization_id: int | None = None,
) -> dict[str, Any]:
    data_dir = organization_data_dir(organization_id)
    data_files = organization_data_files(organization_id)
    db_path = organization_db_path(organization_id)
    data_dir.mkdir(parents=True, exist_ok=True)
    missing = missing_files(data_files)
    if missing:
        names = ", ".join(missing)
        prefix = "Arquivo ausente" if len(missing) == 1 else "Arquivos ausentes"
        return {
            "ready": False,
            "missing_files": missing,
            "sources": [],
            "message": f"{prefix}: {names}",
        }

    if force_rebuild or not database_is_current(db_path, data_files):
        rebuild_database(db_path, data_files)

    sources = load_sources(db_path)
    return {
        "ready": True,
        "missing_files": [],
        "sources": sources,
        "message": "Base carregada com sucesso.",
    }


def refresh_data(
    force_rebuild: bool = True,
    organization_id: int | None = None,
) -> dict[str, Any]:
    global APP_STATE
    state = initialize_data(
        force_rebuild=force_rebuild,
        organization_id=organization_id,
    )
    if organization_id in (None, 1):
        APP_STATE = state
    if organization_id is not None:
        APP_STATES[int(organization_id)] = state
    return state


def get_organization_state(organization_id: int) -> dict[str, Any]:
    organization_id = int(organization_id)
    with organization_data_lock(organization_id):
        state = APP_STATES.get(organization_id)
        if state is None:
            state = refresh_data(force_rebuild=False, organization_id=organization_id)
        return state


def query_cnpj(value: str, db_path: Path | None = None) -> dict[str, Any]:
    key = cnpj_key(value)
    if not key:
        return {
            "query": value,
            "cnpj": "",
            "total": 0,
            "company_name": "",
            "client_status": "",
            "client_portfolio": "",
            "offers": {
                "posse": "",
                "primeira_oferta": "",
                "digital": "",
                "fixa_basica": "",
                "vivo_tech": "",
                "avancada": "",
                "movel": "",
                "vvn": "",
            },
            "contacts": {
                "manager": "",
                "email": "",
                "mobile": "",
            },
            "device_credit": "",
            "broadband_availability": "",
            "mobile_info": load_mobile_info_empty(),
            "limited": False,
            "results": [],
            "message": "Informe um CNPJ valido.",
        }

    target_db_path = db_path or DB_PATH
    with closing(sqlite3.connect(target_db_path, timeout=DB_TIMEOUT_SECONDS)) as conn:
        conn.row_factory = sqlite3.Row
        metrics = load_cnpj_metrics(conn, key)
        company_name = load_company_name(conn, key)
        client_profile = load_client_profile(conn, key)
        device_credit = load_device_credit(conn, key)
        broadband_availability = load_broadband_availability(conn, key)
        mobile_info = load_mobile_info(conn, key)
        total = conn.execute(
            """
            SELECT COUNT(*)
            FROM records
            WHERE cnpj_key = ?
              AND source_key NOT IN ('recomendacao_fixa', 'recomendacao_movel')
            """,
            (key,),
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT source_key, source_label, row_number, cnpj_digits,
                   cnpj_original, cliente, payload_json
            FROM records
            WHERE cnpj_key = ?
              AND source_key NOT IN ('recomendacao_fixa', 'recomendacao_movel')
            ORDER BY source_label, row_number
            LIMIT ?
            """,
            (key, SEARCH_LIMIT + 1),
        ).fetchall()

    limited = len(rows) > SEARCH_LIMIT
    rows = rows[:SEARCH_LIMIT]
    results = []
    for row in rows:
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        results.append(result)

    return {
        "query": value,
        "cnpj": format_cnpj_display(key),
        "normalized": key,
        "total": total,
        "shown": len(results),
        "limited": limited,
        "message": "CNPJ não localizado." if total == 0 else "",
        "company_name": company_name,
        "client_status": client_profile["status"],
        "client_portfolio": client_profile["portfolio"],
        "offers": {
            "posse": client_profile["posse"],
            "primeira_oferta": client_profile["primeira_oferta"],
            "digital": client_profile["digital"],
            "fixa_basica": client_profile["fixa_basica"],
            "vivo_tech": client_profile["vivo_tech"],
            "avancada": client_profile["avancada"],
            "movel": client_profile["movel"],
            "vvn": client_profile["vvn"],
        },
        "contacts": {
            "manager": client_profile["contact_manager"],
            "email": client_profile["contact_email"],
            "mobile": client_profile["contact_mobile"],
        },
        "device_credit": device_credit,
        "broadband_availability": broadband_availability,
        "mobile_info": mobile_info,
        "metrics": metrics,
        "results": results,
    }


def pdf_text(value: Any) -> str:
    text = clean_cell(value)
    text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return text


def build_simple_pdf(lines: list[str], title: str = "Consulta Base A7 Connect") -> bytes:
    page_width = 595
    page_height = 842
    x = 48
    y = 790
    line_height = 15
    content_lines = ["BT", "/F1 11 Tf", f"{x} {y} Td"]
    first_line = True

    for raw_line in lines:
        wrapped = textwrap.wrap(clean_cell(raw_line), width=92) or [""]
        for line in wrapped:
            if first_line:
                content_lines.append(f"({pdf_text(line)}) Tj")
                first_line = False
            else:
                content_lines.append(f"0 -{line_height} Td")
                content_lines.append(f"({pdf_text(line)}) Tj")
        if raw_line == "":
            content_lines.append(f"0 -{line_height} Td")
    content_lines.append("ET")

    stream = "\n".join(content_lines).encode("cp1252", errors="replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ).encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
    ]

    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj)
        output.extend(b"\nendobj\n")

    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info << /Title ({pdf_text(title)}) >> >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("cp1252", errors="replace")
    )
    return bytes(output)


def build_cnpj_pdf(
    value: str,
    db_path: Path | None = None,
) -> tuple[HTTPStatus, bytes | dict[str, Any], str]:
    data = query_cnpj(value) if db_path is None else query_cnpj(value, db_path=db_path)
    if not data.get("total"):
        return HTTPStatus.NOT_FOUND, {"ok": False, "message": data.get("message") or "CNPJ não localizado."}, ""

    metrics = data.get("metrics") or {}
    mobile_info = data.get("mobile_info") or {}
    ranges = mobile_info.get("m_ranges") or []
    range_lines = [
        f"{item.get('label', '-')}: {item.get('count', 0)}"
        for item in ranges
    ]

    lines = [
        "A7 Connect - Consulta Base",
        f"Gerado em: {utc_now().astimezone().strftime('%d/%m/%Y %H:%M')}",
        "",
        "Cliente",
        f"Razão social: {data.get('company_name') or '-'}",
        f"CNPJ: {data.get('cnpj') or format_cnpj_display(data.get('normalized')) or '-'}",
        f"Status: {data.get('client_status') or '-'}",
        f"Carteira: {data.get('client_portfolio') or '-'}",
        f"Crédito de aparelho: {data.get('device_credit') or '-'}",
        f"Disponibilidade de BL: {data.get('broadband_availability') or '-'}",
        "",
        "Indicadores",
        f"Linhas móveis: {metrics.get('mobile_lines', 0)}",
        f"Banda larga: {metrics.get('broadband_lines', 0)}",
        f"Faturamento Móvel: {number_to_brl(mobile_info.get('invoice_amount'))}",
        f"Internet Móvel: {number_to_gb(mobile_info.get('contracted_internet_gb'))}",
        "",
        "Informações da móvel",
        f"Vencimento da fatura: {mobile_info.get('invoice_due') or '-'}",
        f"Valor da fatura: {number_to_brl(mobile_info.get('invoice_amount'))}",
        f"Internet contratada: {number_to_gb(mobile_info.get('contracted_internet_gb'))}",
        "",
        "Distribuição por fidelização",
        *range_lines,
    ]
    filename_digits = cnpj_digits(data.get("cnpj")) or "consulta"
    filename = f"consulta-cnpj-{filename_digits}.pdf"
    return HTTPStatus.OK, build_simple_pdf(lines, "Consulta por CNPJ"), filename


def fetch_user_by_email(conn: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM users WHERE email = ?",
        (normalize_email(email),),
    ).fetchone()


def fetch_user_by_id(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()


def fetch_organization_by_slug(
    conn: sqlite3.Connection,
    slug: Any,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM organizations WHERE slug = ?",
        (normalize_organization_slug(slug),),
    ).fetchone()


def organization_logo(
    organization_id: int,
) -> tuple[Path, str] | None:
    with open_auth_db() as conn:
        organization = conn.execute(
            """
            SELECT logo_filename, logo_content_type
            FROM organizations
            WHERE id = ? AND status = 'ATIVA'
            """,
            (int(organization_id),),
        ).fetchone()
    if not organization or not organization["logo_filename"]:
        return None
    filename = Path(organization["logo_filename"]).name
    path = organization_branding_dir(organization_id) / filename
    if not path.is_file():
        return None
    return path, organization["logo_content_type"] or "application/octet-stream"


def save_organization_logo(
    organization_id: int,
    uploaded_by: int,
    content: bytes,
    declared_content_type: Any = "",
) -> tuple[HTTPStatus, dict[str, Any]]:
    if not content:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Selecione uma imagem para a logo."}
    if len(content) > MAX_LOGO_UPLOAD_BYTES:
        limit_mb = MAX_LOGO_UPLOAD_BYTES // (1024 * 1024)
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {
            "ok": False,
            "message": f"A logo excede o limite de {limit_mb} MB.",
        }
    try:
        content_type, extension = detect_logo_image(content, declared_content_type)
    except ValueError as error:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(error)}

    with open_auth_db() as conn:
        authorized = conn.execute(
            """
            SELECT organizations.id
            FROM organizations
            JOIN users ON users.id = ?
            WHERE organizations.id = ?
              AND organizations.status = 'ATIVA'
              AND users.status = 'ATIVO'
              AND (
                    users.organization_id = organizations.id
                    AND users.perfil = 'ADMIN'
                    OR users.perfil = 'CONTROLE'
                    OR users.is_platform_admin = 1
              )
            """,
            (uploaded_by, int(organization_id)),
        ).fetchone()
    if not authorized:
        return HTTPStatus.FORBIDDEN, {
            "ok": False,
            "message": "Você não pode alterar a identidade visual desta empresa.",
        }

    branding_dir = organization_branding_dir(organization_id)
    branding_dir.mkdir(parents=True, exist_ok=True)
    filename = f"logo{extension}"
    target = branding_dir / filename
    temp_path = branding_dir / f".{filename}.{secrets.token_hex(8)}.tmp"
    try:
        temp_path.write_bytes(content)
        os.replace(temp_path, target)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    now = utc_iso()
    with open_auth_db() as conn:
        cursor = conn.execute(
            """
            UPDATE organizations
            SET logo_filename = ?, logo_content_type = ?,
                logo_atualizada_em = ?, logo_atualizada_por = ?
            WHERE id = ? AND status = 'ATIVA'
            """,
            (filename, content_type, now, uploaded_by, int(organization_id)),
        )
        if not cursor.rowcount:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Empresa não encontrada ou bloqueada."}
        conn.commit()
    return HTTPStatus.OK, {
        "ok": True,
        "message": "Logo da empresa atualizada com sucesso.",
        "logo_url": f"/api/branding/logo?organization_id={int(organization_id)}&v={time.time_ns()}",
        "content_type": content_type,
    }


def list_organizations() -> list[dict[str, Any]]:
    with open_auth_db() as conn:
        rows = conn.execute(
            """
            SELECT organizations.*,
                   COUNT(DISTINCT users.id) AS total_usuarios,
                   COUNT(DISTINCT CASE WHEN users.status = 'ATIVO' THEN users.id END) AS usuarios_ativos,
                   MAX(data_uploads.data_upload) AS ultimo_upload
            FROM organizations
            LEFT JOIN users ON users.organization_id = organizations.id
            LEFT JOIN data_uploads ON data_uploads.organization_id = organizations.id
            GROUP BY organizations.id
            ORDER BY organizations.nome COLLATE NOCASE
            """
        ).fetchall()
    return [
        {
            "id": row["id"],
            "nome": row["nome"],
            "slug": row["slug"],
            "status": row["status"],
            "data_criacao": row["data_criacao"],
            "total_usuarios": row["total_usuarios"],
            "usuarios_ativos": row["usuarios_ativos"] or 0,
            "ultimo_upload": row["ultimo_upload"] or "",
            "has_logo": bool(row["logo_filename"]),
            "registration_url": f"/cadastro?empresa={row['slug']}",
            "login_url": f"/login?empresa={row['slug']}",
        }
        for row in rows
    ]


def list_public_organizations() -> list[dict[str, str]]:
    """Return only active organizations that can receive registration requests."""
    with open_auth_db() as conn:
        rows = conn.execute(
            """
            SELECT nome, slug
            FROM organizations
            WHERE status = 'ATIVA'
            ORDER BY nome COLLATE NOCASE
            """
        ).fetchall()
    return [{"nome": row["nome"], "slug": row["slug"]} for row in rows]


def list_report_organizations() -> list[dict[str, Any]]:
    return [
        {
            "id": item["id"],
            "nome": item["nome"],
            "slug": item["slug"],
            "status": item["status"],
        }
        for item in list_organizations()
    ]


def resolve_admin_organization_id(
    admin_user: dict[str, Any],
    requested_organization_id: Any = None,
) -> tuple[HTTPStatus, int | None, dict[str, Any] | None]:
    """Resolve the company an admin operation may manage.

    Company administrators are always pinned to their own organization. The
    global Controle profile may select any existing organization explicitly.
    """
    own_organization_id = admin_user.get("organization_id")
    if not is_control_user(admin_user):
        return HTTPStatus.OK, int(own_organization_id), None

    raw_id = requested_organization_id
    if raw_id in (None, ""):
        return HTTPStatus.OK, int(own_organization_id), None
    try:
        organization_id = int(raw_id)
    except (TypeError, ValueError):
        return HTTPStatus.BAD_REQUEST, None, {"ok": False, "message": "Empresa inválida."}

    with open_auth_db() as conn:
        organization = conn.execute(
            "SELECT id, nome, slug, status FROM organizations WHERE id = ?",
            (organization_id,),
        ).fetchone()
    if not organization:
        return HTTPStatus.NOT_FOUND, None, {"ok": False, "message": "Empresa não encontrada."}
    return HTTPStatus.OK, organization_id, None


def create_organization(
    platform_user: dict[str, Any],
    data: dict[str, Any],
) -> tuple[HTTPStatus, dict[str, Any]]:
    if not is_control_user(platform_user):
        return HTTPStatus.FORBIDDEN, {"ok": False, "message": "Acesso restrito ao administrador da plataforma."}

    name = clean_cell(data.get("nome"))
    slug = normalize_organization_slug(data.get("slug") or name)
    admin_name = clean_cell(data.get("admin_nome"))
    admin_email = normalize_email(data.get("admin_email"))
    admin_password = str(data.get("admin_senha") or "")
    if len(name) < 2 or len(name) > 120:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Informe o nome da empresa entre 2 e 120 caracteres."}
    if len(slug) < 2:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Informe um código de empresa válido."}
    if not admin_name:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Informe o nome do administrador da empresa."}
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", admin_email):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Informe um e-mail válido para o administrador."}
    password_error = validate_password_strength(admin_password)
    if password_error:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": password_error}

    now = utc_iso()
    with open_auth_db() as conn:
        try:
            cursor = conn.execute(
                """
                INSERT INTO organizations (nome, slug, status, data_criacao, criado_por)
                VALUES (?, ?, 'ATIVA', ?, ?)
                """,
                (name, slug, now, platform_user["id"]),
            )
            organization_id = int(cursor.lastrowid)
            user_cursor = conn.execute(
                """
                INSERT INTO users (
                    nome_completo, email, email_confirmado_em, senha_hash, perfil, status,
                    data_criacao, data_aprovacao, aprovado_por, organization_id
                ) VALUES (?, ?, ?, ?, 'ADMIN', 'ATIVO', ?, ?, ?, ?)
                """,
                (
                    admin_name,
                    admin_email,
                    now,
                    hash_password(admin_password),
                    now,
                    now,
                    platform_user["id"],
                    organization_id,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError as error:
            message = "O código da empresa ou o e-mail do administrador já está em uso."
            print(f"Falha de integridade ao criar empresa: {error}")
            return HTTPStatus.CONFLICT, {"ok": False, "message": message}

    APP_STATES.pop(organization_id, None)
    return HTTPStatus.CREATED, {
        "ok": True,
        "message": "Empresa e administrador criados com sucesso.",
        "organization": {
            "id": organization_id,
            "nome": name,
            "slug": slug,
            "status": "ATIVA",
            "registration_url": f"/cadastro?empresa={slug}",
        },
        "admin": {"id": user_cursor.lastrowid, "nome_completo": admin_name, "email": admin_email},
    }


def update_organization_status(
    platform_user: dict[str, Any],
    organization_id: int,
    status: Any,
) -> tuple[HTTPStatus, dict[str, Any]]:
    if not is_control_user(platform_user):
        return HTTPStatus.FORBIDDEN, {"ok": False, "message": "Acesso restrito ao administrador da plataforma."}
    normalized_status = clean_cell(status).upper()
    if normalized_status not in {"ATIVA", "BLOQUEADA"}:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Status de empresa inválido."}
    if organization_id == platform_user.get("organization_id") and normalized_status == "BLOQUEADA":
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Não é possível bloquear a empresa da sua própria sessão."}
    with open_auth_db() as conn:
        cursor = conn.execute(
            "UPDATE organizations SET status = ? WHERE id = ?",
            (normalized_status, organization_id),
        )
        if not cursor.rowcount:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Empresa não encontrada."}
        if normalized_status == "BLOQUEADA":
            conn.execute(
                """
                UPDATE sessions SET ativo = 0
                WHERE user_id IN (SELECT id FROM users WHERE organization_id = ?)
                """,
                (organization_id,),
            )
        conn.commit()
    return HTTPStatus.OK, {"ok": True, "message": "Status da empresa atualizado com sucesso."}


def create_pending_user(
    data: dict[str, Any],
    ip: str,
    user_agent: str,
    base_url: str,
) -> tuple[bool, str]:
    name = clean_cell(data.get("nome_completo"))
    email = normalize_email(data.get("email"))
    password = str(data.get("senha") or "")
    confirmation = str(data.get("senha_confirmacao") or "")
    organization_slug = normalize_organization_slug(
        data.get("organization_slug") or data.get("empresa") or DEFAULT_ORGANIZATION_SLUG
    )

    if not name:
        return False, "Informe o nome completo."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return False, "Informe um e-mail válido."
    if password != confirmation:
        return False, "A confirmação de senha não confere."

    password_error = validate_password_strength(password)
    if password_error:
        return False, password_error

    try:
        with open_auth_db() as conn:
            organization = fetch_organization_by_slug(conn, organization_slug)
            if not organization or organization["status"] != "ATIVA":
                return False, "Empresa não encontrada ou indisponível. Confira o código informado."
            conn.execute(
                """
                INSERT INTO users (
                    nome_completo, email, senha_hash, perfil, status, data_criacao,
                    organization_id
                ) VALUES (?, ?, ?, 'USUARIO', 'PENDENTE_APROVACAO', ?, ?)
                """,
                (name, email, hash_password(password), utc_iso(), organization["id"]),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        return False, "Este e-mail já está cadastrado."

    request_email_verification(email, ip, user_agent, base_url)
    return (
        True,
        "Cadastro realizado. Enviamos um link de validação para o seu e-mail.",
    )


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    ip: str,
    user_agent: str,
) -> str:
    token = secrets.token_urlsafe(32)
    now = utc_now()
    expiration = now + timedelta(hours=SESSION_DURATION_HOURS)
    conn.execute(
        "UPDATE sessions SET ativo = 0 WHERE user_id = ? AND ativo = 1",
        (user_id,),
    )
    conn.execute(
        """
        INSERT INTO sessions (
            user_id, token_hash, data_criacao, data_expiracao,
            ultimo_uso, ip, user_agent, ativo
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            user_id,
            hash_token(token),
            utc_iso(now),
            utc_iso(expiration),
            utc_iso(now),
            ip,
            user_agent,
        ),
    )
    conn.execute(
        "UPDATE users SET ultimo_login = ? WHERE id = ?",
        (utc_iso(now), user_id),
    )
    conn.commit()
    return token


def authenticate_user(
    email: str,
    password: str,
    ip: str,
    user_agent: str,
) -> tuple[HTTPStatus, dict[str, Any], str | None]:
    with open_auth_db() as conn:
        user = fetch_user_by_email(conn, email)
        if not user or not verify_password(password, user["senha_hash"]):
            return HTTPStatus.UNAUTHORIZED, {"ok": False, "message": "E-mail ou senha inválidos."}, None

        organization = conn.execute(
            "SELECT nome, slug, status FROM organizations WHERE id = ?",
            (user["organization_id"],),
        ).fetchone()
        if not organization or organization["status"] != "ATIVA":
            return (
                HTTPStatus.FORBIDDEN,
                {"ok": False, "message": "A empresa está bloqueada ou indisponível."},
                None,
            )

        if not user["email_confirmado_em"]:
            return (
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "code": "EMAIL_NAO_CONFIRMADO",
                    "message": "Confirme seu e-mail antes de acessar o sistema.",
                },
                None,
            )

        status = user["status"]
        if status == "PENDENTE_APROVACAO":
            return (
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "message": "Seu cadastro ainda está aguardando aprovação do administrador.",
                },
                None,
            )
        if status == "BLOQUEADO":
            return (
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "message": "Seu acesso está temporariamente bloqueado. Entre em contato com o administrador.",
                },
                None,
            )
        if status == "CANCELADO":
            return (
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "message": "Seu cadastro foi cancelado. Entre em contato com o administrador.",
                },
                None,
            )
        if status != "ATIVO":
            return HTTPStatus.FORBIDDEN, {"ok": False, "message": "Usuário sem acesso ao sistema."}, None

        session_token = create_session(conn, user["id"], ip, user_agent)
        response = {
            "ok": True,
            "message": "Login realizado com sucesso.",
            "redirect": "/app",
            "user": {
                **public_user(user),
                "organization_name": organization["nome"],
                "organization_slug": organization["slug"],
            },
        }
        return HTTPStatus.OK, response, session_token


def lookup_session_user(token: str) -> dict[str, Any] | None:
    if not token:
        return None

    now_dt = utc_now()
    now = utc_iso(now_dt)
    session_cutoff = utc_iso(now_dt - timedelta(hours=SESSION_DURATION_HOURS))
    with open_auth_db() as conn:
        row = conn.execute(
            """
            SELECT u.*, COALESCE(e.nome, '') AS equipe_nome, s.id AS session_id,
                   o.nome AS organization_name, o.slug AS organization_slug,
                   o.status AS organization_status
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            JOIN organizations o ON o.id = u.organization_id
            LEFT JOIN equipes e ON e.id = u.equipe_id
            WHERE s.token_hash = ?
              AND s.ativo = 1
              AND s.data_expiracao > ?
              AND s.data_criacao > ?
            """,
            (hash_token(token), now, session_cutoff),
        ).fetchone()
        if not row:
            return None
        if (
            row["status"] != "ATIVO"
            or not row["email_confirmado_em"]
            or row["organization_status"] != "ATIVA"
        ):
            conn.execute(
                "UPDATE sessions SET ativo = 0 WHERE id = ?",
                (row["session_id"],),
            )
            conn.commit()
            return None
        conn.execute(
            "UPDATE sessions SET ultimo_uso = ? WHERE id = ?",
            (now, row["session_id"]),
        )
        conn.commit()
        return {
            "id": row["id"],
            "nome_completo": row["nome_completo"],
            "email": row["email"],
            "perfil": row["perfil"],
            "status": row["status"],
            "equipe_id": row["equipe_id"],
            "equipe_nome": row["equipe_nome"],
            "organization_id": row["organization_id"],
            "organization_name": row["organization_name"],
            "organization_slug": row["organization_slug"],
            "is_platform_admin": bool(row["is_platform_admin"]),
        }


def logout_session(token: str) -> None:
    if not token:
        return
    with open_auth_db() as conn:
        conn.execute(
            "UPDATE sessions SET ativo = 0 WHERE token_hash = ?",
            (hash_token(token),),
        )
        conn.commit()


def list_users(
    search: str = "",
    status: str = "",
    organization_id: int | None = None,
) -> list[dict[str, Any]]:
    query = """
        SELECT users.*, COALESCE(equipes.nome, '') AS equipe_nome,
               COALESCE(gestores.nome_completo, '') AS gestor_nome
        FROM users
        LEFT JOIN equipes ON equipes.id = users.equipe_id
        LEFT JOIN users AS gestores ON gestores.id = users.gestor_id
        WHERE 1 = 1
    """
    params: list[Any] = []
    search_value = clean_cell(search)
    status_value = clean_cell(status).upper()

    if organization_id is not None:
        query += " AND users.organization_id = ?"
        params.append(int(organization_id))

    if search_value:
        query += " AND (users.nome_completo LIKE ? OR users.email LIKE ?)"
        like = f"%{search_value}%"
        params.extend([like, like])
    if status_value in AUTH_STATUSES:
        query += " AND users.status = ?"
        params.append(status_value)

    query += " ORDER BY users.data_criacao DESC, users.id DESC"
    with open_auth_db() as conn:
        rows = conn.execute(query, params).fetchall()
        return [public_user(row) for row in rows]


def list_teams(organization_id: int | None = None) -> list[dict[str, Any]]:
    with open_auth_db() as conn:
        where = "WHERE equipes.organization_id = ?" if organization_id is not None else ""
        params = (int(organization_id),) if organization_id is not None else ()
        rows = conn.execute(
            f"""SELECT equipes.id, equipes.nome, COUNT(users.id) AS total_membros
               FROM equipes LEFT JOIN users ON users.equipe_id = equipes.id
               {where}
               GROUP BY equipes.id, equipes.nome ORDER BY equipes.nome COLLATE NOCASE""",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def list_managers(organization_id: int | None = None) -> list[dict[str, Any]]:
    with open_auth_db() as conn:
        organization_filter = " AND organization_id = ?" if organization_id is not None else ""
        params = (int(organization_id),) if organization_id is not None else ()
        rows = conn.execute(
            f"""
            SELECT id, nome_completo, email, status
            FROM users
            WHERE perfil = 'GESTOR' AND status != 'CANCELADO'
            {organization_filter}
            ORDER BY nome_completo COLLATE NOCASE
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def create_team(
    name: Any,
    organization_id: int | None = None,
) -> tuple[HTTPStatus, dict[str, Any]]:
    team_name = clean_cell(name)
    if len(team_name) < 2 or len(team_name) > 80:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Informe um nome de equipe entre 2 e 80 caracteres."}
    with open_auth_db() as conn:
        try:
            cursor = conn.execute(
                "INSERT INTO equipes (nome, data_criacao, organization_id) VALUES (?, ?, ?)",
                (team_name, utc_iso(), int(organization_id or 1)),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            return HTTPStatus.CONFLICT, {"ok": False, "message": "Já existe uma equipe com esse nome."}
    return HTTPStatus.CREATED, {"ok": True, "message": "Equipe criada com sucesso.", "team": {"id": cursor.lastrowid, "nome": team_name, "total_membros": 0}}


def assign_user_team(
    user_id: int,
    team_id: int | None,
    organization_id: int | None = None,
) -> tuple[HTTPStatus, dict[str, Any]]:
    with open_auth_db() as conn:
        user = fetch_user_by_id(conn, user_id)
        if not user:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if organization_id is not None and user["organization_id"] != int(organization_id):
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if user["perfil"] == "SUPERVISOR" and team_id is None:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "O supervisor precisa permanecer vinculado a uma equipe.",
            }
        if team_id is not None:
            team = conn.execute(
                "SELECT id, organization_id FROM equipes WHERE id = ?",
                (team_id,),
            ).fetchone()
            if not team or team["organization_id"] != user["organization_id"]:
                return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Equipe não encontrada."}
        conn.execute("UPDATE users SET equipe_id = ? WHERE id = ?", (team_id, user_id))
        conn.commit()
    return HTTPStatus.OK, {"ok": True, "message": "Equipe do usuário atualizada com sucesso."}


def assign_user_manager(
    user_id: int,
    manager_id: int | None,
    organization_id: int | None = None,
) -> tuple[HTTPStatus, dict[str, Any]]:
    with open_auth_db() as conn:
        user = fetch_user_by_id(conn, user_id)
        if not user:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if organization_id is not None and user["organization_id"] != int(organization_id):
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if user["perfil"] != "SUPERVISOR":
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "Somente supervisores podem ser vinculados a um gestor.",
            }
        if manager_id is not None:
            manager = fetch_user_by_id(conn, manager_id)
            if not manager or manager["perfil"] != "GESTOR":
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "Selecione um usuário com perfil de gestor.",
                }
            if manager["organization_id"] != user["organization_id"]:
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "O gestor precisa pertencer à mesma empresa do supervisor.",
                }
            if manager["status"] == "CANCELADO":
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "Não é possível vincular um supervisor a um gestor cancelado.",
                }
        conn.execute("UPDATE users SET gestor_id = ? WHERE id = ?", (manager_id, user_id))
        conn.commit()
    message = (
        "Gestor do supervisor atualizado com sucesso."
        if manager_id is not None
        else "Supervisor removido da gestão com sucesso."
    )
    return HTTPStatus.OK, {"ok": True, "message": message}


def assign_user_profile(
    admin_user: dict[str, Any],
    user_id: int,
    profile: Any,
) -> tuple[HTTPStatus, dict[str, Any]]:
    normalized_profile = clean_cell(profile).upper()
    if normalized_profile == "CONTROLE" and not is_control_user(admin_user):
        return HTTPStatus.FORBIDDEN, {
            "ok": False,
            "message": "Somente o perfil Controle pode conceder acesso global.",
        }
    if normalized_profile not in AUTH_PROFILES:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Perfil inválido."}

    with open_auth_db() as conn:
        user = fetch_user_by_id(conn, user_id)
        if not user:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        admin_organization_id = admin_user.get("organization_id")
        if admin_organization_id is not None and user["organization_id"] != int(admin_organization_id):
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if user["id"] == admin_user["id"] and normalized_profile != "ADMIN":
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "Não é possível alterar o próprio perfil de administrador.",
            }
        if normalized_profile == "SUPERVISOR" and user["equipe_id"] is None:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "Vincule o usuário a uma equipe antes de torná-lo supervisor.",
            }
        if user["perfil"] == "GESTOR" and normalized_profile != "GESTOR":
            supervisors_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE gestor_id = ? AND perfil = 'SUPERVISOR'",
                (user_id,),
            ).fetchone()[0]
            if supervisors_count:
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "Reatribua os supervisores deste gestor antes de alterar seu perfil.",
                }
        if user["perfil"] == "ADMIN" and normalized_profile != "ADMIN":
            admin_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE perfil = 'ADMIN' AND organization_id = ?",
                (user["organization_id"],),
            ).fetchone()[0]
            if admin_count <= 1:
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "O sistema precisa manter ao menos um administrador.",
                }

        conn.execute(
            "UPDATE users SET perfil = ?, gestor_id = CASE WHEN ? = 'SUPERVISOR' THEN gestor_id ELSE NULL END WHERE id = ?",
            (normalized_profile, normalized_profile, user_id),
        )
        conn.commit()

    labels = {
        "CONTROLE": "Controle",
        "ADMIN": "Administrador",
        "GESTOR": "Gestor",
        "SUPERVISOR": "Supervisor",
        "USUARIO": "Usuário",
    }
    return HTTPStatus.OK, {
        "ok": True,
        "message": f"Perfil atualizado para {labels[normalized_profile]}.",
    }


def save_search_history(
    user_id: int,
    query_value: str,
    result: dict[str, Any],
    organization_id: int | None = None,
) -> None:
    key = cnpj_key(query_value)
    if not key:
        return

    display = (
        clean_cell(result.get("cnpj"))
        or format_cnpj_display(query_value)
        or format_cnpj_display(key)
    )
    company_name = clean_cell(result.get("company_name"))
    try:
        total = int(result.get("total") or 0)
    except (TypeError, ValueError):
        total = 0

    with open_auth_db() as conn:
        if organization_id is None:
            user_row = fetch_user_by_id(conn, user_id)
            if not user_row:
                return
            organization_id = int(user_row["organization_id"])
        now = utc_iso()
        conn.execute(
            """
            INSERT INTO search_events (
                user_id, cnpj_key, cnpj_display, company_name, data_consulta, total,
                organization_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, key, display, company_name, now, total, organization_id),
        )
        conn.execute(
            """
            INSERT INTO search_history (
                user_id, cnpj_key, cnpj_display, company_name, data_consulta, total,
                organization_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, cnpj_key) DO UPDATE SET
                cnpj_display = excluded.cnpj_display,
                company_name = excluded.company_name,
                data_consulta = excluded.data_consulta,
                total = excluded.total
            """,
            (user_id, key, display, company_name, now, total, organization_id),
        )
        conn.execute(
            """
            DELETE FROM search_history
            WHERE user_id = ?
              AND id NOT IN (
                  SELECT id
                  FROM search_history
                  WHERE user_id = ?
                  ORDER BY data_consulta DESC, id DESC
                  LIMIT 15
              )
            """,
            (user_id, user_id),
        )
        conn.commit()


def list_search_history(user_id: int) -> list[dict[str, Any]]:
    with open_auth_db() as conn:
        rows = conn.execute(
            """
            SELECT cnpj_key, cnpj_display, company_name, data_consulta, total
            FROM search_history
            WHERE user_id = ?
            ORDER BY data_consulta DESC, id DESC
            LIMIT 15
            """,
            (user_id,),
        ).fetchall()

    return [
        {
            "cnpj_key": row["cnpj_key"],
            "cnpj": format_cnpj_display(row["cnpj_display"] or row["cnpj_key"]),
            "company_name": row["company_name"] or "",
            "data_consulta": row["data_consulta"],
            "total": row["total"],
            "found": row["total"] > 0,
        }
        for row in rows
    ]


def manager_report_scope(
    manager_id: int,
    organization_id: int | None = None,
) -> dict[str, Any]:
    with open_auth_db() as conn:
        organization_filter = " AND users.organization_id = ?" if organization_id is not None else ""
        params: list[Any] = [manager_id]
        if organization_id is not None:
            params.append(int(organization_id))
        supervisors = conn.execute(
            f"""
            SELECT users.id, users.nome_completo, users.equipe_id,
                   COALESCE(equipes.nome, '') AS equipe_nome
            FROM users
            LEFT JOIN equipes ON equipes.id = users.equipe_id
            WHERE users.gestor_id = ? AND users.perfil = 'SUPERVISOR'
            {organization_filter}
            ORDER BY users.nome_completo COLLATE NOCASE
            """,
            params,
        ).fetchall()
    return {
        "team_ids": sorted({row["equipe_id"] for row in supervisors if row["equipe_id"] is not None}),
        "supervisors": [
            {
                "id": row["id"],
                "nome_completo": row["nome_completo"],
                "equipe_id": row["equipe_id"],
                "equipe_nome": row["equipe_nome"],
            }
            for row in supervisors
        ],
    }


def usage_ranking_report(
    team_id: int | None = None,
    team_name: str = "",
    *,
    team_ids: list[int] | None = None,
    manager_name: str = "",
    supervisors: list[dict[str, Any]] | None = None,
    filter_team_id: int | None = None,
    filter_user_id: int | None = None,
    organization_id: int | None = None,
    organization_options: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    zone = app_zoneinfo()
    now_utc = utc_now()
    now_local = now_utc.astimezone(zone)
    today = now_local.date()
    month_key = (now_local.year, now_local.month)

    with open_auth_db() as conn:
        users_select = """
            SELECT users.id, users.nome_completo, users.email, users.perfil,
                   users.status, users.ultimo_login,
                   users.equipe_id, COALESCE(equipes.nome, 'Sem equipe') AS equipe_nome
            FROM users LEFT JOIN equipes ON equipes.id = users.equipe_id
        """
        scoped_team_ids = team_ids if team_ids is not None else ([team_id] if team_id is not None else None)
        base_conditions: list[str] = []
        base_params: list[Any] = []
        if organization_id is not None:
            base_conditions.append("users.organization_id = ?")
            base_params.append(int(organization_id))
        if scoped_team_ids is not None:
            if scoped_team_ids:
                placeholders = ", ".join("?" for _ in scoped_team_ids)
                base_conditions.append(f"users.equipe_id IN ({placeholders})")
                base_params.extend(scoped_team_ids)
            else:
                base_conditions.append("0 = 1")

        base_where = " WHERE " + " AND ".join(base_conditions) if base_conditions else ""
        available_users = conn.execute(
            users_select + base_where + " ORDER BY nome_completo COLLATE NOCASE",
            base_params,
        ).fetchall()

        filter_conditions = list(base_conditions)
        filter_params = list(base_params)
        if filter_team_id is not None:
            filter_conditions.append("users.equipe_id = ?")
            filter_params.append(filter_team_id)
        if filter_user_id is not None:
            filter_conditions.append("users.id = ?")
            filter_params.append(filter_user_id)
        filter_where = " WHERE " + " AND ".join(filter_conditions) if filter_conditions else ""
        users = conn.execute(
            users_select + filter_where + " ORDER BY nome_completo COLLATE NOCASE",
            filter_params,
        ).fetchall()

        events_query = """
            SELECT search_events.user_id, search_events.cnpj_key,
                   search_events.cnpj_display, search_events.company_name,
                   search_events.data_consulta
            FROM search_events
            JOIN users ON users.id = search_events.user_id
        """
        events = conn.execute(events_query + filter_where, filter_params).fetchall()

    team_options_by_id = {
        user["equipe_id"]: {"id": user["equipe_id"], "nome": user["equipe_nome"]}
        for user in available_users
        if user["equipe_id"] is not None
    }
    team_options = sorted(
        team_options_by_id.values(),
        key=lambda item: item["nome"].casefold(),
    )
    user_options = [
        {
            "id": user["id"],
            "nome_completo": user["nome_completo"],
            "equipe_id": user["equipe_id"],
            "equipe_nome": user["equipe_nome"],
        }
        for user in available_users
    ]
    selected_team = next(
        (item for item in team_options if item["id"] == filter_team_id),
        None,
    )
    selected_user = next(
        (item for item in user_options if item["id"] == filter_user_id),
        None,
    )

    stats: dict[int, dict[str, Any]] = {}
    for user in users:
        stats[user["id"]] = {
            "user_id": user["id"],
            "nome_completo": user["nome_completo"],
            "email": user["email"],
            "perfil": user["perfil"],
            "status": user["status"],
            "equipe_id": user["equipe_id"],
            "equipe_nome": user["equipe_nome"],
            "consultas_diarias": 0,
            "consultas_mensais": 0,
            "consultas_totais": 0,
            "clientes_unicos_mes": 0,
            "_clientes_mes": set(),
            "ultima_consulta": "",
            "tempo_desde_ultima_consulta": "Nunca",
            "ultimo_login": user["ultimo_login"] or "",
            "tempo_desde_ultimo_login": elapsed_label(user["ultimo_login"], now_utc),
        }

    daily_counts: dict[str, int] = {}
    hourly_counts = {hour: 0 for hour in range(24)}
    monthly_clients: set[str] = set()
    active_monthly_users: set[int] = set()
    client_counts: dict[str, dict[str, Any]] = {}
    team_stats: dict[str, dict[str, Any]] = {}
    start_date = today - timedelta(days=13)

    for offset in range(14):
        day = start_date + timedelta(days=offset)
        daily_counts[day.isoformat()] = 0

    for event in events:
        user_stat = stats.get(event["user_id"])
        if not user_stat:
            continue

        event_dt = parse_iso_datetime(event["data_consulta"])
        if not event_dt:
            continue

        event_local = event_dt.astimezone(zone)
        user_stat["consultas_totais"] += 1
        if event_local.date() == today:
            user_stat["consultas_diarias"] += 1
        if (event_local.year, event_local.month) == month_key:
            user_stat["consultas_mensais"] += 1
            user_stat["_clientes_mes"].add(event["cnpj_key"])
            monthly_clients.add(event["cnpj_key"])
            active_monthly_users.add(event["user_id"])

        day_key = event_local.date().isoformat()
        if day_key in daily_counts:
            daily_counts[day_key] += 1
        hourly_counts[event_local.hour] += 1

        client_key = event["cnpj_key"]
        client = client_counts.setdefault(client_key, {
            "cnpj": format_cnpj_display(event["cnpj_display"] or client_key),
            "cliente": event["company_name"] or "Cliente não identificado",
            "consultas": 0,
            "usuarios": set(),
        })
        client["consultas"] += 1
        client["usuarios"].add(event["user_id"])

        current_last = parse_iso_datetime(user_stat["ultima_consulta"])
        if not current_last or event_dt > current_last:
            user_stat["ultima_consulta"] = event_dt.isoformat(timespec="seconds")

    items = list(stats.values())
    for item in items:
        item["clientes_unicos_mes"] = len(item.pop("_clientes_mes"))
        item["tempo_desde_ultima_consulta"] = elapsed_label(item["ultima_consulta"], now_utc)

        team = team_stats.setdefault(item["equipe_nome"], {
            "equipe": item["equipe_nome"], "consultas": 0, "consultas_mes": 0,
            "usuarios": 0, "usuarios_ativos_mes": 0,
        })
        team["consultas"] += item["consultas_totais"]
        team["consultas_mes"] += item["consultas_mensais"]
        team["usuarios"] += 1
        if item["consultas_mensais"]:
            team["usuarios_ativos_mes"] += 1

    items.sort(
        key=lambda item: (
            item["consultas_totais"],
            item["consultas_mensais"],
            item["consultas_diarias"],
            item["ultima_consulta"] or "",
        ),
        reverse=True,
    )

    for index, item in enumerate(items, start=1):
        item["posicao"] = index

    active_users = sum(1 for item in items if item["status"] == "ATIVO")
    active_users_month = sum(1 for user_id in active_monthly_users if stats[user_id]["status"] == "ATIVO")
    adoption = round(active_users_month * 100 / active_users, 1) if active_users else 0
    top_clients = sorted(client_counts.values(), key=lambda item: item["consultas"], reverse=True)[:8]
    for client in top_clients:
        client["usuarios"] = len(client["usuarios"])

    selected_organization = next(
        (item for item in (organization_options or []) if item["id"] == organization_id),
        None,
    )

    return {
        "ok": True,
        "scope": {
            "type": "manager" if team_ids is not None else ("team" if team_id is not None else "global"),
            "team_id": team_id,
            "team_name": team_name if team_id is not None else "",
            "manager_name": manager_name if team_ids is not None else "",
            "supervisors": supervisors or [],
        },
        "timezone": APP_TIMEZONE,
        "generated_at": utc_iso(now_utc),
        "filters": {
            "teams": team_options,
            "users": user_options,
            "selected_team_id": filter_team_id,
            "selected_team_name": selected_team["nome"] if selected_team else "",
            "selected_user_id": filter_user_id,
            "selected_user_name": selected_user["nome_completo"] if selected_user else "",
            "can_filter_organization": organization_options is not None,
            "organizations": organization_options or [],
            "selected_organization_id": organization_id,
            "selected_organization_name": selected_organization["nome"] if selected_organization else "",
        },
        "summary": {
            "usuarios": len(items),
            "usuarios_ativos": active_users,
            "usuarios_ativos_mes": active_users_month,
            "adocao_mensal": adoption,
            "clientes_unicos_mes": len(monthly_clients),
            "consultas_diarias": sum(item["consultas_diarias"] for item in items),
            "consultas_mensais": sum(item["consultas_mensais"] for item in items),
            "consultas_totais": sum(item["consultas_totais"] for item in items),
        },
        "daily_trend": [{"data": key, "consultas": value} for key, value in daily_counts.items()],
        "hourly_usage": [{"hora": hour, "consultas": hourly_counts[hour]} for hour in range(24)],
        "teams": sorted(team_stats.values(), key=lambda item: item["consultas_mes"], reverse=True),
        "top_clients": top_clients,
        "items": items,
    }


def update_user_status(
    admin_user: dict[str, Any],
    user_id: int,
    action: str,
) -> tuple[HTTPStatus, dict[str, Any]]:
    normalized_action = clean_cell(action).lower()
    now = utc_iso()

    with open_auth_db() as conn:
        user = fetch_user_by_id(conn, user_id)
        if not user:
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        admin_organization_id = admin_user.get("organization_id")
        if admin_organization_id is not None and user["organization_id"] != int(admin_organization_id):
            return HTTPStatus.NOT_FOUND, {"ok": False, "message": "Usuário não encontrado."}
        if user["id"] == admin_user["id"] and normalized_action in {"bloquear", "cancelar"}:
            return (
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "message": "Não é possível bloquear ou cancelar seu próprio usuário."},
            )
        if user["perfil"] == "GESTOR" and normalized_action == "cancelar":
            supervisors_count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE gestor_id = ? AND perfil = 'SUPERVISOR'",
                (user_id,),
            ).fetchone()[0]
            if supervisors_count:
                return HTTPStatus.BAD_REQUEST, {
                    "ok": False,
                    "message": "Reatribua os supervisores deste gestor antes de cancelar seu cadastro.",
                }

        if normalized_action == "aprovar":
            if user["status"] != "PENDENTE_APROVACAO":
                return (
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "message": "Somente usuários pendentes podem ser aprovados."},
                )
            if not user["email_confirmado_em"]:
                return (
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "message": "O usuário precisa confirmar o e-mail antes da aprovação.",
                    },
                )
            conn.execute(
                """
                UPDATE users
                SET status = 'ATIVO',
                    data_aprovacao = COALESCE(data_aprovacao, ?),
                    aprovado_por = COALESCE(aprovado_por, ?),
                    data_bloqueio = NULL,
                    data_cancelamento = NULL
                WHERE id = ?
                """,
                (now, admin_user["id"], user_id),
            )
            message = "Cadastro aprovado com sucesso."
        elif normalized_action == "bloquear":
            if user["status"] == "CANCELADO":
                return (
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "message": "Usuários cancelados não podem ser bloqueados."},
                )
            conn.execute(
                """
                UPDATE users
                SET status = 'BLOQUEADO',
                    data_bloqueio = ?,
                    data_cancelamento = NULL
                WHERE id = ?
                """,
                (now, user_id),
            )
            conn.execute("UPDATE sessions SET ativo = 0 WHERE user_id = ?", (user_id,))
            message = "Usuário bloqueado com sucesso."
        elif normalized_action == "reativar":
            conn.execute(
                """
                UPDATE users
                SET status = 'ATIVO',
                    data_bloqueio = NULL,
                    data_cancelamento = NULL,
                    data_aprovacao = COALESCE(data_aprovacao, ?),
                    aprovado_por = COALESCE(aprovado_por, ?)
                WHERE id = ?
                  AND status = 'BLOQUEADO'
                """,
                (now, admin_user["id"], user_id),
            )
            if conn.total_changes == 0:
                return (
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "message": "Somente usuários bloqueados podem ser reativados."},
                )
            message = "Usuário reativado com sucesso."
        elif normalized_action == "cancelar":
            conn.execute(
                """
                UPDATE users
                SET status = 'CANCELADO',
                    data_cancelamento = ?
                WHERE id = ?
                """,
                (now, user_id),
            )
            conn.execute("UPDATE sessions SET ativo = 0 WHERE user_id = ?", (user_id,))
            message = "Cadastro cancelado com sucesso."
        else:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Ação inválida."}

        conn.commit()
        return HTTPStatus.OK, {"ok": True, "message": message}


def is_reset_rate_limited(conn: sqlite3.Connection, email: str, ip: str) -> bool:
    cutoff = utc_iso(utc_now() - timedelta(seconds=PASSWORD_RESET_WINDOW_SECONDS))
    email_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM password_reset_requests
        WHERE email = ?
          AND data_criacao >= ?
        """,
        (email, cutoff),
    ).fetchone()[0]
    ip_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM password_reset_requests
        WHERE ip_solicitacao = ?
          AND data_criacao >= ?
        """,
        (ip, cutoff),
    ).fetchone()[0]
    return email_count >= PASSWORD_RESET_EMAIL_LIMIT or ip_count >= PASSWORD_RESET_IP_LIMIT


def build_reset_email_body(reset_link: str) -> str:
    return "\n".join(
        [
            "Olá, recebemos uma solicitação para redefinir sua senha.",
            "",
            "Clique no link abaixo para criar uma nova senha:",
            "",
            reset_link,
            "",
            "Este link é válido por 30 minutos.",
            "",
            "Caso você não tenha solicitado essa alteração, ignore este e-mail.",
        ]
    )


def send_transactional_email(
    email: str,
    subject: str,
    body: str,
    outbox_name: str,
) -> None:
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_from = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "no-reply@a7connect.local"

    if smtp_host:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = smtp_from
        message["To"] = email
        message.set_content(body)

        smtp_port = int(os.environ.get("SMTP_PORT", "587"))
        smtp_user = os.environ.get("SMTP_USER")
        smtp_password = os.environ.get("SMTP_PASSWORD")
        use_tls = os.environ.get("SMTP_TLS", "1") != "0"
        use_smtp_auth = os.environ.get("SMTP_AUTH", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as smtp:
            if use_tls:
                smtp.starttls()
            if use_smtp_auth and smtp_user and smtp_password:
                smtp.login(smtp_user, smtp_password)
            smtp.send_message(message)
        return

    outbox_dir = CACHE_DIR / outbox_name
    outbox_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{int(time.time())}-{secrets.token_hex(4)}.txt"
    (outbox_dir / file_name).write_text(
        "\n".join([f"Para: {email}", f"Assunto: {subject}", "", body]),
        encoding="utf-8",
    )


def send_password_reset_email(email: str, reset_link: str) -> None:
    send_transactional_email(
        email,
        "Redefinição de senha - A7 Connect",
        build_reset_email_body(reset_link),
        "password_reset_outbox",
    )


def is_email_verification_rate_limited(
    conn: sqlite3.Connection,
    email: str,
    ip: str,
) -> bool:
    cutoff = utc_iso(utc_now() - timedelta(seconds=EMAIL_VERIFICATION_WINDOW_SECONDS))
    email_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM email_verification_requests
        WHERE email = ? AND data_criacao >= ?
        """,
        (email, cutoff),
    ).fetchone()[0]
    ip_count = conn.execute(
        """
        SELECT COUNT(*)
        FROM email_verification_requests
        WHERE ip_solicitacao = ? AND data_criacao >= ?
        """,
        (ip, cutoff),
    ).fetchone()[0]
    return (
        email_count >= EMAIL_VERIFICATION_EMAIL_LIMIT
        or ip_count >= EMAIL_VERIFICATION_IP_LIMIT
    )


def build_email_verification_body(name: str, verification_link: str) -> str:
    first_name = clean_cell(name).split(" ", 1)[0] or "Olá"
    return "\n".join(
        [
            f"Olá, {first_name}!",
            "",
            "Confirme seu e-mail para validar o cadastro na A7 Connect:",
            "",
            verification_link,
            "",
            f"Este link é válido por {EMAIL_VERIFICATION_HOURS} horas.",
            "",
            "Depois da confirmação, seu cadastro seguirá para aprovação do administrador.",
            "Se você não criou esta conta, ignore este e-mail.",
        ]
    )


def send_email_verification_email(
    email: str,
    name: str,
    verification_link: str,
) -> None:
    send_transactional_email(
        email,
        "Confirme seu e-mail - A7 Connect",
        build_email_verification_body(name, verification_link),
        "email_verification_outbox",
    )


def request_email_verification(
    email: str,
    ip: str,
    user_agent: str,
    base_url: str,
) -> dict[str, Any]:
    normalized_email = normalize_email(email)
    with open_auth_db() as conn:
        limited = is_email_verification_rate_limited(conn, normalized_email, ip)
        conn.execute(
            """
            INSERT INTO email_verification_requests (
                email, ip_solicitacao, user_agent, data_criacao, aceito
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (normalized_email, ip, user_agent, utc_iso(), 0 if limited else 1),
        )

        if not limited:
            user = fetch_user_by_email(conn, normalized_email)
            if (
                user
                and user["status"] != "CANCELADO"
                and not user["email_confirmado_em"]
            ):
                now = utc_now()
                conn.execute(
                    """
                    UPDATE email_verification_tokens
                    SET utilizado = 1,
                        data_utilizacao = COALESCE(data_utilizacao, ?)
                    WHERE user_id = ? AND utilizado = 0
                    """,
                    (utc_iso(now), user["id"]),
                )
                raw_token = secrets.token_urlsafe(36)
                expires_at = now + timedelta(hours=EMAIL_VERIFICATION_HOURS)
                conn.execute(
                    """
                    INSERT INTO email_verification_tokens (
                        user_id, token_hash, data_criacao, data_expiracao,
                        utilizado, ip_solicitacao, user_agent
                    ) VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        user["id"],
                        hash_token(raw_token),
                        utc_iso(now),
                        utc_iso(expires_at),
                        ip,
                        user_agent,
                    ),
                )
                conn.commit()
                organization = conn.execute(
                    "SELECT slug FROM organizations WHERE id = ?",
                    (user["organization_id"],),
                ).fetchone()
                organization_query = (
                    f"&empresa={organization['slug']}" if organization else ""
                )
                verification_link = (
                    f"{base_url}/confirmar-email?token={raw_token}{organization_query}"
                )
                try:
                    send_email_verification_email(
                        normalized_email,
                        user["nome_completo"],
                        verification_link,
                    )
                except Exception as error:
                    print(f"Falha ao enviar e-mail de confirmação: {error}")
                return {"ok": True, "message": GENERIC_VERIFICATION_MESSAGE}

        conn.commit()
    return {"ok": True, "message": GENERIC_VERIFICATION_MESSAGE}


def confirm_email(token: Any) -> tuple[HTTPStatus, dict[str, Any]]:
    clean_token = clean_cell(token)
    if not clean_token:
        return HTTPStatus.BAD_REQUEST, {
            "ok": False,
            "message": "Link de confirmação inválido ou expirado.",
        }

    with open_auth_db() as conn:
        row = conn.execute(
            """
            SELECT evt.*, u.status, u.email_confirmado_em
            FROM email_verification_tokens evt
            JOIN users u ON u.id = evt.user_id
            WHERE evt.token_hash = ?
            """,
            (hash_token(clean_token),),
        ).fetchone()
        if row and row["email_confirmado_em"]:
            return HTTPStatus.OK, {
                "ok": True,
                "message": "Este e-mail já foi confirmado. Você pode voltar para o login.",
            }
        if (
            not row
            or row["utilizado"]
            or row["data_expiracao"] <= utc_iso()
            or row["status"] == "CANCELADO"
        ):
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "message": "Link de confirmação inválido ou expirado.",
            }

        now = utc_iso()
        conn.execute(
            "UPDATE users SET email_confirmado_em = ? WHERE id = ?",
            (now, row["user_id"]),
        )
        conn.execute(
            """
            UPDATE email_verification_tokens
            SET utilizado = 1, data_utilizacao = COALESCE(data_utilizacao, ?)
            WHERE user_id = ? AND utilizado = 0
            """,
            (now, row["user_id"]),
        )
        conn.commit()

    return HTTPStatus.OK, {
        "ok": True,
        "message": "E-mail confirmado com sucesso. Seu cadastro agora aguarda aprovação do administrador.",
    }


def request_password_reset(
    email: str,
    ip: str,
    user_agent: str,
    base_url: str,
) -> dict[str, Any]:
    normalized_email = normalize_email(email)
    with open_auth_db() as conn:
        limited = is_reset_rate_limited(conn, normalized_email, ip)
        conn.execute(
            """
            INSERT INTO password_reset_requests (
                email, ip_solicitacao, user_agent, data_criacao, aceito
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (normalized_email, ip, user_agent, utc_iso(), 0 if limited else 1),
        )

        if not limited:
            user = fetch_user_by_email(conn, normalized_email)
            if user and user["status"] != "CANCELADO":
                conn.execute(
                    """
                    UPDATE password_reset_tokens
                    SET utilizado = 1,
                        data_utilizacao = COALESCE(data_utilizacao, ?)
                    WHERE user_id = ?
                      AND utilizado = 0
                    """,
                    (utc_iso(), user["id"]),
                )
                raw_token = secrets.token_urlsafe(36)
                now = utc_now()
                expires_at = now + timedelta(minutes=PASSWORD_RESET_MINUTES)
                conn.execute(
                    """
                    INSERT INTO password_reset_tokens (
                        user_id, token_hash, data_criacao, data_expiracao,
                        utilizado, ip_solicitacao, user_agent
                    ) VALUES (?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        user["id"],
                        hash_token(raw_token),
                        utc_iso(now),
                        utc_iso(expires_at),
                        ip,
                        user_agent,
                    ),
                )
                conn.commit()
                organization = conn.execute(
                    "SELECT slug FROM organizations WHERE id = ?",
                    (user["organization_id"],),
                ).fetchone()
                organization_query = (
                    f"&empresa={organization['slug']}" if organization else ""
                )
                reset_link = (
                    f"{base_url}/redefinir-senha?token={raw_token}{organization_query}"
                )
                try:
                    send_password_reset_email(normalized_email, reset_link)
                except Exception as error:
                    print(f"Falha ao enviar e-mail de recuperação: {error}")
                return {"ok": True, "message": GENERIC_RESET_MESSAGE}

        conn.commit()
    return {"ok": True, "message": GENERIC_RESET_MESSAGE}


def reset_password(data: dict[str, Any]) -> tuple[HTTPStatus, dict[str, Any]]:
    token = clean_cell(data.get("token"))
    password = str(data.get("senha") or "")
    confirmation = str(data.get("senha_confirmacao") or "")

    if not token:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Token inválido ou expirado."}
    if password != confirmation:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "A confirmação de senha não confere."}
    password_error = validate_password_strength(password)
    if password_error:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "message": password_error}

    with open_auth_db() as conn:
        row = conn.execute(
            """
            SELECT prt.*, u.status
            FROM password_reset_tokens prt
            JOIN users u ON u.id = prt.user_id
            WHERE prt.token_hash = ?
              AND prt.utilizado = 0
              AND prt.data_expiracao > ?
            """,
            (hash_token(token), utc_iso()),
        ).fetchone()
        if not row or row["status"] == "CANCELADO":
            return HTTPStatus.BAD_REQUEST, {"ok": False, "message": "Token inválido ou expirado."}

        now = utc_iso()
        conn.execute(
            "UPDATE users SET senha_hash = ? WHERE id = ?",
            (hash_password(password), row["user_id"]),
        )
        conn.execute(
            """
            UPDATE password_reset_tokens
            SET utilizado = 1,
                data_utilizacao = ?
            WHERE user_id = ?
              AND utilizado = 0
            """,
            (now, row["user_id"]),
        )
        conn.execute("UPDATE sessions SET ativo = 0 WHERE user_id = ?", (row["user_id"],))
        conn.commit()

    return (
        HTTPStatus.OK,
        {"ok": True, "message": "Senha redefinida com sucesso. Faça login novamente."},
    )


class ConsultaHandler(SimpleHTTPRequestHandler):
    def get_cookie_value(self, name: str) -> str:
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return ""
        cookie = SimpleCookie()
        cookie.load(cookie_header)
        morsel = cookie.get(name)
        return morsel.value if morsel else ""

    def get_current_user(self) -> dict[str, Any] | None:
        return lookup_session_user(self.get_cookie_value(SESSION_COOKIE))

    def client_ip(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()
        return self.client_address[0]

    def user_agent(self) -> str:
        return self.headers.get("User-Agent", "")[:500]

    def request_proto(self) -> str:
        proto = self.headers.get("X-Forwarded-Proto") or "http"
        return proto.split(",", 1)[0].strip().lower()

    def should_use_secure_cookie(self) -> bool:
        return secure_cookie_enabled(SESSION_COOKIE_SECURE_MODE, self.request_proto())

    def base_url(self) -> str:
        if PUBLIC_BASE_URL:
            return PUBLIC_BASE_URL
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "127.0.0.1:8000"
        proto = self.request_proto()
        return f"{proto}://{host}".rstrip("/")

    def read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            data = {}
        return data if isinstance(data, dict) else {}

    def read_limited_body(self, max_bytes: int) -> tuple[HTTPStatus, str, bytes | None]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return HTTPStatus.BAD_REQUEST, "Tamanho do upload inválido.", None

        if length <= 0:
            return HTTPStatus.BAD_REQUEST, "Nenhum arquivo foi enviado.", None
        if length > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            return (
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"O upload excede o limite de {limit_mb} MB.",
                None,
            )

        body = self.rfile.read(length)
        if len(body) != length:
            return HTTPStatus.BAD_REQUEST, "Upload incompleto. Tente novamente.", None
        return HTTPStatus.OK, "", body

    def redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def set_session_cookie(self, token: str) -> None:
        max_age = SESSION_DURATION_HOURS * 60 * 60
        secure = "; Secure" if self.should_use_secure_cookie() else ""
        self.send_header(
            "Set-Cookie",
            (
                f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; "
                f"Path=/; Max-Age={max_age}{secure}"
            ),
        )

    def clear_session_cookie(self) -> None:
        secure = "; Secure" if self.should_use_secure_cookie() else ""
        self.send_header(
            "Set-Cookie",
            f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{secure}",
        )

    def send_auth_json(
        self,
        data: dict[str, Any],
        status: HTTPStatus = HTTPStatus.OK,
        session_token: str | None = None,
        clear_session: bool = False,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if session_token:
            self.set_session_cookie(session_token)
        if clear_session:
            self.clear_session_cookie()
        self.end_headers()
        self.wfile.write(body)

    def require_page_user(
        self,
        admin: bool = False,
        reports: bool = False,
        platform: bool = False,
    ) -> dict[str, Any] | None:
        user = self.get_current_user()
        if not user:
            self.redirect("/login")
            return None
        if admin and user["perfil"] != "ADMIN" and not is_control_user(user):
            self.send_error(HTTPStatus.FORBIDDEN)
            return None
        if reports and user["perfil"] not in REPORT_PROFILES:
            self.send_error(HTTPStatus.FORBIDDEN)
            return None
        if platform and not is_control_user(user):
            self.send_error(HTTPStatus.FORBIDDEN)
            return None
        return user

    def require_api_user(
        self,
        admin: bool = False,
        reports: bool = False,
        platform: bool = False,
    ) -> dict[str, Any] | None:
        user = self.get_current_user()
        if not user:
            self.send_json(
                {"ok": False, "message": "Sessão expirada. Faça login novamente."},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return None
        if admin and user["perfil"] != "ADMIN" and not is_control_user(user):
            self.send_json(
                {"ok": False, "message": "Acesso restrito ao administrador."},
                status=HTTPStatus.FORBIDDEN,
            )
            return None
        if reports and user["perfil"] not in REPORT_PROFILES:
            self.send_json(
                {"ok": False, "message": "Acesso restrito a administradores, gestores e supervisores."},
                status=HTTPStatus.FORBIDDEN,
            )
            return None
        if platform and not is_control_user(user):
            self.send_json(
                {"ok": False, "message": "Acesso restrito ao administrador da plataforma."},
                status=HTTPStatus.FORBIDDEN,
            )
            return None
        return user

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/index.html"}:
            target = "/app"
            if parsed.query:
                target = f"{target}?{parsed.query}"
            self.redirect(target if self.get_current_user() else "/login")
            return

        if parsed.path == "/app":
            if not self.require_page_user():
                return
            self.serve_static_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/detail.html":
            if not self.require_page_user():
                return
            self.serve_static_file(STATIC_DIR / "detail.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/historico":
            if not self.require_page_user():
                return
            self.serve_static_file(STATIC_DIR / "historico.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/login":
            if self.get_current_user():
                self.redirect("/app")
                return
            self.serve_static_file(STATIC_DIR / "login.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/cadastro":
            self.serve_static_file(STATIC_DIR / "cadastro.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/aguardando-aprovacao":
            self.serve_static_file(STATIC_DIR / "aguardando-aprovacao.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/verifique-email":
            self.serve_static_file(STATIC_DIR / "verifique-email.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/confirmar-email":
            self.serve_static_file(STATIC_DIR / "confirmar-email.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/esqueci-senha":
            self.serve_static_file(STATIC_DIR / "esqueci-senha.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/redefinir-senha":
            self.serve_static_file(STATIC_DIR / "redefinir-senha.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/admin/usuarios":
            if not self.require_page_user(admin=True):
                return
            self.serve_static_file(STATIC_DIR / "admin-users.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/admin/relatorios":
            if not self.require_page_user(reports=True):
                return
            self.serve_static_file(STATIC_DIR / "admin-reports.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/admin/empresas":
            if not self.require_page_user(platform=True):
                return
            self.serve_static_file(STATIC_DIR / "admin-organizations.html", "text/html; charset=utf-8")
            return

        if parsed.path == "/api/branding/logo":
            current_user = self.get_current_user()
            organization_id = int(current_user["organization_id"]) if current_user else None
            params = parse_qs(parsed.query)
            if current_user and is_control_user(current_user) and params.get("organization_id", [""])[0]:
                status, scoped_organization_id, error = resolve_admin_organization_id(
                    current_user,
                    params.get("organization_id", [""])[0],
                )
                if error:
                    self.send_json(error, status=status)
                    return
                organization_id = scoped_organization_id
            if organization_id is None:
                organization_slug = normalize_organization_slug(
                    params.get("empresa", [""])[0]
                )
                if organization_slug:
                    with open_auth_db() as conn:
                        organization = fetch_organization_by_slug(conn, organization_slug)
                    if organization and organization["status"] == "ATIVA":
                        organization_id = int(organization["id"])
            logo = organization_logo(organization_id) if organization_id is not None else None
            if logo:
                self.send_image(logo[0].read_bytes(), logo[1])
            else:
                fallback = STATIC_DIR / "assets" / "a7connect-logo.jpg"
                self.send_image(fallback.read_bytes(), "image/jpeg")
            return

        if parsed.path == "/api/public/organizations":
            self.send_json({"ok": True, "organizations": list_public_organizations()})
            return

        if parsed.path == "/api/auth/me":
            user = self.get_current_user()
            if not user:
                self.send_json({"ok": False, "user": None}, status=HTTPStatus.UNAUTHORIZED)
                return
            self.send_json({"ok": True, "user": user})
            return

        if parsed.path == "/api/admin/users":
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            params = parse_qs(parsed.query)
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                params.get("organization_id", [""])[0],
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            self.send_json(
                {
                    "ok": True,
                    "organization_id": organization_id,
                    "users": list_users(
                        params.get("search", [""])[0],
                        params.get("status", [""])[0],
                        organization_id,
                    ),
                    "managers": list_managers(organization_id),
                }
            )
            return

        if parsed.path == "/api/admin/teams":
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            params = parse_qs(parsed.query)
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                params.get("organization_id", [""])[0],
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            self.send_json({"ok": True, "organization_id": organization_id, "teams": list_teams(organization_id)})
            return

        if parsed.path == "/api/platform/organizations":
            platform_user = self.require_api_user(platform=True)
            if not platform_user:
                return
            self.send_json(
                {
                    "ok": True,
                    "organizations": list_organizations(),
                    "current_organization_id": platform_user["organization_id"],
                }
            )
            return

        if parsed.path == "/api/admin/reports/usage":
            user = self.require_api_user(reports=True)
            if not user:
                return
            params = parse_qs(parsed.query)
            try:
                raw_team_filter = params.get("team_id", [""])[0]
                raw_user_filter = params.get("user_id", [""])[0]
                raw_organization_filter = params.get("organization_id", [""])[0]
                filter_team_id = int(raw_team_filter) if raw_team_filter else None
                filter_user_id = int(raw_user_filter) if raw_user_filter else None
                filter_organization_id = int(raw_organization_filter) if raw_organization_filter else None
            except (TypeError, ValueError):
                self.send_json(
                    {"ok": False, "message": "Filtro de empresa, equipe ou usuário inválido."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            organization_options = list_report_organizations() if is_control_user(user) else None
            if organization_options is None:
                report_organization_id = user["organization_id"]
            else:
                valid_organization_ids = {item["id"] for item in organization_options}
                if filter_organization_id is not None and filter_organization_id not in valid_organization_ids:
                    self.send_json(
                        {"ok": False, "message": "Empresa inválida para o relatório."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                report_organization_id = filter_organization_id

            if user["perfil"] == "SUPERVISOR" and user["equipe_id"] is None:
                self.send_json(
                    {
                        "ok": False,
                        "message": "Seu perfil de supervisor ainda não está vinculado a uma equipe.",
                    },
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            if user["perfil"] == "SUPERVISOR":
                self.send_json(
                    usage_ranking_report(
                        team_id=user["equipe_id"],
                        team_name=user["equipe_nome"],
                        filter_team_id=filter_team_id,
                        filter_user_id=filter_user_id,
                        organization_id=report_organization_id,
                        organization_options=organization_options,
                    )
                )
                return
            if user["perfil"] == "GESTOR":
                scope = manager_report_scope(user["id"], user["organization_id"])
                self.send_json(
                    usage_ranking_report(
                        team_ids=scope["team_ids"],
                        manager_name=user["nome_completo"],
                        supervisors=scope["supervisors"],
                        filter_team_id=filter_team_id,
                        filter_user_id=filter_user_id,
                        organization_id=report_organization_id,
                        organization_options=organization_options,
                    )
                )
                return
            self.send_json(
                usage_ranking_report(
                    filter_team_id=filter_team_id,
                    filter_user_id=filter_user_id,
                    organization_id=report_organization_id,
                    organization_options=organization_options,
                )
            )
            return

        if parsed.path == "/api/status":
            user = self.require_api_user()
            if not user:
                return
            self.send_json(get_organization_state(user["organization_id"]))
            return

        if parsed.path == "/api/history":
            user = self.require_api_user()
            if not user:
                return
            self.send_json({"ok": True, "items": list_search_history(user["id"])})
            return

        if parsed.path == "/api/search":
            user = self.require_api_user()
            if not user:
                return
            state = get_organization_state(user["organization_id"])
            if not state.get("ready"):
                self.send_json(state, status=HTTPStatus.SERVICE_UNAVAILABLE)
                return

            params = parse_qs(parsed.query)
            cnpj = params.get("cnpj", [""])[0]
            result = query_cnpj(cnpj, organization_db_path(user["organization_id"]))
            save_search_history(user["id"], cnpj, result, user["organization_id"])
            self.send_json(result)
            return

        if parsed.path == "/api/detail":
            user = self.require_api_user()
            if not user:
                return
            state = get_organization_state(user["organization_id"])
            if not state.get("ready"):
                self.send_json(state, status=HTTPStatus.SERVICE_UNAVAILABLE)
                return

            params = parse_qs(parsed.query)
            cnpj = params.get("cnpj", [""])[0]
            detail_type = params.get("type", [""])[0]
            self.send_json(
                query_detail(
                    cnpj,
                    detail_type,
                    organization_db_path(user["organization_id"]),
                )
            )
            return

        if parsed.path == "/api/export/pdf":
            user = self.require_api_user()
            if not user:
                return
            state = get_organization_state(user["organization_id"])
            if not state.get("ready"):
                self.send_json(state, status=HTTPStatus.SERVICE_UNAVAILABLE)
                return

            params = parse_qs(parsed.query)
            cnpj = params.get("cnpj", [""])[0]
            status, payload, filename = build_cnpj_pdf(
                cnpj,
                organization_db_path(user["organization_id"]),
            )
            if isinstance(payload, dict):
                self.send_json(payload, status=status)
                return
            self.send_pdf(payload, filename)
            return

        if parsed.path.startswith("/static/"):
            target = (ROOT / parsed.path.lstrip("/")).resolve()
            if not target.is_relative_to(STATIC_DIR):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content_type = {
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
                ".webp": "image/webp",
                ".svg": "image/svg+xml",
                ".ico": "image/x-icon",
            }.get(target.suffix.lower(), "application/octet-stream")
            self.serve_static_file(target, content_type)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/admin/branding/logo":
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            requested_organization_id = parse_qs(parsed.query).get("organization_id", [""])[0]
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                requested_organization_id,
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            status, message, body = self.read_limited_body(MAX_LOGO_UPLOAD_BYTES)
            if body is None:
                self.send_json({"ok": False, "message": message}, status=status)
                return
            with organization_data_lock(organization_id):
                response_status, response = save_organization_logo(
                    organization_id,
                    admin_user["id"],
                    body,
                    self.headers.get("Content-Type", ""),
                )
            self.send_json(response, status=response_status)
            return

        if parsed.path == "/api/admin/data/upload":
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            params = parse_qs(parsed.query)
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                params.get("organization_id", [""])[0],
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return

            status, message, body = self.read_limited_body(MAX_UPLOAD_BYTES)
            if body is None:
                self.send_json({"ok": False, "message": message}, status=status)
                return

            try:
                parts = parse_multipart_form(self.headers.get("Content-Type", ""), body)
                refresh_value = clean_cell(params.get("refresh", ["1"])[0]).lower()
                refresh_after_upload = refresh_value not in {"0", "false", "nao", "não"}
                with organization_data_lock(organization_id):
                    response_status, response = save_uploaded_data_files(
                        parts,
                        refresh_after_upload=refresh_after_upload,
                        organization_id=organization_id,
                        uploaded_by=admin_user["id"],
                    )
            except ValueError as error:
                self.send_json(
                    {"ok": False, "message": str(error)},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            except Exception as error:
                print(f"Falha ao atualizar CSVs: {error}")
                self.send_json(
                    {"ok": False, "message": "Não foi possível atualizar os arquivos da base."},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return

            self.send_json(response, status=response_status)
            return

        if parsed.path == "/api/auth/login":
            data = self.read_json_body()
            status, response, session_token = authenticate_user(
                normalize_email(data.get("email")),
                str(data.get("senha") or ""),
                self.client_ip(),
                self.user_agent(),
            )
            self.send_auth_json(response, status=status, session_token=session_token)
            return

        if parsed.path == "/api/auth/register":
            data = self.read_json_body()
            ok, message = create_pending_user(
                data,
                self.client_ip(),
                self.user_agent(),
                self.base_url(),
            )
            self.send_json(
                {"ok": ok, "message": message},
                status=HTTPStatus.CREATED if ok else HTTPStatus.BAD_REQUEST,
            )
            return

        if parsed.path == "/api/auth/email/confirm":
            data = self.read_json_body()
            status, response = confirm_email(data.get("token"))
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/auth/email/resend":
            data = self.read_json_body()
            response = request_email_verification(
                normalize_email(data.get("email")),
                self.client_ip(),
                self.user_agent(),
                self.base_url(),
            )
            self.send_json(response)
            return

        if parsed.path == "/api/auth/logout":
            logout_session(self.get_cookie_value(SESSION_COOKIE))
            self.send_auth_json(
                {"ok": True, "message": "Logout realizado com sucesso."},
                clear_session=True,
            )
            return

        if parsed.path == "/api/auth/password/forgot":
            data = self.read_json_body()
            response = request_password_reset(
                normalize_email(data.get("email")),
                self.client_ip(),
                self.user_agent(),
                self.base_url(),
            )
            self.send_json(response)
            return

        if parsed.path == "/api/auth/password/reset":
            data = self.read_json_body()
            status, response = reset_password(data)
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/data/refresh":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            with organization_data_lock(organization_id):
                state = refresh_data(
                    force_rebuild=bool(data.get("force")),
                    organization_id=organization_id,
                )
            response_status = HTTPStatus.OK if state.get("ready") else HTTPStatus.SERVICE_UNAVAILABLE
            self.send_json(
                {
                    "ok": bool(state.get("ready")),
                    "ready": bool(state.get("ready")),
                    "message": state.get("message", ""),
                    "missing_files": state.get("missing_files", []),
                    "sources": state.get("sources", []),
                },
                status=response_status,
            )
            return

        if parsed.path == "/api/admin/users/action":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            scoped_admin_user = {**admin_user, "organization_id": organization_id}
            try:
                user_id = int(data.get("user_id"))
            except (TypeError, ValueError):
                self.send_json(
                    {"ok": False, "message": "Usuário inválido."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            status, response = update_user_status(
                scoped_admin_user,
                user_id,
                str(data.get("action") or ""),
            )
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/admin/teams":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            status, response = create_team(data.get("nome"), organization_id)
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/admin/users/team":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            try:
                user_id = int(data.get("user_id"))
                raw_team_id = data.get("equipe_id")
                team_id = None if raw_team_id in (None, "") else int(raw_team_id)
            except (TypeError, ValueError):
                self.send_json({"ok": False, "message": "Usuário ou equipe inválida."}, status=HTTPStatus.BAD_REQUEST)
                return
            status, response = assign_user_team(
                user_id,
                team_id,
                organization_id,
            )
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/admin/users/profile":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            scoped_admin_user = {**admin_user, "organization_id": organization_id}
            try:
                user_id = int(data.get("user_id"))
            except (TypeError, ValueError):
                self.send_json(
                    {"ok": False, "message": "Usuário inválido."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            status, response = assign_user_profile(scoped_admin_user, user_id, data.get("perfil"))
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/admin/users/manager":
            data = self.read_json_body()
            admin_user = self.require_api_user(admin=True)
            if not admin_user:
                return
            scope_status, organization_id, scope_error = resolve_admin_organization_id(
                admin_user,
                data.get("organization_id"),
            )
            if scope_error:
                self.send_json(scope_error, status=scope_status)
                return
            try:
                user_id = int(data.get("user_id"))
                raw_manager_id = data.get("gestor_id")
                manager_id = None if raw_manager_id in (None, "") else int(raw_manager_id)
            except (TypeError, ValueError):
                self.send_json(
                    {"ok": False, "message": "Usuário ou gestor inválido."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            status, response = assign_user_manager(
                user_id,
                manager_id,
                organization_id,
            )
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/platform/organizations":
            data = self.read_json_body()
            platform_user = self.require_api_user(platform=True)
            if not platform_user:
                return
            status, response = create_organization(platform_user, data)
            self.send_json(response, status=status)
            return

        if parsed.path == "/api/platform/organizations/status":
            data = self.read_json_body()
            platform_user = self.require_api_user(platform=True)
            if not platform_user:
                return
            try:
                organization_id = int(data.get("organization_id"))
            except (TypeError, ValueError):
                self.send_json(
                    {"ok": False, "message": "Empresa inválida."},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            status, response = update_organization_status(
                platform_user,
                organization_id,
                data.get("status"),
            )
            self.send_json(response, status=status)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def send_json(self, data: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_pdf(self, body: bytes, filename: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_image(self, body: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=60")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def serve_static_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        body = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        message = format % args
        message = re.sub(r"(token=)[^&\s]+", r"\1[redacted]", message)
        print(f"{self.address_string()} - {message}")


def run() -> None:
    global APP_STATE

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))

    initialize_auth_database()

    print("Inicializando base local...")
    APP_STATE = initialize_data()
    APP_STATES[1] = APP_STATE
    if APP_STATE["ready"]:
        total = sum(source["indexed_count"] for source in APP_STATE["sources"])
        print(f"Base pronta: {total} registros indexados.")
    else:
        print(APP_STATE["message"])

    server = ThreadingHTTPServer((host, port), ConsultaHandler)
    print(f"Acesse: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado.")


if __name__ == "__main__":
    run()
