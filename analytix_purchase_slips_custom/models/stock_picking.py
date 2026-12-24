# -*- coding: utf-8 -*-
from odoo import models, _


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _is_purchase_return(self):
        """Return True when this picking is a return back to a vendor/supplier."""
        self.ensure_one()
        if self.picking_type_id.code != 'outgoing':
            return False
        if self.location_dest_id.usage == 'supplier':
            return True
        if self.return_id and self.return_id.picking_type_id.code == 'incoming':
            return True
        return False

    def _is_sales_return(self):
        """Return True when this picking is a customer return into our warehouse."""
        self.ensure_one()
        if self.picking_type_id.code != 'incoming':
            return False
        if self.location_id.usage == 'customer':
            return True
        if self.return_id and self.return_id.picking_type_id.code == 'outgoing':
            return True
        return False

    def _get_slip_report_title(self):
        """Return a clear, standardized document title for the slip report."""
        self.ensure_one()
        if self._is_purchase_return():
            return _('Purchase Return Slip')
        if self._is_sales_return():
            return _('Customer Return Slip')
        if self.picking_type_id.code == 'incoming':
            return _('Goods Receipt Note')
        if self.picking_type_id.code == 'outgoing':
            return _('Delivery Note')
        return self.picking_type_id._get_code_report_name() or _('Transfer Slip')

    def _get_slip_partner(self):
        """Resolve the vendor/customer partner reliably across receipts, deliveries, and returns."""
        self.ensure_one()
        partner = self.partner_id
        if not partner and self.move_ids:
            partner = self.move_ids[:1].partner_id
        if not partner and self.return_id:
            partner = self.return_id.partner_id or (self.return_id.move_ids[:1].partner_id if self.return_id.move_ids else False)
        if not partner and self.purchase_id:
            partner = self.purchase_id.partner_id
        return partner

    def _get_slip_warehouse_partner(self):
        """Resolve the warehouse partner (falling back to company partner)."""
        self.ensure_one()
        return self.picking_type_id.warehouse_id.partner_id or self.company_id.partner_id

    def _get_slip_company_arabic_details(self, company=None):
        """Return Arabic company details from res.company custom fields if any Arabic value is set."""
        self.ensure_one()
        company = company or self.company_id or self.env.company
        if not company:
            return {}

        def _get_val(field_name):
            if field_name in company._fields:
                val = getattr(company, field_name, False)
                return val.strip() if isinstance(val, str) and val.strip() else False
            return False

        arabic_name = _get_val('company_arabic_name')
        street1 = _get_val('street1_arabic')
        street2 = _get_val('street2_arabic')
        city = _get_val('city_arabic')
        state = _get_val('state_arabic')
        country = _get_val('country_arabic')

        address_lines = []
        if street1:
            address_lines.append(street1)
        if street2:
            address_lines.append(street2)
        city_state = '، '.join([p for p in [city, state] if p])
        if city_state:
            address_lines.append(city_state)
        if country:
            address_lines.append(country)

        if not (arabic_name or address_lines):
            return {}

        return {
            'name': arabic_name,
            'address_lines': address_lines,
            'vat': company.vat or False,
        }

    def _get_slip_partner_details(self, partner):
        """Return a complete dict of partner address and tax details, merging commercial partner fallbacks."""
        self.ensure_one()
        if not partner:
            return {}
        commercial = partner.commercial_partner_id or partner

        # Prefer specific partner address if populated, else fall back to commercial partner address
        has_own_addr = any([partner.street, partner.street2, partner.city, partner.state_id, partner.zip, partner.country_id])
        addr_src = partner if has_own_addr else commercial

        address_lines = []
        if addr_src.street:
            address_lines.append(addr_src.street.strip())
        if addr_src.street2:
            address_lines.append(addr_src.street2.strip())
        city_parts = [p for p in [addr_src.city, addr_src.state_id.name if addr_src.state_id else False, addr_src.zip] if p]
        if city_parts:
            address_lines.append(', '.join(city_parts))
        if addr_src.country_id:
            address_lines.append(addr_src.country_id.name)

        company_partner = self.company_id.partner_id if self.company_id else False
        is_own_company = bool(company_partner and (partner == company_partner or commercial == company_partner))

        vat = (
            partner.vat
            or commercial.vat
            or (self.company_id.vat if is_own_company else False)
            or False
        )
        company_registry = (
            partner.company_registry
            or commercial.company_registry
            or (self.company_id.company_registry if is_own_company else False)
            or False
        )

        return {
            'name': partner.name or commercial.name or '',
            'parent_name': commercial.name if (partner != commercial and commercial.name) else False,
            'address_lines': address_lines,
            'phone': False,
            'email': False,
            'vat': vat,
            'company_registry': company_registry,
        }

    def _get_slip_address_sections(self):
        """Return dynamic left/right address sections with directional headings for all slip types."""
        self.ensure_one()
        partner = self._get_slip_partner()
        warehouse_partner = self._get_slip_warehouse_partner()

        left = False
        right = False

        if self._is_purchase_return():
            if partner:
                left = {'heading': _('Return To'), 'partner': partner}
            if warehouse_partner:
                right = {'heading': _('Return From'), 'partner': warehouse_partner}
        elif self._is_sales_return():
            if partner:
                left = {'heading': _('Return From'), 'partner': partner}
            if warehouse_partner:
                right = {'heading': _('Return To'), 'partner': warehouse_partner}
        elif self.picking_type_id.code == 'incoming':
            if partner:
                left = {'heading': _('Received From'), 'partner': partner}
            if warehouse_partner:
                right = {'heading': _('Received To'), 'partner': warehouse_partner}
        elif self.picking_type_id.code == 'outgoing':
            if warehouse_partner:
                left = {'heading': _('Delivered From'), 'partner': warehouse_partner}
            if partner:
                right = {'heading': _('Delivered To'), 'partner': partner}
        else:
            if warehouse_partner:
                left = {'heading': _('From'), 'partner': warehouse_partner}
            if partner:
                right = {'heading': _('To'), 'partner': partner}

        return {
            'left': left,
            'right': right,
        }

    def _get_slip_date_label(self):
        """Return context-appropriate date label for the slip."""
        self.ensure_one()
        if self._is_purchase_return() or self._is_sales_return():
            return _('Return Date')
        if self.picking_type_id.code == 'incoming':
            return _('Receipt Date')
        return _('Shipping Date')

    def _get_slip_qty_labels(self):
        """Return (ordered_label, done_label) matching the picking direction."""
        self.ensure_one()
        if self._is_purchase_return() or self._is_sales_return():
            return (_('Return Qty'), _('Returned'))
        if self.picking_type_id.code == 'incoming':
            return (_('Ordered'), _('Received'))
        return (_('Ordered'), _('Delivered'))

    def _get_slip_totals(self):
        """Return summary totals (line_count, total_ordered, total_done) for the slip table."""
        self.ensure_one()
        if self.state == 'done' and self.move_line_ids:
            moves = self.move_ids.filtered(lambda m: m.state != 'cancel')
            total_ordered = sum(moves.mapped('product_uom_qty'))
            total_done = sum(self.move_line_ids.mapped('quantity'))
            line_count = len(moves) or len(self.move_line_ids)
        else:
            moves = self.move_ids.filtered(lambda m: m.product_uom_qty)
            total_ordered = sum(moves.mapped('product_uom_qty'))
            total_done = sum(moves.mapped('quantity'))
            line_count = len(moves)
        return {
            'line_count': line_count,
            'total_ordered': total_ordered,
            'total_done': total_done,
        }

    def _get_move_pricing_info(self, move):
        """Resolve unit price, discount, taxes, and currency for a stock.move (receipt, return, or delivery)."""
        self.ensure_one()
        company = self.company_id or self.env.company
        product = move.product_id
        target_uom = move.product_uom or product.uom_id

        # 1. Purchase Order Line (direct or via returned move)
        po_line = move.purchase_line_id
        if not po_line and move.origin_returned_move_id:
            po_line = move.origin_returned_move_id.purchase_line_id
        if po_line:
            unit_price = po_line.price_unit
            if po_line.product_uom_id and target_uom and po_line.product_uom_id != target_uom:
                unit_price = po_line.product_uom_id._compute_price(unit_price, target_uom)
            return {
                'unit_price': unit_price,
                'discount': po_line.discount or 0.0,
                'taxes': po_line.tax_ids,
                'currency': po_line.currency_id or company.currency_id,
            }

        # 2. Sale Order Line (direct or via returned move)
        if 'sale_line_id' in move._fields:
            so_line = move.sale_line_id
            if not so_line and move.origin_returned_move_id:
                so_line = move.origin_returned_move_id.sale_line_id
            if so_line:
                unit_price = so_line.price_unit
                if so_line.product_uom_id and target_uom and so_line.product_uom_id != target_uom:
                    unit_price = so_line.product_uom_id._compute_price(unit_price, target_uom)
                so_taxes = so_line.tax_ids if 'tax_ids' in so_line._fields else so_line.tax_id
                return {
                    'unit_price': unit_price,
                    'discount': so_line.discount or 0.0,
                    'taxes': so_taxes,
                    'currency': so_line.currency_id or company.currency_id,
                }

        # 3. Fallback to move price_unit or product cost/list price + default company taxes
        is_purchase_side = self._is_purchase_return() or (self.picking_type_id.code == 'incoming' and not self._is_sales_return())
        if move.price_unit and move.price_unit > 0:
            unit_price = move.price_unit
        elif is_purchase_side:
            unit_price = product.standard_price
        else:
            unit_price = product.lst_price
        if product.uom_id and target_uom and product.uom_id != target_uom:
            unit_price = product.uom_id._compute_price(unit_price, target_uom)

        default_taxes = (product.supplier_taxes_id if is_purchase_side else product.taxes_id).filtered(
            lambda t: t.company_id == company
        )
        return {
            'unit_price': unit_price,
            'discount': 0.0,
            'taxes': default_taxes,
            'currency': company.currency_id,
        }

    def _get_slip_pricing_data(self):
        """Return structured line rows with Unit Price, VAT, Subtotal, Total, and document totals."""
        self.ensure_one()
        company = self.company_id or self.env.company
        partner = self._get_slip_partner()
        currency = self.purchase_id.currency_id if self.purchase_id else company.currency_id

        moves = self.move_ids.filtered(lambda m: m.state != 'cancel' and (m.product_uom_qty or m.quantity))
        has_serial = bool(
            self.state == 'done'
            and self.env.user.has_group('stock.group_lot_on_delivery_slip')
            and self.move_line_ids.mapped('lot_id')
        )

        lines = []
        amount_untaxed = 0.0
        amount_tax = 0.0
        amount_total = 0.0
        total_ordered = 0.0
        total_done = 0.0

        for move in moves:
            pinfo = self._get_move_pricing_info(move)
            line_currency = pinfo['currency'] or currency
            if currency == company.currency_id and line_currency != company.currency_id:
                currency = line_currency

            unit_price = pinfo['unit_price']
            discount = pinfo['discount']
            net_unit_price = unit_price * (1.0 - discount / 100.0)
            taxes = pinfo['taxes']
            tax_names = ', '.join(taxes.mapped('name')) if taxes else '-'

            desc = ''
            if move.description_picking and move.description_picking != move.product_id.name:
                desc = move._get_report_description_picking() if hasattr(move, '_get_report_description_picking') else move.description_picking
                if desc == move.product_id.display_name or desc == move.product_id.name:
                    desc = ''

            if has_serial and move.move_line_ids:
                for idx, ml in enumerate(move.move_line_ids):
                    qty_done = ml.quantity
                    qty_ordered = move.product_uom_qty if idx == 0 else 0.0
                    uom = ml.product_uom_id or move.product_uom
                    tax_res = taxes.compute_all(
                        net_unit_price,
                        currency=line_currency,
                        quantity=qty_done,
                        product=move.product_id,
                        partner=partner,
                    )
                    sub = tax_res['total_excluded']
                    tot = tax_res['total_included']
                    tax_amt = tot - sub

                    amount_untaxed += sub
                    amount_tax += tax_amt
                    amount_total += tot
                    total_ordered += qty_ordered
                    total_done += qty_done

                    lines.append({
                        'sl_no': len(lines) + 1,
                        'product_name': move.product_id.display_name,
                        'description': desc,
                        'lot_name': ml.lot_id.name or '',
                        'qty_ordered': qty_ordered,
                        'qty_done': qty_done,
                        'uom_name': uom.name if uom else '',
                        'unit_price': unit_price,
                        'discount': discount,
                        'tax_names': tax_names,
                        'price_subtotal': sub,
                        'price_tax': tax_amt,
                        'price_total': tot,
                        'currency': line_currency,
                    })
            else:
                qty_ordered = move.product_uom_qty
                qty_done = move.quantity
                calc_qty = qty_done if self.state == 'done' else (qty_done or qty_ordered)
                uom = move.product_uom
                tax_res = taxes.compute_all(
                    net_unit_price,
                    currency=line_currency,
                    quantity=calc_qty,
                    product=move.product_id,
                    partner=partner,
                )
                sub = tax_res['total_excluded']
                tot = tax_res['total_included']
                tax_amt = tot - sub

                amount_untaxed += sub
                amount_tax += tax_amt
                amount_total += tot
                total_ordered += qty_ordered
                total_done += qty_done

                lines.append({
                    'sl_no': len(lines) + 1,
                    'product_name': move.product_id.display_name,
                    'description': desc,
                    'lot_name': '',
                    'qty_ordered': qty_ordered,
                    'qty_done': qty_done,
                    'uom_name': uom.name if uom else '',
                    'unit_price': unit_price,
                    'discount': discount,
                    'tax_names': tax_names,
                    'price_subtotal': sub,
                    'price_tax': tax_amt,
                    'price_total': tot,
                    'currency': line_currency,
                })

        return {
            'lines': lines,
            'has_serial': has_serial,
            'currency': currency,
            'line_count': len(lines),
            'total_ordered': total_ordered,
            'total_done': total_done,
            'amount_untaxed': amount_untaxed,
            'amount_tax': amount_tax,
            'amount_total': amount_total,
        }
