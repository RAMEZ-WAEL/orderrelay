/** Focus what `find` returns once the pending change is on screen. Owl renders in the next frame; a hidden element cannot be focused. */
export function focusSoon(find) {
    requestAnimationFrame(() => requestAnimationFrame(() => find()?.focus()));
}
