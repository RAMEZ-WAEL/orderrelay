import { Component } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { ageOf, fullTime, relativeTime } from "./time";

const SLOW_CHECK_MS = 90 * 1000;

export function isChecking(store) {
    return store.scan?.state === "pending";
}

export function isSlow(store) {
    return isChecking(store) && ageOf(store.scan.started_at) > SLOW_CHECK_MS;
}

/** Error texts come with and without a full stop. */
function sentence(text) {
    return text.replace(/\.?$/, ".");
}

/** Connection and last check of one store, in words. */
export class StoreHealth extends Component {
    static template = "order_relay.StoreHealth";
    static props = { store: Object, canOperate: Boolean, starting: Boolean, check: Function, openOrders: Function, openForm: Function, openChecks: Function };

    setup() {
        this.fullTime = fullTime;
    }

    get checking() {
        return this.props.starting || isChecking(this.props.store);
    }

    get status() {
        const { scan, has_credentials: connected, last_done_at: lastDone } = this.props.store;
        const lastGood = lastDone
            ? _t("Last complete check %s.", relativeTime(lastDone))
            : _t("No check has completed yet.");
        if (!connected) {
            return {
                tone: "danger",
                icon: "fa-chain-broken",
                title: _t("Credentials missing"),
                text: _t("Orders cannot be read or updated until an administrator adds them."),
            };
        }
        if (this.checking) {
            if (scan?.state === "pending" && scan.error) {
                return { tone: "warning", icon: "fa-refresh", title: _t("Check is being retried"), text: `${sentence(scan.error)} ${lastGood}` };
            }
            if (isSlow(this.props.store)) {
                return {
                    tone: "info",
                    icon: "fa-refresh",
                    title: _t("Still checking"),
                    text: _t("Started %s. It continues in the background, also if you leave this screen.", relativeTime(scan.started_at)),
                };
            }
            return { tone: "info", icon: "fa-refresh", title: _t("Checking the store…"), text: lastGood };
        }
        if (!scan) {
            return { tone: "warning", icon: "fa-question-circle", title: _t("Not checked yet"), text: _t("The first check compares recent store orders with Odoo.") };
        }
        if (scan.state === "failed") {
            return { tone: "danger", icon: "fa-times-circle", title: _t("Last check failed"), text: `${sentence(scan.error)} ${lastGood}` };
        }
        return {
            tone: "success",
            icon: "fa-check-circle",
            title: _t("Checked %s", relativeTime(scan.finished_at)),
            text: scan.seen === 1 ? _t("1 order compared") : _t("%s orders compared", scan.seen),
        };
    }

    /** Orders the last finished check sent to review. */
    get flagged() {
        const { scan } = this.props.store;
        return scan?.state === "done" && !this.checking ? scan.flagged : [];
    }

    openFlagged() {
        return this.props.openOrders(_t("Sent to review by the last check"), [["id", "in", this.flagged]]);
    }
}
