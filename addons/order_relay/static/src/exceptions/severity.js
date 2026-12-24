import { _t } from "@web/core/l10n/translation";

/** The server decides the severity of a problem. Shape and wording tell it as well as the colour does. */
export const SEVERITIES = {
    conflict: { icon: "fa-exclamation-triangle", label: _t("Both sides disagree") },
    error: { icon: "fa-times-circle", label: _t("Could not be processed") },
    blocked: { icon: "fa-pause-circle", label: _t("Import stopped") },
    ready: { icon: "fa-arrow-circle-right", label: _t("Ready to import") },
};
