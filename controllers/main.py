import base64
import hmac
import json
import logging

import psycopg2

from odoo import SUPERUSER_ID
from odoo.exceptions import ValidationError
from odoo.http import request, Controller, route
from odoo.service.model import PG_CONCURRENCY_ERRORS_TO_RETRY
from odoo.tools import float_compare, float_round
from ..services.company_service import get_or_create_company

_logger = logging.getLogger(__name__)

# Docker internal / loopback network prefixes. Fine for quick filtering / non-critical use, but not a real IP validation.
_INTERNAL_PREFIXES = ('172.', '10.', '192.168.', '127.', '::1')

# The digits data/decimal_precision.xml sets; the backend's documents assume Odoo rounds no further.
_QUANTITY_DIGITS = 3
_PRICE_DIGITS = 6


_NT_SAVINGS_REQUIRED = (
    'partner_id', 'period_start', 'period_end', 'discount_status', 'consumption_nt_kwh', 'consumption_ht_kwh',
    'price_advantage_gross', 'savings_amount', 'savings_cumulative', 'savings_counted_from',
)
_NT_SAVINGS_FIELDS = _NT_SAVINGS_REQUIRED[1:] + ('customer_number', 'contract_number', 'meter_point', 'statement_date')

_ATTACHMENT_TARGETS = {'invoice_id': 'account.move', 'statement_id': 'ebere.nt.savings.statement'}

