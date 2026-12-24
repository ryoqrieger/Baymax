"""
Authentication views and the two access-control decorators.

Session keys set at login (read by core.utils.nav_context and every view):
    user_id, role, user_name, email
"""
import functools
import hmac
import hashlib
import math
import re
import secrets
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.auth.hashers import check_password, is_password_usable, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError
from django.shortcuts import redirect, render
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods, require_POST

from core.components import (
    ALL_ROLES,
    BAYMAX_TABLES,
    CAMPUS_CONTACTS,
    EMERGENCY_NUMBER,
    FORGOT_MAX_REQUESTS,
    FORGOT_MIN_SECONDS,
    FORGOT_WINDOW_SECONDS,
    HELPLINES,
    SCREENING_NOTICE,
    DJANGO_TABLES,
    DEPARTMENT_CHOICES,
    GOOGLE_PROFILE_KEY,
    GOOGLE_PROFILE_TTL_SECONDS,
    LOGIN_MAX_ATTEMPTS,
    LOGIN_WINDOW_SECONDS,
    OTP_MAX_ATTEMPTS,
    OTP_RESEND_SECONDS,
    OTP_TTL_SECONDS,
    PASSWORD_LINK_SALT,
    PASSWORD_LINK_TTL_SECONDS,
    PASSWORD_RESET_SALT,
    PASSWORD_RESET_TTL_SECONDS,
    ROLE_DASHBOARD,
    ROLE_LOGIN,
    ROLE_LOGIN_TEXT,
    ROLE_STUDENT,
    VALID_DEPARTMENTS,
)
from core.db import connect_db
from core.email_utils import EmailSendError, send_otp_email, send_password_reset_email
from core.utils import (
    make_password_link_token,
    mask_email,
    password_link_matches,
    read_password_link_token,
    safe_reverse,
)


# ════════════════════════════════════════════════════════════════════
#  DECORATORS
# ════════════════════════════════════════════════════════════════════

def _account_is_active(user_id) -> bool:
    """True while the account exists and has not been deactivated by Admin IT."""
    if not user_id:
        return False
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT is_active FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            return bool(row and row['is_active'])
    finally:
        conn.close()


def login_required_role(*roles):
    """Restrict a view to one or more user roles."""
    def decorator(view_func):
        @functools.wraps(view_func)
        def wrapper(request, *args, **kwargs):
            current = request.session.get('role')
            if current in roles:
                if _account_is_active(request.session.get('user_id')):
                    return view_func(request, *args, **kwargs)
                # Deactivated (or removed) since signing in: end the session now.
                request.session.flush()
                messages.error(request, 'This account has been deactivated. Please contact Admin IT.')
                return redirect(ROLE_LOGIN[current])
            if current in ROLE_DASHBOARD:
                # Signed in, but this page belongs to another role.
                messages.error(request, "You don't have access to that page.")
                return redirect(ROLE_DASHBOARD[current])
            # Not signed in: send them to the sign-in page of the role this page is for.
            return redirect(ROLE_LOGIN[roles[0]] if len(roles) == 1 else 'login')
        return wrapper
    return decorator


def _rate_limit_key(email: str, scope: str = 'rate_limit') -> str:
    return f'{scope}:{email.strip().lower()}'


def rate_limit(max_attempts: int = 5, window: int = 900, scope: str = 'rate_limit'):
    """
    Flag a POST as rate-limited once `max_attempts` failures were recorded
    for the submitted email within `window` seconds.

    The decorated view stays in charge of the response: it reads
    `request.rate_limited` and calls record_failed_attempt() /
    clear_failed_attempts() as the outcome becomes known.

    `scope` keeps separate counters apart (sign-in failures vs. forgot-password
    requests for the same email).
    """
    def decorator(view_func):
        @functools.wraps(view_func)
        def wrapper(request, *args, **kwargs):
            request.rate_limited = False
            request.rate_limit_key = None
            request.rate_limit_window = window
            if request.method == 'POST':
                request.rate_limit_key = _rate_limit_key(request.POST.get('email', ''), scope)
                request.rate_limited = cache.get(request.rate_limit_key, 0) >= max_attempts
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator


