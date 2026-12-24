import { deserializeDateTime, toLocaleDateTimeString } from "@web/core/l10n/dates";

export function relativeTime(value) {
    return value ? deserializeDateTime(value).toRelative() : "";
}

export function fullTime(value) {
    return value ? toLocaleDateTimeString(deserializeDateTime(value)) : "";
}

/** Milliseconds since a server time. */
export function ageOf(value) {
    return value ? -deserializeDateTime(value).diffNow().toMillis() : 0;
}
