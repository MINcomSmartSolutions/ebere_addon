import base64
import json
import os
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

API_ENV = {'ODOO_API_USER': 'api', 'ODOO_API_PASSWORD': 'secret'}


@tagged('post_install', '-at_install')
class TestNtSavingsAPI(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env['res.partner'].create({'name': 'Erika Muster', 'lang': 'de_DE'})

    def setUp(self):
        super().setUp()
        patcher = patch.dict(os.environ, API_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, **overrides):
        payload = {
            'partner_id': self.partner.id, 'period_start': '2027-01-01', 'period_end': '2027-01-31',
            'discount_status': 'inactive', 'consumption_nt_kwh': 38.4, 'consumption_ht_kwh': 211.6,
            'price_advantage_gross': 0.19, 'savings_amount': 7.30, 'savings_cumulative': 7.30,
            'savings_counted_from': '2027-01-01', 'customer_number': 38, 'meter_point': 'DE1234567891234567',
            **overrides,
        }
        payload = {key: value for key, value in payload.items() if value is not None}
        response = self.url_open('/api/v1/internal/billing/create_nt_savings_statement', data=json.dumps(payload),
                                 headers={
                                     'Content-Type': 'application/json',
                                     'Authorization': 'Basic ' + base64.b64encode(b'api:secret').decode(),
                                 })
        self.env.invalidate_all()
        return response.status_code, response.json()

    def _statements(self):
        return self.env['ebere.nt.savings.statement'].search([('partner_id', '=', self.partner.id)])

    def test_creates_statement_with_own_number_and_no_move(self):
        moves_before = self.env['account.move'].search_count([])
        status, body = self._post()
        self.assertEqual((status, body['success']), (201, True))
        statement = self._statements()
        self.assertEqual(statement.id, body['statement_id'])
        self.assertTrue(statement.name.startswith('SIM/'))
        self.assertEqual((statement.state, statement.customer_number), ('draft', '38'))
        self.assertAlmostEqual(statement.consumption_total_kwh, 250.0)
        self.assertAlmostEqual(statement.nt_share, 0.1536)
        self.assertEqual(statement.period_label, 'Januar 2027')
        self.assertEqual(self.env['account.move'].search_count([]), moves_before)

    def test_rerun_overwrites_draft(self):
        first = self._post()[1]
        status, body = self._post(consumption_nt_kwh=40, savings_amount=7.60, savings_cumulative=7.60)
        self.assertEqual((status, body['updated'], body['statement_id']), (200, True, first['statement_id']))
        self.assertEqual(len(self._statements()), 1)
        self.assertAlmostEqual(self._statements().savings_amount, 7.60)

    def test_sent_period_is_refused(self):
        self._post()
        self._statements().state = 'sent'
        status, body = self._post(savings_amount=7.31, savings_cumulative=7.31)
        self.assertEqual((status, body['success']), (409, False))
        self.assertAlmostEqual(self._statements().savings_amount, 7.30)

    def test_inconsistent_savings_are_refused(self):
        status, body = self._post(savings_amount=9.99)
        self.assertEqual((status, body['success']), (400, False))
        self.assertIn('passt nicht', body['error'])
        self.assertFalse(self._statements())

    def test_missing_and_invalid_fields(self):
        self.assertEqual(self._post(savings_amount=None)[0], 400)
        self.assertEqual(self._post(discount_status='installed')[0], 400)
        self.assertEqual(self._post(partner_id=999999)[0], 404)

    def _attach(self, **target):
        response = self.url_open('/api/v1/internal/billing/create_attachment', data=json.dumps({
            'filename': 'details.csv', 'data': base64.b64encode(b'Datum,Verbrauch').decode(), **target,
        }), headers={
            'Content-Type': 'application/json',
            'Authorization': 'Basic ' + base64.b64encode(b'api:secret').decode(),
        })
        return response.status_code, response.json()

    def test_attachment_goes_to_the_statement(self):
        statement_id = self._post()[1]['statement_id']
        status, body = self._attach(statement_id=statement_id)
        self.assertEqual((status, body['success']), (200, True))
        attachment = self.env['ir.attachment'].browse(body['attachment_id'])
        self.assertEqual((attachment.res_model, attachment.res_id, attachment.name),
                         ('ebere.nt.savings.statement', statement_id, 'details.csv'))

    def test_attachment_needs_exactly_one_existing_target(self):
        statement_id = self._post()[1]['statement_id']
        self.assertEqual(self._attach()[0], 400)
        self.assertEqual(self._attach(statement_id=statement_id, invoice_id=1)[0], 400)
        self.assertEqual(self._attach(statement_id=999999)[0], 404)

    def test_wrong_credentials_are_refused(self):
        response = self.url_open('/api/v1/internal/billing/create_nt_savings_statement', data='{}', headers={
            'Content-Type': 'application/json',
            'Authorization': 'Basic ' + base64.b64encode(b'api:falsch').decode(),
        })
        self.assertEqual(response.status_code, 401)


@tagged('post_install', '-at_install')
class TestNtSavingsReport(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.company_registry = 'Amtsgericht München, HRA 106686'
        cls.env.company.external_report_layout_id = cls.env.ref('l10n_din5008.external_layout_din5008')
        partner = cls.env['res.partner'].create({'name': 'Erika Muster', 'lang': 'de_DE'})
        cls.statement = cls.env['ebere.nt.savings.statement'].create({
            'partner_id': partner.id, 'period_start': '2027-01-01', 'period_end': '2027-01-31',
            'consumption_nt_kwh': 38.4, 'consumption_ht_kwh': 211.6, 'price_advantage_gross': 0.19,
            'savings_amount': 7.30, 'savings_cumulative': 7.30, 'savings_counted_from': '2027-01-01',
        })

    def _html(self):
        html, _ = self.env['ir.actions.report']._render_qweb_html(
            'ebere_addon.report_nt_savings_statement', self.statement.ids)
        return html.decode()

    def test_inactive_discount_variant(self):
        html = self._html()
        self.assertIn('Ihre Spar-Vorschau', html)
        self.assertIn('keine Auszahlung oder Verrechnung', html)
        self.assertIn('EBERstrom-Liefervertrag', html)
        self.assertIn('Mögliche Ersparnis seit', html)
        self.assertNotIn('MwSt. 19', html)

    def test_active_discount_variant(self):
        self.statement.discount_status = 'active'
        html = self._html()
        self.assertIn('Ihre NT-Ersparnis', html)
        self.assertIn('mit Ihrer Jahresabrechnung verrechnet', html)
        self.assertNotIn('Spar-Vorschau', html)

    def test_footer_shows_register_without_hrb_label(self):
        html = self._html()
        self.assertIn('Handelsregister:', html)
        self.assertIn('HRA 106686', html)
        self.assertNotIn('HRB', html)

    def test_pdf_is_stored_and_previewed(self):
        pdf = self.statement.pdf_attachment_id
        self.assertTrue(pdf)
        self.assertEqual((pdf.res_model, pdf.res_id), (self.statement._name, self.statement.id))
        self.assertEqual(self.statement.message_main_attachment_id, pdf)

    def test_changed_figures_replace_the_pdf(self):
        previous = self.statement.pdf_attachment_id
        self.statement.write({'consumption_nt_kwh': 40, 'savings_amount': 7.60, 'savings_cumulative': 7.60})
        self.assertNotEqual(self.statement.pdf_attachment_id, previous)
        self.assertFalse(previous.exists())
        self.assertEqual(self.statement.message_main_attachment_id, self.statement.pdf_attachment_id)

    def test_sending_keeps_the_pdf(self):
        pdf = self.statement.pdf_attachment_id
        self.statement.state = 'sent'
        self.assertEqual(self.statement.pdf_attachment_id, pdf)

    def _render(self, xmlid, field):
        template = self.env.ref(xmlid)
        return template._render_field(field, self.statement.ids)[self.statement.id]

    def test_first_template_for_a_winter_preview(self):
        self.assertEqual(self._render('ebere_addon.mail_template_nt_savings_first', 'subject'),
                         'Ihre erste Spar-Vorschau zum NT-Tarif – Januar 2027')
        body = self._render('ebere_addon.mail_template_nt_savings_first', 'body_html')
        for text in ('Im Januar 2027', '7,30', 'EBERstrom-Liefervertrag', 'Nettelkofen',
                     'mailto:ebere-light-info@min2s.com', 'Ihr EBeRE Projekt-Team'):
            self.assertIn(text, body)
        self.assertEqual(self.env.ref('ebere_addon.mail_template_nt_savings_first').reply_to,
                         'ebere-light-info@min2s.com')

    def test_first_template_without_winter_note_and_with_active_discount(self):
        self.statement.write({'period_start': '2027-05-01', 'period_end': '2027-05-31', 'discount_status': 'active'})
        self.assertEqual(self._render('ebere_addon.mail_template_nt_savings_first', 'subject'),
                         'Ihre erste NT-Ersparnis – Mai 2027')
        body = self._render('ebere_addon.mail_template_nt_savings_first', 'body_html')
        self.assertIn('Im Mai 2027', body)
        self.assertIn('haben Sie', body)
        self.assertNotIn('Nettelkofen', body)
        self.assertNotIn('Spar-Vorschau', body)

    def test_partial_period_phrase(self):
        self.statement.write({'period_start': '2026-12-01', 'period_end': '2026-12-06'})
        body = self._render('ebere_addon.mail_template_nt_savings_first', 'body_html')
        self.assertIn('Vom 01.12.2026 bis 06.12.2026', body)

    def test_mail_template_renders_subject(self):
        template = self.env.ref('ebere_addon.mail_template_nt_savings_statement')
        subject = template._render_field('subject', self.statement.ids)[self.statement.id]
        self.assertEqual(subject, 'Ihre Spar-Vorschau – Januar 2027')
