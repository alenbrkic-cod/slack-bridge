import React, { useCallback, useMemo, useState } from 'react'
import { Chats, Eye, Lock, Notebook, Trash } from '@openai/apps-sdk-ui/components/Icon'

// The bridge job writes channels.json (the channels the bot is in, the notes it
// keeps per conversation, and each watched channel's day); this window writes
// only channels-owner.json, the owner's choices: which channels are watched
// and which notes were deleted. The job reads it every minute.
const CHANNELS = 'channels.json'
const OWNER = 'channels-owner.json'
// Which chats a note reaches: those at its writer's level or below.
const NOTE_LEVEL = {
  full: 'given to every chat here',
  limited: 'not given to Full chats',
  ask: 'not given to Full chats',
  watching: 'only for reading along',
}

export const CHANNELS_CSS = `
  .sbc-list { display: flex; flex-direction: column; }
  .sbc-item { padding: 10px 0; border-top: 1px solid var(--border); }
  .sbc-item:first-child { border-top: 0; }
  .sbc-head { display: flex; align-items: center; gap: 12px; }
  .sbc-icon { flex: none; width: 32px; height: 32px; border-radius: 10px; display: grid; place-items: center;
    background: var(--surface-2); color: var(--muted); }
  .sbc-item.on .sbc-icon { background: color-mix(in srgb, var(--accent) 16%, transparent); color: var(--accent-text); }
  .sbc-main { flex: 1; min-width: 0; }
  .sbc-name { font-size: 14px; font-weight: 600; display: flex; align-items: center; gap: 6px; }
  .sbc-name svg { color: var(--muted); }
  .sbc-meta { font-size: 12.5px; color: var(--muted); line-height: 1.4; margin-top: 2px; }
  .sbc-meta .offered { color: var(--accent-text); }
  .sbc-meta .failed { color: var(--danger-text); }
  .sbc-notes { margin: 6px 0 0 44px; font-size: 13px; }
  .sbc-notes summary { cursor: pointer; min-height: 32px; display: inline-flex; align-items: center; gap: 6px;
    color: var(--accent-text); font-weight: 600; }
  .sbc-notes summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 6px; }
  .sbc-note { display: flex; align-items: flex-start; gap: 8px; padding: 6px 0; border-top: 1px solid var(--border); }
  .sbc-note:first-of-type { border-top: 0; }
  .sbc-note-text { flex: 1; min-width: 0; line-height: 1.45; color: var(--text); }
  .sbc-note-by { display: block; color: var(--muted); font-size: 12px; margin-top: 2px; }
  .sbc-del { flex: none; width: 44px; height: 36px; border: 0; border-radius: 8px; background: transparent;
    color: var(--muted); cursor: pointer; display: grid; place-items: center; }
  .sbc-del:hover { color: var(--danger-text); background: color-mix(in srgb, var(--danger) 10%, transparent); }
  .sbc-del:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .sbc-label { font-size: 12.5px; font-weight: 650; color: var(--muted); text-transform: uppercase;
    letter-spacing: .04em; margin: 16px 0 4px; }
`

