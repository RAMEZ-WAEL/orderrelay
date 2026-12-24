import { Component, useState } from "@odoo/owl";
import { RecordSelector } from "@web/core/record_selectors/record_selector";
import { useService } from "@web/core/utils/hooks";
import { formatFloat, formatMonetary } from "@web/views/fields/formatters";
import { relativeTime, fullTime } from "./time";

/** One store order: what is wrong, what both systems say, and what the user may do about it. */
export class ExceptionDetail extends Component {
    static template = "order_relay.ExceptionDetail";
    static components = { RecordSelector };
    static props = {
        order: Object,
        preview: { type: [Object, { value: null }], optional: true },
        notice: { type: [Object, { value: null }], optional: true },
        busy: Boolean,
        run: Function,
        close: Function,
    };

    setup() {
        this.action = useService("action");
        this.state = useState({ showNotifications: false, mapping: {}, partnerId: false, form: null, text: "" });
        this.relativeTime = relativeTime;
        this.fullTime = fullTime;
    }

    get order() {
        return this.props.order;
    }

    get total() {
        return `${formatMonetary(this.order.total, { digits: [16, 2] })} ${this.order.currency}`;
    }

    /** While a mapping is missing, that is the step to offer first. */
    get needsMapping() {
        return ["product_unmapped", "customer_unmapped"].includes(this.order.issue);
    }

    get timeline() {
        const entries = this.order.timeline;
        return this.state.showNotifications ? entries : entries.filter((e) => e.kind !== "notification");
    }

    get notificationCount() {
        return this.order.timeline.filter((e) => e.kind === "notification").length;
    }

    /** Free quantity after the previewed import, summed over lines that share a product. */
    freeAfter(line) {
        const sameProduct = this.order.lines.filter((l) => l.product === line.product);
        return line.free - sameProduct.reduce((sum, l) => sum + l.quantity, 0);
    }

    quantity(value) {
        return formatFloat(value, { digits: [16, 2], trailingZeros: false });
    }

    noticeClass(status) {
        const good = ["ready", "imported", "mapped", "linked", "queued", "requested", "closed", "completed"];
        return good.includes(status) ? "alert-success" : status === "no_change" ? "alert-info" : "alert-warning";
    }

    open(model, id) {
        return this.action.doAction({ type: "ir.actions.act_window", res_model: model, res_id: id, views: [[false, "form"]] });
    }

    openForm(name) {
        Object.assign(this.state, { form: name, text: "" });
    }

    async submitForm(ev) {
        ev.preventDefault();
        const { form, text } = this.state;
        const method = { close: "action_close", request: "action_request_fix" }[form];
        this.state.form = null;
        await this.props.run(method, [text]);
    }

    approve() {
        return this.props.run("action_approve", [this.props.preview.id, this.state.text]);
    }

    mapProduct(line) {
        return this.props.run("action_map_product", [line.id, this.state.mapping[line.id]]);
    }
}