def record_failed_attempt(request) -> None:
    """Count one failure. The window starts at the first failure and is not extended."""
    key = request.rate_limit_key
    if not key:
        return
    if not cache.add(key, 1, request.rate_limit_window):
        try:
            cache.incr(key)
        except ValueError:  # entry expired between add() and incr()
            cache.set(key, 1, request.rate_limit_window)


def clear_failed_attempts(request) -> None:
    if request.rate_limit_key:
        cache.delete(request.rate_limit_key)


# ════════════════════════════════════════════════════════════════════
#  HELPERS
# ════════════════════════════════════════════════════════════════════

_dummy_hash = None


def _verify_password(raw: str, stored) -> bool:
    """
    Check a password. When the user does not exist, a dummy hash is checked
    instead so a wrong email and a wrong password take the same time.
    """
    global _dummy_hash
    if stored is None:
        if _dummy_hash is None:
            _dummy_hash = make_password('baymax-timing-equaliser')
        check_password(raw, _dummy_hash)
        return False
    return check_password(raw, stored)


def _fetch_user_by_email(email: str, role: str = None):
    """
    Look a user up by email. With `role`, only a user of that role is
    returned, so a sign-in page can never see an account of another role.
    """
    sql = ("SELECT id, role, full_name, email, password, is_active "
           "FROM users WHERE LOWER(email) = LOWER(%s)")
    params = [email]
    if role is not None:
        sql += " AND role = %s"
        params.append(role)
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()
    finally:
        conn.close()


def start_session(request, user) -> None:
    """Sign a user in. flush() issues a fresh session key (no session fixation)."""
    request.session.flush()
    request.session['user_id'] = user['id']
    request.session['role'] = user['role']
    request.session['user_name'] = user['full_name']
    request.session['email'] = user['email']


def redirect_to_dashboard(role):
    return redirect(ROLE_DASHBOARD[role])


# ════════════════════════════════════════════════════════════════════
#  VIEWS
# ════════════════════════════════════════════════════════════════════

def landing(request):
    """Public home page. Signed-in users go straight to their dashboard."""
    role = request.session.get('role')
    if role in ROLE_DASHBOARD:
        return redirect_to_dashboard(role)
    return render(request, 'auth/landing.html', {
        'register_url': safe_reverse('register'),
        'portal_urls': {role: safe_reverse(name) for role, name in ROLE_LOGIN.items()},
    })


@require_http_methods(['GET', 'HEAD'])
def help_now(request):
    """
    "Need help now?": emergency number, helplines and campus contacts. Public on purpose, so
    someone who cannot sign in can still reach it. It reads nothing from the database.
    """
    is_student = request.session.get('role') == ROLE_STUDENT
    return render(request, 'auth/help_now.html', {
        'emergency': EMERGENCY_NUMBER,
        'helplines': HELPLINES,
        'campus_contacts': CAMPUS_CONTACTS,
        'screening_notice': SCREENING_NOTICE,
        'is_student': is_student,
        'request_help_url': safe_reverse('student_help') if is_student else None,
        'login_url': None if is_student else safe_reverse('login'),
    })


@require_http_methods(['GET', 'HEAD'])
def health(request):
    """
    Public status check for uptime monitors. Touches the database (which also keeps Neon
    and the function warm) and confirms every required table exists. Returns JSON with
    HTTP 200 when all is well and 503 when not. It never shows error details or any data.
    """
    wanted = list(BAYMAX_TABLES + DJANGO_TABLES)
    try:
        conn = connect_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = ANY(%s)",
                    (wanted,),
                )
                present = {row['table_name'] for row in cur.fetchall()}
        finally:
            conn.close()
    except Exception:
        response = JsonResponse({'status': 'down', 'database': 'unreachable'}, status=503)
    else:
        missing = [name for name in wanted if name not in present]
        if missing:
            response = JsonResponse({'status': 'down', 'database': 'ok', 'missing_tables': missing}, status=503)
        else:
            response = JsonResponse({'status': 'ok', 'database': 'ok', 'tables': len(wanted)})
    response['Cache-Control'] = 'no-store'
    return response


