"""
Core URL routes. Routes are added sprint by sprint:
Sprint 1 auth, Sprint 2 student, Sprint 4 professional,
Sprint 5 authority, Sprint 6 admin.
"""
from django.urls import path

from core.components import ROLE_ADMIN, ROLE_AUTHORITY, ROLE_PROFESSIONAL, ROLE_STUDENT
from core.views import admin, auth, authority, professional, student, cron

urlpatterns = [
    # ── Auth (all roles) ──
    path('', auth.landing, name='landing'),
    path('health/', auth.health, name='health'),
    path('help-now/', auth.help_now, name='help_now'),
    path('login/', auth.login_view, {'portal_role': ROLE_STUDENT}, name='login'),
    path('professional/login/', auth.login_view, {'portal_role': ROLE_PROFESSIONAL}, name='professional_login'),
    path('authority/login/', auth.login_view, {'portal_role': ROLE_AUTHORITY}, name='authority_login'),
    path('admin/login/', auth.login_view, {'portal_role': ROLE_ADMIN}, name='admin_login'),
    path('logout/', auth.logout_view, name='logout'),
    path('register/', auth.register, name='register'),
    path('register/verify/', auth.register_verify, name='register_verify'),
    path('register/resend/', auth.register_resend, name='register_resend'),
    path('register/cancel/', auth.register_cancel, name='register_cancel'),
    path('auth/google/', auth.google_start, name='google_start'),
    path('auth/google/complete/', auth.google_complete, name='google_complete'),
    path('account/password/', auth.change_password, name='change_password'),
    path('account/set-password/<str:token>/', auth.set_password, name='set_password'),
    path('cron/reminders/', cron.reminders, name='cron_reminders'),
    path('account/forgot-password/', auth.forgot_password, name='forgot_password'),
    path('account/reset-password/<str:token>/', auth.reset_password, name='reset_password'),

    # ── Dashboards (placeholders until their sprint) ──
    path('student/dashboard/', student.dashboard, name='student_dashboard'),
    # ── Student portal ──
    path('student/help/', student.help_page, name='student_help'),
    path('student/help/request/<int:professional_id>/', student.help_request, name='student_help_request'),
    path('student/help/book/', student.help_book, name='student_help_book'),
    path('student/help/end/<int:appointment_id>/', student.help_end_session, name='student_help_end'),
    path('student/events/', student.events_page, name='student_events'),
    path('student/events/<int:event_id>/rsvp/', student.event_rsvp, name='student_event_rsvp'),
    path('student/status/', student.status, name='student_status'),
    path('student/status/description/', student.status_description, name='student_status_description'),
    path('student/profile/', student.profile, name='student_profile'),
    path('student/assessment/', student.chatbot, name='chatbot'),
    path('student/assessment/q/<int:number>/', student.chatbot_question, name='chatbot_question'),

    path('professional/dashboard/', professional.dashboard, name='professional_dashboard'),
    path('professional/appointments/', professional.appointments, name='professional_appointments'),
    path('professional/availability/', professional.availability, name='professional_availability'),
    path('professional/availability/<int:slot_id>/delete/', professional.availability_delete, name='professional_availability_delete'),
    path('professional/stats/', professional.stats, name='professional_stats'),
    path('professional/appointments/<int:appointment_id>/', professional.appointment_detail, name='professional_appointment'),
    path('professional/appointments/<int:appointment_id>/accept/', professional.appointment_accept, name='professional_appointment_accept'),
    path('professional/appointments/<int:appointment_id>/decline/', professional.appointment_decline, name='professional_appointment_decline'),
    path('professional/appointments/<int:appointment_id>/cancel/', professional.appointment_cancel, name='professional_appointment_cancel'),
    path('professional/appointments/<int:appointment_id>/notes/', professional.note_add, name='professional_note_add'),
    path('professional/appointments/<int:appointment_id>/notes/<int:note_id>/delete/', professional.note_delete, name='professional_note_delete'),
    path('professional/appointments/<int:appointment_id>/release/', professional.appointment_release, name='professional_appointment_release'),
    path('authority/dashboard/', authority.dashboard, name='authority_dashboard'),
    path('authority/stats/', authority.stats, name='authority_stats'),
    path('authority/stats/figures.csv', authority.stats_csv, name='authority_stats_csv'),
    path('authority/events/', authority.events, name='authority_events'),
    path('authority/events/new/', authority.event_new, name='authority_event_new'),
    path('authority/events/<int:event_id>/edit/', authority.event_edit, name='authority_event_edit'),
    path('authority/events/<int:event_id>/delete/', authority.event_delete, name='authority_event_delete'),
    path('authority/alerts/<int:alert_id>/dismiss/', authority.alert_dismiss, name='authority_alert_dismiss'),
    path('admin/dashboard/', admin.dashboard, name='admin_dashboard'),
    path('admin/users/', admin.users, name='admin_users'),
    path('admin/users/new/', admin.user_new, name='admin_user_new'),
    path('admin/users/<int:user_id>/resend/', admin.user_resend, name='admin_user_resend'),
    path('admin/semester/', admin.semester, name='admin_semester'),
    path('admin/appointments/', admin.appointments, name='admin_appointments'),
    path('admin/events/', admin.events, name='admin_events'),
    path('admin/users/<int:user_id>/deactivate/', admin.user_deactivate, name='admin_user_deactivate'),
    path('admin/users/<int:user_id>/reactivate/', admin.user_reactivate, name='admin_user_reactivate'),
]