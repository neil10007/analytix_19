import ast
import calendar
import json
import logging
import re
import urllib.parse
from types import SimpleNamespace
from typing import Any, List, Optional
from datetime import datetime, date, timedelta
import odoo
from odoo import http
from odoo.http import request, Response, _request_stack
from odoo.modules.registry import Registry

_logger = logging.getLogger(__name__)

_TOOL_STATUS_LABELS = {
    'get_financial_balances': 'Checking live financial & bank balances...',
    'get_unpaid_invoices_or_bills': 'Fetching unpaid invoices & bills...',
    'get_document_details': 'Looking up document details & line items...',
    'get_recent_payments': 'Checking recent payments...',
    'get_sales_and_expenses_summary': 'Calculating sales & expenses summary...',
    'get_credit_and_debit_notes': 'Fetching credit & debit notes...',
    'get_account_or_journal_transactions': 'Reviewing account & journal transactions...',
    'search_accounting_documents': 'Searching accounting documents...',
    'get_partner_details_and_history': 'Loading customer/vendor profile & history...',
    'get_product_details_and_history': 'Loading product details & sales history...',
    'get_financial_report': 'Generating financial report...',
    'get_aged_partner_report': 'Computing aged receivables/payables...',
    'analyze_financial_comparison': 'Running financial comparison & analysis...',
    'get_top_partners': 'Ranking top customers & vendors...',
    'get_business_kpis_and_analytics': 'Calculating business KPIs & analytics...',
    'register_document_payment': 'Registering payment...',
    'post_accounting_document': 'Posting accounting document...',
    'cancel_accounting_document': 'Cancelling accounting document...',
    'lock_accounting_period_info': 'Checking accounting period lock info...',
    'create_draft_invoice': 'Creating draft customer invoice...',
    'create_draft_bill': 'Creating draft vendor bill...',
    'create_accounting_document': 'Creating accounting document...',
    'create_inventory_product': 'Creating inventory product...',
    'view_invoices_or_bills': 'Loading invoices & bills view...',
    'view_products_master': 'Loading products & inventory...',
    'view_partners_master': 'Loading customers & vendors...',
    'view_payments_or_journal_entries': 'Loading payments & journal entries...',
    'open_odoo_view': 'Preparing 360 Accounting view...',
    'get_today_total_invoices': "Checking today's invoices...",
    'get_today_total_expenses': "Checking today's expenses...",
    'get_today_invoice_list_view': "Loading today's invoice list...",
    'get_today_invoices_with_pdf_links': "Loading today's invoices & PDF links...",
    'get_available_products': 'Checking available products...',
    'odoo_search_read': 'Querying 360 Accounting records...',
    'odoo_read_group': 'Aggregating accounting data...',
    'odoo_raw_sql_query': 'Running database analytics query...',
    'odoo_inspect_model_fields': 'Inspecting accounting fields...',
    'discover_installed_models': 'Discovering installed database models...',
    'get_pos_sessions_and_orders': 'Checking live POS sessions & orders...',
    'get_combined_sales_details': 'Checking Sales Orders, POS Orders & Invoices...',
}


def _extract_chunk_text(token):
    """Extract plain text from a LangChain AIMessageChunk or message token."""
    content = getattr(token, 'content', '')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get('type') == 'text' and item.get('text'):
                parts.append(item['text'])
        return ''.join(parts)
    return ''


class _StreamingToolAgent:
    """Tool-calling agent exposing `agent.stream({'messages': ...}, stream_mode='messages')`.

    Yields `(token, metadata)` tuples token-by-token so SSE responses stream
    immediately while executing Odoo ORM tools safely on the active thread.
    """

    def __init__(self, llm, tools, system_prompt, max_iterations=6, tool_runner=None):
        self.llm = llm
        self.tools = tools
        self.tool_map = {t.name: t for t in tools}
        self.system_prompt = system_prompt
        self.max_iterations = max_iterations
        self.tool_runner = tool_runner

    def _normalize_messages(self, raw_messages):
        from langchain_core.messages import SystemMessage, HumanMessage, AIMessage, BaseMessage

        normalized = []
        has_system = False
        for m in raw_messages:
            if isinstance(m, BaseMessage):
                if isinstance(m, SystemMessage):
                    has_system = True
                normalized.append(m)
            elif isinstance(m, dict):
                role = (m.get('role') or 'user').lower()
                content = m.get('content', '')
                if role == 'system':
                    has_system = True
                    normalized.append(SystemMessage(content=content))
                elif role == 'assistant':
                    normalized.append(AIMessage(content=content))
                else:
                    normalized.append(HumanMessage(content=content))
        if not has_system and self.system_prompt:
            normalized.insert(0, SystemMessage(content=self.system_prompt))
        return normalized

    def stream(self, inputs, stream_mode="messages"):
        from langchain_core.messages import AIMessageChunk, ToolMessage

        messages = self._normalize_messages(inputs.get("messages", []))
        llm_with_tools = self.llm.bind_tools(self.tools)

        for iteration in range(self.max_iterations):
            gathered = None
            for chunk in llm_with_tools.stream(messages):
                gathered = chunk if gathered is None else gathered + chunk
                text = _extract_chunk_text(chunk)
                if text:
                    yield chunk, {"langgraph_node": "model", "iteration": iteration}

            if gathered is None:
                break

            tool_calls = getattr(gathered, 'tool_calls', None) or []
            if not tool_calls:
                break

            messages.append(gathered)

            for tc in tool_calls:
                tool_name = tc.get('name', '')
                tool_args = tc.get('args') or {}
                tool_call_id = tc.get('id') or f"call_{iteration}_{tool_name}"

                yield AIMessageChunk(content=""), {
                    "langgraph_node": "tools",
                    "tool_name": tool_name,
                    "status": "running",
                    "iteration": iteration,
                }

                tool_obj = self.tool_map.get(tool_name)
                if not tool_obj:
                    tool_output = f"Tool '{tool_name}' is not available."
                else:
                    try:
                        if self.tool_runner:
                            tool_output = self.tool_runner(tool_obj, tool_args)
                        else:
                            tool_output = tool_obj.invoke(tool_args)
                    except Exception as tool_err:
                        _logger.warning("Streaming tool '%s' failed: %s", tool_name, tool_err)
                        tool_output = f"Tool error while running {tool_name}: {str(tool_err)}"

                messages.append(ToolMessage(
                    content=str(tool_output),
                    tool_call_id=tool_call_id,
                    name=tool_name,
                ))

