// Which alerts are emailed: one switch (`notify_email`) and a box per kind under it, kept in
// `prefs.email`. A box never touched counts as ticked (engine: app/alert_mail.py).
import type { SimmerSettings } from './types';

export type EmailKind = 'watchlist' | 'overnight' | 'crypto';
export const EMAIL_KINDS: { key: EmailKind; label: string; help: string }[] = [
	{ key: 'watchlist', label: 'Watch-list tickers', help: 'a ticker on your watch list is ready, or is no longer; for an admin also the test trades' },
	{ key: 'overnight', label: 'Overnight RQ movers', help: 'the overnight call on a mover appears, changes or is off. Needs the overnight play alerts below' },
	{ key: 'crypto', label: 'Bitcoin / crypto', help: 'a BUY or SELL signal on Bitcoin, or a warning that its price moves sharply' }
];

export const emailBox = (s: SimmerSettings, k: EmailKind): boolean => s.prefs?.email?.[k] !== false;

/** What to save when one box is clicked: always all three, the column is saved whole. */
export const emailPatch = (s: SimmerSettings, k: EmailKind, on: boolean): SimmerSettings => ({
	prefs: { email: Object.fromEntries(EMAIL_KINDS.map((x) => [x.key, x.key === k ? on : emailBox(s, x.key)])) }
});
