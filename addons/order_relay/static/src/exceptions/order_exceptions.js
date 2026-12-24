import { Component, onMounted, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { toLocaleDateTimeString } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { ConnectionLostError } from "@web/core/network/rpc";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useDebounced } from "@web/core/utils/timing";
import { formatMonetary } from "@web/views/fields/formatters";
import { useSetupAction } from "@web/search/action_hook";
import { Layout } from "@web/search/layout";
import { standardActionServiceProps } from "@web/webclient/actions/action_service";
import { ExceptionDetail } from "./exception_detail";
import { focusSoon } from "./focus";
import { SEVERITIES } from "./severity";
import { StoreHealth, isChecking, isSlow } from "./store_health";
import { fullTime, relativeTime } from "./time";

const { DateTime } = luxon;
const POLL_MS = 1500;
const SLOW_POLL_MS = 10 * 1000;
const PAGE = 40;
const MAX_ROWS = 200; // the server returns no more in one answer

/** Review queue for store orders that need a person. All rules live on the server. */
export class OrderExceptions extends Component {
    static template = "order_relay.OrderExceptions";
    static components = { Layout, ExceptionDetail, StoreHealth };
    static props = { ...standardActionServiceProps };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.ui = useService("ui");
        this.detailRef = useRef("detail");
        this.listRef = useRef("list");
        this.severities = SEVERITIES;
        this.maxRows = MAX_ROWS;
        this.relativeTime = relativeTime;
        this.fullTime = fullTime;
        this.lastRequest = { queue: 0, detail: 0 };
        const saved = this.props.state || {};
        const { active_model: model, active_id: activeId } = this.props.action.context || {};
        this.state = useState({
            workspace: null,
            loading: false,
            error: false,
            loadedAt: false,
            search: saved.search || "",
            issue: saved.issue || "",
            limit: saved.limit || PAGE,
            selectedId: saved.selectedId || (model === "relay.order" && activeId) || false,
            detail: null,
            preview: null,
            notice: null,
            busy: false,
            starting: false,
        });
        useSetupAction({
            getLocalState: () => ({
                search: this.state.search,
                issue: this.state.issue,
                limit: this.state.limit,
                selectedId: this.state.selectedId,
            }),
        });
        this.onSearch = useDebounced(() => this.loadQueue(), 250);
        onMounted(() => {
            this.loadQueue();
            if (this.state.selectedId) {
                this.select(this.state.selectedId);
            }
        });
        onWillUnmount(() => {
            this.destroyed = true;
            browser.clearTimeout(this.pollTimer);
        });
        // Bring the selected card into view when the queue is long, e.g. after coming back to this screen.
        useEffect(
            () => {
                // No implicit return: newer browsers answer with a promise, which Owl would take for a cleanup.
                this.listRef.el?.querySelector("[aria-current]")?.scrollIntoView({ block: "nearest" });
            },
            () => [this.state.selectedId, Boolean(this.state.workspace)]
        );
    }

    get display() {
        return { controlPanel: {} };
    }

    // -- Loading -------------------------------------------------------------------------------
    /** Load the queue; an answer that was overtaken by a newer request is dropped. */
    async loadQueue({ silent = false } = {}) {
        const request = ++this.lastRequest.queue;
        const wasChecking = this.state.workspace?.stores.some(isChecking);
        this.state.loading = !silent;
        try {
            const workspace = await (silent ? this.orm.silent : this.orm).call("relay.order", "get_workspace", [], {
                search: this.state.search,
                issue: this.state.issue || null,
                limit: this.state.limit,
            });
            if (request !== this.lastRequest.queue) {
                return;
            }
            Object.assign(this.state, { workspace, error: false, loadedAt: toLocaleDateTimeString(DateTime.now(), { showDate: false, showTime: true }) });
        } catch (error) {
            if (request !== this.lastRequest.queue) {
                return;
            }
            this.state.error = this.explain(error);
        }
        this.state.loading = false;
        this.schedulePoll();
        if (wasChecking && !this.state.error && !this.state.workspace.stores.some(isChecking)) {
            this.reloadDetail(); // the check may have changed the open order as well
        }
    }

    /** Follow a running check until it ends, however long that takes. Slow checks are asked about less often. */
    schedulePoll() {
        browser.clearTimeout(this.pollTimer);
        const running = this.state.workspace?.stores.filter(isChecking) || [];
        if (running.length && !this.destroyed) {
            const delay = this.state.error || running.every(isSlow) ? SLOW_POLL_MS : POLL_MS;
            this.pollTimer = browser.setTimeout(() => this.loadQueue({ silent: true }), delay);
        }
    }

    async loadDetail(id) {
        const request = ++this.lastRequest.detail;
        const detail = await this.orm.call("relay.order", "get_detail", [[id]]);
        return request === this.lastRequest.detail && id === this.state.selectedId ? detail : null;
    }

    async select(id) {
        Object.assign(this.state, { selectedId: id, preview: null, notice: null });
        if (this.state.detail?.id !== id) {
            this.state.detail = null;
        }
        try {
            const detail = await this.loadDetail(id);
            if (!detail) {
                return;
            }
            this.state.detail = detail;
        } catch (error) {
            if (id === this.state.selectedId) {
                this.closeDetail();
                this.notification.add(this.explain(error), { type: "danger", title: _t("This order could not be opened") });
            }
            return;
        }
        // Move the reading position with the selection, for keyboard and screen reader users.
        focusSoon(() => {
            const section = this.detailRef.el;
            section?.scrollTo(0, 0); // wide screens keep the position of the order before
            return section;
        });
    }

    /** Read the open order again. Someone else, or a check, may have solved it in the meantime. */
    async reloadDetail() {
        const { selectedId: id, detail: before, preview, busy } = this.state;
        if (!id || !before || preview || busy) {
            return;
        }
        try {
            const detail = await this.loadDetail(id);
            if (!detail || this.state.busy) {
                return;
            }
            this.state.detail = detail;
            if (before.issue && !detail.issue) {
                this.state.notice = { status: "no_change", message: _t("Solved in the meantime. This order no longer needs review.") };
            }
        } catch (error) {
            this.state.notice = { status: "unread", message: _t("This order could not be refreshed. %s", this.explain(error)) };
        }
    }

    refresh() {
        this.state.preview = null;
        this.loadQueue();
        this.reloadDetail();
    }

    explain(error) {
        if (error instanceof ConnectionLostError) {
            return _t("Odoo does not answer. Check your connection.");
        }
        return error.data?.message || _t("Something went wrong on the server.");
    }

    // -- Moving around -------------------------------------------------------------------------
    closeDetail() {
        const id = this.state.selectedId;
        Object.assign(this.state, { selectedId: false, detail: null, preview: null, notice: null });
        focusSoon(() => this.listRef.el?.querySelector(`[data-id="${id}"]`) || this.listRef.el?.querySelector("button"));
    }

    /** Only one card is a tab stop; the arrow keys reach the others. */
    isTabStop(order) {
        const { orders } = this.state.workspace;
        return order.id === (orders.find((o) => o.id === this.state.selectedId) || orders[0]).id;
    }

    onQueueKeydown(ev) {
        const cards = [...(this.listRef.el?.querySelectorAll(".o_relay_card") || [])];
        const at = cards.indexOf(ev.target);
        const target = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: cards.length - 1 }[ev.key];
        if (at === -1 || target === undefined) {
            return;
        }
        ev.preventDefault();
        cards[Math.max(0, Math.min(target, cards.length - 1))].focus();
    }

    onSearchKeydown(ev) {
        if (ev.key === "ArrowDown") {
            ev.preventDefault();
            this.listRef.el?.querySelector(".o_relay_card")?.focus();
        }
    }

    onDetailKeydown(ev) {
        if (ev.key === "Escape" && !ev.defaultPrevented && this.ui.isSmall && !this.state.busy) {
            ev.preventDefault();
            this.closeDetail();
        }
    }

    // -- Acting --------------------------------------------------------------------------------
    /** Run one decision and tell whether the server carried it out. It answers with the refreshed order. */
    async run(method, args = []) {
        const { selectedId: id, detail } = this.state;
        if (this.state.busy) {
            return false;
        }
        this.state.busy = method;
        try {
            const result = await this.orm.call("relay.order", method, [[id], ...args]);
            if (id === this.state.selectedId) {
                this.lastRequest.detail++; // an older read must not replace this one
                Object.assign(this.state, {
                    detail: result.detail,
                    notice: { status: result.status, message: result.message },
                    preview: result.preview_id ? { id: result.preview_id } : null,
                });
            } else {
                this.notification.add(result.message, { title: _t("Store order %s", detail.title) });
            }
            this.loadQueue({ silent: true });
            return true;
        } catch (error) {
            const refused = error.exceptionName?.startsWith("odoo.exceptions.");
            const message = refused
                ? this.explain(error)
                : _t("It is not known whether this was carried out. Refresh before you try again.");
            if (id === this.state.selectedId) {
                this.state.notice = { status: "error", message };
            } else {
                this.notification.add(message, { type: "danger", title: _t("Store order %s", detail.title) });
            }
            if (!refused) {
                throw error; // Odoo's own handling of lost connections and server errors applies
            }
            return false;
        } finally {
            this.state.busy = false;
        }
    }

    async checkStore(store) {
        this.state.starting = store.id;
        try {
            await this.orm.call("relay.store", "action_check_now", [[store.id]]);
            await this.loadQueue({ silent: true });
            if (!this.state.workspace.stores.some(isChecking)) {
                this.reloadDetail(); // it already ended
            }
        } catch (error) {
            this.notification.add(this.explain(error), { type: "danger", title: _t("The check could not be started") });
        } finally {
            this.state.starting = false;
        }
    }

    // -- Queue ---------------------------------------------------------------------------------
    amount(order) {
        return `${formatMonetary(order.total, { digits: [16, 2] })} ${order.currency}`;
    }

    showMore() {
        this.state.limit = Math.min(this.state.limit + PAGE, MAX_ROWS);
        return this.loadQueue();
    }

    clearFilters() {
        Object.assign(this.state, { search: "", issue: "" });
        return this.loadQueue();
    }

    // -- Native records ------------------------------------------------------------------------
    openList(name, domain) {
        return this.action.doAction({
            type: "ir.actions.act_window",
            name,
            res_model: "relay.order",
            domain,
            views: [[false, "list"], [false, "form"]],
        });
    }

    openReviewList() {
        return this.openList(_t("Needs review"), [["issue_code", "!=", false]]);
    }

    openStore(store) {
        return this.action.doAction({ type: "ir.actions.act_window", res_model: "relay.store", res_id: store.id, views: [[false, "form"]] });
    }

    openChecks(store) {
        return this.action.doAction("order_relay.relay_scan_action", { additionalContext: { search_default_store_id: store.id } });
    }

    openStores() {
        return this.action.doAction("order_relay.relay_store_action");
    }
}

registry.category("actions").add("order_relay.exceptions", OrderExceptions);
