import os
import shutil
import subprocess
from base64 import b64decode
from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .search_attachments import ATTACHMENT_LIMIT, IMAGE_FORMATS, mime_type, validate_image
from .vault import Vault, VaultError


_PDF = 'application/pdf'
_PDF_PREVIEW_SIZE = 1600
_BASE64_LIMIT = 4 * ((ATTACHMENT_LIMIT + 2) // 3)
UPLOAD_REQUEST_LIMIT = _BASE64_LIMIT + 64 * 1024


def _attachment_type(path: str) -> str:
    mime = mime_type(path)
    if mime is None or (mime != _PDF and mime not in IMAGE_FORMATS):
        raise VaultError('Use a .png, .jpg, .jpeg or .pdf path')
    return mime


def decode_attachment(path: str, data_base64: str) -> bytes:
    mime = _attachment_type(path)
    if len(data_base64) > _BASE64_LIMIT:
        raise VaultError('The attachment exceeds the size limit')
    try:
        data = b64decode(data_base64, validate=True)
    except ValueError:
        raise VaultError('The attachment must use standard base64') from None
    if not 0 < len(data) <= ATTACHMENT_LIMIT:
        raise VaultError('The attachment is empty or exceeds the size limit')
    if mime == _PDF:
        try:
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted or not reader.pages:
                raise VaultError('Use an unencrypted PDF with at least one page')
        except (PyPdfError, OSError, ValueError, RecursionError, TypeError, IndexError, KeyError) as error:
            if isinstance(error, VaultError):
                raise
            raise VaultError('The attachment is not a supported PDF') from None
    else:
        validate_image(mime, data)
    return data


def view_attachment(vault: Vault, path: str, page: int | None) -> tuple[str, bytes]:
    mime = _attachment_type(path)
    if page is not None and mime != _PDF:
        raise VaultError('Only a PDF takes a page number')
    if page is not None and not 1 <= page < 2**31:
        raise VaultError('Use a positive PDF page number')
    _, data = vault.read_attachment(path, ATTACHMENT_LIMIT)
    if mime == _PDF:
        return 'image/png', _render_pdf(data, page if page is not None else 1)
    validate_image(mime, data)
    return mime, data


def _render_pdf(data: bytes, page: int) -> bytes:
    pdftoppm = shutil.which('pdftoppm')
    if pdftoppm is None:
        raise VaultError('Install Poppler (pdftoppm) to view PDF pages')
    command = [pdftoppm, '-f', str(page), '-l', str(page), '-singlefile', '-cropbox',
               '-scale-to', str(_PDF_PREVIEW_SIZE), '-png', '-']
    environment = {key: os.environ[key] for key in ('FONTCONFIG_FILE', 'FONTCONFIG_PATH') if key in os.environ}
    try:
        result = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=10, check=False, env=environment)
    except subprocess.TimeoutExpired:
        raise VaultError('PDF page render timed out') from None
    except OSError:
        raise VaultError('Cannot start the PDF renderer') from None
    if result.returncode or not result.stdout.startswith(b'\x89PNG\r\n\x1a\n'):
        raise VaultError('Cannot render that page; check the page number and PDF')
    return result.stdout
