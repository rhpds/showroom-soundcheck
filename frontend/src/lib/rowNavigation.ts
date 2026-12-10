import { goto } from '$app/navigation';

/**
 * Row-level click handler for list tables whose rows are clickable but which
 * also contain real links and buttons.
 *
 * A bare `goto()` in the row's onclick double-fires on Ctrl/Cmd-click and
 * shift-click: the anchor's default action opens a new tab/window *and* the
 * bubbled click navigates the current tab, so the list page is lost as well.
 *
 * Skip the row navigation when the click should be left entirely to the
 * browser or to a more specific element:
 *  - not a plain left click, or a modifier key is held (open in new tab,
 *    new window, download, etc.). Middle-clicks land on `auxclick` rather
 *    than `click`, so this is belt-and-braces for synthetic events;
 *  - the click landed on a nested interactive element (`a`, `button`), which
 *    already handles itself;
 *  - another handler already claimed the event.
 *
 * Clicks on inert parts of the row still navigate normally.
 */
export function rowNavigate(e: MouseEvent, href: string): void {
	if (e.defaultPrevented || e.button !== 0) return;
	if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
	if (e.target instanceof Element && e.target.closest('a, button')) return;
	void goto(href);
}
