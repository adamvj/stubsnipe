"""QR codes, made on this server. The code holds only the guest's token, not a link."""

import base64
import hashlib
import io

import segno


def qr_png(token: str) -> bytes:
    """Black on white with a full quiet border, which is what phone cameras read best."""
    buffer = io.BytesIO()
    segno.make(token, error="m", micro=False).save(buffer, kind="png", scale=12, border=4)
    return buffer.getvalue()


def qr_data_uri(token: str) -> str:
    return "data:image/png;base64," + base64.b64encode(qr_png(token)).decode()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
