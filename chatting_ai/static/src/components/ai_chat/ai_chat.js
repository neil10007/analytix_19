/** @odoo-module **/

import { Component, useState, markup, useRef, onPatched } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { rpc } from "@web/core/network/rpc";
import { useService } from "@web/core/utils/hooks";

function formatMarkdown(rawText, isStreaming = false) {
    if (!rawText) return "";

    let text = rawText.replace(/\r\n/g, '\n');

    if (isStreaming) {
        // 1. Replace incomplete Markdown link at the end: [Label](partial_url...
        //    so raw URL-encoded query strings (e.g. action:open_view?domain=%5B...) never flash in the UI.
        text = text.replace(/\[([^\]]+)\]\(([^)\n]*)$/, (match, label, partialUrl) => {
            const cleanLabel = label.replace(/\*/g, '').trim();
            if (!cleanLabel) return '';
            if (partialUrl.startsWith('ask:') || partialUrl.startsWith('action:ask:')) {
                return `**${cleanLabel}**`;
            }
            return `<span class="btn btn-sm ai_btn_open_view ai_action_link my-1 me-1 d-inline-flex align-items-center opacity-75"><i class="fa fa-spinner fa-spin me-1"></i>${cleanLabel}</span>`;
        });

        // 2. Replace incomplete link immediately after "](" with nothing yet
        text = text.replace(/\[([^\]]+)\]\($/, (match, label) => {
            const cleanLabel = label.replace(/\*/g, '').trim();
            return cleanLabel ? `**${cleanLabel}**` : '';
        });

        // 3. Hide trailing partial table separator line like "|---|---" while streaming
        text = text.replace(/\n\|[\s\-:|]*$/, '');

        // 4. Avoid flickering raw "**" at the very end while streaming bold text
        const boldMatches = text.match(/\*\*/g);
        if (boldMatches && boldMatches.length % 2 === 1) {
            text = text + '**';
        }
    }

    let lines = text.split('\n');
    let inTable = false;
    let tableLines = [];
    let processedLines = [];

    const renderTable = (tLines) => {
        if (tLines.length < 2) return tLines.join('\n');
        const headerRow = tLines[0].trim();
        const headerCols = headerRow.split('|')
            .map(c => c.trim())
            .filter((c, i, a) => !(i === 0 && c === '') && !(i === a.length - 1 && c === ''));
        
        let html = '<div class="ai_table_wrapper"><table class="table table-sm mb-0 ai_chat_table">';
        html += '<thead><tr>';
        for (const col of headerCols) {
            html += `<th>${col}</th>`;
        }
        html += '</tr></thead><tbody>';

        for (let i = 2; i < tLines.length; i++) {
            const row = tLines[i].trim();
            if (!row || !row.includes('|')) continue;
            const cols = row.split('|')
                .map(c => c.trim())
                .filter((c, idx, a) => !(idx === 0 && c === '') && !(idx === a.length - 1 && c === ''));
            html += '<tr>';
            for (const col of cols) {
                html += `<td>${col}</td>`;
            }
            html += '</tr>';
        }
        html += '</tbody></table></div>';
        return html;
    };

    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const isTableLine = line.trim().startsWith('|') && line.trim().endsWith('|');
        if (isTableLine) {
            inTable = true;
            tableLines.push(line);
        } else {
            if (inTable) {
                processedLines.push(renderTable(tableLines));
                tableLines = [];
                inTable = false;
            }
            
            let trimmed = line.trim();
            // Headings
            if (trimmed.startsWith('#### ')) {
                processedLines.push(`<div class="ai_chat_heading_4"><i class="fa fa-caret-right me-1 text-primary"></i>${trimmed.substring(5)}</div>`);
            } else if (trimmed.startsWith('### ')) {
                processedLines.push(`<div class="ai_chat_heading_3"><i class="fa fa-dot-circle-o me-2 text-primary"></i>${trimmed.substring(4)}</div>`);
            } else if (trimmed.startsWith('## ')) {
                processedLines.push(`<div class="ai_chat_heading_2"><i class="fa fa-bookmark me-2 text-primary"></i>${trimmed.substring(3)}</div>`);
            } else if (trimmed.startsWith('# ')) {
                processedLines.push(`<div class="ai_chat_heading_1">${trimmed.substring(2)}</div>`);
            }
            // Numbered list items: "1. Item" or "1) Item"
            else if (/^\d+[\.\)]\s+/.test(trimmed)) {
                const match = trimmed.match(/^(\d+)[\.\)]\s+(.*)/);
                if (match) {
                    const num = match[1];
                    const content = match[2];
                    processedLines.push(`<div class="ai_numbered_step"><span class="ai_step_badge">${num}</span><div class="ai_step_content">${content}</div></div>`);
                } else {
                    processedLines.push(line);
                }
            }
            // Bullet items: "- Item", "* Item", "• Item"
            else if (/^[-*•]\s+/.test(trimmed)) {
                const content = trimmed.replace(/^[-*•]\s+/, '');
                processedLines.push(`<div class="ai_bullet_line"><span class="ai_bullet_dot"></span><div class="ai_bullet_text">${content}</div></div>`);
            }
            // Blockquotes
            else if (trimmed.startsWith('> ')) {
                processedLines.push(`<div class="ai_callout_card"><i class="fa fa-info-circle me-2 text-primary"></i>${trimmed.substring(2)}</div>`);
            } else {
                processedLines.push(line);
            }
        }
    }
    if (inTable) {
        processedLines.push(renderTable(tableLines));
    }

    let parsed = processedLines.join('\n');

    // Bold surrounding links: **[Label](url)** -> [Label](url)
    parsed = parsed.replace(/\*\*\[([^\]]+)\]\(([^)]+)\)\*\*/g, '[$1]($2)');

    // Bold formatting: **text**
    parsed = parsed.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');

    // Italics formatting: *text* (when not part of a tag or bullet)
    parsed = parsed.replace(/(^|[^\*])\*([^\*]+)\*([^\*]|$)/g, '$1<em>$2</em>$3');

    // Inline code: `code`
    parsed = parsed.replace(/`([^`]+)`/g, '<code class="ai_inline_code">$1</code>');

    // Links and Interactive Entity Tags: [Label](url)
    parsed = parsed.replace(/\[([^\]]+)\]\(([^)\n]+)\)/g, (match, label, url) => {
        const cleanUrl = url.trim();
        const cleanLabel = label.replace(/<\/?strong>/g, '');
        
        // Entity click-to-ask link (e.g. ask:Show me all invoices for ABC)
        if (cleanUrl.startsWith('ask:') || cleanUrl.startsWith('action:ask:')) {
            const prompt = cleanUrl.replace(/^(action:)?ask:/, '');
            return `<a href="${cleanUrl}" class="o_ai_entity_tag text-decoration-none" data-ask="${prompt}" title="Click to ask AI for all details and invoices"><i class="fa fa-bolt me-1 text-primary"></i><strong>${cleanLabel}</strong></a>`;
        }

        const isPdf = cleanUrl.includes('/report/pdf');
        const isOpenView = cleanUrl.startsWith('action:open_view') || cleanUrl.startsWith('action:open_list') || (cleanUrl.includes('/web#') && !cleanUrl.includes('id='));
        let icon = 'fa-external-link';
        let btnClass = 'ai_btn_action';
        if (isPdf) {
            icon = 'fa-file-pdf-o';
            btnClass = 'ai_btn_pdf';
        } else if (isOpenView) {
            icon = 'fa-folder-open-o';
            btnClass = 'ai_btn_open_view';
        } else if (cleanUrl.includes('id=') || cleanUrl.includes('model=')) {
            icon = 'fa-eye';
            btnClass = 'ai_btn_view_doc';
        }
        return `<a href="${cleanUrl}" class="btn btn-sm ${btnClass} ai_action_link text-decoration-none my-1 me-1 d-inline-flex align-items-center"><i class="fa ${icon} me-1"></i>${cleanLabel}</a>`;
    });

    // Metric and status highlights (only applied to text nodes outside HTML tags)
    const parts = parsed.split(/(<[^>]+>)/g);
    for (let i = 0; i < parts.length; i++) {
        if (!parts[i].startsWith('<')) {
            // Currency amounts (e.g. 24,892.58 SAR, SAR 24,892.58, $500, etc.)
            parts[i] = parts[i].replace(/\b(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?\s*(?:SAR|USD|EUR|GBP|AED|QAR|KWD|OMR|BHD))\b/gi, '<span class="ai_metric_chip">$1</span>');
            parts[i] = parts[i].replace(/\b((?:SAR|USD|EUR|AED)\s*\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)\b/gi, '<span class="ai_metric_chip">$1</span>');
            
            // Overdue highlights
            parts[i] = parts[i].replace(/\b(\d+\s+(?:currently\s+)?overdue)\b/gi, '<span class="ai_badge_danger">$1</span>');
            parts[i] = parts[i].replace(/\b(overdue)\b/gi, '<span class="ai_badge_danger">$1</span>');

            // Payment status highlights
            parts[i] = parts[i].replace(/\b(not paid|unpaid)\b/gi, '<span class="ai_badge_warning">$1</span>');
            parts[i] = parts[i].replace(/\b(fully paid|paid)\b/gi, '<span class="ai_badge_success">$1</span>');
        }
    }
    parsed = parts.join('');

    // Line breaks
    parsed = parsed.replace(/\n/g, '<br/>');

    // Clean up excessive <br/> around styled blocks
    parsed = parsed.replace(/(<br\/>)+(<div class="ai_)/g, '$2');
    parsed = parsed.replace(/(<\/div>)(<br\/>)+/g, '$1');
    parsed = parsed.replace(/(<br\/>)+(<div class="table-responsive)/g, '$2');

    return parsed;
}

export class AiChatWidget extends Component {
    static template = "chatting_ai.AiChatWidget";
    
    setup() {
        this.actionService = useService("action");
        this.chatBodyRef = useRef("chatBody");
        this.abortController = null;
        this.state = useState({
            isOpen: false,
            messages: [],
            inputValue: "",
            isLoading: false,
            loadingStatus: "Analyzing accounting data...",
        });

        onPatched(() => {
            this.scrollToBottom();
        });
    }

    toggleChat() {
        this.state.isOpen = !this.state.isOpen;
        if (this.state.isOpen) {
            setTimeout(() => this.scrollToBottom(), 100);
        }
    }

    clearChat() {
        this.stopStreaming();
        this.state.messages = [];
    }

    stopStreaming() {
        if (this.abortController) {
            this.abortController.abort();
            this.abortController = null;
        }
        for (const msg of this.state.messages) {
            if (msg.isStreaming) {
                msg.isStreaming = false;
            }
        }
        this.state.isLoading = false;
    }

    get hasActiveStreamBubble() {
        return this.state.messages.some((m) => m.isStreaming && m.content);
    }

    scrollToBottom() {
        if (this.chatBodyRef && this.chatBodyRef.el) {
            this.chatBodyRef.el.scrollTop = this.chatBodyRef.el.scrollHeight;
        }
    }

    onKeydown(ev) {
        if (ev.key === "Enter" && !ev.shiftKey) {
            ev.preventDefault();
            this.sendMessage();
        }
    }

    clickSuggestion(text) {
        this.state.inputValue = text;
        this.sendMessage();
    }

    copyMessage(index) {
        const msg = this.state.messages[index];
        if (!msg || !msg.content) return;

        const textToCopy = msg.content;
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(textToCopy).then(() => {
                msg.copied = true;
                setTimeout(() => { msg.copied = false; }, 2000);
            }).catch(() => {
                this._fallbackCopy(textToCopy, msg);
            });
        } else {
            this._fallbackCopy(textToCopy, msg);
        }
    }

    _fallbackCopy(text, msg) {
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        try {
            document.execCommand("copy");
            msg.copied = true;
            setTimeout(() => { msg.copied = false; }, 2000);
        } catch (e) {
            console.error("Copy failed", e);
        }
        document.body.removeChild(textarea);
    }

    openAction(action) {
        if (!action) return;
        // Always open in a dialog/new window to avoid navigating away from the chatbot
        const act = Object.assign({}, action, { target: 'new' });
        this.actionService.doAction(act);
    }

    onChatClick(ev) {
        const link = ev.target.closest("a");
        if (!link) return;

        const href = link.getAttribute("href");
        if (!href) return;

        // Check if it's an interactive entity ask link (e.g. ask:Show me all invoices for ABC)
        if (href.startsWith("ask:") || href.startsWith("action:ask:") || link.dataset.ask) {
            ev.preventDefault();
            ev.stopPropagation();
            const prompt = link.dataset.ask || href.replace(/^(action:)?ask:/, '');
            this.clickSuggestion(decodeURIComponent(prompt));
            return;
        }

        // Check if it's a PDF report link like /report/pdf/...
        if (href.includes("/report/pdf/")) {
            ev.preventDefault();
            ev.stopPropagation();
            window.open(href, '_blank');
            return;
        }

        // Check if it's an action:open_view or action:open_list link
        if (href.startsWith("action:open_view") || href.startsWith("action:open_list")) {
            ev.preventDefault();
            ev.stopPropagation();
            const queryStr = href.includes('?') ? href.split('?')[1] : '';
            const params = new URLSearchParams(queryStr);
            const model = params.get('model') || 'account.move';
            const name = params.get('name') || '';
            const viewMode = params.get('view_mode') || 'list,form';
            const resId = params.get('res_id') || params.get('id');
            const domainStr = params.get('domain');

            if (resId) {
                this.actionService.doAction({
                    type: 'ir.actions.act_window',
                    res_model: model,
                    res_id: parseInt(resId),
                    views: [[false, 'form']],
                    view_mode: 'form',
                    target: 'new',
                });
                return;
            }

            let domain = [];
            if (domainStr) {
                try {
                    domain = JSON.parse(decodeURIComponent(domainStr));
                } catch (e) {
                    domain = [];
                }
            }

            const views = viewMode.includes('kanban')
                ? [[false, 'kanban'], [false, 'list'], [false, 'form']]
                : [[false, 'list'], [false, 'form']];

            this.actionService.doAction({
                type: 'ir.actions.act_window',
                name: name ? decodeURIComponent(name) : model.replace('.', ' ').replace(/\b\w/g, l => l.toUpperCase()),
                res_model: model,
                views: views,
                view_mode: viewMode,
                domain: domain,
                target: 'current',
            });
            return;
        }

        // Check if it's an Odoo link like /web#id=123&model=account.move or /web#action=...
        if (href.includes("/web#") || href.includes("model=")) {
            ev.preventDefault();
            ev.stopPropagation();

            const hashPart = href.includes("#") ? href.split("#")[1] : href;
            const params = new URLSearchParams(hashPart);
            const actionXmlId = params.get("action");
            const model = params.get("model");
            const resId = params.get("id");
            const viewType = params.get("view_type") || params.get("view_mode");
            const domainStr = params.get("domain");

            if (actionXmlId && !model && !resId) {
                this.actionService.doAction(actionXmlId);
                return;
            }

            if (model && resId) {
                this.actionService.doAction({
                    type: 'ir.actions.act_window',
                    res_model: model,
                    res_id: parseInt(resId),
                    views: [[false, 'form']],
                    view_mode: 'form',
                    target: 'new',
                });
                return;
            }

            if (model) {
                let domain = [];
                if (domainStr) {
                    try {
                        domain = JSON.parse(decodeURIComponent(domainStr));
                    } catch (e) {
                        domain = [];
                    }
                }

                const isKanban = ['product.template', 'res.partner'].includes(model) || (viewType && viewType.includes('kanban'));
                const viewMode = viewType || (isKanban ? 'kanban,list,form' : 'list,form');
                const views = viewMode.includes('kanban')
                    ? [[false, 'kanban'], [false, 'list'], [false, 'form']]
                    : [[false, 'list'], [false, 'form']];

                this.actionService.doAction({
                    type: 'ir.actions.act_window',
                    name: model.replace('.', ' ').replace(/\b\w/g, l => l.toUpperCase()),
                    res_model: model,
                    views: views,
                    view_mode: viewMode,
                    domain: domain,
                    target: 'current',
                });
                return;
            }
        }
    }

    async sendMessage() {
        const text = this.state.inputValue.trim();
        if (!text || this.state.isLoading) {
            return;
        }

        const timeStr = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        const history = this.state.messages
            .filter((m) => m.content)
            .map((m) => ({ role: m.role, content: m.content }));

        this.state.messages.push({ role: 'user', content: text, time: timeStr });
        this.state.inputValue = "";
        this.state.isLoading = true;
        this.state.loadingStatus = "Analyzing accounting data...";
        this.scrollToBottom();

        this.abortController = new AbortController();
        let assistantMsg = null;

        const ensureAssistantMsg = () => {
            if (!assistantMsg) {
                const replyTime = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
                this.state.messages.push({
                    role: 'assistant',
                    content: '',
                    htmlContent: markup(''),
                    time: replyTime,
                    copied: false,
                    action: null,
                    isStreaming: true,
                });
                assistantMsg = this.state.messages[this.state.messages.length - 1];
            }
            return assistantMsg;
        };

        const handleSseEvent = (evt) => {
            if (!evt || !evt.type) return;

            if (evt.type === 'status') {
                this.state.loadingStatus = evt.text || "Analyzing accounting data...";
                return;
            }

            if (evt.type === 'reset') {
                if (assistantMsg) {
                    assistantMsg.content = '';
                    assistantMsg.htmlContent = markup('');
                }
                return;
            }

            if (evt.type === 'token') {
                const chunk = evt.content || '';
                if (!chunk) return;
                const msg = ensureAssistantMsg();
                msg.content += chunk;
                msg.htmlContent = markup(formatMarkdown(msg.content, true));
                return;
            }

            if (evt.type === 'done') {
                const msg = ensureAssistantMsg();
                const finalReply = evt.reply || msg.content;
                msg.content = finalReply;
                msg.htmlContent = markup(formatMarkdown(finalReply, false));
                msg.action = evt.action || null;
                msg.isStreaming = false;

                if (msg.action) {
                    setTimeout(() => this.openAction(msg.action), 300);
                }
                return;
            }

            if (evt.type === 'error') {
                const msg = ensureAssistantMsg();
                msg.content = `Error: ${evt.error || 'An error occurred.'}`;
                msg.htmlContent = markup(formatMarkdown(msg.content));
                msg.isStreaming = false;
            }
        };

        try {
            const response = await fetch("/chatting_ai/ask_stream", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                },
                credentials: "same-origin",
                body: JSON.stringify({
                    message: text,
                    history: history,
                }),
                signal: this.abortController.signal,
            });

            if (!response.ok || !response.body) {
                throw new Error(`HTTP ${response.status}`);
            }

            const reader = response.body.getReader();
            const decoder = new TextDecoder("utf-8");
            let buffer = "";

            while (true) {
                const { value, done } = await reader.read();
                if (done) break;

                buffer += decoder.decode(value, { stream: true });
                const frames = buffer.split("\n\n");
                buffer = frames.pop() || "";

                for (const frame of frames) {
                    const lines = frame.split("\n");
                    for (const line of lines) {
                        if (line.startsWith("data:")) {
                            const jsonStr = line.slice(5).trim();
                            if (!jsonStr) continue;
                            try {
                                const evt = JSON.parse(jsonStr);
                                handleSseEvent(evt);
                            } catch (parseErr) {
                                console.warn("SSE parse warning:", parseErr);
                            }
                        }
                    }
                }
            }

            // Flush any trailing buffered frame
            if (buffer.trim()) {
                for (const line of buffer.split("\n")) {
                    if (line.startsWith("data:")) {
                        const jsonStr = line.slice(5).trim();
                        if (jsonStr) {
                            try {
                                handleSseEvent(JSON.parse(jsonStr));
                            } catch (_e) {
                                // ignore incomplete trailing frame
                            }
                        }
                    }
                }
            }

            if (assistantMsg && assistantMsg.isStreaming) {
                assistantMsg.isStreaming = false;
            }
        } catch (error) {
            if (error && error.name === "AbortError") {
                if (assistantMsg) {
                    assistantMsg.isStreaming = false;
                }
            } else {
                console.error("AI Stream error, falling back to /chatting_ai/ask:", error);
                // Fallback to non-streaming RPC if streaming endpoint fails before any output
                if (!assistantMsg || !assistantMsg.content) {
                    try {
                        const fallbackRes = await rpc("/chatting_ai/ask", {
                            message: text,
                            history: history,
                        });
                        const msg = ensureAssistantMsg();
                        if (fallbackRes.error) {
                            msg.content = `Error: ${fallbackRes.error}`;
                            msg.htmlContent = markup(formatMarkdown(msg.content));
                        } else if (fallbackRes.reply) {
                            msg.content = fallbackRes.reply;
                            msg.htmlContent = markup(formatMarkdown(fallbackRes.reply));
                            msg.action = fallbackRes.action || null;
                            if (msg.action) {
                                setTimeout(() => this.openAction(msg.action), 300);
                            }
                        }
                        msg.isStreaming = false;
                    } catch (_fallbackErr) {
                        const msg = ensureAssistantMsg();
                        msg.content = "An error occurred while connecting to the server.";
                        msg.htmlContent = markup(formatMarkdown(msg.content));
                        msg.isStreaming = false;
                    }
                } else {
                    assistantMsg.isStreaming = false;
                }
            }
        } finally {
            this.abortController = null;
            this.state.isLoading = false;
            setTimeout(() => this.scrollToBottom(), 50);
        }
    }
}

registry.category("main_components").add("chatting_ai.AiChatWidget", {
    Component: AiChatWidget,
});
