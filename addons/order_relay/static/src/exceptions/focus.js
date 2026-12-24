/**
 * Focus what `find` returns once the pending change is on screen. Owl renders in the next frame; a hidden element
 * cannot be focused. An element that is taller than the screen is shown from its top; focus alone would centre it.
 */
export function focusSoon(find) {
    requestAnimationFrame(() => requestAnimationFrame(() => {
        const element = find();
        element?.focus({ preventScroll: true });
        element?.scrollIntoView({ block: element.offsetHeight > window.innerHeight / 2 ? "start" : "nearest" });
    }));
}
