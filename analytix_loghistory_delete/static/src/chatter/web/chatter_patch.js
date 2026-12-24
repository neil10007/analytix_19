/** @odoo-module **/

import { Chatter } from "@mail/chatter/web_portal/chatter";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";

patch(Chatter.prototype, {
    setup() {
        super.setup(...arguments);
        this.dialogService = useService("dialog");
        this.notificationService = useService("notification");
    },

    get canClearRecordLogHistory() {
        return Boolean(
            this.store.isLogHistorySuperAdmin &&
                this.props.threadId &&
                this.state.thread?.model &&
                this.state.thread.model !== "discuss.channel"
        );
    },

    onClickClearLogHistory() {
        if (!this.canClearRecordLogHistory) {
            return;
        }
        const thread = this.state.thread;
        const resModel = thread.model;
        const resId = thread.id;

        this.dialogService.add(ConfirmationDialog, {
            title: _t("Clear All Log History"),
            body: _t(
                "Are you sure you want to permanently delete ALL chatter log history for this record? This action cannot be undone."
            ),
            confirmLabel: _t("Delete All Logs"),
            confirmClass: "btn-danger",
            cancelLabel: _t("Cancel"),
            confirm: async () => {
                const result = await this.orm.call(
                    "mail.message",
                    "action_super_admin_clear_record_logs",
                    [resModel, resId]
                );
                const deletedCount = result?.deleted_count || 0;
                for (const msg of [...thread.messages]) {
                    msg.delete();
                }
                await this.load(thread, ["messages"]);
                this.notificationService.add(
                    deletedCount
                        ? _t("%s log history entry/entries permanently deleted.", deletedCount)
                        : _t("No log history entries found for this record."),
                    { type: deletedCount ? "success" : "info" }
                );
            },
        });
    },
});
