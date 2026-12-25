import { Component, useEffect, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { RecordSelector } from "@web/core/record_selectors/record_selector";
import { useService } from "@web/core/utils/hooks";
import { formatFloat, formatMonetary } from "@web/views/fields/formatters";
import { focusSoon } from "./focus";
import { SEVERITIES } from "./severity";
import { fullTime, relativeTime } from "./time";

const GOOD = ["ready", "imported", "mapped", "linked", "queued", "requested", "closed", "completed"];
const HANDLED_BY_HAND = ["amounts_unsupported", "currency_unsupported"]; // no preview will ever succeed

/** Kinds of history entries, recognizable without colour. */
const KINDS = {
    info: { icon: "fa-info", label: _t("Information") },
    success: { icon: "fa-check", label: _t("Done") },
    warning: { icon: "fa-exclamation", label: _t("Problem") },
    person: { icon: "fa-user", label: _t("Decision") },
    notification: { icon: "fa-bell-o", label: _t("Notification") },
};

/** One store order: what is wrong, what both systems say, and what the user may do about it. */
export class ExceptionDetail extends Component {
    static template = "order_relay.ExceptionDetail";
    static components = { RecordSelector };
    static props = {
        order: Object,
        preview: { type: [Object, { value: null }], optional: true },
        notice: { type: [Object, { value: null }], optional: true },
        busy: [String, Boolean],
        run: Function,
        cancelPreview: Function,
        close: Function,
    };

    setup() {
        this.action = useService("action");
        this.titleRef = useRef("title");
        this.barRef = useRef("bar");
        this.state = useState({ showNotifications: false, mapping: {}, partnerId: false, form: false, text: "" });
        this.severities = SEVERITIES;
        this.kinds = KINDS;
        this.relativeTime = relativeTime;
        this.fullTime = fullTime;
        this.productPlaceholder = _t("Choose the Odoo product");
        this.contactPlaceholder = _t("Choose the Odoo contact");
        // A form that opens takes the focus; closing it gives the focus back to the button that opened it.
        useEffect(
            (form) => {
                if (form) {
                    this.barRef.el?.querySelector("input")?.focus();
                    return () => this.barRef.el?.querySelector(`[data-action="${form}"]`)?.focus();
                }
            },
            () => [this.state.form]
        );
    }

    get order() {
        return this.props.order;
    }

    get total() {
        return `${formatMonetary(this.order.total, { digits: [16, 2] })} ${this.order.currency}`;
    }

    // -- What is wrong -------------------------------------------------------------------------
    get current() {
        return this.order.issues[0];
    }

    get later() {
        return this.order.issues.slice(1);
    }

    get unmappedLines() {
        return this.current?.code === "product_unmapped" ? this.order.lines.filter((line) => !line.product) : [];
    }

    /** While a mapping is missing, that is the step to offer first. */
    get needsMapping() {
        return this.unmappedLines.length > 0 || this.current?.code === "customer_unmapped";
    }

    /** Who has to act, when it is not the person looking at the screen. */
    get waitingFor() {
        const { actions } = this.order;
        if (!Object.values(actions).some(Boolean)) {
            return _t("You can view orders but not change them. Ask an operator or a supervisor.");
        }
        if (actions.map || actions.link_sale || actions.close) {
            return "";
        }
        if (this.order.fix_requested_by && this.needsMapping) {
            return _t("Waiting for a supervisor to add the mapping.");
        }
        return {
            existing_sale: _t("Only a supervisor can link a sale."),
            amounts_unsupported: _t("Only a supervisor can close an order."),
            currency_unsupported: _t("Only a supervisor can close an order."),
        }[this.current?.code] || "";
    }

    // -- What to do ----------------------------------------------------------------------------
    /** Buttons this user may press, with the one that solves the current problem first. */
    get buttons() {
        const { actions } = this.order;
        const all = {
            link_sale: { label: _t("Link existing sale"), method: "action_link_sale" },
            retry_store_update: { label: _t("Retry store update"), method: "action_retry_store_update" },
            request_fix: { label: _t("Request mapping"), onClick: () => this.openForm("request_fix") },
            preview: { label: _t("Preview import"), method: "action_preview" },
            check: { label: _t("Check again"), method: "action_check" },
            close: { label: _t("Close order"), onClick: () => this.openForm("close") },
        };
        const allowed = Object.keys(all).filter((name) => actions[name]);
        let primary = allowed.find((name) => name !== "close");
        if (HANDLED_BY_HAND.includes(this.current?.code)) {
            primary = actions.close && "close";
        } else if (this.needsMapping) {
            primary = actions.request_fix && "request_fix"; // a supervisor maps in the panel below instead
        }
        return allowed
            .sort((a, b) => (b === primary) - (a === primary))
            .map((name) => ({ name, onClick: () => this.run(all[name].method), ...all[name], primary: name === primary }));
    }

    openForm(name) {
        Object.assign(this.state, { form: name, text: "" });
    }

    onFormKeydown(ev) {
        if (ev.key === "Escape") {
            ev.preventDefault();
            this.cancelForm();
        }
    }

    cancelForm() {
        if (this.props.preview) {
            this.state.text = "";
            this.props.cancelPreview();
            this.focusTitle();
        } else {
            this.openForm(false);
        }
    }

    async submitForm() {
        const method = this.state.form === "close" ? "action_close" : "action_request_fix";
        // What was typed stays when the server refuses.
        if (await this.run(method, [this.state.text])) {
            this.openForm(false);
        }
    }

    async approve() {
        if (await this.run("action_approve", [this.props.preview.id, this.state.text])) {
            this.state.text = "";
        }
    }

    /** Run an action, then continue at the top, where the result is shown, or in the form that was refused. */
    async run(method, args) {
        const done = await this.props.run(method, args);
        focusSoon(() => (!done && this.barRef.el?.querySelector("input")) || this.titleRef.el);
        return done;
    }

    focusTitle() {
        focusSoon(() => this.titleRef.el);
    }

    // -- What both sides hold ------------------------------------------------------------------
    quantity(value) {
        return formatFloat(value, { digits: [16, 2], trailingZeros: false });
    }

    /** Units the store asks for, summed over lines that share a product. */
    wanted(line) {
        return this.order.lines.filter((l) => l.product_id === line.product_id).reduce((sum, l) => sum + l.quantity, 0);
    }

    /** What is wrong with a number, in words; empty when it is fine. */
    remark(line, column) {
        if (!line.product_id) {
            return "";
        }
        const wanted = this.wanted(line);
        if (column === "free" && !this.order.sale && line.free < wanted) {
            return _t("%s short", this.quantity(wanted - line.free));
        }
        if (column === "ordered" && line.ordered !== wanted) {
            return _t("store: %s", this.quantity(wanted));
        }
        if (column === "delivered" && line.delivered !== wanted && this.order.issues.some((i) => i.code === "delivery_mismatch")) {
            return line.delivered < wanted
                ? _t("%s missing", this.quantity(wanted - line.delivered))
                : _t("%s too many", this.quantity(line.delivered - wanted));
        }
        return "";
    }

    /** One row per product: what is free now and what the import would leave. */
    get stockChanges() {
        const products = new Map(this.order.lines.map((line) => [line.product_id, line]));
        return [...products.values()].map((line) => {
            const wanted = this.wanted(line);
            const reserved = Math.max(0, Math.min(line.free, wanted));
            return { ...line, wanted, waiting: wanted - reserved, after: line.free - reserved };
        });
    }

    // -- History and records -------------------------------------------------------------------
    get timeline() {
        const entries = this.order.timeline;
        return this.state.showNotifications ? entries : entries.filter((e) => e.kind !== "notification");
    }

    get notificationCount() {
        return this.order.timeline.filter((e) => e.kind === "notification").length;
    }

    noticeClass(status) {
        return GOOD.includes(status) ? "alert-success" : status === "no_change" ? "alert-info" : "alert-warning";
    }

    open(model, id) {
        return this.action.doAction({ type: "ir.actions.act_window", res_model: model, res_id: id, views: [[false, "form"]] });
    }
}