class BillingAPI(Controller):
    """Internal billing API consumed by the Node.js backend.

    Every route uses ``auth='none'`` so that Odoo does not try cookie or
    session-based auth.  Instead the controller itself decodes an HTTP
    Basic-Auth header and authenticates the supplied credentials against
    the Odoo user database.  An additional check restricts access to
    Docker-internal / loopback IP ranges.

    Write routes run their writes in ``cr.savepoint()``: they catch errors and
    return normally, so Odoo would otherwise commit whatever was written before
    the error.  The savepoint also flushes inside the ``try``, so constraint
    violations still get a JSON error.
    """

    # Security helpers

    @staticmethod
    def _is_internal_network():
        """Return *True* when the caller's IP belongs to an internal range."""
        remote = request.httprequest.remote_addr or ''
        return any(remote.startswith(p) for p in _INTERNAL_PREFIXES)

    @staticmethod
    def _authenticate_basic():
        """Decode HTTP Basic-Auth and validate against environment variables.

        Returns ``True`` on success or ``False`` on failure.
        """
        import os

        expected_user = os.environ.get('ODOO_API_USER', '')
        expected_password = os.environ.get('ODOO_API_PASSWORD', '')

        if not expected_user or not expected_password:
            _logger.error('ODOO_API_USER or ODOO_API_PASSWORD not configured')
            return False

        header = request.httprequest.headers.get('Authorization', '')
        if not header.startswith('Basic '):
            return False

        try:
            decoded = base64.b64decode(header[6:]).decode('utf-8')
            login, password = decoded.split(':', 1)
        except Exception:
            return False

        # Constant-time comparison to prevent timing attacks; `&` instead of `and` so both always run.
        return (hmac.compare_digest(login.encode(), expected_user.encode())
                & hmac.compare_digest(password.encode(), expected_password.encode()))

    def _secured(self):
        """Run network + auth checks.

        Returns ``(True, None)`` on success or ``(None, Response)`` on
        failure.
        """
        if not self._is_internal_network():
            return None, self._error('Forbidden: external access denied', 403)
        authenticated = self._authenticate_basic()
        if not authenticated:
            return None, self._error('Unauthorized', 401)
        return True, None

    # Response helpers

    @staticmethod
    def _error(message, status=400):
        return request.make_json_response(
            {'success': False, 'error': message},
            status=status,
        )

    @classmethod
    def _failure(cls, exc, route_name):
        """500 JSON for an error caught by a write route; call it inside the ``except`` block.

        Concurrency errors are re-raised so that Odoo's ``retrying`` reruns the request.  A
        database error answers with its primary message only, without the failing row.
        """
        if isinstance(exc, psycopg2.OperationalError) and exc.pgcode in PG_CONCURRENCY_ERRORS_TO_RETRY:
            raise exc
        _logger.exception('%s failed', route_name)
        if isinstance(exc, psycopg2.Error) and exc.diag.message_primary:
            return cls._error(exc.diag.message_primary, 500)
        return cls._error(str(exc), 500)

    @staticmethod
    def _ok(data, status=200):
        return request.make_json_response(
            {'success': True, **data},
            status=status,
        )

    @staticmethod
    def _parse_body():
        return json.loads(request.httprequest.data)

    # Routes

    @route('/api/v1/billing/health', type='http', auth='public', methods=['GET'], csrf=False)
    def health_check(self):
        """Simple health check endpoint"""
        return request.make_json_response({'ok'})

    @route('/api/v1/internal/billing/create_invoice', type='http', auth='none', methods=['POST'], csrf=False)
    def create_invoice(self):
        """Create and confirm an invoice (or credit note for tariff 4).

        Expected JSON body::

            {
                "partner_id": 42,
                "billing_period_start": "2025-01-01 00:00:00",
                "billing_period_end": "2025-01-31 23:59:59",
                "tariff_version": 1,
                "invoice_date": "2025-02-01",
                "invoice_date_due": "2025-03-01",
                "invoice_lines": [
                    {"product_code": "fixed_price", "quantity": 250, "price_unit": 0.35},
                    {"type": "section", "name": "Korrekturen …"},
                    {"product_code": "savings_plant_cons", "quantity": 1, "price_unit": -3.12}
                ]
            }
        """
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        required = (
            'partner_id', 'billing_period_start', 'billing_period_end',
            'tariff_version', 'invoice_lines',
        )
        missing = [f for f in required if f not in payload]
        if missing:
            return self._error(f'Missing fields: {", ".join(missing)}')

        try:
            env = request.env(user=SUPERUSER_ID)
            with env.cr.savepoint():
                result = self._do_create_invoice(env, payload)
            return self._ok(result)
        except Exception as exc:
            return self._failure(exc, 'create_invoice')

    @route('/api/v1/internal/billing/create_attachment', type='http', auth='none', methods=['POST'], csrf=False)
    def create_attachment(self):
        """Attach a base-64 encoded file to an existing invoice or NT savings statement.

        Expected JSON body, with exactly one of ``invoice_id`` and ``statement_id``::

            {
                "invoice_id": 123,
                "filename": "report.pdf",
                "data": "<base64>"
            }
        """
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        missing = [f for f in ('filename', 'data') if f not in payload]
        if missing:
            return self._error(f'Missing fields: {", ".join(missing)}')
        targets = [key for key in _ATTACHMENT_TARGETS if key in payload]
        if len(targets) != 1:
            return self._error('Exactly one of invoice_id and statement_id is required')
        model = _ATTACHMENT_TARGETS[targets[0]]

        try:
            env = request.env(user=SUPERUSER_ID)
            record = env[model].browse(int(payload[targets[0]])).exists()
            if not record:
                return self._error(f'{model} {payload[targets[0]]} not found', 404)
            with env.cr.savepoint():
                attachment = env['ir.attachment'].sudo().create({
                    'name': payload['filename'],
                    'res_model': model,
                    'res_id': record.id,
                    'type': 'binary',
                    'datas': payload['data'],
                })
            return self._ok({'attachment_id': attachment.id})
        except Exception as exc:
            return self._failure(exc, 'create_attachment')

    @route('/api/v1/internal/billing/create_nt_savings_statement', type='http', auth='none', methods=['POST'],
           csrf=False)
    def create_nt_savings_statement(self):
        """Create the monthly NT savings overview (Spar-Vorschau) of a tariff-4 customer, or update its draft.

        Not an invoice: nothing is booked and Odoo shows the figures as sent. A period that already has a draft is
        overwritten, so a corrected rerun replaces it; once sent, the period is refused with 409.

        Expected JSON body::

            {
                "partner_id": 42,
                "period_start": "2027-01-01",
                "period_end": "2027-01-31",
                "discount_status": "inactive",         # or "active"
                "consumption_nt_kwh": 38.4,
                "consumption_ht_kwh": 211.6,
                "price_advantage_gross": 0.19,          # EUR/kWh, HT - NT gross
                "savings_amount": 7.30,                 # gross, rounded to cents
                "savings_cumulative": 7.30,             # gross, since savings_counted_from
                "savings_counted_from": "2027-01-01",
                "customer_number": "38",                # optional
                "contract_number": "1111111",           # optional
                "meter_point": "DE1234567891234567",    # optional
                "statement_date": "2027-02-03"          # optional, defaults to today
            }
        """
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        missing = [field for field in _NT_SAVINGS_REQUIRED if field not in payload]
        if missing:
            return self._error(f'Missing fields: {", ".join(missing)}')
        if payload['discount_status'] not in ('inactive', 'active'):
            return self._error("Invalid field: discount_status must be 'inactive' or 'active'")

        try:
            env = request.env(user=SUPERUSER_ID)
            partner = env['res.partner'].browse(int(payload['partner_id'])).exists()
            if not partner:
                return self._error(f"Partner with id {payload['partner_id']} not found", 404)

            Statement = env['ebere.nt.savings.statement']
            existing = Statement.search([
                ('partner_id', '=', partner.id),
                ('period_start', '=', payload['period_start']),
                ('period_end', '=', payload['period_end']),
            ], limit=1)
            if existing.state == 'sent':
                return self._error(f'{existing.name} for this period was already sent', 409)

            values = {field: payload[field] for field in _NT_SAVINGS_FIELDS if field in payload}
            values['partner_id'] = partner.id
            for field in ('customer_number', 'contract_number', 'meter_point'):
                if values.get(field) is not None:
                    values[field] = str(values[field])
            with env.cr.savepoint():
                if existing:
                    existing.write(values)
                    statement = existing
                else:
                    company = get_or_create_company(env) or env.company
                    statement = Statement.create({**values, 'company_id': company.id})
            return self._ok({
                'statement_id': statement.id,
                'display_name': statement.name,
                'updated': bool(existing),
            }, status=200 if existing else 201)
        except ValidationError as exc:
            return self._error(exc.args[0], 400)
        except Exception as exc:
            return self._failure(exc, 'create_nt_savings_statement')

    @route('/api/v1/internal/partner/read', type='http', auth='none', methods=['POST'], csrf=False)
    def read_partner(self):
        """Return basic partner details (or 404 if missing)."""
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        partner_id = payload.get('partner_id')
        if not partner_id:
            return self._error('Missing field: partner_id')

        try:
            env = request.env(user=SUPERUSER_ID)
            partner = env['res.partner'].sudo().browse(int(partner_id)).exists()
            if not partner:
                return self._error('Partner not found', 404)
            return self._ok({
                'partner': {
                    'id': partner.id,
                    'name': partner.name,
                    'email': partner.email or None,
                },
            })
        except Exception as exc:
            _logger.exception('read_partner failed')
            return self._error(str(exc), 500)

    @staticmethod
    def _german_state_id(region):
        if not region:
            return False
        germany = request.env['res.country'].sudo().search([('code', '=', 'DE')], limit=1)
        return request.env['res.country.state'].sudo().search(
            [('country_id', '=', germany.id), '|', ('name', '=', region), ('code', '=', region)], limit=1).id

    @route('/api/v1/internal/partner/create', type='http', auth='none', methods=['POST'], csrf=False)
    def create_partner(self):
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        try:
            email = payload.get('email')
            name = payload.get('name')
            surname = payload.get('surname')
            street = payload.get('street')
            city = payload.get('city')
            state = payload.get('region')
            zip = payload.get('zip')

            if not email or not name or not surname:
                return self._error('Missing fields: email, name, surname')

            # Check if partner with this email already exists
            existing_partner = request.env['res.partner'].sudo().search([('email', '=', email)], limit=1)

            # Check if user with this email/login already exists. Even though we do not create a user for this partner.
            existing_user = request.env['res.users'].sudo().search([('login', '=', email)], limit=1)

            if existing_partner:
                return self._error(f'Partner with email {email} already exists', 409)

            if existing_user:
                return self._error(f'User with email {email} already exists', 409)

            # Create the partner
            germany = request.env['res.country'].sudo().search([('code', '=', 'DE')], limit=1)
            state_id = self._german_state_id(state)
            partner_values = {
                'name': f'{name} {surname}',
                'street': street,
                'zip': zip,
                'city': city,
                'state_id': state_id,
                'email': email,
                'country_id': germany.id,
                'lang': 'de_DE',
                'tz': 'Europe/Berlin',
            }
            with request.env.cr.savepoint():
                partner = request.env['res.partner'].sudo().create(
                    {k: v for k, v in partner_values.items() if v}
                )

            return self._ok({'partner_id': partner.id}, status=201)

        except Exception as exc:
            return self._failure(exc, 'create_partner')

    @route('/api/v1/internal/partner/update', type='http', auth='none', methods=['POST'], csrf=False)
    def update_partner(self):
        """Overwrite a partner's name and address with the backend's values; absent keys stay unchanged.

        ``name`` and ``surname`` form the single Odoo name, so sending either one rewrites it from both:
        a missing one counts as empty.
        """
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        partner_id = payload.get('partner_id')
        if not partner_id:
            return self._error('Missing field: partner_id')
        try:
            partner_id = int(partner_id)
        except (TypeError, ValueError):
            return self._error('Invalid field: partner_id')

        try:
            partner = request.env['res.partner'].sudo().browse(partner_id).exists()
            if not partner:
                return self._error(f'Partner {partner_id} not found', 404)

            values = {}
            if 'name' in payload or 'surname' in payload:
                values['name'] = f"{payload.get('name') or ''} {payload.get('surname') or ''}".strip()
                if not values['name']:
                    return self._error('Invalid field: name and surname are empty')
            for key in ('street', 'city', 'zip'):
                if key in payload:
                    values[key] = payload[key] or False
            if 'region' in payload:
                values['state_id'] = self._german_state_id(payload['region'])
                if payload['region'] and not values['state_id']:
                    return self._error(f"Invalid field: region {payload['region']!r} is no German state")
            with request.env.cr.savepoint():
                partner.write(values)
            return self._ok({'partner_id': partner.id})

        except Exception as exc:
            return self._failure(exc, 'update_partner')

    @route('/api/v1/internal/partner/send_password', type='http', auth='none', methods=['POST'], csrf=False)
    def send_partner_password(self):
        """Email login credentials for the frontend app to a partner.

        Intended to be triggered by another internal service.  The partners
        are Odoo contacts only (no Odoo login) — the password is used by the
        external frontend, not by Odoo.

        Expected JSON body::

            {
                "partner_id": 42,
                "password": "the-password"
            }

        The partner's email and the password are then sent to the partner's
        email address using the ``ebere_addon.mail_template_partner_password``
        template.
        """
        _, err = self._secured()
        if err:
            return err

        try:
            payload = self._parse_body()
        except Exception as exc:
            return self._error(f'Invalid JSON: {exc}')

        partner_id = payload.get('partner_id')
        if not partner_id:
            return self._error('Missing field: partner_id')
        try:
            partner_id = int(partner_id)
        except ValueError:
            return self._error('Invalid field: partner_id')


        password = payload.get('password')
        if not password or password.strip() == '':
            return self._error('Missing field: password')
        if password.strip() != password:
            return self._error('Invalid field: password')
        if len(password.strip()) < 5 or len(password.strip()) > 64:
            return self._error('Password length must be between 5 and 64 characters')

        try:
            env = request.env(user=SUPERUSER_ID)
            result = self._do_send_partner_password(
                env, int(partner_id), password,
            )
            return self._ok(result)
        except ValueError as exc:
            return self._error(str(exc), 404)
        except Exception as exc:
            _logger.exception('send_partner_password failed')
            return self._error(str(exc), 500)

    # Core invoice logic

    def _do_create_invoice(self, env, payload):
        """Create an ``account.move``, confirm it, return key fields."""
        partner_id = int(payload['partner_id'])
        tariff_version = int(payload['tariff_version'])

        # Validate partner
        partner = env['res.partner'].sudo().browse(partner_id).exists()
        if not partner:
            raise ValueError(f'Partner with id {partner_id} not found')

        company = get_or_create_company(env) or env.company
        line_cmds = self._build_line_commands(env, payload['invoice_lines'], company)

        move_type = 'out_refund' if tariff_version == 4 else 'out_invoice'

        invoice_vals = {
            'move_type': move_type,
            'billing_period_start': payload['billing_period_start'],
            'billing_period_end': payload['billing_period_end'],
            'show_delivery_date': False,
            'state': 'draft',
            'partner_id': partner_id,
            'invoice_date': payload.get('invoice_date'),
            'invoice_date_due': payload.get('invoice_date_due'),
            'invoice_origin': 'DeltaBilling',
            'invoice_payment_term_id': 1,
            'invoice_user_id': 2,
            'tax_country_id': 57,
            'company_id': company.id,
            'invoice_line_ids': line_cmds,
        }

        # Optional customer / contract identifiers
        if payload.get('customer_number'):
            invoice_vals['customer_number'] = str(payload['customer_number'])
        if payload.get('contract_number'):
            invoice_vals['contract_number'] = str(payload['contract_number'])
        if payload.get('meter_point'):
            invoice_vals['meter_point'] = str(payload['meter_point'])

        invoice = env['account.move'].sudo().create(invoice_vals)
        _logger.info('Created draft invoice id=%s partner=%s', invoice.id, partner_id)
        # Before the switch below, which negates tarif 5's quantities.
        self._check_booked_lines(invoice, payload['invoice_lines'])

        # Tarif 5 is a delta invoice of credits that usually nets negative, which Odoo
        # refuses to post; the native switch turns it into a credit note.
        if tariff_version == 5 and invoice.amount_total < 0:
            invoice.action_switch_move_type()

        invoice.sudo().action_post()
        _logger.info('Confirmed invoice id=%s name=%s', invoice.id, invoice.display_name)

        return {
            'bill_id': invoice.id,
            'display_name': invoice.display_name,
            'amount_total': invoice.amount_total,
            'state': invoice.state,
            # As booked: quantity and price at Odoo's precisions, the line net rounded to cents and VAT on that net,
            # so the backend's own documents can show the credit note's figures instead of recomputing them.
            'lines': [{
                'product_code': line.product_id.default_code,
                'quantity': line.quantity,
                'price_unit': line.price_unit,
                'price_subtotal': line.price_subtotal,
                'price_total': line.price_total,
            } for line in invoice.invoice_line_ids.filtered(lambda line: line.display_type == 'product')],
        }

    # Partner password / app access

    def _do_send_partner_password(self, env, partner_id, password):
        """Email the frontend-app credentials to the partner.

        Partners are Odoo contacts only; no ``res.users`` record is created.
        """
        partner = env['res.partner'].sudo().browse(partner_id).exists()
        if not partner:
            raise ValueError(f'Partner with id {partner_id} not found')
        if not partner.email:
            raise ValueError(f'Partner {partner_id} has no email address')

        if not password or not password.strip():
            raise ValueError('Password cannot be empty')

        template = env.ref('ebere_addon.mail_template_partner_password')
        template.with_context(password=password, ebere_mail_allowed=True).send_mail(partner.id, force_send=True)
        _logger.info('Sent credentials email to partner=%s (%s)', partner.id, partner.email)

        return {
            'partner_id': partner.id,
            'email': partner.email,
        }

    @staticmethod
    def _resolve_tax(env, amount, price_include, company, cache):
        """Find an existing sale ``account.tax`` of *company* by amount and price_include flag.

        Raises ``ValueError`` when none exists; taxes are never created here.
        Returns the tax recordset.  Results are cached by (amount, price_include)
        for the duration of the request.
        """
        key = (amount, price_include)
        if key in cache:
            return cache[key]

        Tax = env['account.tax'].sudo()
        tax = Tax.search([
            *Tax._check_company_domain(company),
            ('amount', '=', amount),
            ('price_include', '=', price_include),
            ('type_tax_use', '=', 'sale'),
        ], limit=1)

        if not tax:
            raise ValueError(
                f'Kein {amount:g} %-Steuersatz ({"inkl." if price_include else "exkl."}) in Odoo eingerichtet')

        cache[key] = tax
        return tax

    @staticmethod
    def _build_line_commands(env, lines, company):
        """Translate JSON line items into Odoo ``(0, 0, vals)`` commands.

        Each element is either:

        * ``{"type": "section", "name": "…"}`` → section header
        * ``{"product_code": "…", "quantity": …, "price_unit": …}`` → product line

        Optional per-line fields:

        * ``"tax_amount": 19, "tax_included": true`` → override the default tax.
          ``tax_included: true`` means ``price_unit`` is brutto;
          ``tax_included: false`` (or omitted) means netto.
          If no matching tax exists the request fails; taxes are never created.
        """
        Product = env['product.product'].sudo()
        product_cache = {}
        tax_cache = {}
        commands = []

        for item in lines:
            if item.get('type') == 'section':
                commands.append((0, 0, {
                    'display_type': 'line_section',
                    'name': item['name'],
                }))
                continue

            code = item.get('product_code')
            if not code:
                raise ValueError('Invoice line missing product_code')

            if code not in product_cache:
                product = Product.search([('default_code', '=', code)], limit=1)
                if not product:
                    raise ValueError(f"Product with code '{code}' not found")
                product_cache[code] = product.id

            vals = {'product_id': product_cache[code]}
            if 'quantity' in item:
                vals['quantity'] = item['quantity']
            if 'price_unit' in item:
                vals['price_unit'] = item['price_unit']

            # Override default tax when the backend specifies amount + included flag
            if 'tax_amount' in item:
                price_include = bool(item.get('tax_included', False))
                tax = BillingAPI._resolve_tax(env, float(item['tax_amount']), price_include, company, tax_cache)
                vals['tax_ids'] = [(6, 0, [tax.id])]

            commands.append((0, 0, vals))

        return commands

    @staticmethod
    def _check_booked_lines(invoice, items):
        """Refuse the draft when Odoo would book a product line other than the backend sent it.

        Quantity and price may only be rounded to the backend's digits: a coarser precision setting or another tax
        would book amounts that the backend's documents don't show.
        """
        def tax_label(amount, price_include):
            return f'{amount:g} % {"inkl." if price_include else "exkl."}'

        sent = [item for item in items if item.get('type') != 'section']
        booked = invoice.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
        for number, (item, line) in enumerate(zip(sent, booked, strict=True), 1):
            differences = [
                f'{label} {value} statt {item[key]}'
                for label, key, value, digits in (
                    ('Menge', 'quantity', line.quantity, _QUANTITY_DIGITS),
                    ('Preis', 'price_unit', line.price_unit, _PRICE_DIGITS),
                )
                if key in item
                and float_compare(value, float_round(float(item[key]), precision_digits=digits), precision_digits=digits)
            ]
            if 'tax_amount' in item:
                sent_tax = tax_label(float(item['tax_amount']), bool(item.get('tax_included', False)))
                booked_tax = ', '.join(tax_label(tax.amount, tax.price_include) for tax in line.tax_ids) or 'keine'
                if booked_tax != sent_tax:
                    differences.append(f'Steuer {booked_tax} statt {sent_tax}')
            if differences:
                raise ValueError(
                    f'Odoo würde Position {number} ({item["product_code"]}) anders buchen: {", ".join(differences)}')