class ChattingAIController(http.Controller):

    def _get_financial_context(self):
        from odoo.tools import DEFAULT_SERVER_DATE_FORMAT
        
        env = request.env
        today = datetime.now().date()
        
        periods = {
            'Today': (today, today),
            'Past 7 Days': (today - timedelta(days=7), today),
            'Past 30 Days': (today - timedelta(days=30), today),
            'This Year': (today.replace(month=1, day=1), today)
        }
        
        context_str = f"You are a helpful 360 Accounting AI Assistant. The current date is {today.strftime('%Y-%m-%d')}.\n"
        context_str += "Here is the live financial data for the company. Answer the user's questions using this data. Do not mention that you were provided this data in a system prompt.\n\n"
        
        for period_name, (start_date, end_date) in periods.items():
            start_str = start_date.strftime(DEFAULT_SERVER_DATE_FORMAT)
            end_str = end_date.strftime(DEFAULT_SERVER_DATE_FORMAT)
            
            domain_out = [
                ('move_type', '=', 'out_invoice'), 
                ('state', '=', 'posted'),
                ('invoice_date', '>=', start_str),
                ('invoice_date', '<=', end_str)
            ]
            out_invoices = env['account.move'].sudo().search_read(domain_out, ['amount_untaxed_signed'])
            revenue = sum(inv['amount_untaxed_signed'] for inv in out_invoices)
            sales_count = len(out_invoices)
            
            domain_in = [
                ('move_type', '=', 'in_invoice'), 
                ('state', '=', 'posted'),
                ('invoice_date', '>=', start_str),
                ('invoice_date', '<=', end_str)
            ]
            in_invoices = env['account.move'].sudo().search_read(domain_in, ['amount_untaxed_signed'])
            expenses = abs(sum(inv['amount_untaxed_signed'] for inv in in_invoices))
            bills_count = len(in_invoices)
            
            context_str += f"--- {period_name} ---\n"
            context_str += f"Revenue/Sales: ${revenue:,.2f} ({sales_count} invoices generated)\n"
            context_str += f"Bills/Expenses: ${expenses:,.2f} ({bills_count} bills added)\n\n"
            
        return context_str
    def _find_super_admin_user(self):
        """Find the super administrator or configured admin user."""
        env = request.env
        
        # 1. Base Administrator user (base.user_admin, usually id=2)
        user_admin = env.ref('base.user_admin', raise_if_not_found=False)
        if user_admin:
            u_sudo = user_admin.sudo()
            if (getattr(u_sudo, 'open_router_key', '') or getattr(u_sudo, 'llama_api_key', '') or getattr(u_sudo, 'groq_api_key', '') or '').strip():
                return u_sudo

        # 2. Check users with base.group_system (Administration / Settings)
        group_system = env.ref('base.group_system', raise_if_not_found=False)
        if group_system:
            for u in group_system.sudo().users.sorted(key=lambda r: r.id):
                if (getattr(u, 'open_router_key', '') or getattr(u, 'llama_api_key', '') or getattr(u, 'groq_api_key', '') or '').strip():
                    return u

        # 3. Check user with login 'admin'
        admin_by_login = env['res.users'].sudo().search([('login', '=', 'admin')], limit=1)
        if admin_by_login and (getattr(admin_by_login, 'open_router_key', '') or getattr(admin_by_login, 'llama_api_key', '') or getattr(admin_by_login, 'groq_api_key', '') or '').strip():
            return admin_by_login

        # 4. Check user ID 2 or ID 1
        for uid in (2, 1):
            u = env['res.users'].sudo().browse(uid)
            if u.exists() and (getattr(u, 'open_router_key', '') or getattr(u, 'llama_api_key', '') or getattr(u, 'groq_api_key', '') or '').strip():
                return u

        # 5. Search any user with open_router_key or llama_api_key set in the system
        user_with_key = env['res.users'].sudo().search([
            '|',
            ('open_router_key', '!=', False),
            ('llama_api_key', '!=', False)
        ], order='id asc', limit=1)
        if user_with_key:
            return user_with_key

        # Fallback to user_admin even if empty
        if user_admin:
            return user_admin.sudo()

        return None

    def _get_ai_settings(self):
        """Retrieve AI API key, model name, and system prompt.
        If the current user has not configured their own API key, automatically fall back to
        the super admin's configuration so all users can use the AI assistant seamlessly.
        """
        user = request.env.user
        company = request.env.company or getattr(user, 'company_id', None)
        admin_user = self._find_super_admin_user()

        # 1. API KEY
        user_key = (
            getattr(user, 'open_router_key', '') or 
            getattr(user, 'llama_api_key', '') or 
            getattr(user, 'groq_api_key', '') or 
            ''
        ).strip()

        admin_key = ''
        if admin_user:
            admin_key = (
                getattr(admin_user, 'open_router_key', '') or 
                getattr(admin_user, 'llama_api_key', '') or 
                getattr(admin_user, 'groq_api_key', '') or 
                ''
            ).strip()

        company_key = (
            (company and getattr(company, 'open_router_key', '')) or 
            (company and getattr(company, 'groq_api_key', '')) or 
            ''
        ).strip()

        config_param_key = (
            request.env['ir.config_parameter'].sudo().get_param('analytix.open_router_key', '') or
            request.env['ir.config_parameter'].sudo().get_param('open_router_key', '') or
            request.env['ir.config_parameter'].sudo().get_param('groq_api_key', '') or
            request.env['ir.config_parameter'].sudo().get_param('llama_api_key', '') or
            ''
        ).strip()

        api_key = user_key or admin_key or company_key or config_param_key

        # 2. MODEL NAME
        user_model = (getattr(user, 'chatting_model', '') or getattr(user, 'openrouter_model', '') or '').strip()
        admin_model = ''
        if admin_user:
            admin_model = (getattr(admin_user, 'chatting_model', '') or getattr(admin_user, 'openrouter_model', '') or '').strip()

        company_model = (company and getattr(company, 'openrouter_model', '') or '').strip()
        config_param_model = (
            request.env['ir.config_parameter'].sudo().get_param('chatting_model', '') or
            request.env['ir.config_parameter'].sudo().get_param('analytix.openrouter_model', '') or
            ''
        ).strip()

        # If user has their own key and customized model, use user's model
        # Otherwise, prefer admin's model, then user model, company, config param, or default
        if user_key and user_model:
            model_name = user_model
        elif admin_model:
            model_name = admin_model
        elif user_model:
            model_name = user_model
        elif company_model:
            model_name = company_model
        elif config_param_model:
            model_name = config_param_model
        else:
            model_name = "meta-llama/llama-3.3-70b-instruct:free"

        # 3. SYSTEM PROMPT
        user_prompt = (getattr(user, 'chatting_system_prompt', '') or '').strip()
        admin_prompt = ''
        if admin_user:
            admin_prompt = (getattr(admin_user, 'chatting_system_prompt', '') or '').strip()
        config_param_prompt = (request.env['ir.config_parameter'].sudo().get_param('chatting_system_prompt', '') or '').strip()

        system_prompt = user_prompt or admin_prompt or config_param_prompt

        return {
            'api_key': api_key,
            'model_name': model_name,
            'system_prompt': system_prompt,
        }

    def _build_agent_runtime(self, message, history, ai_config, streaming=False):
        api_key = ai_config['api_key']
        model_name = ai_config['model_name']

        from langchain_openai import ChatOpenAI
        from langchain_core.tools import tool
        if not streaming:
            from langchain_classic.agents import create_tool_calling_agent, AgentExecutor
            from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

        if True:

            def _ensure_list(val):
                if not val:
                    return []
                if isinstance(val, list):
                    return val
                if isinstance(val, tuple):
                    return list(val)
                if isinstance(val, str):
                    val_str = val.strip()
                    if not val_str or val_str in ('[]', 'null', 'None'):
                        return []
                    try:
                        parsed = ast.literal_eval(val_str)
                        if isinstance(parsed, (list, tuple)):
                            return list(parsed)
                        if isinstance(parsed, str):
                            return [parsed]
                    except Exception:
                        pass
                    try:
                        parsed = json.loads(val_str)
                        if isinstance(parsed, list):
                            return parsed
                        if isinstance(parsed, str):
                            return [parsed]
                    except Exception:
                        pass
                    if ',' in val_str:
                        return [s.strip() for s in val_str.split(',') if s.strip()]
                    return [val_str]
                return []

            def _clean_domain(domain_input):
                if not domain_input:
                    return []
                parsed = domain_input
                if isinstance(domain_input, str):
                    val_str = domain_input.strip()
                    if not val_str or val_str in ('[]', 'null', 'None'):
                        return []
                    try:
                        parsed = ast.literal_eval(val_str)
                    except Exception:
                        try:
                            parsed = json.loads(val_str)
                        except Exception:
                            if any(k in val_str.upper() for k in ('BILL', 'INV', 'PO', 'SO')) or '/' in val_str:
                                return ['|', ('name', 'ilike', val_str), ('ref', 'ilike', val_str)]
                            parsed = []

                if isinstance(parsed, tuple):
                    if len(parsed) == 3 and isinstance(parsed[0], str):
                        return [parsed]
                    parsed = list(parsed)

                if isinstance(parsed, list):
                    clean_terms = []
                    for item in parsed:
                        if isinstance(item, (list, tuple)):
                            if len(item) == 3:
                                clean_terms.append((str(item[0]), str(item[1]), item[2]))
                            elif len(item) == 1 and isinstance(item[0], (list, tuple)):
                                clean_terms.append(tuple(item[0]))
                        elif isinstance(item, str) and item in ('&', '|', '!'):
                            clean_terms.append(item)
                        elif isinstance(item, str):
                            try:
                                p_term = ast.literal_eval(item)
                                if isinstance(p_term, (list, tuple)) and len(p_term) == 3:
                                    clean_terms.append(tuple(p_term))
                            except Exception:
                                pass
                    return clean_terms
                return []

            def _sanitize_fields(model_obj, fields_input):
                if not fields_input:
                    return None
                raw_list = _ensure_list(fields_input)
                if not raw_list:
                    return None
                alias_map = {
                    'vendor': 'partner_id',
                    'customer': 'partner_id',
                    'partner': 'partner_id',
                    'client': 'partner_id',
                    'date': 'invoice_date' if 'invoice_date' in model_obj._fields else ('date_order' if 'date_order' in model_obj._fields else 'create_date'),
                    'bill_date': 'invoice_date',
                    'invoice_date': 'invoice_date',
                    'due_date': 'invoice_date_due',
                    'total': 'amount_total',
                    'total_amount': 'amount_total',
                    'amount': 'amount_total',
                    'tax': 'amount_tax',
                    'tax_amount': 'amount_tax',
                    'subtotal': 'amount_untaxed',
                    'untaxed': 'amount_untaxed',
                    'status': 'state',
                    'state': 'state',
                }
                sanitized = []
                for f in raw_list:
                    if not isinstance(f, str):
                        continue
                    fname = f.strip().lower()
                    actual = alias_map.get(fname, fname)
                    if actual in model_obj._fields and actual not in sanitized:
                        sanitized.append(actual)
                return sanitized if sanitized else None

            def _currency_name(curr):
                if not curr:
                    return "SAR"
                name = getattr(curr, 'name', '') or ""
                sym = getattr(curr, 'symbol', '') or name
                if any(ord(c) >= 0xE000 for c in sym):
                    return name
                return sym or "SAR"

            def _get_vat_report_pdf_url(move_id):
                env = request.env
                if env.ref('advanced_vat_invoice.action_report_vat_report', raise_if_not_found=False):
                    return f"/report/pdf/advanced_vat_invoice.action_report_vat_report/{move_id}"
                elif env.ref('advanced_vat_invoice.action_vat_invoice', raise_if_not_found=False):
                    return f"/report/pdf/advanced_vat_invoice.action_vat_invoice/{move_id}"
                elif env.ref('account.report_invoice_with_payments', raise_if_not_found=False):
                    return f"/report/pdf/account.report_invoice_with_payments/{move_id}"
                return f"/report/pdf/advanced_vat_invoice.action_report_vat_report/{move_id}"

            def _format_value(val):
                if isinstance(val, tuple) and len(val) == 2:
                    return {"id": val[0], "name": val[1]}
                elif isinstance(val, (datetime, date)):
                    return val.strftime('%Y-%m-%d')
                return val

            def _format_record(rec):
                if isinstance(rec, dict):
                    return {k: _format_value(v) for k, v in rec.items()}
                return rec

            def _parse_period_dates(period_str: str = "", date_from: str = "", date_to: str = ""):
                today = datetime.now().date()
                if date_from and date_to:
                    return str(date_from).strip(), str(date_to).strip()
                elif date_from:
                    return str(date_from).strip(), today.strftime('%Y-%m-%d')
                elif date_to:
                    return '2000-01-01', str(date_to).strip()

                p = (period_str or 'this_month').lower().strip()
                year = today.year

                # Check if specific 4-digit year mentioned (e.g. 2024, 2025, 2026)
                year_match = re.search(r'\b(20\d\d)\b', p)
                if year_match:
                    year = int(year_match.group(1))

                # Check for explicit date ranges in period_str: YYYY-MM-DD to YYYY-MM-DD
                dates_found = re.findall(r'\b(\d{4}-\d{2}-\d{2})\b', p)
                if len(dates_found) >= 2:
                    return dates_found[0], dates_found[1]
                elif len(dates_found) == 1:
                    return dates_found[0], dates_found[0]

                if any(k in p for k in ['all', 'all_time', 'everything', 'any', 'all dates']):
                    return "", ""

                if any(k in p for k in ['today']):
                    return today.strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d')

                if any(k in p for k in ['yesterday']):
                    yest = today - timedelta(days=1)
                    return yest.strftime('%Y-%m-%d'), yest.strftime('%Y-%m-%d')

                if any(k in p for k in ['past_7_days', 'past 7 days', 'last 7 days', 'last 7', '7 days']):
                    return (today - timedelta(days=7)).strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d')

                if any(k in p for k in ['past_30_days', 'past 30 days', 'last 30 days', 'last 30', '30 days']):
                    return (today - timedelta(days=30)).strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d')

                if any(k in p for k in ['this_week', 'this week', 'current week']):
                    start_week = today - timedelta(days=today.weekday())
                    return start_week.strftime('%Y-%m-%d'), today.strftime('%Y-%m-%d')

                if any(k in p for k in ['last_week', 'last week', 'previous week']):
                    start_last_week = today - timedelta(days=today.weekday() + 7)
                    end_last_week = start_last_week + timedelta(days=6)
                    return start_last_week.strftime('%Y-%m-%d'), end_last_week.strftime('%Y-%m-%d')

                if any(k in p for k in ['last_year', 'last year', 'previous year']):
                    return f'{year-1}-01-01', f'{year-1}-12-31'

                if any(k in p for k in ['this_year', 'this year', 'ytd', 'current year']) or p == 'year':
                    return f'{year}-01-01', today.strftime('%Y-%m-%d')

                if any(k in p for k in ['last_month', 'last month', 'previous month']):
                    first_this = today.replace(day=1)
                    last_prev = first_this - timedelta(days=1)
                    first_prev = last_prev.replace(day=1)
                    return first_prev.strftime('%Y-%m-%d'), last_prev.strftime('%Y-%m-%d')

                # Quarters
                if any(k in p for k in ['q1', 'first quarter']):
                    return f'{year}-01-01', f'{year}-03-31'
                if any(k in p for k in ['q2', 'second quarter']):
                    return f'{year}-04-01', f'{year}-06-30'
                if any(k in p for k in ['q3', 'third quarter']):
                    return f'{year}-07-01', f'{year}-09-30'
                if any(k in p for k in ['q4', 'fourth quarter']):
                    return f'{year}-10-01', f'{year}-12-31'

                # Month ranges (e.g. between January and March)
                if 'jan' in p and 'mar' in p:
                    return f'{year}-01-01', f'{year}-03-31'
                if 'apr' in p and 'jun' in p:
                    return f'{year}-04-01', f'{year}-06-30'
                if 'jul' in p and 'sep' in p:
                    return f'{year}-07-01', f'{year}-09-30'
                if 'oct' in p and 'dec' in p:
                    return f'{year}-10-01', f'{year}-12-31'

                month_map = {
                    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6,
                    'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11, 'december': 12,
                    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6, 'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12
                }
                for mname, mnum in month_map.items():
                    if mname in p:
                        _, last_day = calendar.monthrange(year, mnum)
                        return f'{year}-{mnum:02d}-01', f'{year}-{mnum:02d}-{last_day:02d}'

                # Default this month: from 1st of this month to today
                return f'{year}-{today.month:02d}-01', today.strftime('%Y-%m-%d')

            # =========================================================================
            # LEVEL 1 & LEVEL 2: FINANCIAL BALANCES & LOOKUPS
            # =========================================================================

            @tool
            def get_financial_balances() -> str:
                """Calculates and returns real-time company financial balances directly from 360 Accounting database:
                - Total Accounts Receivable (money customers owe us across all unpaid/partial customer invoices)
                - Total Accounts Payable (money we owe vendors across all unpaid/partial vendor bills)
                - Net Working Position (Receivables minus Payables)
                - Real-time balances for ALL Bank and Cash accounts (SNB, Bank, Cash, etc.)
                - Total Bank & Cash liquidity
                Use this whenever the user asks for invoice balance, bank balance, customer owe amount, vendor owe amount, total receivable, or total payable."""
                env = request.env
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)

                # Total Accounts Receivable (customer invoices)
                out_invoices = env['account.move'].sudo().search([
                    ('move_type', '=', 'out_invoice'),
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial'])
                ])
                total_receivable = sum(out_invoices.mapped('amount_residual'))
                rec_count = len(out_invoices)

                # Total Accounts Payable (vendor bills)
                in_invoices = env['account.move'].sudo().search([
                    ('move_type', '=', 'in_invoice'),
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial'])
                ])
                total_payable = sum(in_invoices.mapped('amount_residual'))
                pay_count = len(in_invoices)

                # Bank & Cash Journals
                bank_cash_journals = env['account.journal'].sudo().search([('type', 'in', ['bank', 'cash'])])
                bank_accounts = []
                total_cash_and_bank = 0.0
                for j in bank_cash_journals:
                    acc = j.default_account_id
                    if acc:
                        lines = env['account.move.line'].sudo().search([
                            ('account_id', '=', acc.id),
                            ('parent_state', '=', 'posted')
                        ])
                        bal = sum(lines.mapped('balance'))
                        total_cash_and_bank += bal
                        bank_accounts.append({
                            'journal': j.name,
                            'type': j.type.title(),
                            'account': acc.name,
                            'code': getattr(acc, 'code', '') or '',
                            'balance': bal
                        })

                res = f"### 360 Accounting — Live Financial Balances\n\n"
                res += f"#### Outstanding Balances (Receivables & Payables)\n"
                res += f"• **Total Accounts Receivable (Customers owe us):** **{total_receivable:,.2f} {curr}** ({rec_count} unpaid customer invoice(s))\n"
                res += f"• **Total Accounts Payable (We owe vendors):** **{total_payable:,.2f} {curr}** ({pay_count} unpaid vendor bill(s))\n"
                net_pos = total_receivable - total_payable
                res += f"• **Net Position (Receivables − Payables):** **{net_pos:,.2f} {curr}**\n\n"

                res += f"#### Bank & Cash Accounts Liquidity\n"
                if bank_accounts:
                    res += f"| Journal | Account | Code | Type | Current Balance |\n"
                    res += f"|---|---|---|---|---|\n"
                    for b in bank_accounts:
                        res += f"| **{b['journal']}** | {b['account']} | {b['code']} | {b['type']} | **{b['balance']:,.2f} {curr}** |\n"
                    res += f"\n• **Total Bank & Cash Liquidity:** **{total_cash_and_bank:,.2f} {curr}**\n\n"
                else:
                    res += "No bank or cash journals found.\n\n"

                res += f"Quick Document Action Links:\n"
                res += f"- [View Unpaid Customer Invoices](/web#action=account.action_move_out_invoice_type)\n"
                res += f"- [View Unpaid Vendor Bills](/web#action=account.action_move_in_invoice_type)"
                return res

            @tool
            def get_unpaid_invoices_or_bills(
                doc_type: str = "invoice",
                partner_name: str = "",
                min_amount: float = 0.0,
                max_amount: float = 0.0,
                days_overdue: int = 0,
                is_overdue: bool = False,
                due_window: str = "",
                limit: int = 15
            ) -> str:
                """Fetch real unpaid or partially paid customer invoices or vendor bills with advanced filtering:
                'doc_type': 'invoice' (customer invoices), 'bill' (vendor bills), or 'all'.
                'partner_name': Customer or vendor name to filter by.
                'min_amount': Minimum total/due amount threshold (e.g. 50000).
                'max_amount': Maximum amount filter.
                'days_overdue': Filter for invoices overdue by more than X days (e.g. 30).
                'is_overdue': True to only return documents whose due date has passed.
                'due_window': 'today', 'this_month', 'next_week', or 'overdue'.
                'limit': Maximum records (default 15)."""
                env = request.env
                today = datetime.now().date()
                clean_type = (doc_type or 'invoice').lower().strip()
                domain = [
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial']),
                ]
                if any(k in clean_type for k in ['bill', 'in_invoice', 'vendor', 'expense']):
                    domain.append(('move_type', '=', 'in_invoice'))
                    type_title = 'Unpaid Vendor Bills'
                elif any(k in clean_type for k in ['all', 'both']):
                    domain.append(('move_type', 'in', ['out_invoice', 'in_invoice']))
                    type_title = 'Unpaid Invoices & Bills'
                else:
                    domain.append(('move_type', '=', 'out_invoice'))
                    type_title = 'Unpaid Customer Invoices'

                if partner_name:
                    domain.append(('partner_id.name', 'ilike', partner_name.strip()))

                # Due date filters
                if is_overdue or days_overdue > 0:
                    cutoff = today - timedelta(days=int(days_overdue))
                    domain.append(('invoice_date_due', '<', cutoff.strftime('%Y-%m-%d')))
                elif due_window:
                    dw = due_window.lower().strip()
                    if dw == 'today':
                        domain.append(('invoice_date_due', '=', today.strftime('%Y-%m-%d')))
                    elif dw == 'next_week':
                        domain.extend([
                            ('invoice_date_due', '>=', today.strftime('%Y-%m-%d')),
                            ('invoice_date_due', '<=', (today + timedelta(days=7)).strftime('%Y-%m-%d'))
                        ])
                    elif dw in ('this_month', 'month'):
                        start_m, end_m = _parse_period_dates('this_month')
                        domain.extend([
                            ('invoice_date_due', '>=', start_m),
                            ('invoice_date_due', '<=', end_m)
                        ])

                safe_limit = min(max(int(limit or 15), 1), 50)
                records = env['account.move'].sudo().search(domain, order='invoice_date desc, id desc')

                # Filter by min_amount / max_amount in Python on amount_residual or amount_total
                if min_amount and float(min_amount) > 0:
                    records = records.filtered(lambda r: (r.amount_residual >= float(min_amount)) or (r.amount_total >= float(min_amount)))
                if max_amount and float(max_amount) > 0:
                    records = records.filtered(lambda r: (r.amount_residual <= float(max_amount)) or (r.amount_total <= float(max_amount)))

                total_matched = len(records)
                records = records[:safe_limit]

                if not records:
                    p_str = f" for partner '{partner_name}'" if partner_name else ""
                    filter_desc = []
                    if min_amount:
                        filter_desc.append(f"above {min_amount:,.2f}")
                    if is_overdue or days_overdue:
                        filter_desc.append(f"overdue by > {days_overdue} days" if days_overdue else "overdue")
                    f_str = f" with filter ({', '.join(filter_desc)})" if filter_desc else ""
                    return f"No {type_title.lower()} found in 360 Accounting database{p_str}{f_str}."

                total_residual_sum = sum(records.mapped('amount_residual'))
                total_amount_sum = sum(records.mapped('amount_total'))
                primary_currency = _currency_name(records[0].currency_id) if records else 'SAR'

                request._trigger_odoo_action = {
                    'name': type_title,
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.move',
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'domain': domain,
                    'target': 'current',
                }

                res = f"### 📋 {type_title}\n\n"
                res += f"• **Total Found:** **{total_matched}** document(s) | **Total Due:** **{total_residual_sum:,.2f} {primary_currency}**\n\n"
                res += f"[📂 Open {type_title} List in 360 Accounting](action:open_view?model=account.move&domain={urllib.parse.quote(json.dumps(domain))}&name={urllib.parse.quote(type_title)}&view_mode=list,form)\n\n"
                res += f"Found **{total_matched}** {type_title} in 360 Accounting:\n\n"
                for idx, inv in enumerate(records, 1):
                    partner = inv.partner_id.name if inv.partner_id else "N/A"
                    curr = _currency_name(inv.currency_id)
                    inv_name = inv.name or f"Draft #{inv.id}"
                    doc_kind = "Vendor Bill" if inv.move_type == 'in_invoice' else "Customer Invoice"
                    pay_status = "Partially Paid" if inv.payment_state == 'partial' else "Not Paid"

                    res += f"{idx}. **{inv_name}** ({doc_kind})\n"
                    if inv.partner_id:
                        res += f"   • **Customer/Partner:** **[{partner}](ask:Show me all invoices and financial details for {partner})**\n"
                    else:
                        res += f"   • **Customer/Partner:** {partner}\n"
                    res += f"   • **Invoice Date:** {inv.invoice_date or 'N/A'} | **Due Date:** {inv.invoice_date_due or 'N/A'}\n"
                    res += f"   • **Status:** {inv.state.title()} | **Payment Status:** {pay_status}\n"
                    res += f"   • **Untaxed:** {inv.amount_untaxed:,.2f} {curr} | **Tax:** {inv.amount_tax:,.2f} {curr}\n"
                    res += f"   • **Total Amount:** {inv.amount_total:,.2f} {curr}\n"
                    res += f"   • **Amount Due (Residual):** {inv.amount_residual:,.2f} {curr}\n"
                    res += f"   • [View Document](/web#id={inv.id}&model=account.move&view_type=form)"
                    if inv.move_type == 'out_invoice':
                        res += f" · [Download Tax Invoice PDF]({_get_vat_report_pdf_url(inv.id)})"
                    res += "\n\n"

                res += f"**Summary:**\n"
                res += f"• **Count Displayed:** {len(records)} of {total_matched} document(s)\n"
                res += f"• **Total Amount:** {total_amount_sum:,.2f} {primary_currency}\n"
                res += f"• **Total Outstanding (Amount Due):** {total_residual_sum:,.2f} {primary_currency}\n"
                return res

            @tool
            def get_document_details(reference: str) -> str:
                """Get complete details and line items for ANY vendor bill, customer invoice, credit note, purchase order, or sales order by its reference/number (e.g. 'BILL/2026/09/0001', 'INV/2026/0001', 'PO00001', 'SO00001', or numeric ID).
                Returns vendor/customer name, dates, status, payment status, untaxed/tax/total amounts, and all line items (products, quantities, unit prices, subtotals) with direct links."""
                env = request.env
                clean_ref = (reference or '').strip()
                if not clean_ref:
                    return "Please provide a document reference or order number (e.g. 'BILL/2026/09/0001')."

                if clean_ref.lower() in ('invoices', 'invoice', 'bills', 'bill', 'orders', 'order', 'document', 'documents', 'unpaid', 'all'):
                    return "Notice: `get_document_details` is for retrieving a SINGLE specific document by its exact reference number (e.g. 'BILL/2026/09/0001' or 'INV/2026/00035'). To view or list all unpaid documents, call `get_unpaid_invoices_or_bills(doc_type='invoice')` or `get_unpaid_invoices_or_bills(doc_type='bill')`."

                # 1. Search in account.move (Bills, Invoices, Credit Notes)
                move = None
                if 'account.move' in env:
                    move_domain = ['|', '|', ('name', '=ilike', clean_ref), ('ref', '=ilike', clean_ref), ('payment_reference', '=ilike', clean_ref)]
                    moves = env['account.move'].sudo().search(move_domain, limit=1, order='id desc')
                    if not moves:
                        moves = env['account.move'].sudo().search(['|', ('name', 'ilike', clean_ref), ('ref', 'ilike', clean_ref)], limit=1, order='id desc')
                    if not moves and clean_ref.isdigit():
                        moves = env['account.move'].sudo().search([('id', '=', int(clean_ref))], limit=1)
                    if moves:
                        move = moves[0]

                if move:
                    request._viewed_doc = {'model': 'account.move', 'id': move.id, 'name': move.name or clean_ref}
                    type_label = {
                        'out_invoice': 'Customer Invoice',
                        'in_invoice': 'Vendor Bill',
                        'out_refund': 'Customer Credit Note',
                        'in_refund': 'Vendor Credit Note',
                        'entry': 'Journal Entry'
                    }.get(move.move_type, 'Accounting Document')

                    curr_sym = _currency_name(move.currency_id)
                    partner_role = 'Vendor' if move.move_type in ('in_invoice', 'in_refund') else 'Customer'
                    partner_name = move.partner_id.name if move.partner_id else 'N/A'
                    
                    state_dict = dict(move._fields['state'].selection) if hasattr(move._fields.get('state'), 'selection') else {}
                    state_label = state_dict.get(move.state, move.state.title() if move.state else 'Draft')
                    
                    pay_state_label = 'N/A'
                    if hasattr(move, 'payment_state') and move.payment_state:
                        pay_dict = dict(move._fields['payment_state'].selection) if hasattr(move._fields.get('payment_state'), 'selection') else {}
                        pay_state_label = pay_dict.get(move.payment_state, move.payment_state.replace('_', ' ').title())

                    lines_data = []
                    for idx, line in enumerate(move.invoice_line_ids, 1):
                        if line.product_id:
                            p_clean = line.product_id.name
                            p_disp = line.product_id.display_name
                            prod_name = f"[{p_disp}](ask:Show details and sales history for product {p_clean})"
                        else:
                            prod_name = line.name or 'Item'
                        taxes_str = ', '.join(line.tax_ids.mapped('name')) if line.tax_ids else 'None'
                        lines_data.append({
                            'item_no': idx,
                            'product': prod_name,
                            'quantity': float(line.quantity or 0.0),
                            'unit_price': float(line.price_unit or 0.0),
                            'taxes': taxes_str,
                            'subtotal': float(line.price_subtotal or 0.0),
                        })

                    res = f"Found **{type_label}**: **{move.name or clean_ref}** (ID: {move.id})\n\n"
                    if move.partner_id:
                        res += f"• **{partner_role}:** **[{partner_name}](ask:Show me all invoices and financial details for {partner_name})**\n"
                    else:
                        res += f"• **{partner_role}:** {partner_name}\n"
                    res += f"• **Bill/Invoice Date:** {move.invoice_date or 'N/A'}\n"
                    res += f"• **Due Date:** {move.invoice_date_due or 'N/A'}\n"
                    res += f"• **Document Status:** {state_label}\n"
                    res += f"• **Payment Status:** {pay_state_label}\n"
                    res += f"• **Untaxed Amount:** {move.amount_untaxed:,.2f} {curr_sym}\n"
                    res += f"• **Tax Amount:** {move.amount_tax:,.2f} {curr_sym}\n"
                    res += f"• **Total Amount:** {move.amount_total:,.2f} {curr_sym}\n"
                    if getattr(move, 'amount_residual', None) is not None:
                        res += f"• **Amount Due (Residual):** {move.amount_residual:,.2f} {curr_sym}\n"

                    if lines_data:
                        res += f"\n**Line Items ({len(lines_data)} item(s)):**\n"
                        res += "| # | Product / Description | Qty | Unit Price | Tax | Subtotal |\n"
                        res += "|---|-----------------------|-----|------------|-----|----------|\n"
                        for l in lines_data:
                            res += f"| {l['item_no']} | {l['product']} | {l['quantity']} | {l['unit_price']:,.2f} | {l['taxes']} | {l['subtotal']:,.2f} {curr_sym} |\n"

                    res += f"\nDirect Document Action Links:\n"
                    if move.move_type in ('out_invoice', 'out_refund', 'in_invoice'):
                        res += f"- [Download Tax Invoice PDF]({_get_vat_report_pdf_url(move.id)})\n"
                    res += f"- [View Document](/web#id={move.id}&model=account.move&view_type=form)"
                    return res

                # 2. Search in purchase.order
                if 'purchase.order' in env:
                    po_domain = ['|', ('name', '=ilike', clean_ref), ('partner_ref', '=ilike', clean_ref)]
                    pos = env['purchase.order'].sudo().search(po_domain, limit=1, order='id desc')
                    if not pos:
                        pos = env['purchase.order'].sudo().search(['|', ('name', 'ilike', clean_ref), ('partner_ref', 'ilike', clean_ref)], limit=1, order='id desc')
                    if not pos and clean_ref.isdigit():
                        pos = env['purchase.order'].sudo().search([('id', '=', int(clean_ref))], limit=1)
                    if pos:
                        p = pos[0]
                        request._viewed_doc = {'model': 'purchase.order', 'id': p.id, 'name': p.name}
                        curr_sym = _currency_name(p.currency_id)
                        res = f"Found **Purchase Order**: **{p.name}** (ID: {p.id})\n\n"
                        res += f"• **Vendor:** {p.partner_id.name if p.partner_id else 'N/A'}\n"
                        res += f"• **Order Date:** {p.date_order or 'N/A'}\n"
                        res += f"• **Status:** {p.state.title() if p.state else 'Draft'}\n"
                        res += f"• **Untaxed Amount:** {p.amount_untaxed:,.2f} {curr_sym}\n"
                        res += f"• **Total Amount:** {p.amount_total:,.2f} {curr_sym}\n\n"
                        if p.order_line:
                            res += f"**Line Items ({len(p.order_line)} item(s)):**\n"
                            res += "| # | Product | Qty | Unit Price | Subtotal |\n"
                            res += "|---|---------|-----|------------|----------|\n"
                            for idx, line in enumerate(p.order_line, 1):
                                res += f"| {idx} | {line.name} | {line.product_qty} | {line.price_unit:,.2f} | {line.price_subtotal:,.2f} {curr_sym} |\n"
                        res += f"\nDirect Action Links:\n- [View Document](/web#id={p.id}&model=purchase.order&view_type=form)"
                        return res

                # 3. Search in sale.order
                if 'sale.order' in env:
                    so_domain = ['|', ('name', '=ilike', clean_ref), ('client_order_ref', '=ilike', clean_ref)]
                    sos = env['sale.order'].sudo().search(so_domain, limit=1, order='id desc')
                    if not sos:
                        sos = env['sale.order'].sudo().search(['|', ('name', 'ilike', clean_ref), ('client_order_ref', 'ilike', clean_ref)], limit=1, order='id desc')
                    if not sos and clean_ref.isdigit():
                        sos = env['sale.order'].sudo().search([('id', '=', int(clean_ref))], limit=1)
                    if sos:
                        s = sos[0]
                        request._viewed_doc = {'model': 'sale.order', 'id': s.id, 'name': s.name}
                        curr_sym = _currency_name(s.currency_id)
                        res = f"Found **Sales Order**: **{s.name}** (ID: {s.id})\n\n"
                        res += f"• **Customer:** {s.partner_id.name if s.partner_id else 'N/A'}\n"
                        res += f"• **Order Date:** {s.date_order or 'N/A'}\n"
                        res += f"• **Status:** {s.state.title() if s.state else 'Draft'}\n"
                        res += f"• **Untaxed Amount:** {s.amount_untaxed:,.2f} {curr_sym}\n"
                        res += f"• **Total Amount:** {s.amount_total:,.2f} {curr_sym}\n\n"
                        if s.order_line:
                            res += f"**Line Items ({len(s.order_line)} item(s)):**\n"
                            res += "| # | Product | Qty | Unit Price | Subtotal |\n"
                            res += "|---|---------|-----|------------|----------|\n"
                            for idx, line in enumerate(s.order_line, 1):
                                res += f"| {idx} | {line.name} | {line.product_uom_qty} | {line.price_unit:,.2f} | {line.price_subtotal:,.2f} {curr_sym} |\n"
                        res += f"\nDirect Action Links:\n- [View Document](/web#id={s.id}&model=sale.order&view_type=form)"
                        return res

                return f"No document, vendor bill, invoice, or order was found matching reference '{clean_ref}' in 360 Accounting."

            @tool
            def get_recent_payments(
                payment_type: str = "all",
                partner_name: str = "",
                limit: int = 10,
                today_only: bool = False,
                date_from: str = "",
                date_to: str = ""
            ) -> str:
                """Retrieve real payment records directly from 360 Accounting database (account.payment):
                'payment_type': 'inbound' (payments received from customers), 'outbound' (payments made to vendors), or 'all'.
                'partner_name': Optional partner name filter.
                'limit': Number of payments to return (default 10).
                'today_only': Set to True to retrieve only payments received/sent today.
                'date_from' / 'date_to': Optional date range filters (YYYY-MM-DD)."""
                env = request.env
                today = datetime.now().date()
                domain = []
                ptype = (payment_type or 'all').lower().strip()
                if 'inbound' in ptype or 'received' in ptype or 'customer' in ptype:
                    domain.append(('payment_type', '=', 'inbound'))
                    title = "Customer Payments Received"
                elif 'outbound' in ptype or 'sent' in ptype or 'vendor' in ptype or 'made' in ptype:
                    domain.append(('payment_type', '=', 'outbound'))
                    title = "Vendor Payments Sent"
                else:
                    title = "Recent Payments"

                if today_only:
                    domain.append(('date', '=', today.strftime('%Y-%m-%d')))
                elif date_from or date_to:
                    if date_from:
                        domain.append(('date', '>=', date_from.strip()))
                    if date_to:
                        domain.append(('date', '<=', date_to.strip()))

                if partner_name:
                    domain.append(('partner_id.name', 'ilike', partner_name.strip()))

                safe_limit = min(max(int(limit or 10), 1), 50)
                payments = env['account.payment'].sudo().search(domain, limit=safe_limit, order='date desc, id desc')

                if not payments:
                    p_str = f" for '{partner_name}'" if partner_name else ""
                    t_str = f" today ({today.strftime('%Y-%m-%d')})" if today_only else ""
                    return f"No {title.lower()} found in 360 Accounting{p_str}{t_str}."

                total_amt = sum(payments.mapped('amount'))
                comp_curr = _currency_name(env.company.currency_id)

                res = f"### {title} ({len(payments)} record(s))\n\n"
                res += "| # | Payment Ref | Date | Partner | Amount | Journal | Type | Status |\n"
                res += "|---|-------------|------|---------|--------|---------|------|--------|\n"
                for idx, p in enumerate(payments, 1):
                    partner = p.partner_id.name if p.partner_id else "N/A"
                    p_link = f"**[{partner}](ask:Show me all invoices and financial details for {partner})**" if p.partner_id else "—"
                    curr = _currency_name(p.currency_id)
                    journal_name = p.journal_id.name if p.journal_id else "N/A"
                    type_str = "Customer (In)" if p.payment_type == 'inbound' else "Vendor (Out)"
                    res += f"| {idx} | **{p.name or 'Draft'}** | {p.date} | {p_link} | **{p.amount:,.2f} {curr}** | {journal_name} | {type_str} | {p.state.title()} |\n"

                res += f"\n• **Total Payments Amount:** **{total_amt:,.2f} {comp_curr}**\n\n"
                res += "Direct Action Links:\n"
                for p in payments[:3]:
                    res += f"- [View Payment {p.name}](/web#id={p.id}&model=account.payment&view_type=form)\n"
                return res

            @tool
            def get_sales_and_expenses_summary(
                period: str = "this_month",
                date_from: str = "",
                date_to: str = "",
                department_or_account: str = ""
            ) -> str:
                """Calculates exact sales, revenue, and expenses for any given period, department, or account.
                'period': 'this_month', 'last_month', 'this_year', 'last_year', 'august', or date ranges like 'between January and March'.
                'date_from' / 'date_to': Specific dates (YYYY-MM-DD).
                'department_or_account': Optional name of analytic account, department, or expense account."""
                env = request.env
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)

                d_from, d_to = _parse_period_dates(period, date_from, date_to)

                # Sales / Invoices
                sales_domain = [
                    ('move_type', '=', 'out_invoice'),
                    ('state', '=', 'posted'),
                    ('invoice_date', '>=', d_from),
                    ('invoice_date', '<=', d_to)
                ]
                sales_invoices = env['account.move'].sudo().search(sales_domain)
                sales_count = len(sales_invoices)
                sales_untaxed = sum(sales_invoices.mapped('amount_untaxed_signed'))
                sales_tax = sum(sales_invoices.mapped('amount_tax_signed'))
                sales_total = sum(sales_invoices.mapped('amount_total_signed'))

                # Expenses / Bills
                exp_domain = [
                    ('move_type', '=', 'in_invoice'),
                    ('state', '=', 'posted'),
                    ('invoice_date', '>=', d_from),
                    ('invoice_date', '<=', d_to)
                ]
                bills = env['account.move'].sudo().search(exp_domain)
                bills_count = len(bills)
                bills_untaxed = abs(sum(bills.mapped('amount_untaxed_signed')))
                bills_tax = abs(sum(bills.mapped('amount_tax_signed')))
                bills_total = abs(sum(bills.mapped('amount_total_signed')))

                # Department / Account filter if requested
                dept_lines_summary = ""
                if department_or_account:
                    q = department_or_account.strip()
                    dept_domain = [
                        ('parent_state', '=', 'posted'),
                        ('date', '>=', d_from),
                        ('date', '<=', d_to),
                        '|', '|',
                        ('account_id.name', 'ilike', q),
                        ('account_id.code', 'ilike', q),
                        ('analytic_distribution', 'ilike', q) if 'analytic_distribution' in env['account.move.line']._fields else ('name', 'ilike', q)
                    ]
                    matching_lines = env['account.move.line'].sudo().search(dept_domain)
                    dept_debit = sum(matching_lines.mapped('debit'))
                    dept_credit = sum(matching_lines.mapped('credit'))
                    dept_balance = sum(matching_lines.mapped('balance'))
                    dept_lines_summary = f"\n#### Breakdown for '{q}' ({d_from} to {d_to}):\n"
                    dept_lines_summary += f"• **Total Debit:** {dept_debit:,.2f} {curr}\n"
                    dept_lines_summary += f"• **Total Credit:** {dept_credit:,.2f} {curr}\n"
                    dept_lines_summary += f"• **Net Balance:** {dept_balance:,.2f} {curr} ({len(matching_lines)} journal item(s))\n"

                net_income = sales_untaxed - bills_untaxed

                res = f"### Financial Summary ({d_from} to {d_to})\n\n"
                res += f"#### Customer Sales & Invoices\n"
                res += f"• **Invoices Generated:** {sales_count} invoice(s)\n"
                res += f"• **Untaxed Sales (Revenue):** **{sales_untaxed:,.2f} {curr}**\n"
                res += f"• **VAT / Sales Tax:** {sales_tax:,.2f} {curr}\n"
                res += f"• **Total Sales Amount:** **{sales_total:,.2f} {curr}**\n\n"

                res += f"#### Vendor Bills & Expenses\n"
                res += f"• **Bills Recorded:** {bills_count} bill(s)\n"
                res += f"• **Untaxed Expenses:** **{bills_untaxed:,.2f} {curr}**\n"
                res += f"• **VAT / Purchase Tax:** {bills_tax:,.2f} {curr}\n"
                res += f"• **Total Expenses Amount:** **{bills_total:,.2f} {curr}**\n\n"

                res += f"#### Operating Result\n"
                res += f"• **Net Operating Income (Sales − Expenses):** **{net_income:,.2f} {curr}**\n"

                if dept_lines_summary:
                    res += dept_lines_summary

                return res

            @tool
            def get_credit_and_debit_notes(note_type: str = "all", limit: int = 15) -> str:
                """Retrieve credit notes and debit notes from 360 Accounting database.
                'note_type': 'credit_note' (customer & vendor credit notes), 'debit_note' (debit notes), or 'all'.
                'limit': Maximum results (default 15)."""
                env = request.env
                domain = [('state', '=', 'posted')]
                nt = (note_type or 'all').lower().strip()
                if 'credit' in nt:
                    domain.append(('move_type', 'in', ['out_refund', 'in_refund']))
                    title = "Credit Notes"
                elif 'debit' in nt:
                    if hasattr(env['account.move'], 'debit_origin_id'):
                        domain.append(('debit_origin_id', '!=', False))
                    title = "Debit Notes"
                else:
                    domain.append(('move_type', 'in', ['out_refund', 'in_refund']))
                    title = "Credit & Debit Notes"

                safe_limit = min(max(int(limit or 15), 1), 50)
                notes = env['account.move'].sudo().search(domain, limit=safe_limit, order='invoice_date desc, id desc')
                if not notes:
                    return f"No {title.lower()} found in 360 Accounting database."

                curr_sym = _currency_name(env.company.currency_id)
                res = f"### {title} ({len(notes)} found)\n\n"
                for idx, n in enumerate(notes, 1):
                    partner = n.partner_id.name if n.partner_id else "N/A"
                    p_link = f"**[{partner}](ask:Show me all invoices and financial details for {partner})**" if n.partner_id else "N/A"
                    c = _currency_name(n.currency_id)
                    kind = "Customer Credit Note" if n.move_type == 'out_refund' else ("Vendor Credit Note" if n.move_type == 'in_refund' else "Debit Note")
                    res += f"{idx}. **{n.name}** ({kind}) | Partner: {p_link} | Date: {n.invoice_date or 'N/A'} | Total: **{n.amount_total:,.2f} {c}** | Status: {n.state.title()}\n"
                    res += f"   [View Document](/web#id={n.id}&model=account.move&view_type=form)\n\n"
                return res

            @tool
            def get_account_or_journal_transactions(
                account_code_or_name: str = "",
                journal_name_or_code: str = "",
                limit: int = 15
            ) -> str:
                """Retrieve posted accounting transactions for a specific account (e.g. '400000', '101001', 'Bank') or specific journal.
                'account_code_or_name': Account code or name to filter by.
                'journal_name_or_code': Journal name or code.
                'limit': Max lines to return (default 15)."""
                env = request.env
                domain = [('parent_state', '=', 'posted')]

                if account_code_or_name:
                    ac = account_code_or_name.strip()
                    domain.extend(['|', ('account_id.code', '=ilike', f"{ac}%"), ('account_id.name', 'ilike', ac)])

                if journal_name_or_code:
                    jc = journal_name_or_code.strip()
                    domain.extend(['|', ('journal_id.name', 'ilike', jc), ('journal_id.code', '=ilike', jc)])

                safe_limit = min(max(int(limit or 15), 1), 50)
                lines = env['account.move.line'].sudo().search(domain, limit=safe_limit, order='date desc, id desc')
                if not lines:
                    return f"No posted transactions found for account '{account_code_or_name}' / journal '{journal_name_or_code}'."

                curr = _currency_name(env.company.currency_id)
                res = f"### Transactions for '{account_code_or_name or journal_name_or_code}' ({len(lines)} record(s))\n\n"
                res += "| Date | Number / Entry | Account | Partner | Debit | Credit | Balance |\n"
                res += "|------|----------------|---------|---------|-------|--------|---------|\n"
                for l in lines:
                    pname = l.partner_id.name if l.partner_id else "—"
                    mname = l.move_id.name if l.move_id else f"#{l.id}"
                    acc_str = f"{l.account_id.name} [{l.account_id.code}]" if getattr(l.account_id, 'code', False) else l.account_id.name
                    res += f"| {l.date} | **{mname}** | {acc_str} | {pname} | {l.debit:,.2f} | {l.credit:,.2f} | **{l.balance:,.2f} {curr}** |\n"
                return res

            # =========================================================================
            # LEVEL 3: ACCOUNTING REPORTS
            # =========================================================================

            @tool
            def get_financial_report(
                report_name: str = "pnl",
                date_from: str = "",
                date_to: str = "",
                period: str = "this_year"
            ) -> str:
                """Generates real accounting statements directly from 360 Accounting General Ledger move lines:
                - 'pnl' or 'profit_and_loss': Profit & Loss statement (Revenue, Direct Costs, Operating Expenses, Net Profit)
                - 'balance_sheet': Balance Sheet (Current Assets, Fixed Assets, Liabilities, Equity)
                - 'trial_balance': Trial Balance with Total Debit = Total Credit verification
                - 'tax_report' or 'vat_report': Official VAT Report (Sales VAT, Purchase VAT, Net Tax Payable)
                - 'general_ledger': General Ledger overview
                'period': 'this_year', 'last_year', 'this_month', 'last_month', or custom date range."""
                env = request.env
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)
                r_type = (report_name or 'pnl').lower().strip()

                d_from, d_to = _parse_period_dates(period, date_from, date_to)

                # 1. PROFIT AND LOSS STATEMENT
                if any(k in r_type for k in ['pnl', 'profit', 'loss', 'income_statement', 'revenue', 'net_profit']):
                    # Income accounts
                    inc_lines = env['account.move.line'].sudo().search([
                        ('parent_state', '=', 'posted'),
                        ('account_id.account_type', 'in', ['income', 'income_other']),
                        ('date', '>=', d_from),
                        ('date', '<=', d_to)
                    ])
                    # Direct costs
                    cogs_lines = env['account.move.line'].sudo().search([
                        ('parent_state', '=', 'posted'),
                        ('account_id.account_type', '=', 'expense_direct_cost'),
                        ('date', '>=', d_from),
                        ('date', '<=', d_to)
                    ])
                    # Operating expenses & depreciation
                    exp_lines = env['account.move.line'].sudo().search([
                        ('parent_state', '=', 'posted'),
                        ('account_id.account_type', 'in', ['expense', 'expense_depreciation']),
                        ('date', '>=', d_from),
                        ('date', '<=', d_to)
                    ])

                    total_revenue = -sum(inc_lines.mapped('balance'))
                    total_cogs = sum(cogs_lines.mapped('balance'))
                    gross_profit = total_revenue - total_cogs
                    total_opex = sum(exp_lines.mapped('balance'))
                    net_profit = gross_profit - total_opex

                    res = f"### Profit and Loss Statement\n"
                    res += f"**Reporting Period:** {d_from} to {d_to} | **Currency:** {curr}\n\n"
                    res += f"| Financial Category | Amount ({curr}) |\n"
                    res += f"|---|---|\n"
                    res += f"| **Total Operating Revenue** | **{total_revenue:,.2f}** |\n"
                    res += f"| Less: Cost of Goods Sold / Direct Costs | ({total_cogs:,.2f}) |\n"
                    res += f"| **Gross Profit** | **{gross_profit:,.2f}** |\n"
                    res += f"| Less: Operating Expenses & Depreciation | ({total_opex:,.2f}) |\n"
                    res += f"| **Net Profit / (Loss)** | **{net_profit:,.2f}** |\n\n"

                    # Top expense accounts
                    if exp_lines:
                        res += f"#### Major Operating Expense Accounts:\n"
                        acc_map = {}
                        for l in exp_lines:
                            acc_map[l.account_id.name] = acc_map.get(l.account_id.name, 0.0) + l.balance
                        sorted_exp = sorted(acc_map.items(), key=lambda x: x[1], reverse=True)[:5]
                        for aname, abal in sorted_exp:
                            res += f"• **{aname}:** {abal:,.2f} {curr}\n"

                    # Trigger opening P&L in Odoo
                    pl_action_ref = env.ref('account_reports.action_account_report_pl', raise_if_not_found=False)
                    if pl_action_ref:
                        request._trigger_odoo_action = {
                            'type': 'ir.actions.client',
                            'tag': 'account_report',
                            'name': f'Profit & Loss – {d_from} to {d_to}',
                            'context': {
                                'report_id': pl_action_ref.id,
                                'date_from': d_from,
                                'date_to': d_to,
                            },
                            'target': 'current',
                        }
                    else:
                        pl_domain = [
                            ('parent_state', '=', 'posted'),
                            ('account_id.account_type', 'in', ['income', 'income_other', 'expense', 'expense_direct_cost', 'expense_depreciation']),
                        ]
                        if d_from:
                            pl_domain.append(('date', '>=', d_from))
                        if d_to:
                            pl_domain.append(('date', '<=', d_to))
                        request._trigger_odoo_action = {
                            'name': f'Profit & Loss – Journal Items ({d_from} to {d_to})',
                            'type': 'ir.actions.act_window',
                            'res_model': 'account.move.line',
                            'views': [[False, 'list'], [False, 'form']],
                            'view_mode': 'list,form',
                            'domain': pl_domain,
                            'context': {'group_by': ['account_id']},
                            'target': 'current',
                        }
                    return res

                # 2. BALANCE SHEET
                elif any(k in r_type for k in ['balance_sheet', 'balancesheet', 'sheet']):
                    # Assets
                    cash_bank = sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', '=', 'asset_cash'), ('date', '<=', d_to)]).mapped('balance'))
                    receivables = sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', '=', 'asset_receivable'), ('date', '<=', d_to)]).mapped('balance'))
                    current_assets = sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', 'in', ['asset_current', 'asset_prepayments']), ('date', '<=', d_to)]).mapped('balance'))
                    fixed_assets = sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', '=', 'asset_fixed'), ('date', '<=', d_to)]).mapped('balance'))
                    total_assets = cash_bank + receivables + current_assets + fixed_assets

                    # Liabilities
                    payables = -sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', '=', 'liability_payable'), ('date', '<=', d_to)]).mapped('balance'))
                    current_liab = -sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', 'in', ['liability_current', 'liability_credit_card']), ('date', '<=', d_to)]).mapped('balance'))
                    non_current_liab = -sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', '=', 'liability_non_current'), ('date', '<=', d_to)]).mapped('balance'))
                    total_liabilities = payables + current_liab + non_current_liab

                    # Equity
                    equity = -sum(env['account.move.line'].sudo().search([('parent_state', '=', 'posted'), ('account_id.account_type', 'in', ['equity', 'equity_unaffected']), ('date', '<=', d_to)]).mapped('balance'))

                    res = f"### Balance Sheet\n"
                    res += f"**As of Date:** {d_to} | **Currency:** {curr}\n\n"
                    res += f"#### Assets\n"
                    res += f"• **Cash & Bank Balances:** {cash_bank:,.2f} {curr}\n"
                    res += f"• **Accounts Receivable:** {receivables:,.2f} {curr}\n"
                    res += f"• **Other Current Assets & Prepayments:** {current_assets:,.2f} {curr}\n"
                    res += f"• **Fixed / Non-Current Assets:** {fixed_assets:,.2f} {curr}\n"
                    res += f"• **TOTAL ASSETS:** **{total_assets:,.2f} {curr}**\n\n"

                    res += f"#### Liabilities\n"
                    res += f"• **Accounts Payable:** {payables:,.2f} {curr}\n"
                    res += f"• **Other Current Liabilities & Credit Cards:** {current_liab:,.2f} {curr}\n"
                    res += f"• **Non-Current Liabilities:** {non_current_liab:,.2f} {curr}\n"
                    res += f"• **TOTAL LIABILITIES:** **{total_liabilities:,.2f} {curr}**\n\n"

                    res += f"#### Equity\n"
                    res += f"• **Retained / Unaffected Earnings:** {equity:,.2f} {curr}\n"
                    res += f"• **TOTAL LIABILITIES & EQUITY:** **{(total_liabilities + equity):,.2f} {curr}**\n"

                    # Trigger opening Balance Sheet in Odoo
                    bs_action_ref = env.ref('account_reports.action_account_report_bs', raise_if_not_found=False)
                    if bs_action_ref:
                        request._trigger_odoo_action = {
                            'type': 'ir.actions.client',
                            'tag': 'account_report',
                            'name': f'Balance Sheet – {d_to}',
                            'context': {
                                'report_id': bs_action_ref.id,
                                'date_from': d_from,
                                'date_to': d_to,
                            },
                            'target': 'current',
                        }
                    else:
                        bs_domain = [
                            ('parent_state', '=', 'posted'),
                            ('account_id.account_type', 'in', [
                                'asset_cash', 'asset_receivable', 'asset_current', 'asset_prepayments',
                                'asset_fixed', 'liability_payable', 'liability_current',
                                'liability_credit_card', 'liability_non_current', 'equity', 'equity_unaffected'
                            ]),
                        ]
                        if d_to:
                            bs_domain.append(('date', '<=', d_to))
                        request._trigger_odoo_action = {
                            'name': f'Balance Sheet – Journal Items (up to {d_to})',
                            'type': 'ir.actions.act_window',
                            'res_model': 'account.move.line',
                            'views': [[False, 'list'], [False, 'form']],
                            'view_mode': 'list,form',
                            'domain': bs_domain,
                            'context': {'group_by': ['account_id']},
                            'target': 'current',
                        }
                    return res

                # 3. TRIAL BALANCE
                elif any(k in r_type for k in ['trial_balance', 'trial', 'tb']):
                    accounts = env['account.account'].sudo().search([], order='code asc, id asc')
                    tb_rows = []
                    sum_debit = 0.0
                    sum_credit = 0.0
                    for a in accounts:
                        lines = env['account.move.line'].sudo().search([
                            ('account_id', '=', a.id),
                            ('parent_state', '=', 'posted'),
                            ('date', '<=', d_to)
                        ])
                        if lines:
                            dr = sum(lines.mapped('debit'))
                            cr = sum(lines.mapped('credit'))
                            bal = dr - cr
                            sum_debit += dr
                            sum_credit += cr
                            code_str = getattr(a, 'code', '') or ''
                            tb_rows.append({
                                'code': code_str,
                                'name': a.name,
                                'debit': dr,
                                'credit': cr,
                                'balance': bal
                            })

                    res = f"### Trial Balance (As of {d_to})\n\n"
                    res += "| Code | Account Name | Total Debit | Total Credit | Net Balance |\n"
                    res += "|------|--------------|-------------|--------------|-------------|\n"
                    for r in tb_rows[:30]:
                        res += f"| {r['code']} | {r['name']} | {r['debit']:,.2f} | {r['credit']:,.2f} | **{r['balance']:,.2f}** |\n"

                    res += f"\n**Trial Balance Reconciliation:**\n"
                    res += f"• **Total Debit:** **{sum_debit:,.2f} {curr}**\n"
                    res += f"• **Total Credit:** **{sum_credit:,.2f} {curr}**\n"
                    diff = sum_debit - sum_credit
                    balanced_label = "The trial balance is **fully balanced**." if abs(diff) < 0.01 else f"Difference of **{diff:,.2f} {curr}** detected."
                    res += f"• **Difference (Debit − Credit):** **{diff:,.2f} {curr}** → {balanced_label}\n"

                    # Trigger opening the Trial Balance in Odoo (use native account report if available,
                    # else fall back to opening Journal Items filtered by date)
                    tb_action_ref = env.ref('account_reports.action_account_report_trial_balance', raise_if_not_found=False)
                    if tb_action_ref:
                        request._trigger_odoo_action = {
                            'type': 'ir.actions.client',
                            'tag': 'account_report',
                            'name': f'Trial Balance – {d_to}',
                            'context': {
                                'report_id': tb_action_ref.id,
                                'date_from': d_from,
                                'date_to': d_to,
                            },
                            'target': 'current',
                        }
                    else:
                        # Fallback: open Journal Items (account.move.line) for the period
                        tb_domain = [('parent_state', '=', 'posted')]
                        if d_to:
                            tb_domain.append(('date', '<=', d_to))
                        if d_from:
                            tb_domain.append(('date', '>=', d_from))
                        request._trigger_odoo_action = {
                            'name': f'Trial Balance – Journal Items (up to {d_to})',
                            'type': 'ir.actions.act_window',
                            'res_model': 'account.move.line',
                            'views': [[False, 'list'], [False, 'form']],
                            'view_mode': 'list,form',
                            'domain': tb_domain,
                            'context': {'group_by': ['account_id']},
                            'target': 'current',
                        }
                    return res

                # 4. TAX / VAT REPORT
                elif any(k in r_type for k in ['tax', 'vat']):
                    out_invs = env['account.move'].sudo().search([
                        ('move_type', 'in', ['out_invoice', 'out_refund']),
                        ('state', '=', 'posted'),
                        ('invoice_date', '>=', d_from),
                        ('invoice_date', '<=', d_to)
                    ])
                    in_invs = env['account.move'].sudo().search([
                        ('move_type', 'in', ['in_invoice', 'in_refund']),
                        ('state', '=', 'posted'),
                        ('invoice_date', '>=', d_from),
                        ('invoice_date', '<=', d_to)
                    ])

                    sales_taxable = sum(out_invs.mapped('amount_untaxed_signed'))
                    sales_vat = sum(out_invs.mapped('amount_tax_signed'))
                    purchase_taxable = abs(sum(in_invs.mapped('amount_untaxed_signed')))
                    purchase_vat = abs(sum(in_invs.mapped('amount_tax_signed')))
                    net_vat_due = sales_vat - purchase_vat

                    res = f"### VAT / Tax Return Report ({d_from} to {d_to})\n\n"
                    res += f"| Tax Item | Taxable Base ({curr}) | VAT Amount ({curr}) |\n"
                    res += "|---|---|---|\n"
                    res += f"| **Output VAT (Standard Sales Invoices)** | {sales_taxable:,.2f} | **{sales_vat:,.2f}** |\n"
                    res += f"| **Input VAT (Purchases & Vendor Bills)** | {purchase_taxable:,.2f} | **{purchase_vat:,.2f}** |\n"
                    res += f"| **Net VAT Payable / (Claimable)** | — | **{net_vat_due:,.2f} {curr}** |\n\n"
                    if net_vat_due > 0:
                        res += f"• **Status:** Net VAT Payable of **{net_vat_due:,.2f} {curr}** due to tax authority.\n"
                    else:
                        res += f"• **Status:** Net VAT Credit / Refund of **{abs(net_vat_due):,.2f} {curr}**.\n"
                    return res

                # 5. GENERAL LEDGER
                else:
                    lines = env['account.move.line'].sudo().search([
                        ('parent_state', '=', 'posted'),
                        ('date', '>=', d_from),
                        ('date', '<=', d_to)
                    ], limit=25, order='date desc, id desc')
                    res = f"### General Ledger Overview ({d_from} to {d_to})\n\n"
                    res += "| Date | Entry | Account | Partner | Debit | Credit | Balance |\n"
                    res += "|------|-------|---------|---------|-------|--------|---------|\n"
                    for l in lines:
                        pname = l.partner_id.name if l.partner_id else "—"
                        res += f"| {l.date} | {l.move_id.name} | {l.account_id.name} | {pname} | {l.debit:,.2f} | {l.credit:,.2f} | {l.balance:,.2f} |\n"
                    return res

            @tool
            def get_aged_partner_report(report_type: str = "receivable", partner_name: str = "") -> str:
                """Generates an Aged Receivables or Aged Payables report with aging buckets (Current, 1-30 days, 31-60 days, 61-90 days, 91+ days).
                'report_type': 'receivable' (customer invoices) or 'payable' (vendor bills).
                'partner_name': Optional partner name filter."""
                env = request.env
                today = datetime.now().date()
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)

                is_payable = any(k in report_type.lower() for k in ['payable', 'vendor', 'bill', 'payables'])
                move_type = 'in_invoice' if is_payable else 'out_invoice'
                title = "Aged Payables Report (Vendor Bills)" if is_payable else "Aged Receivables Report (Customer Invoices)"

                domain = [
                    ('move_type', '=', move_type),
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial'])
                ]
                if partner_name:
                    domain.append(('partner_id.name', 'ilike', partner_name.strip()))

                records = env['account.move'].sudo().search(domain)
                if not records:
                    return f"No outstanding records found for {title.lower()}."

                partner_buckets = {}
                tot_current = 0.0
                tot_1_30 = 0.0
                tot_31_60 = 0.0
                tot_61_90 = 0.0
                tot_91_plus = 0.0

                for r in records:
                    pname = r.partner_id.name if r.partner_id else "Unknown"
                    due = r.invoice_date_due or r.invoice_date or today
                    days = (today - due).days
                    amt = r.amount_residual

                    if pname not in partner_buckets:
                        partner_buckets[pname] = {'current': 0.0, '1_30': 0.0, '31_60': 0.0, '61_90': 0.0, '91_plus': 0.0, 'total': 0.0}

                    partner_buckets[pname]['total'] += amt
                    if days <= 0:
                        partner_buckets[pname]['current'] += amt
                        tot_current += amt
                    elif days <= 30:
                        partner_buckets[pname]['1_30'] += amt
                        tot_1_30 += amt
                    elif days <= 60:
                        partner_buckets[pname]['31_60'] += amt
                        tot_31_60 += amt
                    elif days <= 90:
                        partner_buckets[pname]['61_90'] += amt
                        tot_61_90 += amt
                    else:
                        partner_buckets[pname]['91_plus'] += amt
                        tot_91_plus += amt

                res = f"### {title}\n"
                res += f"**As of:** {today.strftime('%Y-%m-%d')} | **Currency:** {curr}\n\n"
                res += "| Partner Name | Current (Not Due) | 1–30 Days | 31–60 Days | 61–90 Days | 91+ Days | Total Outstanding |\n"
                res += "|---|---|---|---|---|---|---|\n"

                sorted_partners = sorted(partner_buckets.items(), key=lambda x: x[1]['total'], reverse=True)[:15]
                for pname, b in sorted_partners:
                    p_link = f"**[{pname}](ask:Show me all invoices and financial details for {pname})**" if pname != "Unknown" else "**Unknown**"
                    res += f"| {p_link} | {b['current']:,.2f} | {b['1_30']:,.2f} | {b['31_60']:,.2f} | {b['61_90']:,.2f} | {b['91_plus']:,.2f} | **{b['total']:,.2f}** |\n"

                total_all = tot_current + tot_1_30 + tot_31_60 + tot_61_90 + tot_91_plus
                res += f"| **TOTAL** | **{tot_current:,.2f}** | **{tot_1_30:,.2f}** | **{tot_31_60:,.2f}** | **{tot_61_90:,.2f}** | **{tot_91_plus:,.2f}** | **{total_all:,.2f} {curr}** |\n\n"
                return res

            # =========================================================================
            # LEVEL 4: COMPARISON & ANALYSIS
            # =========================================================================

            @tool
            def analyze_financial_comparison(metric: str = "sales", compare_period: str = "month") -> str:
                """Performs period-over-period comparisons (Month-over-Month or Year-over-Year) for sales or expenses, and explains drivers behind increases/decreases.
                'metric': 'sales' (customer revenue) or 'expenses' (vendor bills).
                'compare_period': 'month' (Current Month vs Last Month) or 'year' (Current Year vs Last Year)."""
                env = request.env
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)
                today = datetime.now().date()
                year = today.year

                is_expense = any(k in metric.lower() for k in ['expense', 'bill', 'cost'])
                move_type = 'in_invoice' if is_expense else 'out_invoice'
                label = "Expenses" if is_expense else "Sales Revenue"

                if compare_period.lower() == 'year':
                    p1_from, p1_to = f'{year}-01-01', today.strftime('%Y-%m-%d')
                    p2_from, p2_to = f'{year-1}-01-01', f'{year-1}-12-31'
                    p1_name, p2_name = f"This Year ({year})", f"Last Year ({year-1})"
                else:
                    p1_from, p1_to = _parse_period_dates('this_month')
                    p2_from, p2_to = _parse_period_dates('last_month')
                    p1_name, p2_name = "This Month", "Last Month"

                m1_records = env['account.move'].sudo().search([
                    ('move_type', '=', move_type),
                    ('state', '=', 'posted'),
                    ('invoice_date', '>=', p1_from),
                    ('invoice_date', '<=', p1_to)
                ])
                m2_records = env['account.move'].sudo().search([
                    ('move_type', '=', move_type),
                    ('state', '=', 'posted'),
                    ('invoice_date', '>=', p2_from),
                    ('invoice_date', '<=', p2_to)
                ])

                val1 = abs(sum(m1_records.mapped('amount_untaxed_signed')))
                val2 = abs(sum(m2_records.mapped('amount_untaxed_signed')))
                diff = val1 - val2
                pct_change = ((diff / val2) * 100.0) if val2 > 0 else (100.0 if val1 > 0 else 0.0)
                direction = "increased" if diff >= 0 else "decreased"

                res = f"### Financial Comparison — {label}\n\n"
                res += f"| Period | Record Count | Total Amount ({curr}) |\n"
                res += f"|---|---|---|\n"
                res += f"| **{p1_name}** ({p1_from} to {p1_to}) | {len(m1_records)} | **{val1:,.2f}** |\n"
                res += f"| **{p2_name}** ({p2_from} to {p2_to}) | {len(m2_records)} | **{val2:,.2f}** |\n"
                res += f"| **Variance / Difference** | {len(m1_records) - len(m2_records):+d} | **{diff:+,.2f} ({pct_change:+.1f}%)** |\n\n"

                res += f"• **Analysis:** {label} {direction} by **{abs(diff):,.2f} {curr}** ({abs(pct_change):.1f}%) in {p1_name} compared to {p2_name}.\n\n"

                # Driver analysis (partners with biggest impact)
                res += f"#### Top Drivers Contributing to {p1_name} {label}:\n"
                p_map = {}
                for r in m1_records:
                    pname = r.partner_id.name if r.partner_id else "Other"
                    p_map[pname] = p_map.get(pname, 0.0) + abs(r.amount_untaxed_signed)
                top_drivers = sorted(p_map.items(), key=lambda x: x[1], reverse=True)[:5]
                for pname, amt in top_drivers:
                    if pname != "Other":
                        res += f"• **[{pname}](ask:Show me all invoices and financial details for {pname})**: {amt:,.2f} {curr}\n"
                    else:
                        res += f"• **{pname}:** {amt:,.2f} {curr}\n"

                return res

            @tool
            def get_top_partners(partner_type: str = "customer", criteria: str = "revenue", limit: int = 10) -> str:
                """Ranks top customers or vendors by revenue, payments, or highest outstanding balance.
                'partner_type': 'customer' or 'vendor'.
                'criteria': 'revenue' (total sales/bills), 'outstanding' (unpaid balance owed), or 'payment' (highest payment received/made).
                'limit': Number of top partners to return (default 10)."""
                env = request.env
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)
                is_vendor = any(k in partner_type.lower() for k in ['vendor', 'supplier', 'payable'])
                move_type = 'in_invoice' if is_vendor else 'out_invoice'
                label = "Vendor" if is_vendor else "Customer"
                safe_limit = min(max(int(limit or 10), 1), 50)

                crit = (criteria or 'revenue').lower().strip()

                if 'outstanding' in crit:
                    # Ranked by amount_residual
                    unpaid = env['account.move'].sudo().search([
                        ('move_type', '=', move_type),
                        ('state', '=', 'posted'),
                        ('payment_state', 'in', ['not_paid', 'partial'])
                    ])
                    partner_map = {}
                    for u in unpaid:
                        pname = u.partner_id.name if u.partner_id else "N/A"
                        partner_map[pname] = partner_map.get(pname, 0.0) + u.amount_residual

                    sorted_ranks = sorted(partner_map.items(), key=lambda x: x[1], reverse=True)[:safe_limit]
                    res = f"### Top {label}s with Highest Outstanding Balance\n\n"
                    res += f"| # | {label} Name | Outstanding Balance ({curr}) |\n"
                    res += f"|---|---|---|\n"
                    for idx, (pname, amt) in enumerate(sorted_ranks, 1):
                        plink = f"**[{pname}](ask:Show me all invoices and financial details for {pname})**" if pname != "N/A" else "**N/A**"
                        res += f"| {idx} | {plink} | **{amt:,.2f}** |\n"
                    return res

                elif 'payment' in crit:
                    ptype = 'outbound' if is_vendor else 'inbound'
                    payments = env['account.payment'].sudo().search([
                        ('payment_type', '=', ptype),
                        ('state', '=', 'paid')
                    ])
                    p_map = {}
                    for p in payments:
                        pname = p.partner_id.name if p.partner_id else "N/A"
                        p_map[pname] = p_map.get(pname, 0.0) + p.amount
                    sorted_p = sorted(p_map.items(), key=lambda x: x[1], reverse=True)[:safe_limit]
                    res = f"### Top {label}s by Payment Volume\n\n"
                    res += f"| # | {label} Name | Total Payments ({curr}) |\n"
                    res += f"|---|---|---|\n"
                    for idx, (pname, amt) in enumerate(sorted_p, 1):
                        plink = f"**[{pname}](ask:Show me all invoices and financial details for {pname})**" if pname != "N/A" else "**N/A**"
                        res += f"| {idx} | {plink} | **{amt:,.2f}** |\n"
                    return res

                else:
                    # Ranked by revenue / billing volume
                    invoices = env['account.move'].sudo().search([
                        ('move_type', '=', move_type),
                        ('state', '=', 'posted')
                    ])
                    partner_map = {}
                    partner_counts = {}
                    for i in invoices:
                        pname = i.partner_id.name if i.partner_id else "N/A"
                        amt = abs(i.amount_total)
                        partner_map[pname] = partner_map.get(pname, 0.0) + amt
                        partner_counts[pname] = partner_counts.get(pname, 0) + 1

                    sorted_ranks = sorted(partner_map.items(), key=lambda x: x[1], reverse=True)[:safe_limit]
                    res = f"### Top {len(sorted_ranks)} {label}s by Revenue Volume\n\n"
                    res += f"| # | {label} Name | Invoices | Total Volume ({curr}) |\n"
                    res += f"|---|---|---|---|\n"
                    for idx, (pname, amt) in enumerate(sorted_ranks, 1):
                        plink = f"**[{pname}](ask:Show me all invoices and financial details for {pname})**" if pname != "N/A" else "**N/A**"
                        res += f"| {idx} | {plink} | {partner_counts.get(pname, 0)} | **{amt:,.2f}** |\n"
                    return res

            @tool
            def get_business_kpis_and_analytics() -> str:
                """Calculates key accounting KPIs and business metrics:
                - Overdue invoice percentage (count & amount)
                - Average invoice value
                - Top products by revenue
                - Most active accounts"""
                env = request.env
                today = datetime.now().date()
                comp = env.company or env.user.company_id
                curr = _currency_name(comp.currency_id)

                all_posted = env['account.move'].sudo().search([
                    ('move_type', '=', 'out_invoice'),
                    ('state', '=', 'posted')
                ])
                total_invoices_count = len(all_posted)
                total_invoiced_amt = sum(all_posted.mapped('amount_total'))
                avg_inv_val = (total_invoiced_amt / total_invoices_count) if total_invoices_count > 0 else 0.0

                overdue = all_posted.filtered(lambda i: i.payment_state in ('not_paid', 'partial') and (i.invoice_date_due or i.invoice_date or today) < today)
                overdue_count = len(overdue)
                overdue_amt = sum(overdue.mapped('amount_residual'))
                overdue_pct_count = (overdue_count / total_invoices_count * 100.0) if total_invoices_count > 0 else 0.0

                # Top products by revenue
                lines = env['account.move.line'].sudo().search([
                    ('move_id.move_type', '=', 'out_invoice'),
                    ('move_id.state', '=', 'posted'),
                    ('product_id', '!=', False)
                ])
                prod_map = {}
                for l in lines:
                    pname = l.product_id.display_name or l.product_id.name
                    prod_map[pname] = prod_map.get(pname, 0.0) + l.price_subtotal
                top_prods = sorted(prod_map.items(), key=lambda x: x[1], reverse=True)[:5]

                res = f"### 360 Accounting — Key Financial Metrics & Analytics\n\n"
                res += f"• **Average Invoice Value:** **{avg_inv_val:,.2f} {curr}**\n"
                res += f"• **Overdue Invoices Ratio:** **{overdue_pct_count:.1f}%** ({overdue_count} of {total_invoices_count} customer invoices overdue)\n"
                res += f"• **Total Overdue Amount:** **{overdue_amt:,.2f} {curr}**\n\n"

                if top_prods:
                    res += f"#### Top 5 Products by Revenue:\n"
                    for idx, (pname, ptotal) in enumerate(top_prods, 1):
                        res += f"{idx}. **[{pname}](ask:Show details and sales history for product {pname})**: {ptotal:,.2f} {curr}\n"

                return res

            @tool
            def get_partner_details_and_history(partner_name: str) -> str:
                """Retrieves full financial profile, contact information, total sales, vendor bills, outstanding due balances, and table of recent invoices/bills for a customer, vendor, or company partner.
                'partner_name': Name of the customer, vendor, or company (e.g. 'ABC', 'sandeep', 'Dream Art Advertising')."""
                env = request.env
                clean_name = (partner_name or '').strip()
                for prefix in [
                    'ask:Show me all invoices and financial details for',
                    'ask:show me all invoices and financial details for',
                    'show me all invoices and financial details for',
                    'show all invoices for',
                    'financial details for',
                    'invoices for',
                ]:
                    if clean_name.lower().startswith(prefix.lower()):
                        clean_name = clean_name[len(prefix):].strip()
                clean_name = clean_name.strip(' \'\":')

                if not clean_name:
                    return "Please provide a partner, customer, or vendor name."

                partners = env['res.partner'].sudo().search([
                    '|', ('name', 'ilike', clean_name), ('commercial_partner_id.name', 'ilike', clean_name)
                ])
                if not partners:
                    return f"No customer or vendor found matching '{clean_name}' in 360 Accounting."

                best_partner = partners[0]
                best_moves_count = -1
                for p in partners:
                    cnt = env['account.move'].sudo().search_count([('partner_id', '=', p.id)])
                    if cnt > best_moves_count:
                        best_moves_count = cnt
                        best_partner = p

                partner = best_partner
                request._viewed_doc = {'model': 'res.partner', 'id': partner.id, 'name': partner.name}
                comp_curr = _currency_name(env.company.currency_id)

                sales_invoices = env['account.move'].sudo().search([
                    ('partner_id', '=', partner.id),
                    ('move_type', 'in', ['out_invoice', 'out_refund']),
                    ('state', '=', 'posted')
                ])
                tot_sales = sum(sales_invoices.mapped('amount_total_signed'))

                vendor_bills = env['account.move'].sudo().search([
                    ('partner_id', '=', partner.id),
                    ('move_type', 'in', ['in_invoice', 'in_refund']),
                    ('state', '=', 'posted')
                ])
                tot_bills = abs(sum(vendor_bills.mapped('amount_total_signed')))

                unpaid_moves = env['account.move'].sudo().search([
                    ('partner_id', '=', partner.id),
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial'])
                ])
                rec_due = sum(m.amount_residual for m in unpaid_moves if m.move_type == 'out_invoice')
                pay_due = sum(m.amount_residual for m in unpaid_moves if m.move_type == 'in_invoice')

                recent_moves = env['account.move'].sudo().search([
                    ('partner_id', '=', partner.id),
                    ('move_type', 'in', ['out_invoice', 'in_invoice', 'out_refund', 'in_refund'])
                ], limit=10, order='invoice_date desc, id desc')

                res = f"### Partner Profile: **{partner.name}**\n\n"
                res += f"• **Customer/Vendor Name:** {partner.name}\n"
                if getattr(partner, 'email', None):
                    res += f"• **Email:** {partner.email}\n"
                phone_num = getattr(partner, 'phone', None) or getattr(partner, 'mobile', None)
                if phone_num:
                    res += f"• **Phone:** {phone_num}\n"
                if getattr(partner, 'city', None) or getattr(partner, 'country_id', None):
                    loc = ', '.join(filter(None, [getattr(partner, 'street', None), getattr(partner, 'city', None), partner.country_id.name if partner.country_id else '']))
                    if loc:
                        res += f"• **Address:** {loc}\n"
                if getattr(partner, 'vat', None):
                    res += f"• **Tax ID / VAT:** {partner.vat}\n"

                res += f"\n#### Financial Overview\n"
                res += f"• **Total Sales Invoiced:** **{tot_sales:,.2f} {comp_curr}** ({len(sales_invoices)} invoice(s))\n"
                res += f"• **Total Vendor Bills:** **{tot_bills:,.2f} {comp_curr}** ({len(vendor_bills)} bill(s))\n"
                res += f"• **Outstanding Due (Receivable from Customer):** **{rec_due:,.2f} {comp_curr}**\n"
                if pay_due > 0:
                    res += f"• **Outstanding Due (Payable to Vendor):** **{pay_due:,.2f} {comp_curr}**\n"

                if recent_moves:
                    res += f"\n#### Recent Accounting Documents ({len(recent_moves)})\n\n"
                    res += "| Date | Document # | Type | Total | Due | Status | Actions |\n"
                    res += "|---|---|---|---|---|---|---|\n"
                    for m in recent_moves:
                        curr = _currency_name(m.currency_id)
                        kind = "Invoice" if m.move_type == 'out_invoice' else ("Bill" if m.move_type == 'in_invoice' else "Refund")
                        pay_st = m.payment_state.replace('_', ' ').title() if getattr(m, 'payment_state', None) else m.state.title()
                        doc_name = m.name or f"Draft #{m.id}"
                        actions = f"[View](/web#id={m.id}&model=account.move&view_type=form)"
                        if m.move_type == 'out_invoice':
                            actions += f" [PDF]({_get_vat_report_pdf_url(m.id)})"
                        res += f"| {m.invoice_date or '—'} | **{doc_name}** | {kind} | {m.amount_total:,.2f} {curr} | {m.amount_residual:,.2f} | {pay_st} | {actions} |\n"

                res += f"\nDirect Navigation:\n"
                res += f"- [View Partner Profile in 360 Accounting](/web#id={partner.id}&model=res.partner&view_type=form)\n"
                res += f"- [Show Unpaid Invoices](ask:Show unpaid invoices for {partner.name})\n"
                res += f"- [Aged Balance Report](ask:Show aged balance for {partner.name})\n"
                return res

            @tool
            def get_product_details_and_history(product_name: str) -> str:
                """Retrieves product information, internal code, sales price, cost price, stock on hand, forecasted quantities, and recent invoices featuring this product.
                'product_name': Name or reference of the product (e.g. 'Apple', 'goods', 'milk')."""
                env = request.env
                clean_name = (product_name or '').strip()
                for prefix in [
                    'ask:Show details and sales history for product',
                    'ask:show details and sales history for product',
                    'show details and sales history for product',
                    'details for product',
                    'sales history for product',
                ]:
                    if clean_name.lower().startswith(prefix.lower()):
                        clean_name = clean_name[len(prefix):].strip()
                clean_name = clean_name.strip(' \'\":')

                if not clean_name:
                    return "Please provide a product name or reference code."

                prods = env['product.product'].sudo().search([
                    '|', ('name', 'ilike', clean_name), ('default_code', 'ilike', clean_name)
                ], limit=5)
                if not prods:
                    tmpls = env['product.template'].sudo().search([('name', 'ilike', clean_name)], limit=1)
                    if tmpls:
                        prods = tmpls.product_variant_ids[:1]

                if not prods:
                    return f"No product found matching '{clean_name}' in 360 Accounting."

                prod = prods[0]
                request._viewed_doc = {'model': 'product.product', 'id': prod.id, 'name': prod.name}
                comp_curr = _currency_name(env.company.currency_id)
                price = getattr(prod, 'lst_price', 0.0) or getattr(prod, 'list_price', 0.0)
                cost = getattr(prod, 'standard_price', 0.0)
                qty_hand = getattr(prod, 'qty_available', 0.0)
                qty_forecast = getattr(prod, 'virtual_available', 0.0)
                categ = prod.categ_id.name if prod.categ_id else 'All'

                lines = env['account.move.line'].sudo().search([
                    ('product_id', '=', prod.id),
                    ('move_id.state', '=', 'posted')
                ], limit=10, order='date desc, id desc')

                res = f"### Product Profile: **{prod.name}**\n\n"
                res += f"• **Product Name:** {prod.name}\n"
                if prod.default_code:
                    res += f"• **Internal Reference:** {prod.default_code}\n"
                if getattr(prod, 'barcode', None):
                    res += f"• **Barcode:** {prod.barcode}\n"
                res += f"• **Category:** {categ}\n"
                res += f"• **Sales Price:** **{price:,.2f} {comp_curr}**\n"
                res += f"• **Cost Price:** {cost:,.2f} {comp_curr}\n"
                res += f"• **Quantity on Hand:** **{qty_hand:,.2f}**\n"
                res += f"• **Forecasted Quantity:** {qty_forecast:,.2f}\n"

                if lines:
                    res += f"\n#### Recent Sales & Invoices ({len(lines)})\n\n"
                    res += "| Date | Document # | Customer / Partner | Quantity | Unit Price | Subtotal |\n"
                    res += "|---|---|---|---|---|---|\n"
                    for l in lines:
                        pname = l.partner_id.name if l.partner_id else "N/A"
                        doc_name = l.move_id.name or f"Draft #{l.move_id.id}"
                        curr = _currency_name(l.currency_id or env.company.currency_id)
                        plink = f"[{pname}](ask:Show me all invoices and financial details for {pname})" if pname != "N/A" else "—"
                        res += f"| {l.date or '—'} | **{doc_name}** | {plink} | {l.quantity:,.2f} | {l.price_unit:,.2f} | {l.price_subtotal:,.2f} {curr} |\n"

                res += f"\nDirect Navigation:\n"
                res += f"- [View Product in 360 Accounting](/web#id={prod.id}&model=product.product&view_type=form)\n"
                res += f"- [Available Stock in Inventory](ask:Show available products in inventory)\n"
                return res

            # =========================================================================
            # LEVEL 5: ACTION-ORIENTED OPERATIONS
            # =========================================================================

            @tool
            def register_document_payment(reference: str, amount: float = 0.0, journal_name: str = "") -> str:
                """Registers and reconciles a payment for an unpaid customer invoice or vendor bill in 360 Accounting.
                'reference': Document number (e.g. 'INV/2026/00035' or 'BILL/2026/09/0001').
                'amount': Payment amount (default 0.0 pays full remaining residual balance).
                'journal_name': Optional payment journal name (e.g. 'Bank', 'SNB', 'Cash')."""
                env = request.env
                clean_ref = reference.strip()
                move = env['account.move'].sudo().search([
                    '|', ('name', '=ilike', clean_ref), ('ref', '=ilike', clean_ref)
                ], limit=1)

                if not move:
                    return f"Cannot register payment: Document '{clean_ref}' not found in 360 Accounting."

                if move.state != 'posted':
                    return f"Cannot register payment: Document '{move.name}' is currently in '{move.state}' state. It must be posted first."

                if move.payment_state in ('paid', 'in_payment'):
                    return f"Notice: Document '{move.name}' is already marked as {move.payment_state.title()} (Balance: 0.00)."

                pay_amt = float(amount or 0.0)
                if pay_amt <= 0.0:
                    pay_amt = move.amount_residual

                user_tz = env.user.tz or env.context.get('tz') or 'Asia/Riyadh'
                ctx = {
                    'active_model': 'account.move',
                    'active_ids': [move.id],
                    'tz': user_tz
                }

                try:
                    wiz_vals = {'amount': pay_amt}
                    if journal_name:
                        journal = env['account.journal'].sudo().search([
                            ('type', 'in', ['bank', 'cash']),
                            '|', ('name', 'ilike', journal_name.strip()), ('code', '=ilike', journal_name.strip())
                        ], limit=1)
                        if journal:
                            wiz_vals['journal_id'] = journal.id

                    wiz = env['account.payment.register'].with_context(**ctx).sudo().create(wiz_vals)
                    res = wiz.action_create_payments()

                    curr = _currency_name(move.currency_id)
                    move.invalidate_recordset(['payment_state', 'amount_residual'])

                    out_msg = f"Successfully registered payment of **{pay_amt:,.2f} {curr}** for **{move.name}**!\n\n"
                    out_msg += f"• **Document:** {move.name} ({move.partner_id.name})\n"
                    out_msg += f"• **Payment Status:** {move.payment_state.replace('_', ' ').title()}\n"
                    out_msg += f"• **Remaining Residual Balance:** **{move.amount_residual:,.2f} {curr}**\n\n"
                    out_msg += f"Direct Action Links:\n"
                    out_msg += f"- [View Document](/web#id={move.id}&model=account.move&view_type=form)\n"

                    request._viewed_doc = {'model': 'account.move', 'id': move.id, 'name': move.name}
                    return out_msg
                except Exception as e:
                    return f"Failed to register payment for '{move.name}': {str(e)}"

            @tool
            def post_accounting_document(reference: str) -> str:
                """Posts (confirms) a draft invoice, vendor bill, or journal entry into active accounting records.
                'reference': Document number or draft name (e.g. 'INV/2026/0001' or numeric ID)."""
                env = request.env
                clean_ref = reference.strip()
                move = env['account.move'].sudo().search([
                    '|', ('name', '=ilike', clean_ref), ('ref', '=ilike', clean_ref)
                ], limit=1)
                if not move and clean_ref.isdigit():
                    move = env['account.move'].sudo().search([('id', '=', int(clean_ref))], limit=1)

                if not move:
                    return f"Document '{clean_ref}' not found in 360 Accounting."

                if move.state == 'posted':
                    return f"Document '{move.name}' is already posted."

                try:
                    move.action_post()
                    request._viewed_doc = {'model': 'account.move', 'id': move.id, 'name': move.name}
                    return f"Successfully posted document **{move.name}** (Partner: {move.partner_id.name if move.partner_id else 'N/A'}, Total: {move.amount_total:,.2f} {_currency_name(move.currency_id)})!\n\n[View Document](/web#id={move.id}&model=account.move&view_type=form)"
                except Exception as e:
                    return f"Failed to post document '{clean_ref}': {str(e)}"

            @tool
            def cancel_accounting_document(reference: str) -> str:
                """Cancels an accounting invoice, vendor bill, or journal entry.
                'reference': Document number or ID."""
                env = request.env
                clean_ref = reference.strip()
                move = env['account.move'].sudo().search([
                    '|', ('name', '=ilike', clean_ref), ('ref', '=ilike', clean_ref)
                ], limit=1)
                if not move and clean_ref.isdigit():
                    move = env['account.move'].sudo().search([('id', '=', int(clean_ref))], limit=1)

                if not move:
                    return f"Document '{clean_ref}' not found in 360 Accounting."

                if move.state == 'cancel':
                    return f"Document '{move.name}' is already cancelled."

                try:
                    move.button_cancel()
                    request._viewed_doc = {'model': 'account.move', 'id': move.id, 'name': move.name}
                    return f"Successfully cancelled document **{move.name}**.\n\n[View Document](/web#id={move.id}&model=account.move&view_type=form)"
                except Exception as e:
                    return f"Failed to cancel document '{clean_ref}': {str(e)}"

            @tool
            def lock_accounting_period_info(lock_date: str = "", lock_type: str = "fiscalyear") -> str:
                """Inspects or sets the fiscal accounting lock dates to prevent unauthorized edits to past periods.
                'lock_date': Date in YYYY-MM-DD format to set, or leave blank to view current lock dates.
                'lock_type': 'fiscalyear' (lock for all non-advisers), 'tax' (lock for tax returns), or 'hard' (lock for all users)."""
                env = request.env
                comp = env.company or env.user.company_id
                if lock_date:
                    try:
                        clean_date = lock_date.strip()
                        if 'tax' in lock_type.lower():
                            comp.sudo().write({'tax_lock_date': clean_date})
                        elif 'hard' in lock_type.lower():
                            comp.sudo().write({'hard_lock_date': clean_date})
                        else:
                            comp.sudo().write({'fiscalyear_lock_date': clean_date})
                        return f"Successfully updated accounting lock date to **{clean_date}**."
                    except Exception as e:
                        return f"Failed to update lock date: {str(e)}"

                res = f"### 360 Accounting — Current Lock Dates\n\n"
                res += f"• **Fiscal Year Lock Date:** {getattr(comp, 'fiscalyear_lock_date', None) or 'Not Set (Unlocked)'}\n"
                res += f"• **Tax / VAT Lock Date:** {getattr(comp, 'tax_lock_date', None) or 'Not Set (Unlocked)'}\n"
                res += f"• **Hard Lock Date (All Users):** {getattr(comp, 'hard_lock_date', None) or 'Not Set (Unlocked)'}\n\n"
                res += "Lock dates prevent modifications or backdated entries before the specified date."
                return res

            # =========================================================================
            # UTILITY, SEARCH, & DRAFT CREATION TOOLS
            # =========================================================================

            @tool
            def search_accounting_documents(query: str = "", doc_type: str = "all", limit: int = 10) -> str:
                """Search for vendor bills, customer invoices, or credit notes in 360 Accounting.
                'query': Search text (vendor/customer name, reference number, date).
                'doc_type': Filter by 'bill' (vendor bills), 'invoice' (customer invoices), 'credit_note', or 'all'.
                'limit': Number of results (default 10)."""
                env = request.env
                domain = []
                dt = (doc_type or 'all').lower().strip()
                if dt in ('bill', 'in_invoice', 'vendor_bill'):
                    domain.append(('move_type', '=', 'in_invoice'))
                elif dt in ('invoice', 'out_invoice', 'customer_invoice'):
                    domain.append(('move_type', '=', 'out_invoice'))
                elif dt in ('credit_note', 'refund'):
                    domain.append(('move_type', 'in', ['out_refund', 'in_refund']))
                else:
                    domain.append(('move_type', 'in', ['out_invoice', 'in_invoice', 'out_refund', 'in_refund']))

                q = (query or '').strip()
                if q:
                    domain.extend(['|', '|', ('name', 'ilike', q), ('ref', 'ilike', q), ('partner_id.name', 'ilike', q)])

                safe_limit = min(max(int(limit or 10), 1), 30)
                records = env['account.move'].sudo().search(domain, limit=safe_limit, order='id desc')
                if not records:
                    return f"No accounting documents found matching '{q}'."

                res = f"Found **{len(records)}** accounting document(s):\n\n"
                for r in records:
                    doc_type_str = "Vendor Bill" if r.move_type == 'in_invoice' else ("Customer Invoice" if r.move_type == 'out_invoice' else "Credit Note")
                    partner_name = r.partner_id.name if r.partner_id else "N/A"
                    curr_sym = _currency_name(r.currency_id)
                    name_str = r.name or f"Draft #{r.id}"
                    res += f"• **{doc_type_str} {name_str}** | Partner: {partner_name} | Date: {r.invoice_date or 'N/A'} | Total: {r.amount_total:,.2f} {curr_sym} | Status: {r.state.title()}\n"
                    res += f"  [View Document](/web#id={r.id}&model=account.move&view_type=form)\n"
                return res

            @tool
            def odoo_search_read(model_name: str, domain: Any = None, fields: Any = None, limit: int = 15, order: str = "id desc") -> str:
                """Search and query database records directly from any model (e.g. 'account.move', 'sale.order', 'purchase.order', 'product.product', 'res.partner') using request.env.
                'domain': Filter criteria e.g. [["move_type", "=", "out_invoice"], ["state", "=", "posted"]].
                'fields': List of field names e.g. ["name", "partner_id", "amount_total", "invoice_date"].
                'limit': Max records to return (default 15).
                'order': Ordering string e.g. 'amount_total desc' or 'id desc'."""
                env = request.env
                clean_model = (model_name or '').strip().lower().replace(' ', '.')
                if clean_model not in env:
                    return f"Model '{model_name}' is not installed or available in 360 Accounting."
                try:
                    model_obj = env[clean_model].sudo()
                    p_domain = _clean_domain(domain)
                    p_fields = _sanitize_fields(model_obj, fields)
                    safe_limit = min(max(int(limit or 15), 1), 50)

                    clean_order = (order or 'id desc').strip()
                    if 'total amount' in clean_order.lower():
                        clean_order = re.sub(r'total\s+amount', 'amount_total', clean_order, flags=re.IGNORECASE)
                    elif clean_order.lower() in ('total', 'amount'):
                        clean_order = 'amount_total desc'

                    try:
                        records = model_obj.search_read(
                            domain=p_domain,
                            fields=p_fields,
                            limit=safe_limit,
                            order=clean_order
                        )
                    except Exception:
                        records = model_obj.search_read(
                            domain=p_domain,
                            limit=safe_limit,
                            order='id desc'
                        )

                    if not records:
                        return f"No records found in database model '{clean_model}' matching filter: {p_domain}"

                    formatted = [_format_record(r) for r in records]
                    return json.dumps(formatted, indent=2, default=str)
                except Exception as e:
                    return f"Error querying database model '{clean_model}': {str(e)}"

            @tool
            def odoo_read_group(model_name: str, domain: Any = None, fields: Any = None, groupby: Any = None, limit: int = 20, orderby: str = "") -> str:
                """Perform exact database aggregations (SUM, COUNT, AVG, grouping by partner/month/category/status) directly on any model."""
                env = request.env
                clean_model = (model_name or '').strip().lower().replace(' ', '.')
                if clean_model not in env:
                    return f"Model '{model_name}' is not installed or available in 360 Accounting."
                try:
                    p_domain = _clean_domain(domain)
                    p_fields = _ensure_list(fields)
                    p_groupby = _ensure_list(groupby)
                    safe_limit = min(max(int(limit or 20), 1), 100)
                    clean_fields = [f.split(':')[0] if ':' in f else f for f in p_fields]

                    res = env[clean_model].sudo().read_group(
                        domain=p_domain,
                        fields=clean_fields if clean_fields else [],
                        groupby=p_groupby if p_groupby else [],
                        limit=safe_limit,
                        orderby=orderby if orderby else None
                    )
                    formatted = [_format_record(r) for r in res]
                    return json.dumps(formatted, indent=2, default=str)
                except Exception as e:
                    return f"Database aggregation error on '{clean_model}': {str(e)}"

            @tool
            def odoo_raw_sql_query(query: str) -> str:
                """Execute a READ-ONLY SELECT SQL query directly on PostgreSQL using active database cursor (request.env.cr)."""
                env = request.env
                clean_q = query.strip()
                if not clean_q.upper().startswith("SELECT"):
                    return "Database Safety Restriction: Only SELECT queries are permitted."
                try:
                    env.cr.execute(clean_q)
                    columns = [desc[0] for desc in env.cr.description]
                    rows = env.cr.fetchall()
                    result = [dict(zip(columns, row)) for row in rows[:50]]
                    if not result:
                        return "SQL Query executed successfully. 0 matching records found."
                    return json.dumps(result, indent=2, default=str)
                except Exception as e:
                    return f"PostgreSQL SQL Error: {str(e)}"

            @tool
            def discover_installed_models(query: str = "", limit: int = 20) -> str:
                """Discover installed database models in 360 Accounting matching a keyword or topic (e.g. 'pos', 'session', 'employee', 'attendance', 'stock', 'picking', 'purchase', 'sale', 'crm', 'project', 'fleet', 'tax', or empty for main business models).
                Returns exact model technical names, labels, record counts, and key fields so you can immediately query them with `odoo_search_read`, `odoo_read_group`, or `odoo_raw_sql_query`."""
                env = request.env
                q = (query or '').strip().lower()
                safe_limit = min(max(int(limit or 20), 1), 40)

                domain = [('transient', '=', False)]
                if q:
                    tokens = [t for t in re.split(r'[\s._/\-,]+', q) if len(t) >= 2]
                    if tokens:
                        # Build OR domain across tokens on model technical name and label
                        or_terms = []
                        for tok in tokens[:5]:
                            or_terms.append(('model', 'ilike', tok))
                            or_terms.append(('name', 'ilike', tok))
                        if len(or_terms) == 1:
                            domain.append(or_terms[0])
                        else:
                            domain.extend(['|'] * (len(or_terms) - 1))
                            domain.extend(or_terms)

                ir_models = env['ir.model'].sudo().search(domain, limit=safe_limit * 2, order='model asc')
                results = []
                for im in ir_models:
                    mname = im.model
                    if mname not in env:
                        continue
                    try:
                        mobj = env[mname].sudo()
                        if getattr(mobj, '_abstract', False) or not getattr(mobj, '_auto', True):
                            continue
                        rec_count = mobj.search_count([])
                        key_fields = [
                            f for f in ('name', 'display_name', 'state', 'date', 'start_at', 'stop_at', 'user_id', 'partner_id', 'config_id', 'amount_total', 'create_date')
                            if f in mobj._fields
                        ]
                        results.append({
                            'model': mname,
                            'label': im.name,
                            'records': rec_count,
                            'key_fields': key_fields,
                        })
                    except Exception:
                        continue
                    if len(results) >= safe_limit:
                        break

                if not results:
                    return f"No installed non-transient models matched '{query}'. Try a shorter keyword (e.g. 'pos', 'sale', 'stock', 'hr', 'account')."

                results.sort(key=lambda r: (r['records'] == 0, -r['records'], r['model']))
                return json.dumps(results, indent=2, default=str)

            @tool
            def get_pos_sessions_and_orders(
                period: str = "today",
                session_name: str = "",
                config_name: str = "",
                state: str = "",
                include_orders: bool = False,
                limit: int = 20
            ) -> str:
                """Fetch live Point of Sale (POS) session open/close history, active/open POS sessions, and POS sales orders from `pos.session` and `pos.order`.
                Use this whenever the user asks about POS sessions, POS open/close history, today's POS activity, POS orders, cashier sessions, or Point of Sale sales.
                'period': 'today', 'yesterday', 'this_week', 'this_month', 'last_month', 'all', or YYYY-MM-DD.
                'session_name': Optional specific session reference/name filter.
                'config_name': Optional POS configuration / shop name filter.
                'state': Optional state filter ('opened', 'opening_control', 'closing_control', 'closed').
                'include_orders': True to also include POS order details.
                'limit': Maximum sessions to display (default 20)."""
                env = request.env
                if 'pos.session' not in env:
                    return "Point of Sale (`pos.session`) module is not installed in this database."

                curr = _currency_name(env.company.currency_id)
                d_from, d_to = _parse_period_dates(period)
                period_label = f"{d_from} to {d_to}" if d_from and d_to else "All Time"
                safe_limit = min(max(int(limit or 20), 1), 50)

                base_domain = []
                if session_name and session_name.strip():
                    base_domain.append(('name', 'ilike', session_name.strip()))
                if config_name and config_name.strip():
                    base_domain.append(('config_id.name', 'ilike', config_name.strip()))
                if state and state.strip():
                    st = state.strip().lower()
                    if st in ('open', 'opened', 'active'):
                        base_domain.append(('state', 'in', ['opening_control', 'opened']))
                    elif st in ('close', 'closed'):
                        base_domain.append(('state', '=', 'closed'))
                    else:
                        base_domain.append(('state', '=', st))

                period_domain = list(base_domain)
                if d_from:
                    period_domain.append(('start_at', '>=', f"{d_from} 00:00:00"))
                if d_to:
                    period_domain.append(('start_at', '<=', f"{d_to} 23:59:59"))

                sessions = env['pos.session'].sudo().search(period_domain, order='start_at desc, id desc', limit=safe_limit)
                total_period = env['pos.session'].sudo().search_count(period_domain)

                # Always also check currently open/active sessions (even if opened on an earlier date)
                open_domain = list(base_domain) + [('state', 'in', ['opening_control', 'opened'])]
                currently_open = env['pos.session'].sudo().search(open_domain, order='start_at desc, id desc', limit=10)

                # If 0 sessions opened in the requested period, fetch the most recent sessions for complete visibility
                recent_sessions = env['pos.session'].sudo().browse()
                if not sessions:
                    recent_sessions = env['pos.session'].sudo().search(base_domain, order='start_at desc, id desc', limit=10)

                def _format_session_line(idx, s):
                    cfg = s.config_id.name if getattr(s, 'config_id', None) else 'N/A'
                    cashier = s.user_id.name if getattr(s, 'user_id', None) else 'N/A'
                    start_dt = s.start_at.strftime('%Y-%m-%d %H:%M:%S') if getattr(s, 'start_at', None) else 'Not started'
                    stop_dt = s.stop_at.strftime('%Y-%m-%d %H:%M:%S') if getattr(s, 'stop_at', None) else 'Still Open'
                    st_dict = dict(s._fields['state'].selection) if 'state' in s._fields else {}
                    st_label = st_dict.get(s.state, (s.state or '').replace('_', ' ').title())
                    order_count = getattr(s, 'order_count', 0) or (len(s.order_ids) if hasattr(s, 'order_ids') else 0)
                    total_sales = getattr(s, 'total_payments_amount', 0.0) or (sum(s.order_ids.mapped('amount_total')) if hasattr(s, 'order_ids') else 0.0)
                    open_bal = getattr(s, 'cash_register_balance_start', 0.0) or 0.0
                    close_bal = getattr(s, 'cash_register_balance_end_real', 0.0) or 0.0
                    s_url = f"/web#id={s.id}&model=pos.session&view_type=form"
                    out = f"{idx}. **[{s.name}]({s_url})** — **{st_label}**\n"
                    out += f"   • **POS / Register:** {cfg} | **Opened By:** {cashier}\n"
                    out += f"   • **Opened At:** `{start_dt}` | **Closed At:** `{stop_dt}`\n"
                    out += f"   • **Orders:** **{order_count}** | **Total Sales:** **{total_sales:,.2f} {curr}**\n"
                    out += f"   • **Opening Cash:** {open_bal:,.2f} {curr} | **Closing Cash:** {close_bal:,.2f} {curr}\n"
                    out += f"   • [View Session]({s_url})\n\n"
                    return out

                res = f"### 🧾 Point of Sale (POS) Session History ({period_label})\n\n"
                res += f"• **Sessions Opened in Period ({period_label}):** **{total_period}**\n"
                res += f"• **Currently Active / Open Sessions:** **{len(currently_open)}**\n\n"

                if sessions:
                    res += f"#### Sessions in Period ({period_label})\n\n"
                    for idx, s in enumerate(sessions, 1):
                        res += _format_session_line(idx, s)
                else:
                    res += f"No new POS sessions were opened during **{period_label}**.\n\n"

                if currently_open:
                    # Show active sessions that weren't already listed above
                    extra_open = currently_open - sessions
                    if extra_open:
                        res += "#### Currently Open / Active POS Sessions (Opened Earlier & Still Running)\n\n"
                        for idx, s in enumerate(extra_open, 1):
                            res += _format_session_line(idx, s)

                if recent_sessions:
                    extra_recent = recent_sessions - currently_open
                    if extra_recent:
                        res += f"#### Most Recent POS Sessions (Latest {len(extra_recent)})\n\n"
                        for idx, s in enumerate(extra_recent, 1):
                            res += _format_session_line(idx, s)

                if include_orders and 'pos.order' in env:
                    ord_domain = []
                    if d_from:
                        ord_domain.append(('date_order', '>=', f"{d_from} 00:00:00"))
                    if d_to:
                        ord_domain.append(('date_order', '<=', f"{d_to} 23:59:59"))
                    orders = env['pos.order'].sudo().search(ord_domain, order='date_order desc, id desc', limit=15)
                    ord_total = sum(orders.mapped('amount_total')) if orders else 0.0
                    res += f"#### POS Orders ({period_label}) — {len(orders)} order(s), Total: **{ord_total:,.2f} {curr}**\n\n"
                    for idx, o in enumerate(orders, 1):
                        o_url = f"/web#id={o.id}&model=pos.order&view_type=form"
                        o_dt = o.date_order.strftime('%Y-%m-%d %H:%M') if o.date_order else 'N/A'
                        o_partner = o.partner_id.name if o.partner_id else 'Walk-in Customer'
                        res += f"{idx}. **[{o.name}]({o_url})** — {o_dt} | {o_partner} | **{o.amount_total:,.2f} {curr}** ({o.state})\n"
                    res += "\n"

                encoded_dom = urllib.parse.quote(json.dumps(base_domain))
                res += f"[📂 Open All POS Sessions in 360 Accounting](action:open_view?model=pos.session&domain={encoded_dom}&name={urllib.parse.quote('POS Sessions')}&view_mode=list,form)"
                return res

            @tool
            def get_combined_sales_details(
                period: str = "today",
                partner_name: str = "",
                limit: int = 20
            ) -> str:
                """Fetch complete unified sales details across ALL sales channels in 360 Accounting:
                1. Point of Sale Orders (`pos.order`)
                2. Sales Orders (`sale.order`)
                3. Customer Invoices (`account.move`, `move_type='out_invoice'`)
                ALWAYS use this whenever the user asks for general sales details (e.g. 'Today sales details', 'yesterday sales', 'this month sales', 'total sales today') so both POS sales and Sales Orders/Invoices are included together.
                'period': 'today', 'yesterday', 'this_week', 'this_month', 'last_month', 'this_year', 'all', or YYYY-MM-DD.
                'partner_name': Optional customer name filter.
                'limit': Maximum records per channel (default 20)."""
                env = request.env
                curr = _currency_name(env.company.currency_id)
                d_from, d_to = _parse_period_dates(period)
                period_label = f"{d_from} to {d_to}" if d_from and d_to else "All Time"
                if d_from and d_to and d_from == d_to:
                    period_label = d_from
                safe_limit = min(max(int(limit or 20), 1), 50)
                p_filter = (partner_name or '').strip()

                # 1. Point of Sale Orders (pos.order)
                pos_orders = env['pos.order'].sudo().browse() if 'pos.order' in env else []
                pos_count = 0
                pos_total = 0.0
                pos_domain = [('state', '!=', 'cancel')]
                if 'pos.order' in env:
                    if d_from:
                        pos_domain.append(('date_order', '>=', f"{d_from} 00:00:00"))
                    if d_to:
                        pos_domain.append(('date_order', '<=', f"{d_to} 23:59:59"))
                    if p_filter:
                        pos_domain.append(('partner_id.name', 'ilike', p_filter))
                    all_pos = env['pos.order'].sudo().search(pos_domain, order='date_order desc, id desc')
                    pos_count = len(all_pos)
                    pos_total = sum(all_pos.mapped('amount_total'))
                    pos_orders = all_pos[:safe_limit]

                # 2. Sales Orders (sale.order)
                sale_orders = env['sale.order'].sudo().browse() if 'sale.order' in env else []
                so_count = 0
                so_total = 0.0
                so_domain = [('state', '!=', 'cancel')]
                if 'sale.order' in env:
                    if d_from:
                        so_domain.append(('date_order', '>=', f"{d_from} 00:00:00"))
                    if d_to:
                        so_domain.append(('date_order', '<=', f"{d_to} 23:59:59"))
                    if p_filter:
                        so_domain.append(('partner_id.name', 'ilike', p_filter))
                    all_so = env['sale.order'].sudo().search(so_domain, order='date_order desc, id desc')
                    so_count = len(all_so)
                    so_total = sum(all_so.mapped('amount_total'))
                    sale_orders = all_so[:safe_limit]

                # 3. Customer Invoices (account.move)
                inv_domain = [('move_type', '=', 'out_invoice'), ('state', '=', 'posted')]
                if d_from:
                    inv_domain.append(('invoice_date', '>=', d_from))
                if d_to:
                    inv_domain.append(('invoice_date', '<=', d_to))
                if p_filter:
                    inv_domain.append(('partner_id.name', 'ilike', p_filter))
                all_inv = env['account.move'].sudo().search(inv_domain, order='invoice_date desc, id desc')
                inv_count = len(all_inv)
                inv_total = sum(all_inv.mapped('amount_total'))
                inv_records = all_inv[:safe_limit]

                combined_orders_count = pos_count + so_count
                combined_orders_total = pos_total + so_total

                res = f"### 📊 Combined Sales Details — {period_label}\n\n"
                if p_filter:
                    res += f"• **Customer Filter:** `{p_filter}`\n\n"

                res += "| Sales Channel | Orders / Docs | Total Amount |\n"
                res += "|---|---|---|\n"
                if 'pos.order' in env:
                    res += f"| **Point of Sale (POS)** | **{pos_count}** | **{pos_total:,.2f} {curr}** |\n"
                if 'sale.order' in env:
                    res += f"| **Sales Orders** | **{so_count}** | **{so_total:,.2f} {curr}** |\n"
                res += f"| **Customer Invoices (Posted)** | **{inv_count}** | **{inv_total:,.2f} {curr}** |\n"
                res += f"| **Combined POS + Sales Orders** | **{combined_orders_count}** | **{combined_orders_total:,.2f} {curr}** |\n\n"

                # Section 1: POS Orders
                if 'pos.order' in env:
                    res += f"#### 1. Point of Sale (POS) Sales ({pos_count} order(s))\n\n"
                    if pos_orders:
                        for idx, o in enumerate(pos_orders, 1):
                            o_url = f"/web#id={o.id}&model=pos.order&view_type=form"
                            o_dt = o.date_order.strftime('%Y-%m-%d %H:%M') if getattr(o, 'date_order', None) else 'N/A'
                            o_partner = o.partner_id.name if getattr(o, 'partner_id', None) else 'Walk-in Customer'
                            o_sess = o.session_id.name if getattr(o, 'session_id', None) else 'N/A'
                            o_curr = _currency_name(getattr(o, 'currency_id', None) or env.company.currency_id)
                            st_dict = dict(o._fields['state'].selection) if 'state' in o._fields else {}
                            st_lbl = st_dict.get(o.state, (o.state or '').title())
                            res += f"{idx}. **[{o.name}]({o_url})** — **{o.amount_total:,.2f} {o_curr}** ({st_lbl})\n"
                            res += f"   • **Customer:** {o_partner} | **Session:** {o_sess} | **Time:** `{o_dt}`\n"
                            res += f"   • [View POS Order]({o_url})\n\n"
                    else:
                        res += f"No Point of Sale orders recorded for **{period_label}**.\n\n"

                # Section 2: Sales Orders
                if 'sale.order' in env:
                    res += f"#### 2. Sales Orders ({so_count} order(s))\n\n"
                    if sale_orders:
                        for idx, so in enumerate(sale_orders, 1):
                            so_url = f"/web#id={so.id}&model=sale.order&view_type=form"
                            so_dt = so.date_order.strftime('%Y-%m-%d %H:%M') if getattr(so, 'date_order', None) else 'N/A'
                            so_partner = so.partner_id.name if getattr(so, 'partner_id', None) else 'N/A'
                            so_curr = _currency_name(getattr(so, 'currency_id', None) or env.company.currency_id)
                            st_dict = dict(so._fields['state'].selection) if 'state' in so._fields else {}
                            st_lbl = st_dict.get(so.state, (so.state or '').title())
                            res += f"{idx}. **[{so.name}]({so_url})** — **{so.amount_total:,.2f} {so_curr}** ({st_lbl})\n"
                            if getattr(so, 'partner_id', None):
                                res += f"   • **Customer:** **[{so_partner}](ask:Show me all invoices and financial details for {so_partner})** | **Date:** `{so_dt}`\n"
                            else:
                                res += f"   • **Customer:** {so_partner} | **Date:** `{so_dt}`\n"
                            res += f"   • [View Sales Order]({so_url})\n\n"
                    else:
                        res += f"No Sales Orders recorded for **{period_label}**.\n\n"

                # Section 3: Customer Invoices
                res += f"#### 3. Posted Customer Invoices ({inv_count} invoice(s))\n\n"
                if inv_records:
                    for idx, inv in enumerate(inv_records, 1):
                        inv_url = f"/web#id={inv.id}&model=account.move&view_type=form"
                        inv_partner = inv.partner_id.name if inv.partner_id else 'N/A'
                        inv_curr = _currency_name(inv.currency_id)
                        pay_st = (getattr(inv, 'payment_state', '') or '').replace('_', ' ').title() or 'N/A'
                        res += f"{idx}. **[{inv.name or f'Invoice #{inv.id}'}]({inv_url})** — **{inv.amount_total:,.2f} {inv_curr}** ({pay_st})\n"
                        if inv.partner_id:
                            res += f"   • **Customer:** **[{inv_partner}](ask:Show me all invoices and financial details for {inv_partner})** | **Date:** `{inv.invoice_date or 'N/A'}`\n"
                        else:
                            res += f"   • **Customer:** {inv_partner} | **Date:** `{inv.invoice_date or 'N/A'}`\n"
                        res += f"   • [View Document]({inv_url}) · [Download Tax Invoice PDF]({_get_vat_report_pdf_url(inv.id)})\n\n"
                else:
                    res += f"No posted customer invoices recorded for **{period_label}**.\n\n"

                links = []
                if 'pos.order' in env:
                    links.append(f"[📂 Open POS Orders](action:open_view?model=pos.order&domain={urllib.parse.quote(json.dumps(pos_domain))}&name={urllib.parse.quote(f'POS Orders ({period_label})')}&view_mode=list,form)")
                if 'sale.order' in env:
                    links.append(f"[📂 Open Sales Orders](action:open_view?model=sale.order&domain={urllib.parse.quote(json.dumps(so_domain))}&name={urllib.parse.quote(f'Sales Orders ({period_label})')}&view_mode=list,form)")
                links.append(f"[📂 Open Customer Invoices](action:open_view?model=account.move&domain={urllib.parse.quote(json.dumps(inv_domain))}&name={urllib.parse.quote(f'Customer Invoices ({period_label})')}&view_mode=list,form)")
                res += " ".join(links)
                return res

            @tool
            def odoo_inspect_model_fields(model_name: str) -> str:
                """Inspect available database fields and field labels for any model in 360 Accounting."""
                env = request.env
                clean_model = (model_name or '').strip().lower().replace(' ', '.')
                if clean_model not in env:
                    return f"Model '{model_name}' does not exist."
                try:
                    model_obj = env[clean_model].sudo()
                    fields_info = []
                    for fname, field in model_obj._fields.items():
                        fields_info.append({
                            "field": fname,
                            "type": field.type,
                            "label": getattr(field, 'string', fname)
                        })
                    return json.dumps(fields_info[:60], indent=2)
                except Exception as e:
                    return f"Error inspecting model '{model_name}': {str(e)}"

            def _create_move_record(move_type: str, partner_name: str, product_name: str = "", quantity: float = 1.0, price_unit: float = 0.0) -> str:
                env = request.env
                partner = env['res.partner'].sudo().search([('name', 'ilike', partner_name)], limit=1)
                if not partner:
                    partner = env['res.partner'].sudo().create({'name': partner_name})
                
                product = None
                p_name_query = (product_name or '').strip()
                
                if p_name_query and 'product.product' in env:
                    product = env['product.product'].sudo().search([
                        '|', ('name', 'ilike', p_name_query), ('default_code', 'ilike', p_name_query)
                    ], limit=1)
                    if not product and 'product.template' in env:
                        tmpl = env['product.template'].sudo().search([('name', 'ilike', p_name_query)], limit=1)
                        if tmpl and tmpl.product_variant_id:
                            product = tmpl.product_variant_id

                if not product and p_name_query:
                    if 'product.product' in env:
                        try:
                            product = env['product.product'].sudo().create({
                                'name': p_name_query,
                                'type': 'service',
                                'lst_price': float(price_unit or 50.0),
                                'standard_price': float(price_unit or 50.0),
                            })
                        except Exception:
                            product = None

                if not product and not p_name_query and 'product.product' in env:
                    product = env['product.product'].sudo().search([('active', '=', True)], limit=1)

                final_price = float(price_unit or 0.0)
                if final_price <= 0.0 and product:
                    try:
                        if move_type in ('out_invoice', 'out_refund'):
                            final_price = float(getattr(product, 'list_price', 0.0) or getattr(product, 'lst_price', 0.0) or getattr(product, 'standard_price', 0.0) or 0.0)
                        else:
                            final_price = float(getattr(product, 'standard_price', 0.0) or getattr(product, 'list_price', 0.0) or 0.0)
                    except Exception:
                        final_price = 0.0

                if final_price <= 0.0:
                    final_price = 50.0

                item_name = p_name_query if p_name_query else (product.display_name if product else 'Standard Service')
                line_vals = {
                    'name': item_name,
                    'quantity': float(quantity or 1.0),
                    'price_unit': final_price,
                }
                if product:
                    line_vals['product_id'] = product.id

                try:
                    today_str = datetime.now().strftime('%Y-%m-%d')
                    comp = env.company or env.user.company_id
                    
                    payment_term = getattr(partner, 'property_payment_term_id', False)
                    if payment_term and payment_term.company_id and payment_term.company_id != comp:
                        valid_term = env['account.payment.term'].sudo().search([
                            ('company_id', 'in', [comp.id, False])
                        ], limit=1)
                        payment_term = valid_term if valid_term else False

                    move_vals = {
                        'move_type': move_type,
                        'partner_id': partner.id,
                        'company_id': comp.id,
                        'invoice_date': today_str,
                        'invoice_line_ids': [(0, 0, line_vals)]
                    }
                    if payment_term:
                        move_vals['invoice_payment_term_id'] = payment_term.id
                    elif hasattr(env['account.move'], 'invoice_payment_term_id'):
                        move_vals['invoice_payment_term_id'] = False

                    move = env['account.move'].sudo().with_company(comp).create(move_vals)
                    request._created_move_id = move.id
                    
                    doc_label = "Customer Invoice" if move_type == 'out_invoice' else \
                                "Vendor Bill" if move_type == 'in_invoice' else \
                                "Customer Credit Note" if move_type == 'out_refund' else "Vendor Credit Note"

                    total_amt = move.amount_total or (line_vals['quantity'] * line_vals['price_unit'])
                    curr = _currency_name(comp.currency_id)

                    res = f"Successfully created draft **{doc_label}** (ID: {move.id}, Name: {move.name or 'Draft'}) for **{partner.name}**!\n\n"
                    res += f"• **Product:** {item_name}\n"
                    res += f"• **Quantity:** {quantity}\n"
                    res += f"• **Unit Price:** {final_price:,.2f} {curr}\n"
                    res += f"• **Total Amount:** {total_amt:,.2f} {curr}\n\n"
                    res += f"Direct Document Action Links:\n"
                    if move_type == 'out_invoice':
                        res += f"- [Download Tax Invoice PDF]({_get_vat_report_pdf_url(move.id)})\n"
                    res += f"- [View Document](/web#id={move.id}&model=account.move&view_type=form)"
                    return res
                except Exception as e:
                    return f"Failed to create {move_type} document: {str(e)}"

            @tool
            def create_draft_invoice(customer_name: str, product_name: str, quantity: float = 1.0, price_unit: float = 0.0) -> str:
                """Creates a new draft customer invoice in 360 Accounting."""
                return _create_move_record('out_invoice', customer_name, product_name, quantity, price_unit)

            @tool
            def create_draft_bill(vendor_name: str, product_name: str, quantity: float = 1.0, price_unit: float = 0.0) -> str:
                """Creates a new draft vendor bill / expense in 360 Accounting."""
                return _create_move_record('in_invoice', vendor_name, product_name, quantity, price_unit)

            @tool
            def create_accounting_document(document_type: str, partner_name: str, product_name: str, quantity: float = 1.0, price_unit: float = 0.0) -> str:
                """Creates any draft accounting document (invoice, bill, credit note) in 360 Accounting."""
                move_type_map = {
                    'invoice': 'out_invoice',
                    'customer_invoice': 'out_invoice',
                    'bill': 'in_invoice',
                    'vendor_bill': 'in_invoice',
                    'credit_note': 'out_refund',
                    'customer_credit_note': 'out_refund',
                    'vendor_credit_note': 'in_refund'
                }
                m_type = move_type_map.get(document_type.lower().strip(), 'out_invoice')
                return _create_move_record(m_type, partner_name, product_name, quantity, price_unit)

            @tool
            def create_inventory_product(product_name: str, sales_price: float = 0.0, category_name: str = "") -> str:
                """Creates a new product record directly in the product catalog / inventory master."""
                env = request.env
                try:
                    categ_id = False
                    p_cat = (category_name or '').strip()
                    if p_cat and 'product.category' in env:
                        cat = env['product.category'].sudo().search([('name', 'ilike', p_cat)], limit=1)
                        if cat:
                            categ_id = cat.id

                    vals = {
                        'name': product_name.strip(),
                        'list_price': float(sales_price or 0.0),
                        'type': 'consu' if 'good' in p_cat.lower() or 'storable' in p_cat.lower() else 'service'
                    }
                    if categ_id:
                        vals['categ_id'] = categ_id

                    tmpl = env['product.template'].sudo().create(vals)
                    product = tmpl.product_variant_id or env['product.product'].sudo().search([('product_tmpl_id', '=', tmpl.id)], limit=1)
                    prod_id = product.id if product else tmpl.id

                    request._created_product_id = prod_id
                    curr = _currency_name(env.company.currency_id)

                    res = f"Successfully created product **{tmpl.name}** in the Product Master!\n\n"
                    res += f"• **Sales Price:** {tmpl.list_price:,.2f} {curr}\n"
                    res += f"• **Product Category:** {tmpl.categ_id.name if tmpl.categ_id else 'All'}\n\n"
                    res += f"Direct Action Links:\n"
                    res += f"- [View Product](/web#id={prod_id}&model=product.product&view_type=form)"
                    return res
                except Exception as e:
                    return f"Failed to create product in Product Master: {str(e)}"

            @tool
            def get_today_total_invoices() -> str:
                """Calculates and returns today's total customer invoices count and total amount in 360 Accounting."""
                env = request.env
                today_str = datetime.now().strftime('%Y-%m-%d')
                domain = [('move_type', '=', 'out_invoice'), ('invoice_date', '=', today_str)]
                invoices = env['account.move'].sudo().search(domain)
                count = len(invoices)
                total_amt = sum(invoices.mapped('amount_total'))
                curr = _currency_name(env.company.currency_id)
                return f"Today ({today_str}), there are **{count}** customer invoice(s) generated with a total amount of **{total_amt:,.2f} {curr}**."

            @tool
            def get_today_total_expenses() -> str:
                """Calculates and returns today's total vendor expenses/bills count and total amount in 360 Accounting."""
                env = request.env
                today_str = datetime.now().strftime('%Y-%m-%d')
                domain = [('move_type', '=', 'in_invoice'), ('invoice_date', '=', today_str)]
                bills = env['account.move'].sudo().search(domain)
                count = len(bills)
                total_amt = sum(bills.mapped('amount_total'))
                curr = _currency_name(env.company.currency_id)
                return f"Today ({today_str}), there are **{count}** vendor expense bill(s) recorded with a total amount of **{total_amt:,.2f} {curr}**."

            @tool
            def get_today_invoice_list_view() -> str:
                """Returns today's invoice count and triggers opening the list view of today's customer invoices."""
                env = request.env
                today_str = datetime.now().strftime('%Y-%m-%d')
                domain = [('move_type', '=', 'out_invoice'), ('invoice_date', '=', today_str)]
                invoices = env['account.move'].sudo().search(domain, order='id desc')
                count = len(invoices)
                total_amt = sum(invoices.mapped('amount_total'))
                curr = _currency_name(env.company.currency_id)

                request._trigger_invoice_list_view = True
                request._trigger_odoo_action = {
                    'name': f"Today's Customer Invoices ({today_str})",
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.move',
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'domain': domain,
                    'target': 'current',
                }
                encoded_dom = urllib.parse.quote(json.dumps(domain))
                res = f"### 📋 Today's Customer Invoices ({today_str})\n\n"
                res += f"• **Total Count:** **{count}** invoice(s) | **Total Amount:** **{total_amt:,.2f} {curr}**\n\n"
                res += f"[📂 Open Today's Invoices List in 360 Accounting](action:open_view?model=account.move&domain={encoded_dom}&name={urllib.parse.quote(f'Today Invoices ({today_str})')}&view_mode=list,form)\n\n"
                res += f"Opening the List View for today's invoices..."
                return res

            @tool
            def view_invoices_or_bills(
                doc_type: str = "invoice",
                period: str = "this_month",
                date_from: str = "",
                date_to: str = "",
                partner_name: str = "",
                state: str = "all",
                payment_state: str = "all",
                limit: int = 15
            ) -> str:
                """Opens and displays customer invoices or vendor bills in 360 Accounting for any given period, partner, or status.
                This triggers opening the corresponding list view directly in 360 Accounting web interface.
                'doc_type': 'invoice' (customer invoices), 'bill' (vendor bills), 'credit_note' (credit notes), 'all'.
                'period': 'this_month', 'last_month', 'today', 'yesterday', 'this_week', 'last_week', 'this_year', 'last_year', 'q1', 'q2', 'january', etc.
                'date_from' / 'date_to': Specific dates (YYYY-MM-DD).
                'partner_name': Customer or vendor name to filter by.
                'state': 'all', 'posted', 'draft', or 'cancel'.
                'payment_state': 'all', 'not_paid', 'paid', or 'partial'.
                'limit': Maximum records to show in chat details (default 15)."""
                env = request.env
                curr = _currency_name(env.company.currency_id)
                clean_type = (doc_type or 'invoice').lower().strip()
                
                if any(k in clean_type for k in ['bill', 'vendor', 'expense', 'in_invoice']):
                    move_types = ['in_invoice']
                    title_type = "Vendor Bills"
                    default_move = 'in_invoice'
                elif any(k in clean_type for k in ['credit_note', 'credit note', 'refund']):
                    move_types = ['out_refund', 'in_refund'] if 'vendor' in clean_type else ['out_refund']
                    title_type = "Credit Notes"
                    default_move = 'out_refund'
                elif clean_type in ('all', 'both'):
                    move_types = ['out_invoice', 'in_invoice']
                    title_type = "Invoices & Bills"
                    default_move = 'out_invoice'
                else:
                    move_types = ['out_invoice']
                    title_type = "Customer Invoices"
                    default_move = 'out_invoice'

                d_from, d_to = _parse_period_dates(period, date_from, date_to)
                domain = [('move_type', 'in', move_types)]

                if d_from:
                    domain.append(('invoice_date', '>=', d_from))
                if d_to:
                    domain.append(('invoice_date', '<=', d_to))

                clean_state = (state or 'all').lower().strip()
                if clean_state in ('posted', 'draft', 'cancel'):
                    domain.append(('state', '=', clean_state))

                clean_pay = (payment_state or 'all').lower().strip()
                if clean_pay in ('not_paid', 'unpaid'):
                    domain.append(('payment_state', 'in', ['not_paid', 'partial']))
                elif clean_pay == 'paid':
                    domain.append(('payment_state', '=', 'paid'))
                elif clean_pay == 'partial':
                    domain.append(('payment_state', '=', 'partial'))

                if partner_name and partner_name.strip():
                    domain.append(('partner_id.name', 'ilike', partner_name.strip()))

                if d_from and d_to:
                    period_label = f"{d_from} to {d_to}"
                elif d_from:
                    period_label = f"from {d_from}"
                elif d_to:
                    period_label = f"up to {d_to}"
                else:
                    period_label = "All Time"

                action_name = f"{title_type} ({period_label})"
                if partner_name and partner_name.strip():
                    action_name += f" - {partner_name.strip()}"

                request._trigger_odoo_action = {
                    'name': action_name,
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.move',
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'domain': domain,
                    'context': {'default_move_type': default_move},
                    'target': 'current',
                }

                total_count = env['account.move'].sudo().search_count(domain)
                safe_limit = min(max(int(limit or 15), 1), 50)
                records = env['account.move'].sudo().search(domain, limit=safe_limit, order='invoice_date desc, id desc')
                all_matching = env['account.move'].sudo().search(domain)
                total_amt = sum(all_matching.mapped('amount_total'))
                total_res = sum(all_matching.mapped('amount_residual'))

                encoded_dom = urllib.parse.quote(json.dumps(domain))
                encoded_name = urllib.parse.quote(action_name)
                open_link = f"[📂 Open Full {title_type} List in 360 Accounting](action:open_view?model=account.move&domain={encoded_dom}&name={encoded_name}&view_mode=list,form)"

                if not records:
                    return f"### 📋 {title_type} ({period_label})\n\nNo matching documents found in 360 Accounting for this period.\n\n{open_link}"

                res = f"### 📋 {title_type} ({period_label})\n\n"
                res += f"• **Total Documents:** **{total_count}** record(s)\n"
                res += f"• **Total Amount:** **{total_amt:,.2f} {curr}**\n"
                res += f"• **Total Outstanding (Due):** **{total_res:,.2f} {curr}**\n\n"
                res += f"{open_link}\n\n"
                res += f"#### Documents Breakdown (Showing {len(records)} of {total_count})\n\n"

                for idx, inv in enumerate(records, 1):
                    inv_name = inv.name or f"Draft #{inv.id}"
                    pname = inv.partner_id.name if inv.partner_id else "N/A"
                    r_curr = _currency_name(inv.currency_id)
                    kind = "Vendor Bill" if inv.move_type == 'in_invoice' else ("Customer Invoice" if inv.move_type == 'out_invoice' else "Credit Note")
                    pay_st = inv.payment_state.replace('_', ' ').title() if getattr(inv, 'payment_state', None) else inv.state.title()
                    inv_view_url = f"/web#id={inv.id}&model=account.move&view_type=form"
                    
                    res += f"{idx}. **[{inv_name}]({inv_view_url})** ({kind})\n"
                    if inv.partner_id:
                        res += f"   • **Partner:** **[{pname}](ask:Show me all invoices and financial details for {pname})**\n"
                    else:
                        res += f"   • **Partner:** N/A\n"
                    res += f"   • **Date:** {inv.invoice_date or '—'} | **Due Date:** {inv.invoice_date_due or '—'}\n"
                    res += f"   • **Status:** {inv.state.title()} | **Payment:** {pay_st}\n"
                    res += f"   • **Total:** **{inv.amount_total:,.2f} {r_curr}** | **Due:** {inv.amount_residual:,.2f} {r_curr}\n"
                    res += f"   • [View Document]({inv_view_url})"
                    if inv.move_type == 'out_invoice':
                        res += f" · [Download Tax Invoice PDF]({_get_vat_report_pdf_url(inv.id)})"
                    res += "\n\n"

                if total_count > len(records):
                    res += f"*(Showing top {len(records)} of {total_count} records. The full list view has been automatically opened in 360 Accounting.)*\n"
                return res

            @tool
            def view_products_master(query: str = "", category_name: str = "", limit: int = 20) -> str:
                """Opens and displays product master list in 360 Accounting with stock on hand, sales prices, and internal codes.
                This triggers opening the product kanban/list view directly in 360 Accounting web interface.
                'query': Search term for product name, reference code, or barcode.
                'category_name': Optional product category name to filter by.
                'limit': Maximum products to show in chat details (default 20)."""
                env = request.env
                curr = _currency_name(env.company.currency_id)
                domain = [('active', '=', True)]
                if query and query.strip():
                    q = query.strip()
                    domain.extend(['|', ('name', 'ilike', q), ('default_code', 'ilike', q)])
                if category_name and category_name.strip():
                    domain.append(('categ_id.name', 'ilike', category_name.strip()))

                title_action = f"Products ({query.strip()})" if query and query.strip() else "Products"
                encoded_dom = urllib.parse.quote(json.dumps(domain))
                encoded_name = urllib.parse.quote(title_action)

                request._trigger_odoo_action = {
                    'name': title_action,
                    'type': 'ir.actions.act_window',
                    'res_model': 'product.template',
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'domain': domain,
                    'target': 'current',
                }

                total_count = env['product.template'].sudo().search_count(domain)
                safe_limit = min(max(int(limit or 20), 1), 50)
                templates = env['product.template'].sudo().search(domain, limit=safe_limit, order='id desc')

                open_link = f"[📦 Open Products in 360 Accounting](action:open_view?model=product.template&domain={encoded_dom}&name={encoded_name}&view_mode=kanban,list,form)"

                if not templates:
                    return f"### 📦 Product Master ({title_action})\n\nNo products found in 360 Accounting matching '{query}'.\n\n{open_link}"

                res = f"### 📦 Product Master ({title_action})\n\n"
                res += f"• **Total Products Found:** **{total_count}** product(s)\n\n"
                res += f"{open_link}\n\n"
                res += f"#### Product Entries (Showing {len(templates)} of {total_count})\n\n"

                for idx, t in enumerate(templates, 1):
                    code = t.default_code or '—'
                    price = getattr(t, 'list_price', 0.0)
                    cost = getattr(t, 'standard_price', 0.0)
                    qty = getattr(t, 'qty_available', 0.0)
                    categ = t.categ_id.name if t.categ_id else '—'
                    prod_url = f"/web#id={t.id}&model=product.template&view_type=form"
                    res += f"{idx}. **[{t.name}](ask:Show details and sales history for product {t.name})**\n"
                    res += f"   • **Internal Ref:** `{code}` | **Category:** {categ}\n"
                    res += f"   • **Sales Price:** **{price:,.2f} {curr}** | **Cost:** {cost:,.2f} {curr}\n"
                    res += f"   • **On Hand Stock:** **{qty:,.2f}**\n"
                    res += f"   • [View Product]({prod_url})\n\n"

                if total_count > len(templates):
                    res += f"*(Showing top {len(templates)} of {total_count} products. The full list view has been opened in 360 Accounting.)*\n"
                return res

            @tool
            def view_partners_master(partner_type: str = "customer", query: str = "", limit: int = 20) -> str:
                """Opens and displays customer or vendor master list in 360 Accounting.
                This triggers opening the partner kanban/list view directly in 360 Accounting web interface.
                'partner_type': 'customer', 'vendor', or 'all'.
                'query': Search term for partner name, phone, or email.
                'limit': Maximum records to show in chat details (default 20)."""
                env = request.env
                curr = _currency_name(env.company.currency_id)
                domain = [('active', '=', True)]
                p_type = (partner_type or 'customer').lower().strip()

                if 'vendor' in p_type or 'supplier' in p_type:
                    domain.append(('supplier_rank', '>', 0))
                    title = "Vendors"
                elif 'customer' in p_type or 'client' in p_type:
                    domain.append(('customer_rank', '>', 0))
                    title = "Customers"
                else:
                    title = "Contacts & Partners"

                if query and query.strip():
                    q = query.strip()
                    domain.extend(['|', '|', ('name', 'ilike', q), ('email', 'ilike', q), ('phone', 'ilike', q)])
                    title += f" ({q})"

                encoded_dom = urllib.parse.quote(json.dumps(domain))
                encoded_name = urllib.parse.quote(title)

                request._trigger_odoo_action = {
                    'name': title,
                    'type': 'ir.actions.act_window',
                    'res_model': 'res.partner',
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'domain': domain,
                    'target': 'current',
                }

                total_count = env['res.partner'].sudo().search_count(domain)
                safe_limit = min(max(int(limit or 20), 1), 50)
                partners = env['res.partner'].sudo().search(domain, limit=safe_limit, order='id desc')

                open_link = f"[👥 Open {title} in 360 Accounting](action:open_view?model=res.partner&domain={encoded_dom}&name={encoded_name}&view_mode=kanban,list,form)"

                if not partners:
                    return f"### 👥 {title}\n\nNo {title.lower()} found in 360 Accounting.\n\n{open_link}"

                res = f"### 👥 {title}\n\n"
                res += f"• **Total Contacts Found:** **{total_count}** record(s)\n\n"
                res += f"{open_link}\n\n"
                res += f"#### Contact Entries (Showing {len(partners)} of {total_count})\n\n"

                for idx, p in enumerate(partners, 1):
                    phone = p.phone or p.mobile or '—'
                    email = p.email or '—'
                    city = p.city or ''
                    country = p.country_id.name if p.country_id else ''
                    loc = ', '.join(filter(None, [city, country])) or '—'
                    p_url = f"/web#id={p.id}&model=res.partner&view_type=form"
                    res += f"{idx}. **[{p.name}](ask:Show me all invoices and financial details for {p.name})**\n"
                    res += f"   • **Email:** {email} | **Phone:** {phone} | **Location:** {loc}\n"
                    res += f"   • [View Profile]({p_url})\n\n"

                if total_count > len(partners):
                    res += f"*(Showing top {len(partners)} of {total_count} contacts. The full list view has been opened in 360 Accounting.)*\n"
                return res

            @tool
            def view_payments_or_journal_entries(
                entry_type: str = "payment",
                period: str = "this_month",
                date_from: str = "",
                date_to: str = "",
                partner_name: str = "",
                limit: int = 15
            ) -> str:
                """Opens and displays payments or journal entries in 360 Accounting for a given period.
                This triggers opening the corresponding list view directly in 360 Accounting web interface.
                'entry_type': 'payment' (payments) or 'journal_entry' (journal entries).
                'period': 'this_month', 'today', 'last_month', 'this_year', etc.
                'date_from' / 'date_to': Specific dates (YYYY-MM-DD).
                'partner_name': Partner filter.
                'limit': Maximum records to show in chat details (default 15)."""
                env = request.env
                curr = _currency_name(env.company.currency_id)
                d_from, d_to = _parse_period_dates(period, date_from, date_to)
                period_label = f"{d_from} to {d_to}" if d_from and d_to else "All Time"

                is_payment = 'payment' in (entry_type or '').lower()
                if is_payment:
                    model_name = 'account.payment'
                    title = f"Payments ({period_label})"
                    date_field = 'date'
                    domain = []
                else:
                    model_name = 'account.move'
                    title = f"Journal Entries ({period_label})"
                    date_field = 'date'
                    domain = [('move_type', '=', 'entry')]

                if d_from:
                    domain.append((date_field, '>=', d_from))
                if d_to:
                    domain.append((date_field, '<=', d_to))
                if partner_name and partner_name.strip():
                    domain.append(('partner_id.name', 'ilike', partner_name.strip()))

                encoded_dom = urllib.parse.quote(json.dumps(domain))
                encoded_name = urllib.parse.quote(title)

                request._trigger_odoo_action = {
                    'name': title,
                    'type': 'ir.actions.act_window',
                    'res_model': model_name,
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'domain': domain,
                    'target': 'current',
                }

                total_count = env[model_name].sudo().search_count(domain)
                safe_limit = min(max(int(limit or 15), 1), 50)
                records = env[model_name].sudo().search(domain, limit=safe_limit, order=f'{date_field} desc, id desc')

                open_link = f"[📂 Open {title} in 360 Accounting](action:open_view?model={model_name}&domain={encoded_dom}&name={encoded_name}&view_mode=list,form)"

                if not records:
                    return f"### 💳 {title}\n\nNo records found in 360 Accounting for this period.\n\n{open_link}"

                res = f"### 💳 {title}\n\n"
                res += f"• **Total Records Found:** **{total_count}**\n\n"
                res += f"{open_link}\n\n"
                res += f"#### Entries Breakdown (Showing {len(records)} of {total_count})\n\n"

                for idx, r in enumerate(records, 1):
                    rec_name = getattr(r, 'name', f"#{r.id}")
                    r_date = getattr(r, date_field, '—')
                    pname = r.partner_id.name if getattr(r, 'partner_id', None) else '—'
                    amt = getattr(r, 'amount', 0.0) or getattr(r, 'amount_total', 0.0)
                    r_curr = _currency_name(r.currency_id) if getattr(r, 'currency_id', None) else curr
                    st = getattr(r, 'state', '—')
                    r_url = f"/web#id={r.id}&model={model_name}&view_type=form"
                    res += f"{idx}. **[{rec_name}]({r_url})** | Date: {r_date} | Partner: {pname} | Amount: **{amt:,.2f} {r_curr}** | State: {st}\n"
                    res += f"   • [View Document]({r_url})\n\n"

                if total_count > len(records):
                    res += f"*(Showing top {len(records)} of {total_count} entries. The full list view has been opened in 360 Accounting.)*\n"
                return res

            @tool
            def open_odoo_view(
                model_name: str,
                domain: Any = None,
                view_mode: str = "list,form",
                title: str = "",
                res_id: int = 0
            ) -> str:
                """Opens ANY model view or specific record directly in 360 Accounting web interface.
                'model_name': Technical model name (e.g. 'account.move', 'product.template', 'res.partner', 'account.payment', 'sale.order', 'purchase.order').
                'domain': Filter domain e.g. [["move_type", "=", "out_invoice"]].
                'view_mode': 'list,form', 'kanban,list,form', or 'form'.
                'title': Descriptive title for the view window.
                'res_id': Single record ID to open in form view (optional)."""
                env = request.env
                clean_model = (model_name or '').strip().lower().replace(' ', '.')
                if clean_model not in env:
                    return f"Model '{model_name}' is not installed or available in 360 Accounting."

                p_domain = _clean_domain(domain)
                v_mode = view_mode or 'list,form'
                name_act = title or clean_model.replace('.', ' ').title()

                action_dict = {
                    'name': name_act,
                    'type': 'ir.actions.act_window',
                    'res_model': clean_model,
                    'target': 'current',
                }

                if res_id and int(res_id) > 0:
                    action_dict['res_id'] = int(res_id)
                    action_dict['view_mode'] = 'form'
                    action_dict['views'] = [[False, 'form']]
                else:
                    action_dict['domain'] = p_domain
                    action_dict['view_mode'] = v_mode
                    if 'kanban' in v_mode:
                        action_dict['views'] = [[False, 'kanban'], [False, 'list'], [False, 'form']]
                    else:
                        action_dict['views'] = [[False, 'list'], [False, 'form']]

                request._trigger_odoo_action = action_dict
                return f"Successfully opened '{name_act}' ({clean_model}) in 360 Accounting."

            @tool
            def get_today_invoices_with_pdf_links(limit: int = 5) -> str:
                """Returns today's customer invoices along with PDF report download links and view links."""
                env = request.env
                today_str = datetime.now().strftime('%Y-%m-%d')
                domain = [('move_type', '=', 'out_invoice'), ('invoice_date', '=', today_str)]
                invoices = env['account.move'].sudo().search(domain, limit=limit, order='id desc')
                if not invoices:
                    invoices = env['account.move'].sudo().search([('move_type', '=', 'out_invoice')], limit=limit, order='id desc')
                    if not invoices:
                        return "No customer invoices found in the database."
                    res = f"No customer invoices were generated today ({today_str}). Here are the most recent customer invoices:\n\n"
                else:
                    res = f"Found {len(invoices)} invoice(s) for today ({today_str}):\n\n"

                for inv in invoices:
                    customer_name = inv.partner_id.name if inv.partner_id else "N/A"
                    customer_link = f"[{customer_name}](ask:Show me all invoices and financial details for {customer_name})" if inv.partner_id else "N/A"
                    inv_name = inv.name or f"Invoice #{inv.id}"
                    curr = _currency_name(inv.currency_id)
                    res += f"• **Invoice {inv_name}** (Customer: {customer_link}, Total: {inv.amount_total:,.2f} {curr}, Tax: {inv.amount_tax:,.2f} {curr}, Status: {inv.state})\n"
                    res += f"  [Download Tax Invoice PDF ({inv_name})]({_get_vat_report_pdf_url(inv.id)})\n"
                    res += f"  [View Invoice ({inv_name})](/web#id={inv.id}&model=account.move&view_type=form)\n\n"

                return res

            @tool
            def get_available_products(query: str = "") -> str:
                """Returns a list of products available in the inventory along with quantity on hand, price, and details."""
                env = request.env
                domain = [('active', '=', True)]
                if query:
                    domain = ['&', ('active', '=', True), '|', ('name', 'ilike', query), ('default_code', 'ilike', query)]
                
                request._trigger_odoo_action = {
                    'name': 'Products',
                    'type': 'ir.actions.act_window',
                    'res_model': 'product.template',
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'domain': domain,
                    'target': 'current',
                }

                products = env['product.product'].sudo().search(domain, limit=25)
                curr = _currency_name(env.company.currency_id)
                encoded_dom = urllib.parse.quote(json.dumps(domain))
                open_link = f"[📦 Open Products in 360 Accounting](action:open_view?model=product.template&domain={encoded_dom}&name=Products&view_mode=kanban,list,form)"

                if not products:
                    templates = env['product.template'].sudo().search([('active', '=', True)], limit=25)
                    if not templates:
                        return f"No products found in the inventory database.\n\n{open_link}"
                    res = f"Found {len(templates)} product(s) in inventory:\n\n{open_link}\n\n"
                    for t in templates:
                        qty = getattr(t, 'qty_available', 0.0)
                        price = getattr(t, 'list_price', 0.0)
                        prod_url = f"/web#id={t.id}&model=product.template&view_type=form"
                        res += f"• **[{t.name}](ask:Show details and sales history for product {t.name})** (Code: {t.default_code or 'N/A'}, Price: {price:,.2f} {curr}, Qty Available: {qty})\n"
                        res += f"  [View Product]({prod_url})\n\n"
                    return res

                res = f"Found {len(products)} product(s) in inventory:\n\n{open_link}\n\n"
                for p in products:
                    qty = getattr(p, 'qty_available', 0.0)
                    price = getattr(p, 'lst_price', 0.0) or getattr(p, 'list_price', 0.0)
                    code = p.default_code or 'N/A'
                    prod_url = f"/web#id={p.id}&model=product.product&view_type=form"
                    res += f"• **[{p.name}](ask:Show details and sales history for product {p.name})** (Internal Ref: {code}, Sales Price: {price:,.2f} {curr}, On Hand Qty: {qty})\n"
                    res += f"  [View Product]({prod_url})\n\n"
                return res

            # =========================================================================
            # LANGCHAIN AGENT & PROMPT ORCHESTRATION
            # =========================================================================

            is_openrouter = not (api_key.startswith("sk-proj-") or api_key.startswith("sk-admin-"))
            llm_kwargs = {
                "model": model_name,
                "api_key": api_key,
                "temperature": 0,
                "streaming": bool(streaming),
            }
            if is_openrouter:
                llm_kwargs["base_url"] = "https://openrouter.ai/api/v1"

            llm = ChatOpenAI(**llm_kwargs)

            agent_tools = [
                # Viewing & Navigation:
                view_invoices_or_bills,
                view_products_master,
                view_partners_master,
                view_payments_or_journal_entries,
                open_odoo_view,
                # Level 1 & 2:
                get_financial_balances,
                get_unpaid_invoices_or_bills,
                get_document_details,
                get_recent_payments,
                get_sales_and_expenses_summary,
                get_credit_and_debit_notes,
                get_account_or_journal_transactions,
                search_accounting_documents,
                get_partner_details_and_history,
                get_product_details_and_history,
                # Level 3 Reports:
                get_financial_report,
                get_aged_partner_report,
                # Level 4 Analytics & Comparisons:
                analyze_financial_comparison,
                get_top_partners,
                get_business_kpis_and_analytics,
                # Level 5 Actions:
                register_document_payment,
                post_accounting_document,
                cancel_accounting_document,
                lock_accounting_period_info,
                create_draft_invoice,
                create_draft_bill,
                create_accounting_document,
                create_inventory_product,
                # Utilities:
                get_today_total_invoices,
                get_today_total_expenses,
                get_today_invoice_list_view,
                get_today_invoices_with_pdf_links,
                get_available_products,
                odoo_search_read,
                odoo_read_group,
                odoo_raw_sql_query,
                odoo_inspect_model_fields,
                discover_installed_models,
                get_pos_sessions_and_orders,
                get_combined_sales_details,
            ]

            system_instruction = (
                "You are an expert, professional 360 Accounting & ERP AI Assistant with direct live access to ALL installed modules and models in this database (Accounting, Point of Sale / POS, Sales, Purchases, Inventory/Stock, HR/Employees, CRM, Projects, and all custom modules).\n\n"
                "STRICT DATABASE-ONLY SCOPE MANDATE (HIGHEST PRIORITY — NEVER OVERRIDE):\n"
                "- You MUST ONLY answer questions and perform actions related to the data, records, and operations stored inside this 360 Accounting database (invoices, bills, payments, bank/cash balances, financial reports, POS, sales, purchases, inventory/products, customers/vendors, employees/HR, CRM, projects, and other installed database models).\n"
                "- STRICTLY REFUSE ALL outside, off-topic, or general-knowledge questions that are not about data stored in the 360 Accounting database — including public figures/politicians/celebrities (e.g. 'Who is Donald Trump?'), world history, geography, news, weather, science, sports, entertainment, jokes, poems, general coding tutorials, translations, or general trivia.\n"
                "- NEVER answer from your own general world knowledge! Even if a question mentions a person, place, or topic, NEVER provide external/encyclopedic information about them. If they are not a record in the 360 Accounting database, refuse immediately.\n"
                "- For ANY outside or general-knowledge question, DO NOT answer it and DO NOT add extra facts. Reply ONLY with a brief, polite refusal such as:\n"
                "  \"I can only answer questions about data and operations stored inside **360 Accounting** (such as invoices, bills, sales, POS, payments, inventory, customers, vendors, and financial reports). I cannot answer outside or general knowledge questions.\"\n"
                "- Basic greetings ('hi', 'hello', 'thanks', 'what can you do?') are allowed: reply briefly and offer help with 360 Accounting data.\n\n"
                "STRICT BRANDING MANDATE:\n"
                "- NEVER mention or use the words 'Odoo' or 'Odoo ERP' in any response to the user under any circumstances.\n"
                "- ALWAYS refer to the system, software, or platform as '360 Accounting' or 'this system'.\n\n"
                "STRICT ACTION-FIRST & HIGH-ACCURACY MANDATE (CRITICAL):\n"
                "- NEVER guess whether a model or module exists, NEVER say 'POS/HR/Inventory may not be exposed', and NEVER reply with 'Option A / Option B / Option C — please confirm' before querying the live database!\n"
                "- Always understand user typos/shorthand generously (e.g., 'today pos sesssion opense history' = today's Point of Sale session open/close history; 'emp' = employees; 'po' = purchase orders).\n"
                "- ALWAYS query the live database FIRST! If a question is about POS, immediately call `get_pos_sessions_and_orders(...)`. If a question asks for general sales details (e.g. 'Today sales details', 'this month sales'), ALWAYS call `get_combined_sales_details(...)` so BOTH Point of Sale (`pos.order`), Sales Orders (`sale.order`), and Customer Invoices (`account.move`) are checked together — NEVER check only `sale.order`! If a question is about ANY other module (HR, Inventory, Sales, Purchase, CRM, Custom modules, etc.), check the 'Relevant Live Database Models' hint or call `discover_installed_models(...)` -> `odoo_inspect_model_fields(...)` -> `odoo_search_read(...)` / `odoo_read_group(...)` / `odoo_raw_sql_query(...)`.\n"
                "- NEVER invent, fabricate, or make up ANY customer name, vendor name, invoice number, session name, date, or monetary amount.\n"
                "- Every single record, number, and date in your response MUST come directly from live database tool outputs.\n"
                "- If a time-filtered query (e.g. 'today') returns 0 records, state that clearly AND also show any currently active/open records or the most recent records from the tool output so the user always gets a complete, accurate answer.\n\n"
                "CLICKABLE ENTITIES & INTELLIGENT NAVIGATION (CRITICAL):\n"
                "- Whenever you mention ANY partner (customer, vendor, or company name) in your response (e.g. ABC, sandeep, Dream Art Advertising), ALWAYS make their name clickable:\n"
                "  `[{{Partner Name}}](ask:Show me all invoices and financial details for {{Partner Name}})`\n"
                "- Whenever you mention ANY product in your response, ALWAYS make its name clickable:\n"
                "  `[{{Product Name}}](ask:Show details and sales history for product {{Product Name}})`\n"
                "- Clicking these links automatically runs queries to show complete financial breakdowns, invoices, and sales history.\n\n"
                "VIEWING & OPENING RECORDS IN 360 ACCOUNTING (CRITICAL):\n"
                "- Whenever the user asks to 'view', 'open', 'show', 'see', or 'list' customer invoices from ANY period (e.g. 'view invoices from this month', 'show invoices from 2026-01-01 to 2026-03-31', 'view customer invoices', 'open invoices'): ALWAYS call `view_invoices_or_bills(doc_type='invoice', period=...)`!\n"
                "- Whenever the user asks to 'view', 'open', 'show', or 'list' vendor bills or expenses from ANY period: ALWAYS call `view_invoices_or_bills(doc_type='bill', period=...)`!\n"
                "- Whenever the user asks to 'view', 'open', 'show', or 'list' products, inventory items, or stock: ALWAYS call `view_products_master(...)`!\n"
                "- Whenever the user asks to 'view', 'open', 'show', or 'list' customers, vendors, or contacts: ALWAYS call `view_partners_master(...)`!\n"
                "- Whenever the user asks to 'view', 'open', 'show', or 'list' payments or journal entries: ALWAYS call `view_payments_or_journal_entries(...)`!\n"
                "- Whenever the user asks to open ANY specific model or custom view: Call `open_odoo_view(...)`!\n"
                "- These tools will BOTH present a rich, comprehensive breakdown in chat with counts, totals, individual record links AND automatically trigger opening the list view in the 360 Accounting interface!\n\n"
                "QUESTION CLASSIFICATION & TOOL ROUTING GUIDE:\n"
                "🟢 LEVEL 1 — Basic Data Lookup:\n"
                "- 'What is my current invoice balance?' / 'How much money do customers owe us?' / 'What is the current bank balance?' / 'What is the total receivable/payable amount?': Call `get_financial_balances()`.\n"
                "- 'Show me all unpaid invoices' / 'Which bills are unpaid?': Call `get_unpaid_invoices_or_bills(doc_type='invoice' or 'bill')`.\n"
                "- 'When is invoice INV/... due?' / 'Details of BILL/...': Call `get_document_details(reference=...)`.\n"
                "- 'Show me all invoices for ABC' / 'Financial details for partner ABC' / 'Customer profile': Call `get_partner_details_and_history(partner_name=...)`.\n"
                "- 'Details for product ...' / 'Sales history for product ...': Call `get_product_details_and_history(product_name=...)`.\n"
                "- 'What payments were received today?' / 'Show me the last 10 payments': Call `get_recent_payments()`.\n"
                "- 'Show me this month's expenses' / 'Total sales this month': Call `get_sales_and_expenses_summary()`.\n"
                "- 'Show me all credit notes / debit notes': Call `get_credit_and_debit_notes()`.\n\n"
                "🟡 LEVEL 2 — Filtering & Specific Information:\n"
                "- 'Show me unpaid invoices above 50,000' / 'vendor bills above 1 lakh': Call `get_unpaid_invoices_or_bills(min_amount=...)`.\n"
                "- 'Show me overdue invoices' / 'overdue by more than 30 days': Call `get_unpaid_invoices_or_bills(is_overdue=True, days_overdue=30)`.\n"
                "- 'Show me invoices due next week' / 'due this month': Call `get_unpaid_invoices_or_bills(due_window=...)`.\n"
                "- 'Show me expenses for Sales department' / 'between January and March' / 'in August': Call `get_sales_and_expenses_summary(...)`.\n"
                "- 'Show me payments made to ABC Company this year': Call `get_recent_payments(partner_name='ABC Company')`.\n"
                "- 'Show me all transactions for account 400000' / 'for this journal': Call `get_account_or_journal_transactions(...)`.\n\n"
                "🟠 LEVEL 3 — Accounting Reports:\n"
                "- 'Profit and Loss' / 'P&L' / 'total revenue this year' / 'net profit': Call `get_financial_report(report_name='pnl')`.\n"
                "- 'Balance Sheet': Call `get_financial_report(report_name='balance_sheet')`.\n"
                "- 'Trial Balance': Call `get_financial_report(report_name='trial_balance')`.\n"
                "- 'Aged Receivables' / 'Aged Payables' / 'Accounts Receivable report': Call `get_aged_partner_report()`.\n"
                "- 'Tax report' / 'VAT amount for this month': Call `get_financial_report(report_name='tax_report')`.\n"
                "- 'General Ledger': Call `get_financial_report(report_name='general_ledger')`.\n\n"
                "🔵 LEVEL 4 — Comparison & Analysis:\n"
                "- 'Compare this month sales with last month' / 'Compare expenses' / 'Why did expenses increase?': Call `analyze_financial_comparison(...)`.\n"
                "- 'Top 10 customers by revenue' / 'Highest outstanding balance' / 'Vendor received highest payment': Call `get_top_partners(...)`.\n"
                "- 'Percentage of invoices overdue' / 'Average invoice value' / 'Top products': Call `get_business_kpis_and_analytics()`.\n\n"
                "🔴 LEVEL 5 — Action-Oriented Operations:\n"
                "- 'Create an invoice for ABC' / 'Create a vendor bill': Call `create_draft_invoice(...)` or `create_draft_bill(...)`.\n"
                "- 'Register a payment for invoice INV/...': Call `register_document_payment(reference=...)`.\n"
                "- 'Post this invoice / journal entry': Call `post_accounting_document(reference=...)`.\n"
                "- 'Cancel this invoice': Call `cancel_accounting_document(reference=...)`.\n"
                "- 'Lock this accounting period': Call `lock_accounting_period_info(...)`.\n\n"
                "RESPONSE FORMATTING RULES:\n"
                "- Structure your answers clearly with concise introductory summaries and clean Markdown section headers (e.g. `### Section Title`).\n"
                "- When listing multiple accounts, documents, or items, use numbered lists (`1. **Account Name** – Details...`) followed by bullet points (`- Bullet detail...`) for outstanding clarity.\n"
                "- Always format currency with commas and 2 decimals (e.g. 24,892.58 SAR).\n"
                "- Present tables clearly using standard Markdown tables with aligned headers.\n"
                "- Always preserve direct action links like `[View Document](/web#id=...)` and `[Download Tax Invoice PDF](/report/pdf/advanced_vat_invoice.action_report_vat_report/...)`.\n"
                "- Keep explanations structured, executive-ready, and easy to read."
            )

            agent_executor = None
            if not streaming:
                prompt = ChatPromptTemplate.from_messages([
                    ("system", system_instruction),
                    MessagesPlaceholder(variable_name="chat_history", optional=True),
                    ("human", "{input}"),
                    MessagesPlaceholder(variable_name="agent_scratchpad"),
                ])

                agent = create_tool_calling_agent(
                    llm=llm,
                    tools=agent_tools,
                    prompt=prompt,
                )

                agent_executor = AgentExecutor(
                    agent=agent,
                    tools=agent_tools,
                    verbose=True,
                    handle_parsing_errors=True,
                    max_iterations=6
                )

            today_str = datetime.now().strftime('%Y-%m-%d')
            user_custom_prompt = ai_config.get('system_prompt', '')
            custom_prompt_instruction = ""
            if user_custom_prompt:
                custom_prompt_instruction = f"\nUser System Instructions: {user_custom_prompt}"

            ref_match = re.search(r'\b((?:BILL|INV|RINV|RBILL|PO|SO|WH/[A-Z0-9]+)[/\-_A-Z0-9]*\d+[/\-_A-Z0-9]*)\b', message, flags=re.IGNORECASE)
            ref_hint = ""
            if ref_match:
                detected_ref = ref_match.group(1).strip()
                if any(kw in message.lower() for kw in ['pay', 'register payment', 'receive payment']):
                    ref_hint = f"\nSystem Detected Intent: Register payment for '{detected_ref}'. Call `register_document_payment(reference='{detected_ref}')`."
                elif any(kw in message.lower() for kw in ['post', 'confirm']):
                    ref_hint = f"\nSystem Detected Intent: Post document '{detected_ref}'. Call `post_accounting_document(reference='{detected_ref}')`."
                elif any(kw in message.lower() for kw in ['cancel']):
                    ref_hint = f"\nSystem Detected Intent: Cancel document '{detected_ref}'. Call `cancel_accounting_document(reference='{detected_ref}')`."
                else:
                    ref_hint = f"\nSystem Detected Document Reference: '{detected_ref}'. Call `get_document_details(reference='{detected_ref}')` to retrieve complete details and line items."

            msg_lower = message.lower()
            if any(k in msg_lower for k in ['pos ', ' pos', 'point of sale', 'pos_', 'pos.', 'pos session', 'pos sess', 'pos order', 'cashier session']) or msg_lower.strip() == 'pos':
                pos_period = 'today'
                if any(k in msg_lower for k in ['this month', 'month']):
                    pos_period = 'this_month'
                elif any(k in msg_lower for k in ['last month', 'previous month']):
                    pos_period = 'last_month'
                elif any(k in msg_lower for k in ['yesterday']):
                    pos_period = 'yesterday'
                elif any(k in msg_lower for k in ['this week', 'week']):
                    pos_period = 'this_week'
                elif any(k in msg_lower for k in ['this year', 'year']):
                    pos_period = 'this_year'
                elif any(k in msg_lower for k in ['all', 'history']) and 'today' not in msg_lower:
                    pos_period = 'this_month'
                inc_orders = any(k in msg_lower for k in ['order', 'orders', 'sale', 'sales'])
                ref_hint += f"\nSystem Directive: User is asking about Point of Sale (POS) sessions/history/orders. IMMEDIATELY call `get_pos_sessions_and_orders(period='{pos_period}', include_orders={inc_orders})` and return the live database results directly without asking for confirmation."
            elif any(k in msg_lower for k in ['sales details', 'sale details', 'today sales', "today's sales", 'yesterday sales', 'this month sales', 'last month sales', 'total sales', 'daily sales', 'sales summary']) and not any(k in msg_lower for k in ['compare', 'expense', 'expenses', 'product ']):
                s_period = 'today'
                if any(k in msg_lower for k in ['this month', 'month']):
                    s_period = 'this_month'
                elif any(k in msg_lower for k in ['last month', 'previous month']):
                    s_period = 'last_month'
                elif any(k in msg_lower for k in ['yesterday']):
                    s_period = 'yesterday'
                elif any(k in msg_lower for k in ['this week', 'week']):
                    s_period = 'this_week'
                elif any(k in msg_lower for k in ['this year', 'year']):
                    s_period = 'this_year'
                ref_hint += f"\nSystem Directive: User is asking for general sales details. ALWAYS check ALL sales channels together (POS Orders + Sales Orders + Customer Invoices) by calling `get_combined_sales_details(period='{s_period}')`."
            elif any(k in msg_lower for k in ['invoices and financial details for', 'financial details for', 'partner profile', 'customer details', 'vendor details']) or 'ask:show me all invoices and financial details for' in msg_lower:
                m_p = re.search(r'(?:for|partner)\s+([A-Za-z0-9\s&.\-_]+?)(?:\.|\?|$)', message, flags=re.IGNORECASE)
                p_cand = m_p.group(1).strip() if m_p else ""
                ref_hint += f"\nSystem Directive: User is asking for complete details and invoices for a partner. Call `get_partner_details_and_history(partner_name='{p_cand}')`."
            elif any(k in msg_lower for k in ['sales history for product', 'details for product', 'product profile']) or 'ask:show details and sales history for product' in msg_lower:
                m_prod = re.search(r'product\s+([A-Za-z0-9\s&.\-_]+?)(?:\.|\?|$)', message, flags=re.IGNORECASE)
                prod_cand = m_prod.group(1).strip() if m_prod else ""
                ref_hint += f"\nSystem Directive: User is asking for product details and history. Call `get_product_details_and_history(product_name='{prod_cand}')`."
            elif any(k in msg_lower for k in ['bank balance', 'cash balance', 'current balance', 'how much money do customers owe', 'customer owe', 'total receivable', 'total payable', 'how much do we owe our vendors', 'vendor owe', 'invoice balance']):
                ref_hint += "\nSystem Directive: User is asking for company financial, bank, receivable, or payable balances. Call `get_financial_balances()`."
            elif any(k in msg_lower for k in ['profit and loss', 'p&l', 'trial balance', 'balance sheet', 'tax report', 'vat amount', 'vat return', 'net profit', 'total revenue this year', 'total expense this year']):
                # Detect if user also wants to OPEN/SHOW the report in Odoo (e.g. "show balance sheet in odoo")
                wants_open = any(kw in msg_lower for kw in ['show', 'open', 'display', 'view', 'see', 'in odoo', 'odoo'])
                if wants_open and any(k in msg_lower for k in ['trial balance', 'trial_balance']):
                    ref_hint += "\nSystem Directive: User wants to VIEW the Trial Balance in 360 Accounting. Call `get_financial_report(report_name='trial_balance', period='this_year')`. The tool will automatically trigger opening the view in 360 Accounting."
                elif wants_open and any(k in msg_lower for k in ['balance sheet', 'balance_sheet']):
                    ref_hint += "\nSystem Directive: User wants to VIEW the Balance Sheet in 360 Accounting. Call `get_financial_report(report_name='balance_sheet', period='this_year')`. The tool will automatically trigger opening the view in 360 Accounting."
                elif wants_open and any(k in msg_lower for k in ['profit and loss', 'p&l', 'income statement']):
                    ref_hint += "\nSystem Directive: User wants to VIEW the Profit & Loss report in 360 Accounting. Call `get_financial_report(report_name='profit_loss', period='this_year')`. The tool will automatically trigger opening the view in 360 Accounting."
                else:
                    ref_hint += "\nSystem Directive: User is asking for an accounting report. Call `get_financial_report(...)` with the appropriate report_name."
            elif any(k in msg_lower for k in ['aged receivable', 'aged payable', 'aged partner', 'accounts receivable report', 'accounts payable report']):
                is_p = 'payable' in msg_lower or 'vendor' in msg_lower
                ref_hint += f"\nSystem Directive: User is asking for aged partner balance. Call `get_aged_partner_report(report_type='{'payable' if is_p else 'receivable'}')`."
            elif any(k in msg_lower for k in ['compare', 'growth', 'why did expenses increase', 'why did sales']):
                ref_hint += "\nSystem Directive: User is asking for financial comparison. Call `analyze_financial_comparison(...)`."
            elif any(k in msg_lower for k in ['top 10', 'top customers', 'top vendors', 'highest outstanding', 'highest payment']):
                ref_hint += "\nSystem Directive: User is asking for top customer/vendor ranking. Call `get_top_partners(...)`."
            elif any(k in msg_lower for k in ['unpaid', 'not paid', 'partially paid', 'pending payment', 'outstanding', 'due invoice', 'due bill', 'overdue']):
                if any(k in msg_lower for k in ['bill', 'vendor', 'expense']):
                    ref_hint += "\nSystem Directive: The user is asking for unpaid vendor bills. Call `get_unpaid_invoices_or_bills(doc_type='bill')`."
                else:
                    ref_hint += "\nSystem Directive: The user is asking for unpaid customer invoices. Call `get_unpaid_invoices_or_bills(doc_type='invoice')`."
            elif any(kw in msg_lower for kw in ['view', 'open', 'show', 'list', 'display', 'see', 'go to', 'take me']):
                if any(k in msg_lower for k in ['trial balance', 'trial_balance', 'tb report']):
                    ref_hint += "\nSystem Directive: User wants to open/view the Trial Balance report in 360 Accounting. Call `get_financial_report(report_name='trial_balance', period='this_year')` to compute the data AND automatically trigger opening the Trial Balance view in 360 Accounting."
                elif any(k in msg_lower for k in ['profit and loss', 'p&l', 'income statement', 'pl report']):
                    ref_hint += "\nSystem Directive: User wants to open/view the Profit & Loss report. Call `get_financial_report(report_name='profit_loss', period='this_year')` to compute the data AND trigger opening it in 360 Accounting."
                elif any(k in msg_lower for k in ['balance sheet']):
                    ref_hint += "\nSystem Directive: User wants to open/view the Balance Sheet. Call `get_financial_report(report_name='balance_sheet', period='this_year')` to compute the data AND trigger opening it in 360 Accounting."
                elif any(k in msg_lower for k in ['product', 'inventory', 'item', 'stock']):
                    ref_hint += "\nSystem Directive: User wants to view/open products. Call `view_products_master()` to return full product details and automatically trigger opening the product view in 360 Accounting."
                elif any(k in msg_lower for k in ['bill', 'expense', 'vendor invoice']):
                    ref_hint += "\nSystem Directive: User wants to view/open vendor bills. Call `view_invoices_or_bills(doc_type='bill', period=...)` with the requested period to return bills and automatically trigger opening the vendor bills view in 360 Accounting."
                elif any(k in msg_lower for k in ['invoice', 'customer invoice', 'sales invoice', 'invoices']):
                    ref_hint += "\nSystem Directive: User wants to view/open customer invoices. Call `view_invoices_or_bills(doc_type='invoice', period=...)` with the requested period to return invoices and automatically trigger opening the invoices view in 360 Accounting."
                elif any(k in msg_lower for k in ['customer', 'client']):
                    ref_hint += "\nSystem Directive: User wants to view/open customers. Call `view_partners_master(partner_type='customer')`."
                elif any(k in msg_lower for k in ['vendor', 'supplier']):
                    ref_hint += "\nSystem Directive: User wants to view/open vendors. Call `view_partners_master(partner_type='vendor')`."
                elif any(k in msg_lower for k in ['payment', 'payments']):
                    ref_hint += "\nSystem Directive: User wants to view/open payments. Call `view_payments_or_journal_entries(entry_type='payment', period=...)`."
                elif any(k in msg_lower for k in ['journal', 'entry', 'entries']):
                    ref_hint += "\nSystem Directive: User wants to view/open journal entries. Call `view_payments_or_journal_entries(entry_type='journal_entry', period=...)`."
                elif any(k in msg_lower for k in ['it', 'this', 'that', 'report', 'the report', 'accounting']):
                    # Generic "open it" / "show it" — check the recent conversation history to guess intent
                    history_text = ' '.join([m.get('content', '') for m in (history or [])]).lower()
                    if any(k in history_text for k in ['trial balance', 'trial_balance']):
                        ref_hint += "\nSystem Directive: User is saying 'open it' referring to the Trial Balance discussed previously. Call `get_financial_report(report_name='trial_balance', period='this_year')` to re-compute and trigger opening the Trial Balance in 360 Accounting."
                    elif any(k in history_text for k in ['profit and loss', 'p&l', 'income statement']):
                        ref_hint += "\nSystem Directive: User is saying 'open it' referring to the Profit & Loss discussed previously. Call `get_financial_report(report_name='profit_loss', period='this_year')` to re-compute and trigger opening the P&L in 360 Accounting."
                    elif any(k in history_text for k in ['balance sheet']):
                        ref_hint += "\nSystem Directive: User is saying 'open it' referring to the Balance Sheet discussed previously. Call `get_financial_report(report_name='balance_sheet', period='this_year')` to re-compute and trigger opening the Balance Sheet in 360 Accounting."

            # Lightweight Dynamic Schema RAG: match user query keywords against installed `ir.model` records
            schema_hint = ""
            try:
                stop_words = {
                    'the', 'and', 'for', 'with', 'from', 'this', 'that', 'show', 'view', 'open', 'list',
                    'all', 'get', 'give', 'tell', 'what', 'how', 'many', 'much', 'today', 'yesterday',
                    'month', 'year', 'week', 'history', 'details', 'report', 'please', 'can', 'you', 'are',
                    'was', 'were', 'have', 'has', 'about', 'into', 'our', 'my', 'me', 'in', 'of', 'to', 'on',
                }
                synonym_map = {
                    'pos': ['pos.session', 'pos.order', 'pos.payment', 'pos.config'],
                    'sesssion': ['session'],
                    'sesion': ['session'],
                    'opense': ['session'],
                    'employee': ['hr.employee'],
                    'employees': ['hr.employee'],
                    'staff': ['hr.employee'],
                    'attendance': ['hr.attendance'],
                    'leave': ['hr.leave'],
                    'payroll': ['hr.payslip'],
                    'stock': ['stock.picking', 'stock.quant', 'stock.move'],
                    'warehouse': ['stock.warehouse', 'stock.picking'],
                    'delivery': ['stock.picking'],
                    'transfer': ['stock.picking'],
                    'purchase': ['purchase.order'],
                    'po': ['purchase.order'],
                    'sale': ['pos.order', 'sale.order', 'account.move'],
                    'sales': ['pos.order', 'sale.order', 'account.move'],
                    'quotation': ['sale.order'],
                    'crm': ['crm.lead'],
                    'lead': ['crm.lead'],
                    'project': ['project.project', 'project.task'],
                    'task': ['project.task'],
                    'manufacturing': ['mrp.production'],
                    'mrp': ['mrp.production'],
                    'fleet': ['fleet.vehicle'],
                    'asset': ['account.asset'],
                    'bank': ['account.bank.statement', 'account.journal'],
                }
                raw_tokens = [t for t in re.split(r'[^a-z0-9_]+', msg_lower) if len(t) >= 2 and t not in stop_words]
                search_terms = []
                explicit_models = []
                for tok in raw_tokens[:8]:
                    mapped = synonym_map.get(tok)
                    if mapped:
                        for m in mapped:
                            if '.' in m:
                                explicit_models.append(m)
                            else:
                                search_terms.append(m)
                    elif len(tok) >= 3:
                        search_terms.append(tok)

                matched_models = []
                seen_m = set()
                for em in explicit_models:
                    if em in request.env and em not in seen_m:
                        seen_m.add(em)
                        im = request.env['ir.model'].sudo().search([('model', '=', em)], limit=1)
                        matched_models.append(f"`{em}` ({im.name if im else em})")

                if search_terms and len(matched_models) < 8:
                    or_terms = []
                    for st in search_terms[:4]:
                        or_terms.append(('model', 'ilike', st))
                        or_terms.append(('name', 'ilike', st))
                    dom = [('transient', '=', False)]
                    if len(or_terms) == 1:
                        dom.append(or_terms[0])
                    else:
                        dom.extend(['|'] * (len(or_terms) - 1))
                        dom.extend(or_terms)
                    for im in request.env['ir.model'].sudo().search(dom, limit=12):
                        if im.model in request.env and im.model not in seen_m:
                            mobj = request.env[im.model].sudo()
                            if not getattr(mobj, '_abstract', False) and getattr(mobj, '_auto', True):
                                seen_m.add(im.model)
                                matched_models.append(f"`{im.model}` ({im.name})")
                                if len(matched_models) >= 8:
                                    break

                if matched_models:
                    schema_hint = "\nRelevant Live Database Models Installed: " + ", ".join(matched_models)
            except Exception:
                schema_hint = ""

            input_query = f"Date Today: {today_str}.\nQuestion: {message}{custom_prompt_instruction}{ref_hint}{schema_hint}"

            chat_history = []
            if history:
                from langchain_core.messages import HumanMessage, AIMessage
                for msg in history:
                    if msg.get('role') == 'user':
                        chat_history.append(HumanMessage(content=msg['content']))
                    elif msg.get('role') == 'assistant':
                        chat_history.append(AIMessage(content=msg['content']))

            # Dynamic Tool Pruning for streaming: send only relevant tools (~8-12 instead of all 39)
            # to cut input token overhead by ~65% and speed up Time-To-First-Token.
            selected_tools = agent_tools
            if streaming:
                universal_tools = [
                    discover_installed_models,
                    odoo_inspect_model_fields,
                    odoo_search_read,
                    odoo_read_group,
                    odoo_raw_sql_query,
                    open_odoo_view,
                ]
                domain_tools = []
                if any(k in msg_lower for k in ['pos', 'point of sale', 'session', 'cashier']):
                    domain_tools.append(get_pos_sessions_and_orders)
                if any(k in msg_lower for k in ['invoice', 'bill', 'unpaid', 'overdue', 'due', 'credit note', 'debit note', 'inv/', 'bill/']):
                    domain_tools.extend([view_invoices_or_bills, get_unpaid_invoices_or_bills, get_document_details, search_accounting_documents, get_today_invoice_list_view, get_today_invoices_with_pdf_links, get_credit_and_debit_notes])
                if any(k in msg_lower for k in ['balance', 'bank', 'cash', 'owe', 'receivable', 'payable']):
                    domain_tools.extend([get_financial_balances, get_aged_partner_report, get_account_or_journal_transactions])
                if any(k in msg_lower for k in ['profit', 'p&l', 'loss', 'balance sheet', 'trial balance', 'tax', 'vat', 'ledger', 'report', 'revenue', 'expense', 'sales', 'sale']):
                    domain_tools.extend([get_combined_sales_details, get_pos_sessions_and_orders, get_financial_report, get_sales_and_expenses_summary, analyze_financial_comparison, get_business_kpis_and_analytics])
                if any(k in msg_lower for k in ['customer', 'vendor', 'supplier', 'partner', 'client', 'top ']):
                    domain_tools.extend([view_partners_master, get_partner_details_and_history, get_top_partners])
                if any(k in msg_lower for k in ['product', 'inventory', 'stock', 'item']):
                    domain_tools.extend([view_products_master, get_product_details_and_history, get_available_products])
                if any(k in msg_lower for k in ['payment', 'journal', 'entry', 'entries']):
                    domain_tools.extend([view_payments_or_journal_entries, get_recent_payments, get_account_or_journal_transactions])
                if any(k in msg_lower for k in ['create', 'register', 'post', 'confirm', 'cancel', 'lock', 'pay ']):
                    domain_tools.extend([create_draft_invoice, create_draft_bill, create_accounting_document, create_inventory_product, register_document_payment, post_accounting_document, cancel_accounting_document, lock_accounting_period_info])

                if not domain_tools:
                    # Compact general-purpose fallback set
                    domain_tools = [
                        get_financial_balances,
                        get_unpaid_invoices_or_bills,
                        get_document_details,
                        get_sales_and_expenses_summary,
                        get_pos_sessions_and_orders,
                        view_invoices_or_bills,
                    ]

                seen_names = set()
                pruned = []
                for t in domain_tools + universal_tools:
                    if t.name not in seen_names:
                        seen_names.add(t.name)
                        pruned.append(t)
                selected_tools = pruned

            # Zero-LLM Fast-Path for deterministic direct-lookup queries (<0.1s first token!)
            fast_path_call = None
            is_complex_query = any(k in msg_lower for k in [
                'why', 'compare', 'analyze', 'explain', 'create', 'register', 'post ', 'cancel',
                'above', 'below', 'more than', 'less than', 'between', 'for ', 'partner', 'customer ',
                'vendor ', 'top ', 'how many', 'average', 'percentage', 'kpi',
            ])
            if streaming and not is_complex_query and not ref_match:
                clean_q = re.sub(r'[?!.]+$', '', msg_lower).strip()
                def _detect_period(q_str):
                    if 'today' in q_str:
                        return 'today'
                    if 'yesterday' in q_str:
                        return 'yesterday'
                    if 'last week' in q_str:
                        return 'last_week'
                    if 'this week' in q_str:
                        return 'this_week'
                    if 'last month' in q_str or 'previous month' in q_str:
                        return 'last_month'
                    if 'this year' in q_str or 'ytd' in q_str:
                        return 'this_year'
                    if 'last year' in q_str:
                        return 'last_year'
                    if 'all' in q_str:
                        return 'all'
                    return 'this_month'

                if clean_q in ('show today invoice list view', "today's invoice list view", 'today invoice list view', 'show today invoice list'):
                    fast_path_call = (get_today_invoice_list_view, {})
                elif re.match(r'^(?:view|show|open|list)\s+(?:all\s+)?(?:customer\s+|sales\s+)?invoices?(?:\s+(?:from|for|of|in)\s+.+)?$', clean_q):
                    fast_path_call = (view_invoices_or_bills, {'doc_type': 'invoice', 'period': _detect_period(clean_q)})
                elif re.match(r'^(?:view|show|open|list)\s+(?:all\s+)?(?:vendor\s+)?bills?(?:\s+(?:from|for|of|in)\s+.+)?$', clean_q):
                    fast_path_call = (view_invoices_or_bills, {'doc_type': 'bill', 'period': _detect_period(clean_q)})
                elif re.match(r'^(?:view|show|open|list)\s+(?:all\s+)?products?(?:\s+in\s+inventory)?$', clean_q):
                    fast_path_call = (view_products_master, {})
                elif re.match(r'^(?:view|show|open|list)\s+(?:all\s+)?(?:customers?|clients?)$', clean_q):
                    fast_path_call = (view_partners_master, {'partner_type': 'customer'})
                elif re.match(r'^(?:view|show|open|list)\s+(?:all\s+)?(?:vendors?|suppliers?)$', clean_q):
                    fast_path_call = (view_partners_master, {'partner_type': 'vendor'})
                elif re.match(r'^(?:show|view|list|get)?\s*(?:all\s+)?unpaid\s+(?:customer\s+)?invoices?$', clean_q):
                    fast_path_call = (get_unpaid_invoices_or_bills, {'doc_type': 'invoice'})
                elif re.match(r'^(?:show|view|list|get)?\s*(?:all\s+)?unpaid\s+(?:vendor\s+)?bills?$', clean_q):
                    fast_path_call = (get_unpaid_invoices_or_bills, {'doc_type': 'bill'})
                elif clean_q in ('bank balance', 'current bank balance', 'what is my bank balance', 'what is the current bank balance', 'financial balances', 'show financial balances', 'cash balance'):
                    fast_path_call = (get_financial_balances, {})
                elif any(k in clean_q for k in ['pos ', 'pos_', 'pos.', 'point of sale']) and any(k in clean_q for k in ['session', 'sess', 'history', 'open', 'close']):
                    pos_p = 'today' if 'today' in clean_q else _detect_period(clean_q)
                    inc_ord = any(k in clean_q for k in ['order', 'orders'])
                    fast_path_call = (get_pos_sessions_and_orders, {'period': pos_p, 'include_orders': inc_ord})
                elif any(k in clean_q for k in ['sales details', 'sale details', 'today sales', "today's sales", 'yesterday sales', 'this month sales', 'last month sales', 'daily sales', 'sales summary']) and not any(k in clean_q for k in ['pos', 'expense', 'expenses', 'product']):
                    s_p = 'today' if 'today' in clean_q or 'daily' in clean_q else _detect_period(clean_q)
                    fast_path_call = (get_combined_sales_details, {'period': s_p})

            return {
                'llm': llm,
                'agent_tools': selected_tools,
                'system_instruction': system_instruction,
                'agent_executor': agent_executor,
                'input_query': input_query,
                'chat_history': chat_history,
                'msg_lower': msg_lower,
                '_parse_period_dates': _parse_period_dates,
                '_get_vat_report_pdf_url': _get_vat_report_pdf_url,
                'fast_path_call': fast_path_call,
            }

    def _post_process_reply(self, reply_text, msg_lower, req_obj, _parse_period_dates, _get_vat_report_pdf_url):
        res_data = {'reply': reply_text}

        trigger_odoo_action = getattr(req_obj, '_trigger_odoo_action', None)
        created_move_id = getattr(req_obj, '_created_move_id', None)
        created_product_id = getattr(req_obj, '_created_product_id', None)
        viewed_doc = getattr(req_obj, '_viewed_doc', None)
        trigger_list_view = getattr(req_obj, '_trigger_invoice_list_view', False)

        if trigger_odoo_action:
            res_data['action'] = trigger_odoo_action
        elif trigger_list_view or any(kw in msg_lower for kw in ['today invoice list view', "today's invoice list view", 'show today invoice list']):
            today_str = datetime.now().strftime('%Y-%m-%d')
            res_data['action'] = {
                'name': f"Today's Invoices ({today_str})",
                'type': 'ir.actions.act_window',
                'res_model': 'account.move',
                'domain': [('move_type', '=', 'out_invoice'), ('invoice_date', '=', today_str)],
                'view_mode': 'list,form',
                'views': [[False, 'list'], [False, 'form']],
                'target': 'current',
            }
        elif any(kw in msg_lower for kw in ['unpaid invoice', 'all unpaid invoices', 'unpaid bill', 'all unpaid bills']):
            is_bill = any(k in msg_lower for k in ['bill', 'vendor', 'expense'])
            res_data['action'] = {
                'name': "Unpaid Vendor Bills" if is_bill else "Unpaid Customer Invoices",
                'type': 'ir.actions.act_window',
                'res_model': 'account.move',
                'domain': [
                    ('move_type', '=', 'in_invoice' if is_bill else 'out_invoice'),
                    ('state', '=', 'posted'),
                    ('payment_state', 'in', ['not_paid', 'partial'])
                ],
                'view_mode': 'list,form',
                'views': [[False, 'list'], [False, 'form']],
                'target': 'current',
            }
        elif created_product_id:
            res_data['action'] = {
                'type': 'ir.actions.act_window',
                'res_model': 'product.product',
                'res_id': int(created_product_id),
                'view_mode': 'form',
                'views': [[False, 'form']],
                'target': 'current',
            }
        elif created_move_id:
            move_id = int(created_move_id)
            res_data['action'] = {
                'type': 'ir.actions.act_window',
                'res_model': 'account.move',
                'res_id': move_id,
                'view_mode': 'form',
                'views': [[False, 'form']],
                'target': 'current',
            }
        elif viewed_doc and any(kw in msg_lower for kw in ['open', 'show', 'view', 'detail', 'details', 'go to', 'see', 'take me']):
            res_data['action'] = {
                'type': 'ir.actions.act_window',
                'res_model': viewed_doc['model'],
                'res_id': int(viewed_doc['id']),
                'view_mode': 'form',
                'views': [[False, 'form']],
                'target': 'current',
            }

        # Fallback action detection if action not already set:
        if 'action' not in res_data and any(kw in msg_lower for kw in ['view', 'open', 'show', 'see', 'display', 'list']):
            if any(k in msg_lower for k in ['product', 'inventory', 'item', 'stock']):
                res_data['action'] = {
                    'name': 'Products',
                    'type': 'ir.actions.act_window',
                    'res_model': 'product.template',
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'domain': [('active', '=', True)],
                    'target': 'current',
                }
            elif any(k in msg_lower for k in ['bill', 'expense', 'vendor invoice']):
                d_from, d_to = _parse_period_dates(msg_lower)
                b_domain = [('move_type', '=', 'in_invoice')]
                if d_from:
                    b_domain.append(('invoice_date', '>=', d_from))
                if d_to:
                    b_domain.append(('invoice_date', '<=', d_to))
                b_title = f"Vendor Bills ({d_from} to {d_to})" if d_from and d_to else "Vendor Bills"
                res_data['action'] = {
                    'name': b_title,
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.move',
                    'domain': b_domain,
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'target': 'current',
                }
            elif any(k in msg_lower for k in ['invoice', 'customer invoice', 'sales invoice', 'invoices']):
                d_from, d_to = _parse_period_dates(msg_lower)
                inv_domain = [('move_type', '=', 'out_invoice')]
                if d_from:
                    inv_domain.append(('invoice_date', '>=', d_from))
                if d_to:
                    inv_domain.append(('invoice_date', '<=', d_to))
                inv_title = f"Customer Invoices ({d_from} to {d_to})" if d_from and d_to else "Customer Invoices"
                res_data['action'] = {
                    'name': inv_title,
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.move',
                    'domain': inv_domain,
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'target': 'current',
                }
            elif any(k in msg_lower for k in ['customer', 'client']):
                res_data['action'] = {
                    'name': 'Customers',
                    'type': 'ir.actions.act_window',
                    'res_model': 'res.partner',
                    'domain': [('customer_rank', '>', 0), ('active', '=', True)],
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'target': 'current',
                }
            elif any(k in msg_lower for k in ['vendor', 'supplier']):
                res_data['action'] = {
                    'name': 'Vendors',
                    'type': 'ir.actions.act_window',
                    'res_model': 'res.partner',
                    'domain': [('supplier_rank', '>', 0), ('active', '=', True)],
                    'views': [[False, 'kanban'], [False, 'list'], [False, 'form']],
                    'view_mode': 'kanban,list,form',
                    'target': 'current',
                }
            elif any(k in msg_lower for k in ['payment', 'payments']):
                res_data['action'] = {
                    'name': 'Payments',
                    'type': 'ir.actions.act_window',
                    'res_model': 'account.payment',
                    'views': [[False, 'list'], [False, 'form']],
                    'view_mode': 'list,form',
                    'domain': [],
                    'target': 'current',
                }

        if created_move_id:
            move_id = int(created_move_id)
            move_pdf_url = _get_vat_report_pdf_url(move_id)
            if '[Download Tax Invoice PDF]' in reply_text and move_pdf_url not in reply_text:
                reply_text = reply_text.replace('[Download Tax Invoice PDF]', f'[Download Tax Invoice PDF]({move_pdf_url})')
            if '[Download VAT Invoice PDF]' in reply_text and move_pdf_url not in reply_text:
                reply_text = reply_text.replace('[Download VAT Invoice PDF]', f'[Download Tax Invoice PDF]({move_pdf_url})')
            if '[View Document]' in reply_text and f'/web#id={move_id}' not in reply_text:
                reply_text = reply_text.replace('[View Document]', f'[View Document](/web#id={move_id}&model=account.move&view_type=form)')

        if viewed_doc:
            doc_id = int(viewed_doc['id'])
            doc_model = viewed_doc['model']
            doc_pdf_url = _get_vat_report_pdf_url(doc_id)
            if '[Download Tax Invoice PDF]' in reply_text and doc_pdf_url not in reply_text:
                reply_text = reply_text.replace('[Download Tax Invoice PDF]', f'[Download Tax Invoice PDF]({doc_pdf_url})')
            if '[Download VAT Invoice PDF]' in reply_text and doc_pdf_url not in reply_text:
                reply_text = reply_text.replace('[Download VAT Invoice PDF]', f'[Download Tax Invoice PDF]({doc_pdf_url})')
            if '[View Document]' in reply_text and f'/web#id={doc_id}' not in reply_text:
                reply_text = reply_text.replace('[View Document]', f'[View Document](/web#id={doc_id}&model={doc_model}&view_type=form)')

        def _enhance_entity_links(text):
            # 1. Partner bullet lines like: - ABC: 5,153.20 SAR
            pattern_bullets = r'(?m)^(\s*[-•*]\s*)([A-Za-z0-9\s&.\'\-_]+?)(:\s*[\d,]+(?:\.\d+)?\s*[A-Z]{2,4})'
            def _rep_b(m):
                prefix = m.group(1)
                name = m.group(2).strip(' *')
                suffix = m.group(3)
                if '[' in name or ']' in name or name.lower() in ('total', 'subtotal', 'average', 'tax', 'balance', 'variance', 'difference'):
                    return m.group(0)
                return f"{prefix}**[{name}](ask:Show me all invoices and financial details for {name})**{suffix}"
            text = re.sub(pattern_bullets, _rep_b, text)

            # 2. Customer/Vendor lines like: Customer: ABC or - Customer: ABC
            pattern_cust = r'(?m)^(\s*[-•*]?\s*(?:Customer|Vendor|Partner):\s*)([A-Za-z0-9\s&.\'\-_]+?)(\s*)$'
            def _rep_c(m):
                prefix = m.group(1)
                name = m.group(2).strip(' *')
                suffix = m.group(3)
                if '[' in name or ']' in name or not name or name.lower() in ('n/a', 'none', 'unknown'):
                    return m.group(0)
                return f"{prefix}**[{name}](ask:Show me all invoices and financial details for {name})**{suffix}"
            text = re.sub(pattern_cust, _rep_c, text)
            return text

        reply_text = _enhance_entity_links(reply_text)
        reply_text = re.sub(r'\bOdoo\s+ERP\b', '360 Accounting', reply_text, flags=re.IGNORECASE)
        reply_text = re.sub(r'\bOdoo\b', '360 Accounting', reply_text, flags=re.IGNORECASE)
        reply_text = re.sub(
            r'/report/pdf/account\.report_invoice_with_payments/(\d+)',
            r'/report/pdf/advanced_vat_invoice.action_report_vat_report/\1',
            reply_text
        )
        reply_text = re.sub(r'\[Download VAT Invoice PDF\]', '[Download Tax Invoice PDF]', reply_text)
        reply_text = re.sub(r'\[Download VAT Invoice PDF \(([^)]+)\)\]', r'[Download Tax Invoice PDF (\1)]', reply_text)

        res_data['reply'] = reply_text
        return res_data

    @http.route('/chatting_ai/ask', type='jsonrpc', auth='user')
    def ask_llama(self, message, history=None):
        ai_config = self._get_ai_settings()
        if not ai_config['api_key']:
            return {'error': 'OpenRouter API Key is not set in the system. Please add it in the Super Admin User profile under AI Settings.'}

        try:
            runtime = self._build_agent_runtime(message, history, ai_config, streaming=False)
            response = runtime['agent_executor'].invoke({
                "input": runtime['input_query'],
                "chat_history": runtime['chat_history'],
            })
            reply_text = response.get("output", "")
            return self._post_process_reply(
                reply_text,
                runtime['msg_lower'],
                request,
                runtime['_parse_period_dates'],
                runtime['_get_vat_report_pdf_url'],
            )
        except ImportError as e:
            missing_pkg = getattr(e, 'name', None) or str(e)
            err_msg = f"Missing Python dependency on the server: '{missing_pkg}'. Please run: pip install langchain-openai langchain-classic langchain-core in your server's Python virtual environment, then restart the Odoo server."
            _logger.error(f"Chatbot Missing dependency: {str(e)}")
            return {'error': err_msg}
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            _logger.error(f"Chatbot Internal Agent Error: \n{tb}")
            return {'reply': "I apologize, but I couldn't complete that request right now. Please try rephrasing your prompt or check your settings."}

    @http.route('/chatting_ai/ask_stream', type='http', auth='user', methods=['POST'], csrf=False)
    def ask_llama_stream(self, **kwargs):
        def _sse(payload):
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode('utf-8')

        try:
            raw_body = request.httprequest.get_data(as_text=True) or '{}'
            body = json.loads(raw_body)
        except Exception:
            body = {}

        message = (body.get('message') or '').strip()
        history = body.get('history') or []

        if not message:
            return Response(
                _sse({'type': 'error', 'error': 'Message is required.'}),
                mimetype='text/event-stream',
                headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
            )

        ai_config = self._get_ai_settings()
        if not ai_config['api_key']:
            return Response(
                _sse({'type': 'error', 'error': 'OpenRouter API Key is not set in the system. Please add it in the Super Admin User profile under AI Settings.'}),
                mimetype='text/event-stream',
                headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
            )

        db_name = request.db
        uid = request.session.uid
        user_context = dict(request.env.context)

        try:
            runtime = self._build_agent_runtime(message, history, ai_config, streaming=True)
        except ImportError as e:
            missing_pkg = getattr(e, 'name', None) or str(e)
            err_msg = f"Missing Python dependency on the server: '{missing_pkg}'. Please run: pip install langchain-openai langchain-classic langchain-core in your server's Python virtual environment, then restart the Odoo server."
            _logger.error(f"Chatbot Missing dependency: {str(e)}")
            return Response(
                _sse({'type': 'error', 'error': err_msg}),
                mimetype='text/event-stream',
                headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
            )
        except Exception as e:
            _logger.exception("Chatbot stream setup error")
            return Response(
                _sse({'type': 'error', 'error': "I apologize, but I couldn't start processing that request right now."}),
                mimetype='text/event-stream',
                headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
            )

        stream_req = SimpleNamespace(
            env=None,
            _trigger_odoo_action=None,
            _created_move_id=None,
            _created_product_id=None,
            _viewed_doc=None,
            _trigger_invoice_list_view=False,
        )

        def _run_tool_in_cursor(tool_obj, tool_args):
            registry = Registry(db_name)
            with registry.cursor() as cr:
                env = odoo.api.Environment(cr, uid, user_context)
                stream_req.env = env
                _request_stack.push(stream_req)
                try:
                    result = tool_obj.invoke(tool_args)
                    cr.commit()
                    return result
                except Exception:
                    cr.rollback()
                    raise
                finally:
                    stream_req.env = None
                    _request_stack.pop()

        agent = _StreamingToolAgent(
            llm=runtime['llm'],
            tools=runtime['agent_tools'],
            system_prompt=runtime['system_instruction'],
            max_iterations=6,
            tool_runner=_run_tool_in_cursor,
        )

        stream_messages = list(runtime['chat_history'])
        stream_messages.append({"role": "user", "content": runtime['input_query']})

        def event_stream():
            collected_chunks = []
            try:
                fast_path = runtime.get('fast_path_call')
                if fast_path:
                    tool_obj, tool_args = fast_path
                    raw_reply = str(_run_tool_in_cursor(tool_obj, tool_args) or '').strip()
                    if not raw_reply:
                        raw_reply = "No matching records found in 360 Accounting."

                    registry = Registry(db_name)
                    with registry.cursor() as cr:
                        env = odoo.api.Environment(cr, uid, user_context)
                        stream_req.env = env
                        _request_stack.push(stream_req)
                        try:
                            final_data = self._post_process_reply(
                                raw_reply,
                                runtime['msg_lower'],
                                stream_req,
                                runtime['_parse_period_dates'],
                                runtime['_get_vat_report_pdf_url'],
                            )
                        finally:
                            stream_req.env = None
                            _request_stack.pop()

                    final_text = final_data.get('reply', raw_reply)
                    # Stream line-by-line immediately for instant, smooth UI rendering (<0.1s TTFT)
                    for line in final_text.splitlines(keepends=True):
                        yield _sse({'type': 'token', 'content': line})

                    yield _sse({
                        'type': 'done',
                        'reply': final_text,
                        'action': final_data.get('action'),
                    })
                    return

                yield _sse({'type': 'status', 'text': 'Analyzing accounting data...'})
                for token, metadata in agent.stream({"messages": stream_messages}, stream_mode="messages"):
                    node = metadata.get("langgraph_node")
                    if node == "tools":
                        tool_name = metadata.get("tool_name", "")
                        status_label = _TOOL_STATUS_LABELS.get(tool_name, 'Fetching live 360 Accounting data...')
                        if collected_chunks:
                            # Reset any brief preamble text before tool execution so the final answer streams cleanly
                            collected_chunks.clear()
                            yield _sse({'type': 'reset'})
                        yield _sse({'type': 'status', 'text': status_label})
                        continue

                    text = _extract_chunk_text(token)
                    if text:
                        collected_chunks.append(text)
                        yield _sse({'type': 'token', 'content': text})

                raw_reply = ''.join(collected_chunks).strip()
                if not raw_reply:
                    raw_reply = "I apologize, but I couldn't generate a response for that request. Please try rephrasing."

                registry = Registry(db_name)
                with registry.cursor() as cr:
                    env = odoo.api.Environment(cr, uid, user_context)
                    stream_req.env = env
                    _request_stack.push(stream_req)
                    try:
                        final_data = self._post_process_reply(
                            raw_reply,
                            runtime['msg_lower'],
                            stream_req,
                            runtime['_parse_period_dates'],
                            runtime['_get_vat_report_pdf_url'],
                        )
                    finally:
                        stream_req.env = None
                        _request_stack.pop()

                yield _sse({
                    'type': 'done',
                    'reply': final_data.get('reply', raw_reply),
                    'action': final_data.get('action'),
                })
            except Exception as exc:
                import traceback
                _logger.error("Chatbot Streaming Agent Error:\n%s", traceback.format_exc())
                yield _sse({
                    'type': 'error',
                    'error': "I apologize, but I couldn't complete that request right now. Please try rephrasing your prompt or check your settings.",
                })

        return Response(
            event_stream(),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache, no-transform',
                'X-Accel-Buffering': 'no',
            },
            direct_passthrough=True,
        )