@rate_limit(max_attempts=LOGIN_MAX_ATTEMPTS, window=LOGIN_WINDOW_SECONDS)
def login_view(request, portal_role=ROLE_STUDENT):
    """
    One sign-in view, four pages (see core/urls.py). Each page only accepts
    accounts of its own role; only the student page offers Google sign-in
    and account creation.
    """
    role = request.session.get('role')
    if role in ROLE_DASHBOARD:
        return redirect_to_dashboard(role)

    title, subtitle = ROLE_LOGIN_TEXT[portal_role]
    is_student_portal = portal_role == ROLE_STUDENT
    context = {
        'email': '',
        'portal_title': title,
        'portal_subtitle': subtitle,
        'register_url': safe_reverse('register') if is_student_portal else None,
        'google_url': safe_reverse('google_start') if is_student_portal else None,
        'landing_url': safe_reverse('landing'),
    }

    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        context['email'] = email

        if not email or not password:
            messages.error(request, 'Please enter your email and password.')
        elif request.rate_limited:
            messages.error(
                request,
                f'Too many failed attempts. Please try again in {LOGIN_WINDOW_SECONDS // 60} minutes.',
            )
        else:
            # Filtering by role here means an account of another role looks
            # exactly like "no such account": same message, same timing.
            user = _fetch_user_by_email(email, portal_role)
            if _verify_password(password, user['password'] if user else None):
                if not user['is_active']:
                    messages.error(request, 'This account has been deactivated. Please contact Admin IT.')
                else:
                    clear_failed_attempts(request)
                    start_session(request, user)
                    messages.success(request, f"Welcome back, {user['full_name']}.")
                    return redirect_to_dashboard(user['role'])
            else:
                record_failed_attempt(request)
                messages.error(request, 'Invalid email or password.')

    return render(request, 'auth/login.html', context)


@require_POST
def logout_view(request):
    role = request.session.get('role')
    request.session.flush()
    messages.info(request, 'You have been signed out.')
    return redirect(ROLE_LOGIN.get(role, 'login'))


@login_required_role(*ALL_ROLES)
def change_password(request):
    """
    Change the password (current password required) — or, for an account that
    has none yet (created with Google), set one (no current password exists).
    """
    user_id = request.session['user_id']

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT password FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()

            if row is None:  # account was removed while signed in
                request.session.flush()
                return redirect('login')

            has_password = is_password_usable(row['password'])

            if request.method == 'POST':
                current = request.POST.get('current_password', '')
                new = request.POST.get('new_password', '')
                confirm = request.POST.get('confirm_password', '')

                errors = []
                if has_password:
                    if not check_password(current, row['password']):
                        errors.append('Your current password is incorrect.')
                    elif new and new == current:
                        errors.append('Your new password must be different from the current one.')
                if new != confirm:
                    errors.append('The new passwords do not match.')
                if not new:
                    errors.append('Please enter a new password.')
                elif new == confirm:
                    try:
                        validate_password(new)
                    except ValidationError as exc:
                        errors.extend(exc.messages)

                if errors:
                    for error in dict.fromkeys(errors):
                        messages.error(request, error)
                else:
                    cur.execute(
                        "UPDATE users SET password = %s WHERE id = %s",
                        (make_password(new), user_id),
                    )
                    conn.commit()
                    request.session.cycle_key()
                    if has_password:
                        messages.success(request, 'Your password has been changed.')
                    else:
                        messages.success(
                            request,
                            'Your password has been set. You can now sign in with Google or with your email and password.',
                        )
                    return redirect_to_dashboard(request.session['role'])
    finally:
        conn.close()

    return render(request, 'auth/change_password.html', {'has_password': has_password})


# ════════════════════════════════════════════════════════════════════
#  STUDENT REGISTRATION WITH EMAIL OTP
#
#  1. /register/         validate the form, email a 6-digit code, keep the
#                        pending account in the session (password hashed,
#                        code stored only as an HMAC)
#  2. /register/verify/  check the code (10-minute expiry, 5 tries),
#                        then create the account and sign the student in
#  3. /register/resend/  new code, at most one every 5 minutes
# ════════════════════════════════════════════════════════════════════

PENDING_KEY = 'registration_pending'
_STUDENT_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9\-_/]{2,29}$')


def _hash_otp(email: str, otp: str) -> str:
    """HMAC of the code, keyed with SECRET_KEY — the plain code is never stored."""
    return hmac.new(
        settings.SECRET_KEY.encode(), f'{email}:{otp}'.encode(), hashlib.sha256
    ).hexdigest()


