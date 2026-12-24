import { Component, markup, onWillStart, onWillUnmount, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { KeepLast } from "@web/core/utils/concurrency";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { useSetupAction } from "@web/search/action_hook";
import { Layout } from "@web/search/layout";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";
import { ExceptionDetail } from "./exception_detail";
import { relativeTime, fullTime } from "./time";

const CHECK_POLL_MS = 1500;
const CHECK_POLL_LIMIT = 60;

/** Review queue for store orders that need a person. All rules live on the server. */
export class OrderExceptions extends Component {
    static template = "order_relay.OrderExceptions";
    static components = { Layout, ExceptionDetail };
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.detailRef = useRef("detail");
        this.lastQueue = new KeepLast();
        this.lastDetail = new KeepLast();
        this.relativeTime = relativeTime;
        this.fullTime = fullTime;
        const saved = this.props.state || {};
        this.state = useState({
            workspace: null,
            error: false,
            search: saved.search || "",
            issue: saved.issue || "",
            selectedId: saved.selectedId || false,
            detail: null,
            preview: null,
            notice: null,
            busy: false,
            checking: false,
        });
        useSetupAction({
            getLocalState: () => ({
                search: this.state.search,
                issue: this.state.issue,
                selectedId: this.state.selectedId,
            }),
        });
        this.onSearch = useDebounced(() => this.loadQueue(), 250);
        onWillStart(async () => {
            await this.loadQueue();
            if (this.state.selectedId) {
                await this.select(this.state.selectedId);
            }
        });
        onWillUnmount(() => (this.destroyed = true));
    }

    get display() {
        return { controlPanel: {} };
    }

    async loadQueue() {
        try {
            this.state.workspace = await this.lastQueue.add(
                this.orm.call("relay.order", "get_workspace", [], {
                    search: this.state.search,
                    issue: this.state.issue || null,
                })
            );
            this.state.error = false;
        } catch (error) {
            this.state.error = error.data?.message || _t("The queue could not be loaded.");
        }
    }

    async select(id) {
        Object.assign(this.state, { selectedId: id, preview: null, notice: null });
        if (this.state.detail?.id !== id) {
            this.state.detail = null;
        }
        try {
            this.state.detail = await this.lastDetail.add(this.orm.call("relay.order", "get_detail", [[id]]));
        } catch (error) {
            this.closeDetail();
            this.notification.add(error.data?.message || _t("This order could not be opened."), { type: "danger" });
            return;
        }
        // Move the reading position with the selection, for keyboard and screen reader users.
        requestAnimationFrame(() => this.detailRef.el?.focus());
    }

    closeDetail() {
        Object.assign(this.state, { selectedId: false, detail: null, preview: null, notice: null });
    }

    /** Run one decision. The server answers with the outcome and the refreshed order. */
    async run(method, args = []) {
        if (this.state.busy) {
            return;
        }
        this.state.busy = true;
        try {
            const result = await this.orm.call("relay.order", method, [[this.state.selectedId], ...args]);
            this.state.detail = result.detail;
            this.state.notice = { status: result.status, message: result.message };
            this.state.preview = result.preview_id ? { id: result.preview_id } : null;
            await this.loadQueue();
        } finally {
            this.state.busy = false;
        }
    }

    async refresh() {
        await this.loadQueue();
        if (this.state.selectedId) {
            await this.select(this.state.selectedId);
        }
    }

    async checkStore(store) {
        this.state.checking = store.id;
        try {
            const { scan_id: scanId } = await this.orm.call("relay.store", "action_check_now", [[store.id]]);
            for (let i = 0; i < CHECK_POLL_LIMIT && !this.destroyed; i++) {
                await new Promise((resolve) => setTimeout(resolve, CHECK_POLL_MS));
                await this.loadQueue();
                const scan = this.state.workspace.stores.find((s) => s.id === store.id)?.scan;
                if (scan && scan.id >= scanId && scan.state !== "pending") {
                    return;
                }
            }
        } finally {
            this.state.checking = false;
        }
    }

    checkSummary(store) {
        const { scan } = store;
        if (!scan) {
            return _t("Not checked yet");
        }
        if (scan.state === "pending") {
            return scan.error ? _t("Check is retrying: %s", scan.error) : _t("Checking the store…");
        }
        if (scan.state === "failed") {
            return _t("Last check failed: %s", scan.error);
        }
        return _t("Checked %(when)s: %(seen)s orders compared, %(flagged)s sent to review", {
            when: relativeTime(scan.finished_at),
            seen: scan.seen,
            flagged: scan.flagged,
        });
    }

    openList(name, domain) {
        return this.action.doAction({
            type: "ir.actions.act_window",
            name,
            res_model: "relay.order",
            domain,
            views: [[false, "list"], [false, "form"]],
            help: markup`<p class="o_view_nocontent_empty_folder">${_t("No orders here")}</p>`,
        });
    }

    openReviewList() {
        return this.openList(_t("Needs review"), [["issue_code", "!=", false]]);
    }

    clearFilters() {
        Object.assign(this.state, { search: "", issue: "" });
        return this.loadQueue();
    }
}

registry.category("actions").add("order_relay.exceptions", OrderExceptions);
