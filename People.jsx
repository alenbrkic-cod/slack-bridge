import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Check, MinusCircle, UserLock, Users } from '@openai/apps-sdk-ui/components/Icon'

// Access is decided per person. The bridge job writes requests.json (people
// who tried the bot); this window writes only access.json (the owner's
// decisions), so the two never overwrite each other. The job reads
// access.json for every message, so a decision applies to the very next one.
// Each allowed person has a level: "limited" (Möbius confines their chats to
// web and Review Bot), "ask" (confined the same way, but may ask the owner to
// approve one task at a time with full access) or "full" (runs as the owner). New people start
// Limited; people allowed before levels existed have no level and keep Full.
// With workspace access on ("workspace": "limited"), every member of the bot's
// own workspace may use it at Limited without asking; the job lists who did
// under "members" so the owner can raise them to Full or block them.
const ACCESS = 'access.json'
const REQUESTS = 'requests.json'

export const PEOPLE_CSS = `
  .sbp-group + .sbp-group { margin-top: 18px; }
  .sbp-label { font-size: 12.5px; font-weight: 650; color: var(--muted); text-transform: uppercase;
    letter-spacing: .04em; margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
  .sbp-count { min-width: 20px; height: 20px; padding: 0 6px; border-radius: 10px; font-size: 12px;
    display: inline-grid; place-items: center; background: var(--accent-fill); color: var(--accent-fg);
    letter-spacing: 0; }
  .sbp-person { display: flex; align-items: center; gap: 12px; padding: 8px 0; border-top: 1px solid var(--border); }
  .sbp-person:first-of-type { border-top: 0; }
  .sbp-avatar { width: 32px; height: 32px; border-radius: 50%; flex: none; display: grid; place-items: center;
    background: color-mix(in srgb, var(--accent) 16%, transparent); color: var(--accent-text);
    font-size: 13px; font-weight: 650; }
  .sbp-request .sbp-avatar { background: color-mix(in srgb, var(--warning) 18%, transparent); color: var(--warning-text); }
  .sbp-blocked .sbp-avatar { background: var(--surface-2); color: var(--muted); }
  .sbp-main { flex: 1; min-width: 0; }
  .sbp-name { font-size: 14px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sbp-meta { font-size: 12.5px; color: var(--muted); }
  .sbp-actions { display: flex; gap: 6px; flex: none; }
  .sbp-btn { min-height: 44px; padding: 0 12px; border-radius: 10px; border: 1px solid var(--border);
    background: transparent; color: var(--text); font: inherit; font-size: 13.5px; font-weight: 600;
    cursor: pointer; display: inline-flex; align-items: center; gap: 6px; }
  .sbp-btn.allow { background: var(--accent-fill); border-color: transparent; color: var(--accent-fg); }
  .sbp-btn.allow:hover { background: var(--accent-fill-hover); }
  .sbp-btn.block:hover { color: var(--danger-text); border-color: color-mix(in srgb, var(--danger) 40%, var(--border)); }
  .sbp-btn:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .sbp-btn:disabled { opacity: .5; cursor: default; }
  .sbp-seg { display: inline-flex; border: 1px solid var(--border); border-radius: 10px; padding: 2px; gap: 2px; }
  .sbp-seg button { min-height: 40px; padding: 0 12px; border: 0; border-radius: 8px; background: transparent;
    color: var(--muted); font: inherit; font-size: 13.5px; font-weight: 600; cursor: pointer; }
  .sbp-seg button[aria-pressed="true"] { background: var(--surface-2); color: var(--text); }
  .sbp-seg button.ask[aria-pressed="true"] { background: color-mix(in srgb, var(--accent) 16%, transparent);
    color: var(--accent-text); }
  .sbp-seg button.full[aria-pressed="true"] { background: color-mix(in srgb, var(--warning) 18%, transparent);
    color: var(--warning-text); }
  .sbp-seg button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .sbp-seg button:disabled { cursor: default; }
  .sbp-empty { display: flex; gap: 10px; align-items: flex-start; padding: 12px; border-radius: 12px;
    background: color-mix(in srgb, var(--warning) 10%, transparent); font-size: 14px; line-height: 1.45; }
  .sbp-switch { display: flex; align-items: center; gap: 12px; padding: 12px; margin-bottom: 16px;
    border: 1px solid var(--border); border-radius: 12px; }
  .sbp-switch-icon { flex: none; color: var(--accent-text); }
  .sbp-switch-text { flex: 1; min-width: 0; font-size: 13.5px; line-height: 1.4; color: var(--muted); }
  .sbp-switch-text b { display: block; font-size: 14px; color: var(--text); font-weight: 600; }
  .sbp-toggle { flex: none; width: 52px; height: 44px; border: 0; padding: 0; background: transparent;
    cursor: pointer; display: grid; place-items: center; }
  .sbp-toggle .track { width: 44px; height: 26px; border-radius: 13px; background: var(--surface-2);
    border: 1px solid var(--border); position: relative; transition: background .15s; }
  .sbp-toggle .knob { position: absolute; top: 2px; left: 2px; width: 20px; height: 20px; border-radius: 50%;
    background: var(--text); opacity: .55; transition: transform .15s, opacity .15s; }
  .sbp-toggle[aria-checked="true"] .track { background: var(--accent-fill); border-color: transparent; }
  .sbp-toggle[aria-checked="true"] .knob { transform: translateX(18px); background: var(--accent-fg); opacity: 1; }
  .sbp-toggle:focus-visible .track { outline: 2px solid var(--accent); outline-offset: 2px; }
  .sbp-toggle:disabled { cursor: default; opacity: .6; }
  .sbp-member .sbp-avatar { background: var(--surface-2); color: var(--text); }
  @media (prefers-reduced-motion: reduce) { .sbp-toggle .track, .sbp-toggle .knob { transition: none; } }
  .sbp-quiet { font-size: 13.5px; color: var(--muted); margin: 4px 0 0; }
  .sbp-error { color: var(--danger-text); font-size: 13px; margin-top: 8px; }
  @media (max-width: 520px) { .sbp-person { flex-wrap: wrap; }
    .sbp-actions { width: 100%; justify-content: flex-end; flex-wrap: wrap; } }
  @media (max-width: 420px) { .sbp-btn span { display: none; } .sbp-btn { padding: 0 12px; }
    .sbp-seg button { padding: 0 9px; } .sbp-btn.text span { display: inline; } }
`