def _new_otp() -> str:
    return f'{secrets.randbelow(10 ** 6):06d}'


def _cooldown_key(email: str) -> str:
    return f'otp_cooldown:{email}'


def _cooldown_remaining(email: str) -> int:
    """Seconds until another code may be sent to this address (0 = allowed now)."""
    sent_at = cache.get(_cooldown_key(email))
    if sent_at is None:
        return 0
    return max(0, math.ceil(OTP_RESEND_SECONDS - (time.time() - sent_at)))


def _minutes(seconds: int) -> int:
    return max(1, math.ceil(seconds / 60))


def _issue_otp(pending: dict) -> None:
    """Create a code, email it, and record it on `pending`. Raises EmailSendError."""
    otp = _new_otp()
    send_otp_email(pending['email'], pending['full_name'], otp, OTP_TTL_SECONDS // 60)
    now = time.time()
    pending['otp_hash'] = _hash_otp(pending['email'], otp)
    pending['otp_expires'] = now + OTP_TTL_SECONDS
    pending['attempts'] = 0
    cache.set(_cooldown_key(pending['email']), now, OTP_RESEND_SECONDS)


def _validate_registration(data: dict) -> dict:
    """Return {field: message} for every problem found (empty dict = valid)."""
    errors = {}

    name = data['full_name']
    if len(name) < 2 or len(name) > 120:
        errors['full_name'] = 'Please enter your full name (2–120 characters).'

    email = data['email']
    try:
        if len(email) > 254:
            raise ValidationError('too long')
        validate_email(email)
    except ValidationError:
        errors['email'] = 'Please enter a valid email address.'

    if not _STUDENT_ID_RE.match(data['student_id']):
        errors['student_id'] = 'Use 3–30 letters, numbers, or dashes (e.g. 2026-1-60-001).'

    if data['department'] not in VALID_DEPARTMENTS:
        errors['department'] = 'Please choose your department.'

    password = data['password']
    if password != data['confirm']:
        errors['confirm'] = 'The passwords do not match.'
    elif password:
        first, _, last = name.partition(' ')
        # Unsaved User: only used so the "too similar to your details" check has
        # something to compare with. Nothing is written to the database.
        probe = User(username=email.split('@')[0], first_name=first, last_name=last, email=email)
        try:
            validate_password(password, user=probe)
        except ValidationError as exc:
            errors['password'] = ' '.join(exc.messages)
    else:
        errors['password'] = 'Please choose a password.'

    return errors


def _find_conflicts(email: str, student_id: str) -> dict:
    """Field errors for an email or student ID that is already registered."""
    conflicts = {}
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE LOWER(email) = LOWER(%s)", (email,))
            if cur.fetchone():
                conflicts['email'] = 'An account with this email already exists.'
            cur.execute("SELECT 1 FROM students WHERE LOWER(student_id) = LOWER(%s)", (student_id,))
            if cur.fetchone():
                conflicts['student_id'] = 'This student ID is already registered.'
    finally:
        conn.close()
    return conflicts


def register(request):
    role = request.session.get('role')
    if role in ROLE_DASHBOARD:
        return redirect_to_dashboard(role)

    form = {'full_name': '', 'email': '', 'student_id': '', 'department': ''}
    errors = {}

    if request.method == 'POST':
        data = {
            'full_name': ' '.join(request.POST.get('full_name', '').split()),
            'email': request.POST.get('email', '').strip().lower(),
            'student_id': request.POST.get('student_id', '').strip(),
            'department': request.POST.get('department', '').strip(),
            'password': request.POST.get('password', ''),
            'confirm': request.POST.get('confirm', ''),
        }
        form = {k: data[k] for k in form}
        errors = _validate_registration(data)

        if not errors:
            errors = _find_conflicts(data['email'], data['student_id'])

        if not errors:
            wait = _cooldown_remaining(data['email'])
            pending = request.session.get(PENDING_KEY)
            same_pending = pending and pending['email'] == data['email']
            if wait and not same_pending:
                messages.error(
                    request,
                    f'A verification code was sent to this address recently. '
                    f'Please check your inbox, or try again in {_minutes(wait)} minute(s).',
                )
            else:
                pending = {
                    'full_name': data['full_name'],
                    'email': data['email'],
                    'student_id': data['student_id'],
                    'department': data['department'],
                    'password_hash': make_password(data['password']),
                }
                if same_pending and wait:
                    # Same person re-submitting inside the cooldown: no new email.
                    pending.update({k: request.session[PENDING_KEY][k]
                                    for k in ('otp_hash', 'otp_expires', 'attempts')})
                    request.session[PENDING_KEY] = pending
                    return redirect('register_verify')
                try:
                    _issue_otp(pending)
                except EmailSendError:
                    messages.error(
                        request,
                        "We couldn't send the verification email. Please check the address and try again shortly.",
                    )
                else:
                    request.session[PENDING_KEY] = pending
                    messages.info(request, f"We sent a 6-digit code to {mask_email(data['email'])}.")
                    return redirect('register_verify')

    return render(request, 'auth/register.html', {
        'form': form,
        'errors': errors,
        'departments': DEPARTMENT_CHOICES,
        'login_url': safe_reverse('login'),
        'landing_url': safe_reverse('landing'),
        'google_url': safe_reverse('google_start'),
    })


def register_verify(request):
    pending = request.session.get(PENDING_KEY)
    if not pending:
        messages.info(request, 'Please fill in the registration form first.')
        return redirect('register')

    if request.method == 'POST':
        code = ''.join(ch for ch in request.POST.get('otp', '') if ch.isdigit())

        # Expiry is checked on EVERY attempt.
        if time.time() > pending['otp_expires']:
            messages.error(request, 'That code has expired. Please request a new one.')
        elif pending['attempts'] >= OTP_MAX_ATTEMPTS:
            messages.error(request, 'Too many incorrect codes. Please request a new one.')
        else:
            pending['attempts'] += 1
            request.session[PENDING_KEY] = pending
            expected = pending['otp_hash']
            if len(code) == 6 and hmac.compare_digest(_hash_otp(pending['email'], code), expected):
                return _complete_registration(request, pending)
            left = OTP_MAX_ATTEMPTS - pending['attempts']
            messages.error(
                request,
                'That code is not correct.' + (f' {left} attempt(s) left.' if left else ' Please request a new code.'),
            )

    wait = _cooldown_remaining(pending['email'])
    return render(request, 'auth/register_otp.html', {
        'masked_email': mask_email(pending['email']),
        'ttl_minutes': OTP_TTL_SECONDS // 60,
        'resend_wait_minutes': _minutes(wait) if wait else 0,
    })


def _complete_registration(request, pending):
    """Create the user + student rows, then sign the new student in."""
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (role, full_name, email, password) "
                "VALUES (%s, %s, %s, %s) RETURNING id, role, full_name, email",
                (ROLE_STUDENT, pending['full_name'], pending['email'], pending['password_hash']),
            )
            user = cur.fetchone()
            cur.execute(
                "INSERT INTO students (user_id, student_id, department) VALUES (%s, %s, %s)",
                (user['id'], pending['student_id'], pending['department']),
            )
        conn.commit()
    except IntegrityError:
        # Someone registered this email between the form and the code.
        conn.rollback()
        request.session.pop(PENDING_KEY, None)
        messages.error(request, 'An account with this email already exists. Please sign in.')
        return redirect('login')
    finally:
        conn.close()

    start_session(request, user)  # flush() also discards the pending data
    messages.success(request, f"Your email is verified. Welcome to Baymax, {user['full_name']}!")
    return redirect_to_dashboard(ROLE_STUDENT)


