import json
import http.client
import urllib.parse
import time
from odoo import models, api, fields


class ZohoSalesOrder(models.Model):
    _name = 'zoho.sales.order'
    _description = 'Zoho Sales Order Integration'


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    zoho_so_number = fields.Char(string='Zoho SO Number', copy=False)

    # -------------------------------------------------------------------------
    # TOKEN CACHING
    # -------------------------------------------------------------------------
    def _get_cached_access_token(self):
        token = self.env['ir.config_parameter'].sudo().get_param('zoho_sales_order.access_token')
        expiry = self.env['ir.config_parameter'].sudo().get_param('zoho_sales_order.access_token_expiry')
        if token and expiry and float(expiry) > time.time():
            return token
        return None

    def _set_cached_access_token(self, token, expires_in=3600):
        expiry = time.time() + expires_in - 30
        self.env['ir.config_parameter'].sudo().set_param('zoho_sales_order.access_token', token)
        self.env['ir.config_parameter'].sudo().set_param('zoho_sales_order.access_token_expiry', str(expiry))

    # -------------------------------------------------------------------------
    # MAIN ACTION BUTTON - FETCH SINGLE SO BY NUMBER
    # -------------------------------------------------------------------------
    def action_fetch_zoho_so(self):
        if not self.zoho_so_number:
            return {'status': 'error', 'message': 'No Zoho SO Number provided.'}

        client_id = '1000.4UYTN85VKOYO74QTADAX1RSAJ8AQSZ'
        client_secret = 'e2aa34675adff7d47e02c92f1313a3032474fea40a'
        refresh_token = '1000.ab6114c68facba0aabc4c22fdaa24c8e.8f7d372c695a1bcd08782c5ac7d18071'

        # ---------------------------------------------------------------------
        # Step 1: Get access token (cached)
        # ---------------------------------------------------------------------
        access_token = self._get_cached_access_token()
        if not access_token:
            token_url = '/oauth/v2/token'
            params = urllib.parse.urlencode({
                'grant_type': 'refresh_token',
                'client_id': client_id,
                'client_secret': client_secret,
                'refresh_token': refresh_token
            })
            conn = http.client.HTTPSConnection('accounts.zoho.com')
            conn.request('POST', f'{token_url}?{params}')
            res = conn.getresponse()
            token_data = res.read().decode()
            conn.close()

            if res.status != 200:
                return {'status': res.status, 'message': f'Error fetching access token: {token_data}'}

            token_json = json.loads(token_data)
            access_token = token_json.get('access_token')
            expires_in = token_json.get('expires_in', 3600)
            if not access_token:
                return {'status': 'error', 'message': f'Failed to get access token: {token_json}'}
            self._set_cached_access_token(access_token, int(expires_in))

        # ---------------------------------------------------------------------
        # Step 2: Fetch Sales Order from Zoho CRM
        # ---------------------------------------------------------------------
        so_number = self.zoho_so_number
        url = (
            f"/crm/v2/Sales_Orders?"
            f"fields=Account_Name,Description,SO_Number,Product_Details,Grand_Total,Subject,Status"
            f"&criteria=(SO_Number:equals:{so_number})"
        )

        conn = http.client.HTTPSConnection('www.zohoapis.com')
        headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
        conn.request('GET', url, headers=headers)
        res = conn.getresponse()
        data = res.read().decode()
        conn.close()

        if res.status != 200:
            return {'status': res.status, 'message': f'Error fetching sales order: {data}'}

        data_json = json.loads(data)
        if not data_json.get('data'):
            return {'status': 'error', 'message': f'No data found in Zoho response: {data_json}'}

        zoho_so = data_json['data'][0]

        # ---------------------------------------------------------------------
        # Step 3: Map Header Info
        # ---------------------------------------------------------------------
        account_name = ''
        if zoho_so.get('Account_Name'):
            if isinstance(zoho_so['Account_Name'], dict):
                account_name = zoho_so['Account_Name'].get('name', '')
            else:
                account_name = zoho_so['Account_Name']

        if account_name:
            partner = self.env['res.partner'].search([('name', '=', account_name)], limit=1)
            if not partner:
                partner = self.env['res.partner'].create({'name': account_name})
            self.partner_id = partner.id

        self.name = zoho_so.get('Subject') or self.name
        self.origin = zoho_so.get('SO_Number') or ''
        self.note = zoho_so.get('Description') or ''
        self.amount_total = zoho_so.get('Grand_Total') or 0.0
        self.state = 'sale'  # optional: mark confirmed
        self.date_order = fields.Datetime.now()

        # ---------------------------------------------------------------------
        # Step 4: Map Product Lines
        # ---------------------------------------------------------------------
        ordered_items = zoho_so.get('Product_Details') or zoho_so.get('Ordered_Items')

        # Optional: Log Zoho JSON for debugging
        self.env['ir.logging'].create({
            'name': 'Zoho Sales Order JSON',
            'type': 'server',
            'level': 'info',
            'dbname': self.env.cr.dbname,
            'message': json.dumps(zoho_so, indent=2),
            'path': __name__,
            'func': 'action_fetch_zoho_so',
            'line': '0',
        })

        if ordered_items and isinstance(ordered_items, list):
            self.order_line.unlink()  # remove old lines before adding new ones
            for item in ordered_items:
                # Product name normalization
                product_name = ''
                if isinstance(item.get('product'), dict):
                    product_name = item['product'].get('name', '')
                else:
                    product_name = (
                        item.get('Product_Name')
                        or item.get('product_name')
                        or item.get('Name')
                        or item.get('name', '')
                    )

                quantity = float(item.get('quantity') or item.get('Quantity') or 1)
                price_unit = float(
                    item.get('list_price')
                    or item.get('List_Price')
                    or item.get('unit_price')
                    or 0.0
                )

                if not product_name:
                    continue

                # Get or create product
                product = self.env['product.product'].search([('name', '=', product_name)], limit=1)
                if not product:
                    product = self.env['product.product'].create({
                        'name': product_name,
                        'list_price': price_unit,
                    })

                # Use default UoM if product doesn't have one
                uom = product.uom_id.id or self.env['uom.uom'].search([], limit=1).id

                # Create sale order line
                self.env['sale.order.line'].create({
                    'order_id': self.id,
                    'product_id': product.id,
                    'name': product.display_name,
                    'product_uom_qty': quantity,
                    'price_unit': price_unit,
                    'product_uom_id': uom,
                })

        return {'status': 200, 'message': f'Zoho Sales Order {so_number} synced successfully.'}

    # -------------------------------------------------------------------------
    # BULK FETCH (Optional)
    # -------------------------------------------------------------------------
    @api.model
    def fetch_zoho_sales_orders(self):
        client_id = '1000.4UYTN85VKOYO74QTADAX1RSAJ8AQSZ'
        client_secret = 'e2aa34675adff7d47e02c92f1313a3032474fea40a'
        refresh_token = '1000.ab6114c68facba0aabc4c22fdaa24c8e.8f7d372c695a1bcd08782c5ac7d18071'

        token_url = '/oauth/v2/token'
        params = urllib.parse.urlencode({
            'grant_type': 'refresh_token',
            'client_id': client_id,
            'client_secret': client_secret,
            'refresh_token': refresh_token
        })

        conn = http.client.HTTPSConnection('accounts.zoho.com')
        conn.request('POST', f'{token_url}?{params}')
        res = conn.getresponse()
        token_data = res.read().decode()
        conn.close()

        token_json = json.loads(token_data)
        access_token = token_json.get('access_token')
        if not access_token:
            raise Exception(f"Failed to get access token: {token_json}")

        # Fetch multiple SOs
        url = '/crm/v2/Sales_Orders'
        conn = http.client.HTTPSConnection('www.zohoapis.com')
        headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
        conn.request('GET', url, headers=headers)
        res = conn.getresponse()
        sales_order_data = res.read().decode()
        conn.close()

        self.env['ir.logging'].create({
            'name': 'Zoho Bulk SO Fetch',
            'type': 'server',
            'level': 'info',
            'dbname': self.env.cr.dbname,
            'message': sales_order_data,
            'path': __name__,
            'func': 'fetch_zoho_sales_orders',
            'line': '0',
        })
        return sales_order_data