function initials(name) {
  return (name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join('').toUpperCase()
}

function ago(seconds) {
  if (!seconds) return ''
  const diff = Math.max(0, Date.now() / 1000 - seconds)
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
  if (diff < 3600) return rtf.format(-Math.max(1, Math.round(diff / 60)), 'minute')
  if (diff < 86400) return rtf.format(-Math.round(diff / 3600), 'hour')
  return rtf.format(-Math.round(diff / 86400), 'day')
}

function normalize(saved) {
  // Version 0.2.0 kept the allowed people under "people".
  const allowed = saved?.allowed || saved?.people || []
  return {
    allowed: Array.isArray(allowed) ? allowed : [],
    blocked: Array.isArray(saved?.blocked) ? saved.blocked : [],
    workspace: saved?.workspace === 'limited' ? 'limited' : 'off',
  }
}

export const LEVEL_TEXT = {
  limited: 'Default · web and PR reviews',
  ask: 'Ask first · more only with your OK',
  full: 'Full access · runs as you',
}
// The default (web and PR reviews) isn't a choice here: tapping the raised level
// someone has again puts them back to the default.
const LEVELS = [['ask', 'Ask first'], ['full', 'Full']]

// Allowed before levels existed means full access, as it was then.
export function levelOf(p) {
  return p.level === 'limited' || p.level === 'ask' ? p.level : 'full'
}

function entry(p, level) {
  return { id: p.id, name: p.name || p.id, handle: p.handle || '', level }
}

export function usePeople() {
  const [access, setAccess] = useState({ allowed: [], blocked: [], workspace: 'off' })
  const [requests, setRequests] = useState([])
  const [members, setMembers] = useState([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const reload = useCallback(async () => {
    try {
      const [saved, asked] = await Promise.all([
        window.mobius.storage.get(ACCESS),
        window.mobius.storage.get(REQUESTS),
      ])
      setAccess(normalize(saved))
      setRequests(Array.isArray(asked?.requests) ? asked.requests : [])
      setMembers(Array.isArray(asked?.members) ? asked.members : [])
    } catch {
      setError('Couldn’t load who has access. Try again in a moment.')
    }
  }, [])

  useEffect(() => { reload() }, [reload])

  const save = useCallback(async (next) => {
    setBusy(true)
    setError('')
    const previous = access
    setAccess(next)
    try {
      await window.mobius.storage.set(ACCESS, { ...next, updated_at: Date.now() })
    } catch {
      setAccess(previous)
      setError('Couldn’t save that. Nothing was changed.')
    }
    setBusy(false)
  }, [access])

  const others = useCallback((list, person) => list.filter((p) => p.id !== person.id), [])

  // Allowing someone starts them Limited; the owner raises them on purpose.
  // verdict is 'allow' (Limited), 'ask' or 'full' (raising a workspace member), or 'block'.
  const decide = useCallback((person, verdict) => save({
    ...access,
    allowed: verdict === 'block'
      ? others(access.allowed, person)
      : [...others(access.allowed, person), entry(person, verdict === 'allow' ? 'limited' : verdict)],
    blocked: verdict === 'block'
      ? [...others(access.blocked, person), entry(person)] : others(access.blocked, person),
  }), [access, others, save])

  // Keeps the person's place in the list.
  const setLevel = useCallback((person, level) => save({
    ...access,
    allowed: access.allowed.map((p) => (p.id === person.id ? entry(p, level) : p)),
  }), [access, save])

  const decided = useMemo(
    () => new Set([...access.allowed, ...access.blocked].map((p) => p.id)), [access])
  const pending = useMemo(
    () => requests.filter((r) => !decided.has(r.id)).sort((a, b) => (b.last_at || 0) - (a.last_at || 0)),
    [requests, decided])
  const using = useMemo(
    () => members.filter((m) => !decided.has(m.id)).sort((a, b) => (b.last_at || 0) - (a.last_at || 0)),
    [members, decided])

  const setWorkspace = useCallback((on) => save({ ...access, workspace: on ? 'limited' : 'off' }), [access, save])

  return { ...access, pending, using, decide, setLevel, setWorkspace, busy, reload, error }
}

function Row({ person, kind, children, meta }) {
  return (
    <div className={`sbp-person sbp-${kind}`}>
      <span className="sbp-avatar" aria-hidden="true">{initials(person.name)}</span>
      <div className="sbp-main">
        <div className="sbp-name">{person.name}</div>
        <div className="sbp-meta">{meta}</div>
      </div>
      <div className="sbp-actions">{children}</div>
    </div>
  )
}

export function People({ state }) {
  const { allowed, blocked, pending, using, workspace, decide, setLevel, setWorkspace, busy, error } = state
  const open = workspace === 'limited'
  const handle = (p) => (p.handle ? `@${p.handle}` : p.id)

  const allowBtn = (p) => (
    <button type="button" className="sbp-btn allow" disabled={busy} onClick={() => decide(p, 'allow')}
      aria-label={`Allow ${p.name}`}>
      <Check width={16} height={16} /><span>Allow</span>
    </button>
  )
  const blockBtn = (p) => (
    <button type="button" className="sbp-btn block" disabled={busy} onClick={() => decide(p, 'block')}
      aria-label={`Block ${p.name}`}>
      <MinusCircle width={16} height={16} /><span>Block</span>
    </button>
  )

  const fullBtn = (p) => (
    <>
      <button type="button" className="sbp-btn text" disabled={busy} onClick={() => decide(p, 'ask')}
        aria-label={`Give ${p.name} ask-first access`}>
        <span>Ask first</span>
      </button>
      <button type="button" className="sbp-btn text" disabled={busy} onClick={() => decide(p, 'full')}
        aria-label={`Give ${p.name} full access`}>
        <span>Full</span>
      </button>
    </>
  )

  return (
    <>
      <div className="sbp-switch">
        <Users className="sbp-switch-icon" width={22} height={22} aria-hidden="true" />
        <div className="sbp-switch-text" id="sbp-workspace-label">
          <b>Everyone in the workspace</b>
          {open
            ? 'On: every member can use the bot without asking. Guests and people from other organisations still need your Allow.'
            : 'Off: only people you allow get answers.'}
        </div>
        <button type="button" role="switch" className="sbp-toggle" aria-checked={open}
          aria-labelledby="sbp-workspace-label" disabled={busy} onClick={() => setWorkspace(!open)}>
          <span className="track"><span className="knob" /></span>
        </button>
      </div>

      {pending.length > 0 && (
        <div className="sbp-group" aria-label="Access requests">
          <p className="sbp-label">Requests <span className="sbp-count">{pending.length}</span></p>
          {pending.map((r) => (
            <Row key={r.id} person={r} kind="request"
              meta={`${handle(r)} · tried ${r.count > 1 ? `${r.count} times, last ` : ''}${ago(r.last_at)} in ${r.where || 'Slack'}`}>
              {allowBtn(r)}{blockBtn(r)}
            </Row>
          ))}
        </div>
      )}

      {using.length > 0 && (
        <div className="sbp-group" aria-label="Using it through workspace access">
          <p className="sbp-label">Using it as workspace members</p>
          {using.map((m) => (
            <Row key={m.id} person={m} kind="member"
              meta={`${handle(m)} · ${open ? 'default' : 'no access while workspace access is off'} · last ${ago(m.last_at)} in ${m.where || 'Slack'}`}>
              {fullBtn(m)}{blockBtn(m)}
            </Row>
          ))}
        </div>
      )}

      <div className="sbp-group" aria-label="Allowed people">
        <p className="sbp-label">People by name</p>
        {allowed.length === 0 ? (
          pending.length === 0 && !open ? (
            <div className="sbp-empty">
              <UserLock width={20} height={20} aria-hidden="true" />
              <span>Nobody can use the bot yet. @mention or DM it once in Slack yourself, and your request appears here to allow.</span>
            </div>
          ) : <p className="sbp-quiet">Nobody yet.</p>
        ) : allowed.map((p) => (
          <Row key={p.id} person={p} kind="allowed" meta={`${handle(p)} · ${LEVEL_TEXT[levelOf(p)]}`}>
            <div className="sbp-seg" role="group" aria-label={`What ${p.name} can do`}>
              {LEVELS.map(([level, label]) => (
                <button key={level} type="button" className={level} disabled={busy}
                  aria-pressed={levelOf(p) === level}
                  title={levelOf(p) === level ? 'Tap again to go back to the default' : undefined}
                  onClick={() => setLevel(p, levelOf(p) === level ? 'limited' : level)}>
                  {label}
                </button>
              ))}
            </div>
            {blockBtn(p)}
          </Row>
        ))}
      </div>

      {blocked.length > 0 && (
        <div className="sbp-group" aria-label="Blocked people">
          <p className="sbp-label">Blocked</p>
          {blocked.map((p) => (
            <Row key={p.id} person={p} kind="blocked" meta={`${handle(p)} · gets no access and no new requests`}>
              {allowBtn(p)}
            </Row>
          ))}
        </div>
      )}
      {error && <p className="sbp-error" role="alert">{error}</p>}
    </>
  )
}
