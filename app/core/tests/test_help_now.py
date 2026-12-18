"""Sprint 9 Chunk 1: the public "Need help now?" page, its links, and the screening notice."""
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from core import components


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class HelpNowPageTests(TestCase):

    def get(self):
        return self.client.get('/help-now/', secure=True)

    def test_page_is_public_and_shows_the_emergency_number_and_helpline(self):
        r = self.get()
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('Call 999', html)
        self.assertIn('href="tel:999"', html)
        for line in components.HELPLINES:
            self.assertIn(line['name'], html)
            self.assertIn(line['number'], html)
            self.assertIn('href="tel:%s"' % line['tel'], html)
            self.assertIn(line['hours'], html)

    def test_kaan_pete_roi_number_is_exact(self):
        self.assertEqual(components.HELPLINES[0]['number'], '+880 9612-119911')
        self.assertEqual(components.HELPLINES[0]['tel'], '+8809612119911')

    def test_screening_notice_is_shown(self):
        self.assertIn('not a diagnosis', self.get().content.decode())

    def test_no_campus_section_while_there_are_no_contacts(self):
        with mock.patch('core.views.auth.CAMPUS_CONTACTS', ()):
            self.assertNotIn('On campus', self.get().content.decode())

    def test_campus_contacts_show_up_when_added(self):
        contact = {'name': 'Student Counseling Office', 'number': '01700-000000', 'tel': '+8801700000000',
                   'about': 'Free sessions.', 'hours': 'Sun to Thu, 9 to 5', 'email': 'counsel@example.edu'}
        with mock.patch('core.views.auth.CAMPUS_CONTACTS', (contact,)):
            html = self.get().content.decode()
        self.assertIn('On campus', html)
        self.assertIn('Student Counseling Office', html)
        self.assertIn('counsel@example.edu', html)

    def test_visitor_is_offered_sign_in_student_is_offered_a_professional(self):
        self.assertIn('Sign in', self.get().content.decode())
        self.assertNotIn('Request a professional', self.get().content.decode())
        with mock.patch('core.views.auth._account_is_active', return_value=True):
            session = self.client.session
            session.update({'user_id': 7, 'role': 'student', 'user_name': 'T', 'email': 't@x.edu'})
            session.save()
            html = self.get().content.decode()
        self.assertIn('Request a professional', html)
        self.assertIn('href="/student/help/"', html)

    def test_post_is_refused(self):
        self.assertEqual(self.client.post('/help-now/', secure=True).status_code, 405)

    def test_footer_link_is_on_other_pages(self):
        self.assertIn('href="/help-now/"', self.client.get('/login/', secure=True).content.decode())


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class StudentNavTests(TestCase):

    def test_student_nav_has_the_urgent_link_last_and_other_roles_do_not(self):
        with mock.patch('core.views.auth._account_is_active', return_value=True):
            session = self.client.session
            session.update({'user_id': 7, 'role': 'student', 'user_name': 'T', 'email': 't@x.edu'})
            session.save()
            html = self.client.get('/help-now/', secure=True).content.decode()
            self.assertIn('nav-link nav-link-urgent active', html)
            session['role'] = 'authority'
            session.save()
            html = self.client.get('/help-now/', secure=True).content.decode()
        self.assertNotIn('nav-link-urgent', html)

    def test_nav_list_in_components(self):
        labels = [label for label, _ in components.ROLE_NAV[components.ROLE_STUDENT]]
        self.assertEqual(labels[-1], 'Need help now?')