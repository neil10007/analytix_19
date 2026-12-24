/** @odoo-module **/

import { toRaw } from "@odoo/owl";
import { ACTION_TAGS } from "@mail/core/common/action";
import { registerMessageAction } from "@mail/core/common/message_actions";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";
import { Deferred } from "@web/core/utils/concurrency";

registerMessageAction("delete-log-permanently", {
    condition: ({ message, store, thread }) =>
        Boolean(
            store.isLogHistorySuperAdmin &&
                message.id > 0 &&
                !message.isTransient &&
                thread?.model &&
                thread.model !== "discuss.channel" &&
                thread.id
        ),
    icon: "fa fa-trash-o",
    name: _t("Delete Log Permanently"),
    onSelected: async ({ message: msg, owner, store }) => {
        const message = toRaw(msg);
        const def = new Deferred();
        store.env.services.dialog.add(
            ConfirmationDialog,
            {
                title: _t("Delete Log Entry Permanently"),
                body: _t(
                    "Are you sure you want to permanently delete this log history entry? This action cannot be undone."
                ),
                confirmLabel: _t("Delete Permanently"),
                confirmClass: "btn-danger",
                cancelLabel: _t("Cancel"),
                confirm: async () => {
                    try {
                        const result = await store.env.services.orm.call(
                            "mail.message",
                            "action_super_admin_delete_messages",
                            [[message.id]]
                        );
                        if (result?.deleted_count) {
                            message.delete();
                            store.env.services.notification.add(
                                _t("Log entry permanently deleted."),
                                { type: "success" }
                            );
                        }
                        def.resolve(true);
                    } catch (error) {
                        def.resolve(false);
                        throw error;
                    }
                },
                cancel: () => def.resolve(false),
            },
            { context: owner, onClose: () => def.resolve(false) }
        );
        return def;
    },
    sequence: 125,
    tags: ACTION_TAGS.DANGER,
});
