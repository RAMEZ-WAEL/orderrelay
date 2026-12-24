import { deserializeDateTime, formatDateTime } from "@web/core/l10n/dates";

export function relativeTime(value) {
    return value ? deserializeDateTime(value).toRelative() : "";
}

export function fullTime(value) {
    return value ? formatDateTime(deserializeDateTime(value)) : "";
}