@require_POST
def register_resend(request):
    pending = request.session.get(PENDING_KEY)
    if not pending:
        return redirect('register')

    wait = _cooldown_remaining(pending['email'])
    if wait:
        messages.error(request, f'Please wait {_minutes(wait)} minute(s) before requesting a new code.')
        return redirect('register_verify')

    try:
        _issue_otp(pending)
    except EmailSendError:
        messages.error(request, "We couldn't send the email. Please try again shortly.")
    else:
        request.session[PENDING_KEY] = pending
        messages.info(request, f"A new code was sent to {mask_email(pending['email'])}.")
    return redirect('register_verify')


def register_cancel(request):
    """'Use a different email': drop the pending registration."""
    request.session.pop(PENDING_KEY, None)
    return redirect('register')


# ════════════════════════════════════════════════════════════════════
#  GOOGLE SIGN-IN / SIGN-UP
#  allauth does the OAuth handshake; core.adapters stores the verified
#  Google identity in the session and sends the browser to google_complete.
# ════════════════════════════════════════════════════════════════════

def google_start(request):
    """Begin Google sign-in (the buttons on the login and register pages)."""
    role = request.session.get('role')
    if role in ROLE_DASHBOARD:
        return redirect_to_dashboard(role)
    return redirect('google_login')


