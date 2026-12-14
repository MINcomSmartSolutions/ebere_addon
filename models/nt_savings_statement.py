from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import float_compare, float_round, format_date

# Active once both the iMSys is installed and the EBERstrom supply contract has started.
DISCOUNT_STATUS = [('inactive', 'noch nicht aktiv'), ('active', 'Vergünstigung aktiv')]

DOCUMENT_TITLES = {'inactive': 'Ihre Spar-Vorschau', 'active': 'Ihre NT-Ersparnis'}

REPORT = 'ebere_addon.report_nt_savings_statement'

# Fields the PDF shows; changing one renders the stored PDF again.
PDF_FIELDS = {
    'name', 'statement_date', 'partner_id', 'company_id', 'customer_number', 'contract_number', 'meter_point',
    'period_start', 'period_end', 'discount_status', 'consumption_nt_kwh', 'consumption_ht_kwh',
    'price_advantage_gross', 'savings_amount', 'savings_cumulative', 'savings_counted_from',
}


class NtSavingsStatement(models.Model):
    """Monthly overview of what a tariff-4 customer saved (or would have saved) in NT periods.

    Deliberately not an ``account.move``: it books nothing, shows no VAT and takes no number from the invoice
    sequence, so it cannot be mistaken for an invoice or credit note (§14c UStG). The figures come from the
    backend and are shown as sent; Odoo only checks that they are consistent.
    """
    _name = 'ebere.nt.savings.statement'
    _description = 'NT-Spar-Übersicht'
    _inherit = ['mail.thread.main.attachment']
    _order = 'period_start desc, id desc'

    name = fields.Char(string='Dokumentnr.', readonly=True, copy=False, default='/')
    state = fields.Selection([('draft', 'Entwurf'), ('sent', 'Versendet')], default='draft', required=True,
                             tracking=True, copy=False)
    statement_date = fields.Date(string='Erstellt am', required=True, default=fields.Date.context_today)
    partner_id = fields.Many2one('res.partner', string='Kunde', required=True, index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    currency_id = fields.Many2one(related='company_id.currency_id')

    customer_number = fields.Char(string='Kundennummer')
    contract_number = fields.Char(string='Vertragsnummer')
    meter_point = fields.Char(string='Zählpunkt Verbraucher')

    period_start = fields.Date(string='Zeitraum von', required=True)
    period_end = fields.Date(string='Zeitraum bis', required=True)
    discount_status = fields.Selection(DISCOUNT_STATUS, string='Vergünstigung', required=True, default='inactive')

    consumption_nt_kwh = fields.Float(string='Verbrauch NT (kWh)', digits=(16, 3), required=True)
    consumption_ht_kwh = fields.Float(string='Verbrauch HT (kWh)', digits=(16, 3), required=True)
    consumption_total_kwh = fields.Float(string='Verbrauch gesamt (kWh)', digits=(16, 3),
                                         compute='_compute_consumption', store=True)
    nt_share = fields.Float(string='NT-Anteil', compute='_compute_consumption', store=True)
    price_advantage_gross = fields.Float(string='Preisvorteil brutto (€/kWh)', digits=(16, 6), required=True)
    savings_amount = fields.Monetary(string='Ersparnis im Zeitraum (brutto)', required=True)
    savings_cumulative = fields.Monetary(string='Ersparnis kumuliert (brutto)', required=True)
    savings_counted_from = fields.Date(string='Ersparnis gezählt ab', required=True)

    pdf_attachment_id = fields.Many2one('ir.attachment', string='PDF', readonly=True, copy=False)
    period_label = fields.Char(compute='_compute_period_label')
    period_phrase = fields.Char(compute='_compute_period_label')
    l10n_din5008_template_data = fields.Binary(compute='_compute_l10n_din5008_template_data')
    l10n_din5008_document_title = fields.Char(compute='_compute_l10n_din5008_document_title')
    # Present (and empty) so l10n_din5008's layout prints the partner's address block.
    l10n_din5008_addresses = fields.Binary(compute='_compute_l10n_din5008_addresses', exportable=False)

    _sql_constraints = [
        ('partner_period_unique', 'unique(partner_id, period_start, period_end)',
         'Für diesen Kunden gibt es für diesen Zeitraum bereits eine Spar-Übersicht.'),
        ('period_order', 'check(period_end >= period_start)', 'Das Zeitraumende liegt vor dem Zeitraumbeginn.'),
        ('consumption_positive', 'check(consumption_nt_kwh >= 0 and consumption_ht_kwh >= 0)',
         'Verbrauchswerte dürfen nicht negativ sein.'),
    ]

    @api.depends('consumption_nt_kwh', 'consumption_ht_kwh')
    def _compute_consumption(self):
        for record in self:
            record.consumption_total_kwh = record.consumption_nt_kwh + record.consumption_ht_kwh
            record.nt_share = (record.consumption_nt_kwh / record.consumption_total_kwh
                               if record.consumption_total_kwh else 0.0)

    @api.depends('period_start', 'period_end', 'partner_id.lang')
    def _compute_period_label(self):
        for record in self:
            start, end = record.period_start, record.period_end
            if not start or not end:
                record.period_label = record.period_phrase = ''
                continue
            lang = record.partner_id.lang or 'de_DE'
            whole_month = start.day == 1 and end == fields.Date.end_of(start, 'month')
            if whole_month:
                record.period_label = format_date(self.env, start, lang_code=lang, date_format='MMMM y')
                record.period_phrase = f'im {record.period_label}'
            else:
                first = format_date(self.env, start, lang_code=lang, date_format='dd.MM.y')
                last = format_date(self.env, end, lang_code=lang, date_format='dd.MM.y')
                record.period_label = f'{first} – {last}'
                record.period_phrase = f'vom {first} bis {last}'

    def _compute_l10n_din5008_template_data(self):
        for record in self:
            record.l10n_din5008_template_data = data = [('Dokumentnr.', record.name)]
            if record.statement_date:
                data.append(('Erstellt am', format_date(self.env, record.statement_date, date_format='dd.MM.y')))
            for label, value in (('Kundennummer', record.customer_number),
                                 ('Vertragsnummer', record.contract_number),
                                 ('Zählpunkt Verbraucher', record.meter_point)):
                if value:
                    data.append((label, value))

    @api.depends('discount_status')
    def _compute_l10n_din5008_document_title(self):
        for record in self:
            record.l10n_din5008_document_title = DOCUMENT_TITLES.get(record.discount_status, '')

    def _compute_l10n_din5008_addresses(self):
        for record in self:
            record.l10n_din5008_addresses = []

    @api.constrains('consumption_nt_kwh', 'price_advantage_gross', 'savings_amount')
    def _check_savings_amount(self):
        """The backend rounds NT kWh × price advantage to cents; anything further off means mismatched inputs."""
        for record in self:
            expected = float_round(record.consumption_nt_kwh * record.price_advantage_gross, precision_digits=2)
            if float_compare(abs(expected - record.savings_amount), 0.01, precision_digits=2) > 0:
                raise ValidationError(
                    f'Ersparnis {record.savings_amount:.2f} € passt nicht zu {record.consumption_nt_kwh:g} kWh × '
                    f'{record.price_advantage_gross:g} €/kWh = {expected:.2f} €')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', '/') == '/':
                vals['name'] = self.env['ir.sequence'].next_by_code('ebere.nt.savings.statement') or '/'
        records = super().create(vals_list)
        records._store_pdf()
        return records

    def write(self, vals):
        result = super().write(vals)
        if PDF_FIELDS & set(vals):
            self._store_pdf()
        return result

    def _store_pdf(self):
        """Store the rendered PDF on each statement, replacing the previous one, and show it in the preview pane.

        The email renders the report again from the same data, so the customer gets what the preview shows.
        """
        Attachment = self.env['ir.attachment'].sudo()
        for record in self:
            pdf, _ = self.env['ir.actions.report'].sudo()._render_qweb_pdf(REPORT, record.ids)
            previous = record.pdf_attachment_id
            attachment = Attachment.create({
                'name': f'{record._get_report_base_filename()}.pdf',
                'raw': pdf,
                'mimetype': 'application/pdf',
                'res_model': self._name,
                'res_id': record.id,
            })
            record.with_context(tracking_disable=True).write({
                'pdf_attachment_id': attachment.id,
                'message_main_attachment_id': attachment.id,
            })
            previous.unlink()

    def _get_report_base_filename(self):
        self.ensure_one()
        return f"{self.l10n_din5008_document_title} {self.name}".replace('/', '_')

    def action_send_by_email(self):
        self.ensure_one()
        template = self.env.ref('ebere_addon.mail_template_nt_savings_statement')
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mail.compose.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_model': self._name,
                'default_res_ids': self.ids,
                'default_template_id': template.id,
                'default_composition_mode': 'comment',
                'default_email_layout_xmlid': 'mail.mail_notification_light',
                'mark_nt_savings_as_sent': True,
            },
        }

    def action_reset_to_draft(self):
        self.write({'state': 'draft'})

    def message_post(self, **kwargs):
        if self.env.context.get('mark_nt_savings_as_sent'):
            self.filtered(lambda record: record.state == 'draft').write({'state': 'sent'})
        return super().message_post(**kwargs)