function ago(seconds) {
  if (!seconds) return ''
  const diff = Math.max(0, Date.now() / 1000 - seconds)
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
  if (diff < 3600) return rtf.format(-Math.max(1, Math.round(diff / 60)), 'minute')
  if (diff < 86400) return rtf.format(-Math.round(diff / 3600), 'hour')
  return rtf.format(-Math.round(diff / 86400), 'day')
}

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many}`
}

export function useChannels() {
  const [data, setData] = useState({ channels: [], notes: {}, watch: {}, limits: {} })
  const [choices, setChoices] = useState({ watched: [], deleted_notes: [] })
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const reload = useCallback(async () => {
    try {
      const [saved, owner] = await Promise.all([
        window.mobius.storage.get(CHANNELS), window.mobius.storage.get(OWNER),
      ])
      setData({
        channels: Array.isArray(saved?.channels) ? saved.channels : [],
        notes: saved?.notes || {}, watch: saved?.watch || {}, limits: saved?.limits || {},
        updated: !!saved,
      })
      setChoices({
        watched: Array.isArray(owner?.watched) ? owner.watched : [],
        deleted_notes: Array.isArray(owner?.deleted_notes) ? owner.deleted_notes : [],
      })
    } catch {
      setError('Couldn’t read the channels. They will reload shortly.')
    }
  }, [])

  const save = useCallback(async (next) => {
    setBusy(true)
    const previous = choices
    setChoices(next)
    try {
      await window.mobius.storage.set(OWNER, { ...next, updated_at: Date.now() })
      setError('')
    } catch {
      setChoices(previous)
      setError('Couldn’t save that. Nothing was changed.')
    }
    setBusy(false)
  }, [choices])

  const setWatched = useCallback((id, on) => save({
    ...choices,
    watched: on ? [...choices.watched.filter((x) => x !== id), id] : choices.watched.filter((x) => x !== id),
  }), [choices, save])

  // Only the newest few hundred deletions matter: the job drops a note once.
  const deleteNote = useCallback((id) => save({
    ...choices, deleted_notes: [...choices.deleted_notes, id].slice(-300),
  }), [choices, save])

  return { ...data, choices, error, busy, reload, setWatched, deleteNote }
}

function Notes({ notes, onDelete, busy }) {
  if (!notes.length) return null
  return (
    <details className="sbc-notes">
      <summary><Notebook width={16} height={16} aria-hidden="true" />{plural(notes.length, 'note', 'notes')}</summary>
      {notes.map((n) => (
        <div className="sbc-note" key={n.id}>
          <span className="sbc-note-text">
            {n.text}
            <span className="sbc-note-by">
              from {n.by === 'watching' ? 'reading along' : (n.by || 'Slack')}
              {` · ${NOTE_LEVEL[n.level] || NOTE_LEVEL.watching}`} · {ago(n.at)}
            </span>
          </span>
          <button type="button" className="sbc-del" disabled={busy} onClick={() => onDelete(n.id)}
            aria-label={`Delete note: ${n.text}`}>
            <Trash width={16} height={16} />
          </button>
        </div>
      ))}
    </details>
  )
}

function watchLine(w, limits) {
  if (!w || !w.day || w.day !== new Date().toISOString().slice(0, 10)) {
    return <>Reading along. Nothing to look at yet today.</>
  }
  const parts = [`${plural(w.looks || 0, 'look', 'looks')} and ${plural(w.offers || 0, 'offer', 'offers')} today`]
  if (w.offers >= (limits.offers_per_day || 3)) parts.push('done offering for today')
  if (w.looking) parts.push('reading now')
  else if (w.waiting) parts.push(`${plural(w.waiting, 'new message', 'new messages')} waiting`)
  const last = w.last
  return (
    <>
      {parts.join(' · ')}
      {last?.outcome && (
        <>
          {' · last: '}
          <span className={last.outcome === 'offered help' ? 'offered' : last.outcome === 'failed' ? 'failed' : ''}>
            {last.outcome}{last.detail && last.outcome !== 'nothing to add' ? ` (${last.detail})` : ''}
          </span>
          {' '}{ago(last.at)}
        </>
      )}
    </>
  )
}

export function Channels({ state }) {
  const { channels, notes, watch, limits, choices, error, busy, setWatched, deleteNote, updated } = state
  const deleted = useMemo(() => new Set(choices.deleted_notes), [choices.deleted_notes])
  const notesFor = (id) => (notes[id]?.notes || []).filter((n) => !deleted.has(n.id))
  const listed = new Set(channels.map((c) => c.id))
  const others = Object.keys(notes).filter((id) => !listed.has(id) && notesFor(id).length)

  return (
    <>
      {channels.length === 0 && (
        <p className="sb-empty">
          {updated ? 'The bot isn’t in any channels yet. Invite it with /invite in Slack.'
            : 'The channel list appears within a few minutes of the bridge connecting.'}
        </p>
      )}
      <div className="sbc-list">
        {channels.map((c) => {
          const on = choices.watched.includes(c.id)
          const list = notesFor(c.id)
          const label = `Read along in #${c.name}`
          return (
            <div className={`sbc-item ${on ? 'on' : ''}`} key={c.id}>
              <div className="sbc-head">
                <span className="sbc-icon" aria-hidden="true">
                  {on ? <Eye width={18} height={18} /> : <Chats width={18} height={18} />}
                </span>
                <div className="sbc-main">
                  <div className="sbc-name">
                    #{c.name}{c.private && <Lock width={14} height={14} aria-label="private channel" />}
                  </div>
                  <div className="sbc-meta">
                    {on ? watchLine(watch[c.id], limits) : 'Answers when asked'}
                  </div>
                </div>
                <button type="button" role="switch" className="sbp-toggle" aria-checked={on}
                  aria-label={label} disabled={busy} onClick={() => setWatched(c.id, !on)}>
                  <span className="track"><span className="knob" /></span>
                </button>
              </div>
              <Notes notes={list} onDelete={deleteNote} busy={busy} />
            </div>
          )
        })}
      </div>
      {others.length > 0 && (
        <>
          <p className="sbc-label">Other conversations</p>
          <div className="sbc-list">
            {others.map((id) => (
              <div className="sbc-item" key={id}>
                <div className="sbc-head">
                  <span className="sbc-icon" aria-hidden="true"><Notebook width={18} height={18} /></span>
                  <div className="sbc-main">
                    <div className="sbc-name">{notes[id].where || id}</div>
                  </div>
                </div>
                <Notes notes={notesFor(id)} onDelete={deleteNote} busy={busy} />
              </div>
            ))}
          </div>
        </>
      )}
      {error && <p className="sbp-error" role="alert">{error}</p>}
    </>
  )
}
