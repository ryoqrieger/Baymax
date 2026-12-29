"""
Private professional notes (Sprint 11).

The text is encrypted with NOTES_KEY before it reaches the database, and every
query is limited to the signed-in author. Notes can be opened or changed only
while the author has an accepted appointment with that student; they are kept
afterwards and come back if the student returns.
"""
import json
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger(__name__)

def _cipher():
    """The Fernet cipher, or None when NOTES_KEY is missing or malformed."""
    if not settings.NOTES_KEY:
        return None
    try:
        return Fernet(settings.NOTES_KEY.encode('ascii'))
    except (ValueError, UnicodeError):
        logger.error('NOTES_KEY is not a valid key, so private notes are switched off')
        return None


def notes_available() -> bool:
    return _cipher() is not None


def _encrypt(cipher, professional_id: int, student_id: int, text: str) -> str:
    # The owner and subject are sealed inside, so a row moved to someone else will not open.
    sealed = json.dumps({'p': professional_id, 's': student_id, 't': text})
    return cipher.encrypt(sealed.encode('utf-8')).decode('ascii')


def _decrypt(cipher, professional_id: int, student_id: int, token: str):
    """The note text, or None when it cannot be opened with this key for this pair."""
    try:
        sealed = json.loads(cipher.decrypt(token.encode('ascii')))
    except (InvalidToken, ValueError, UnicodeError):
        return None
    if sealed.get('p') != professional_id or sealed.get('s') != student_id:
        return None
    return sealed.get('t')


def list_notes(cur, professional_id: int, student_id: int) -> list:
    """The author's notes about one student, newest first. Call only for an open relationship."""
    cipher = _cipher()
    if cipher is None:
        return []
    cur.execute(
        "SELECT id, body_encrypted, created_at FROM private_notes "
        "WHERE professional_id = %s AND student_id = %s ORDER BY created_at DESC, id DESC",
        (professional_id, student_id),
    )
    return [{'id': row['id'], 'created_at': row['created_at'],
             'text': _decrypt(cipher, professional_id, student_id, row['body_encrypted'])}
            for row in cur.fetchall()]


def add_note(cur, professional_id: int, student_id: int, text: str, now) -> bool:
    """False when notes are switched off or the relationship is no longer open."""
    cipher = _cipher()
    if cipher is None:
        return False
    cur.execute(
        "INSERT INTO private_notes (professional_id, student_id, body_encrypted, created_at) "
        "SELECT %s, %s, %s, %s WHERE EXISTS (SELECT 1 FROM appointments a "
        "WHERE a.professional_id = %s AND a.student_id = %s AND a.status = 'accepted') RETURNING id",
        (professional_id, student_id, _encrypt(cipher, professional_id, student_id, text), now,
         professional_id, student_id),
    )
    return cur.fetchone() is not None


def delete_note(cur, professional_id: int, student_id: int, note_id: int) -> bool:
    cur.execute(
        "DELETE FROM private_notes WHERE id = %s AND professional_id = %s AND student_id = %s "
        "AND EXISTS (SELECT 1 FROM appointments a "
        "WHERE a.professional_id = %s AND a.student_id = %s AND a.status = 'accepted') RETURNING id",
        (note_id, professional_id, student_id, professional_id, student_id),
    )
    return cur.fetchone() is not None