def _google_profile(request):
    """The verified Google identity from the session, or None if missing/expired."""
    profile = request.session.get(GOOGLE_PROFILE_KEY)
    if not profile:
        return None
    if time.time() - profile.get('issued_at', 0) > GOOGLE_PROFILE_TTL_SECONDS:
        request.session.pop(GOOGLE_PROFILE_KEY, None)
        return None
    return profile


def google_complete(request):
    """
    Finish a Google sign-in.
    Known student -> signed in. Other known role -> told to use the password
    form. Unknown email -> asked for student ID + department, then registered.
    """
    profile = _google_profile(request)
    if profile is None:
        messages.error(request, 'Your Google sign-in expired. Please try again.')
        return redirect('login')

    user = _fetch_user_by_email(profile['email'])
    if user:
        request.session.pop(GOOGLE_PROFILE_KEY, None)
        if not user['is_active']:
            messages.error(request, 'This account has been deactivated. Please contact Admin IT.')
            return redirect('login')
        if user['role'] != ROLE_STUDENT:
            messages.error(request, 'Staff accounts sign in with email and password, on their own sign-in page.')
            return redirect('login')
        start_session(request, user)
        messages.success(request, f"Welcome back, {user['full_name']}.")
        return redirect_to_dashboard(user['role'])

    form = {'full_name': profile['full_name'], 'student_id': '', 'department': ''}
    errors = {}

    if request.method == 'POST':
        form = {
            'full_name': request.POST.get('full_name', '').strip(),
            'student_id': request.POST.get('student_id', '').strip(),
            'department': request.POST.get('department', '').strip(),
        }
        if len(form['full_name']) < 2 or len(form['full_name']) > 120:
            errors['full_name'] = 'Please enter your full name (2–120 characters).'
        if not _STUDENT_ID_RE.match(form['student_id']):
            errors['student_id'] = 'Use 3–30 letters, numbers, or dashes (e.g. 2026-1-60-001).'
        if form['department'] not in VALID_DEPARTMENTS:
            errors['department'] = 'Please choose your department.'
        if not errors:
            errors = _find_conflicts(profile['email'], form['student_id'])
            errors.pop('email', None)  # handled below via IntegrityError / redirect
        if not errors:
            return _complete_google_registration(request, profile, form)

    return render(request, 'auth/register_google.html', {
        'email': profile['email'],
        'form': form,
        'errors': errors,
        'departments': DEPARTMENT_CHOICES,
        'login_url': safe_reverse('login'),
    })


def _complete_google_registration(request, profile, form):
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (role, full_name, email, password) "
                "VALUES (%s, %s, %s, %s) RETURNING id, role, full_name, email",
                # Unusable password: this account can only sign in with Google.
                (ROLE_STUDENT, form['full_name'], profile['email'], make_password(None)),
            )
            user = cur.fetchone()
            cur.execute(
                "INSERT INTO students (user_id, student_id, department) VALUES (%s, %s, %s)",
                (user['id'], form['student_id'], form['department']),
            )
        conn.commit()
    except IntegrityError:
        conn.rollback()
        messages.error(request, 'That email or student ID is already registered. Please sign in.')
        return redirect('login')
    finally:
        conn.close()

    start_session(request, user)  # flush() also discards the Google profile
    messages.success(request, f"Welcome to Baymax, {user['full_name']}!")
    return redirect_to_dashboard(ROLE_STUDENT)


# ════════════════════════════════════════════════════════════════════
#  SET PASSWORD FROM AN EMAILED LINK (accounts created by Admin IT)
# ════════════════════════════════════════════════════════════════════

def _password_link_page(request, token, mode):
    """
    Shared by the two public "choose a password" pages. mode is 'set' (an account made by
    Admin IT, link lasts days) or 'reset' (forgot password, link lasts an hour). The two kinds
    of link use different salts, so one can never be used on the other page.
    """
    salt, ttl = ((PASSWORD_LINK_SALT, PASSWORD_LINK_TTL_SECONDS) if mode == 'set'
                 else (PASSWORD_RESET_SALT, PASSWORD_RESET_TTL_SECONDS))
    parsed = read_password_link_token(token, salt, ttl)
    user = None
    if parsed:
        user_id, fingerprint = parsed
        conn = connect_db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, role, full_name, email, password, is_active FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
        finally:
            conn.close()
        if row and row['is_active'] and password_link_matches(fingerprint, row['password']):
            user = row

    if user is None:
        return render(request, 'auth/set_password.html', {'valid': False, 'mode': mode}, status=410)

    if request.method == 'POST':
        new = request.POST.get('new_password', '')
        confirm = request.POST.get('confirm_password', '')
        errors = []
        if not new:
            errors.append('Please enter a password.')
        elif new != confirm:
            errors.append('The passwords do not match.')
        else:
            try:
                validate_password(new)
            except ValidationError as exc:
                errors.extend(exc.messages)

        if errors:
            for error in dict.fromkeys(errors):
                messages.error(request, error)
        else:
            conn = connect_db()
            try:
                with conn.cursor() as cur:
                    # Only if the password is still the one the link was made for (blocks a second use).
                    cur.execute(
                        "UPDATE users SET password = %s WHERE id = %s AND password = %s RETURNING id",
                        (make_password(new), user['id'], user['password']),
                    )
                    done = cur.fetchone()
                conn.commit()
            finally:
                conn.close()
            if done:
                if mode == 'reset':
                    # A person locked out by failed sign-ins can sign in right after resetting.
                    cache.delete(_rate_limit_key(user['email']))
                    messages.success(request, 'Your password is reset. You can sign in now.')
                else:
                    messages.success(request, 'Your password is set. You can sign in now.')
                return redirect(ROLE_LOGIN[user['role']])
            return render(request, 'auth/set_password.html', {'valid': False, 'mode': mode}, status=410)

    return render(request, 'auth/set_password.html', {'valid': True, 'mode': mode, 'full_name': user['full_name']})


def set_password(request, token):
    """Public page: the person chooses their own password from the link they were emailed."""
    return _password_link_page(request, token, 'set')


def reset_password(request, token):
    """Public page: choose a new password from a forgot-password link (1 hour, single use)."""
    return _password_link_page(request, token, 'reset')


# ════════════════════════════════════════════════════════════════════
#  FORGOT PASSWORD (Sprint 10)
# ════════════════════════════════════════════════════════════════════

@rate_limit(max_attempts=FORGOT_MAX_REQUESTS, window=FORGOT_WINDOW_SECONDS, scope='forgot')
def forgot_password(request):
    """
    Public page: enter an email, get a reset link if the account exists.

    The answer is the same for every email (unknown, deactivated, rate-limited,
    mail failure, success) so the page can never be used to find out who has an
    account. Every POST counts toward the per-email limit, known or not, and
    every answer takes at least FORGOT_MIN_SECONDS so the sending time does not
    give the answer away either.
    """
    context = {'sent': False, 'email': '', 'ttl_minutes': PASSWORD_RESET_TTL_SECONDS // 60}

    if request.method == 'POST':
        started = time.monotonic()
        email = request.POST.get('email', '').strip()
        context['email'] = email

        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, 'Please enter a valid email address.')
            return render(request, 'auth/forgot_password.html', context)

        record_failed_attempt(request)   # counts every request, not only failures
        if not request.rate_limited:
            user = _fetch_user_by_email(email)
            if user and user['is_active']:
                token = make_password_link_token(user['id'], user['password'], PASSWORD_RESET_SALT)
                link = request.build_absolute_uri(safe_reverse('reset_password', token=token))
                try:
                    send_password_reset_email(
                        user['email'], user['full_name'], link, PASSWORD_RESET_TTL_SECONDS // 60,
                    )
                except EmailSendError:
                    pass   # already logged; the person must not learn whether it worked

        remaining = FORGOT_MIN_SECONDS - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
        context['sent'] = True

    return render(request, 'auth/forgot_password.html', context)